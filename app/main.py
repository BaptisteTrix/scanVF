"""Serveur local : import par lien, téléchargement fidèle, traduction hors-ligne, lecteur."""
from __future__ import annotations

import json
import os
import queue
import re
import threading
import time
import unicodedata
from pathlib import Path

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel
import requests

from . import ai, db, scraper

ROOT = Path(__file__).resolve().parent
LIB = Path(os.environ.get("SCANFR_LIBRARY", ROOT.parent / "library")).resolve()
LIB.mkdir(parents=True, exist_ok=True)
db.init(LIB / "scanfr.db")

app = FastAPI(title="Scan FR")
dl_q: "queue.Queue[tuple]" = queue.Queue()
tr_q: "queue.Queue[tuple]" = queue.Queue()
state_lock = threading.Lock()
status: dict[str, dict] = {}  # "serie/chap" -> {stage, done, total, error}


def slug(s: str) -> str:
    s = unicodedata.normalize("NFKD", s).encode("ascii", "ignore").decode()
    return re.sub(r"[^a-z0-9]+", "-", s.lower()).strip("-")[:60] or "serie"


ANILIST_Q = """query($s:String){Media(search:$s,type:MANGA){title{romaji english}
bannerImage coverImage{extraLarge color} description(asHtml:false) genres averageScore status chapters startDate{year}
characters(perPage:30,sort:[ROLE,RELEVANCE]){nodes{name{first last full alternative}}}}}"""


def _char_names(m: dict) -> list[str]:
    """Prénoms, noms de famille et surnoms des personnages, sans doublons."""
    out: list[str] = []
    for n in ((m.get("characters") or {}).get("nodes") or []):
        nm = n.get("name") or {}
        for v in [nm.get("first"), nm.get("last"), *(nm.get("alternative") or [])]:
            if v and len(v) >= 3 and v not in out:
                out.append(v)
    return out


def series_entries(serie: str) -> list[dict]:
    """Noms à ne pas traduire : personnages AniList + glossaire personnel (« Terme » ou « Terme=Traduction »)."""
    sm = db.load_series(serie) or {}
    meta = sm.get("meta") or {}
    if "characters" not in meta:  # séries importées avant cette fonction : on récupère les personnages une fois
        try:
            r = requests.post("https://graphql.anilist.co", json={"query": ANILIST_Q, "variables": {"s": meta.get("query") or sm.get("title", "")}}, timeout=15)
            meta["characters"] = _char_names(r.json()["data"]["Media"])
            db.series_upsert(serie, meta=meta)
        except Exception:
            pass
    out = [{"src": n} for n in meta.get("characters", [])]
    for e in sm.get("glossary", []):
        src, _, dst = e.partition("=")
        if src.strip():
            out.append({"src": src.strip(), "dst": dst.strip() or src.strip(), "strong": True})
    return out


def fetch_meta(query: str, sdir: Path) -> dict:
    """Infos + couverture + bannière depuis AniList (gratuit, sans clé). Stockées en local pour rester hors-ligne."""
    try:
        r = requests.post("https://graphql.anilist.co", json={"query": ANILIST_Q, "variables": {"s": query}}, timeout=15)
        m = r.json()["data"]["Media"]
    except Exception:
        return {}
    out = {
        "alt_title": (m["title"].get("english") or m["title"].get("romaji")),
        "romaji": m["title"].get("romaji"),
        "description": re.sub(r"<[^>]+>", " ", (m.get("description") or "")).strip(),
        "genres": m.get("genres") or [],
        "score": m.get("averageScore"),
        "status": m.get("status"),
        "year": (m.get("startDate") or {}).get("year"),
        "total_chapters": m.get("chapters"),
        "color": (m.get("coverImage") or {}).get("color"),
        "query": query,
        "characters": _char_names(m),
    }
    sdir.mkdir(parents=True, exist_ok=True)
    for key, url in (("cover", (m.get("coverImage") or {}).get("extraLarge")), ("banner", m.get("bannerImage"))):
        if url:
            try:
                data = requests.get(url, timeout=30).content
                (sdir / f"{key}.jpg").write_bytes(data)
                out[key] = f"{key}.jpg"
            except Exception:
                pass
    return out


def chapter_meta(serie: str, cdir_name: str, create: bool = True) -> dict | None:
    """État d'un chapitre depuis la base, recoupé avec les fichiers réellement présents sur le disque
    (dossier supprimé à la main, images manquantes : le chapitre repasse en « non téléchargé » et peut être repris)."""
    cm = db.load_chapter(serie, cdir_name)
    if cm is None:
        return None
    cdir = LIB / serie / cdir_name

    def listing(sub: str) -> set[str]:
        try:
            return {e.name for e in os.scandir(cdir / sub) if e.is_file() and not e.name.endswith(".part")}
        except OSError:
            return set()

    files = listing("orig")
    fix: dict = {}
    if cm["downloaded"] and (not files or any(p not in files for p in cm["pages"])):
        fix.update(downloaded=False, translated=False, fr_pages=[], pages=sorted(files))
    elif not cm["pages"] and files:
        fix.update(pages=sorted(files))
    if cm["translated"] and "downloaded" not in fix:
        frs = listing("fr")
        if any(Path(p).stem + ".png" not in frs for p in cm["pages"]):
            fix.update(translated=False, fr_pages=[n for n in (Path(p).stem + ".png" for p in cm["pages"]) if n in frs])
    if fix:
        cm.update(fix)
        if create:
            db.chapter_update(serie, cdir_name, **fix)
    return cm


def set_status(key, **kw):
    with state_lock:
        status.setdefault(key, {}).update(kw)


# ---------------- workers ----------------
ACTIVE = {"queued", "listing", "downloading", "queued_translation", "translating"}
paused = threading.Event()          # posé = tout est en pause
gens: dict[str, int] = {}           # "serie/chap" -> génération : annuler = l'incrémenter


class Cancelled(Exception):
    pass


def _bump(key) -> int:
    with state_lock:
        gens[key] = gens.get(key, 0) + 1
        return gens[key]


def alive(key, g) -> bool:
    return gens.get(key) == g


def checkpoint(key, g):
    """Appelé entre deux pages : attend si en pause, s'arrête si annulé."""
    while paused.is_set() and alive(key, g):
        time.sleep(0.4)
    if not alive(key, g):
        raise Cancelled()


def enqueue_dl(serie, cdir, url, referer):
    key = f"{serie}/{cdir}"
    g = _bump(key)
    set_status(key, stage="queued", done=0, total=0, error=None)
    dl_q.put((serie, cdir, url, referer, g))


def enqueue_tr(serie, cdir, src, tgt, total=0):
    key = f"{serie}/{cdir}"
    g = _bump(key)
    set_status(key, stage="queued_translation", done=0, total=total, error=None)
    tr_q.put((serie, cdir, src, tgt, g))


def cancel(key):
    _bump(key)  # les tâches en attente ou en cours de ce chapitre deviennent obsolètes
    with state_lock:
        st = status.get(key)
        if st and st.get("stage") in ACTIVE:
            st.update(stage="cancelled", error=None)


def download_worker():
    while True:
        serie, cdir_name, url, referer, g = dl_q.get()
        key = f"{serie}/{cdir_name}"
        cdir = LIB / serie / cdir_name
        try:
            checkpoint(key, g)
            set_status(key, stage="listing", done=0, total=0, error=None)
            meta = chapter_meta(serie, cdir_name) or {}
            pages = scraper.chapter_pages(url)
            if not pages:
                raise RuntimeError("Aucune image trouvée (site protégé ou chargé en JavaScript ?)")
            (cdir / "orig").mkdir(parents=True, exist_ok=True)
            checkpoint(key, g)
            set_status(key, stage="downloading", total=len(pages))
            files = []
            for i, pu in enumerate(pages, 1):
                checkpoint(key, g)
                stem = str(cdir / "orig" / f"{i:03d}")
                existing = [f for f in (cdir / "orig").glob(f"{i:03d}.*") if f.suffix != ".part"]
                if existing:
                    files.append(existing[0].name)
                else:
                    last = None
                    for attempt in range(3):
                        try:
                            files.append(Path(scraper.download(pu, url, stem)).name)
                            break
                        except Exception as e:  # réseau capricieux
                            last = e; time.sleep(1.5 * (attempt + 1))
                    else:
                        raise RuntimeError(f"Page {i} : {last}")
                set_status(key, done=i)
            checkpoint(key, g)
            db.chapter_update(serie, cdir_name, pages=files, downloaded=True)
            meta = chapter_meta(serie, cdir_name) or meta
            set_status(key, stage="downloaded")
            if meta.get("want_translate"):
                enqueue_tr(serie, cdir_name, meta["src"], meta["tgt"], len(files))
        except Cancelled:
            pass
        except Exception as e:
            if alive(key, g):
                set_status(key, stage="error", error=str(e))
        finally:
            dl_q.task_done()


def translate_worker():
    while True:
        serie, cdir_name, src, tgt, g = tr_q.get()
        key = f"{serie}/{cdir_name}"
        cdir = LIB / serie / cdir_name
        try:
            checkpoint(key, g)
            from . import translate  # import tardif (modèles lourds)
            meta = chapter_meta(serie, cdir_name) or {}
            (cdir / "fr").mkdir(exist_ok=True)
            pages = meta["pages"]
            set_status(key, stage="translating", done=0, total=len(pages), error=None)
            out = []
            names = series_entries(serie)
            for i, name in enumerate(pages, 1):
                checkpoint(key, g)
                dst = cdir / "fr" / (Path(name).stem + ".png")
                if not dst.exists():
                    tmp = dst.with_name(dst.stem + ".part.png")
                    translate.translate_page(str(cdir / "orig" / name), str(tmp), src, tgt, names)
                    if not alive(key, g):      # annulé pendant le calcul : on jette la page en cours
                        tmp.unlink(missing_ok=True)
                        raise Cancelled()
                    tmp.replace(dst)
                out.append(dst.name)
                db.chapter_update(serie, cdir_name, fr_pages=out)
                set_status(key, done=i)
            db.chapter_update(serie, cdir_name, translated=True)
            set_status(key, stage="done")
        except Cancelled:
            pass
        except Exception as e:
            if alive(key, g):
                set_status(key, stage="error", error=f"Traduction : {e}")
        finally:
            tr_q.task_done()


def backfill_meta():
    """Au démarrage : récupère couverture/bannière/personnages des séries qui n'en ont pas encore (importées avant)."""
    for sl in db.slugs():
        sm = db.load_series(sl)
        if not sm or (sm.get("meta") or {}).get("cover"):
            continue
        new = fetch_meta(sm.get("title", ""), LIB / sl)
        if new:
            db.series_upsert(sl, meta=new)


@app.on_event("startup")
def start_workers():
    n = db.import_legacy(LIB)   # reprend les anciens series.json / chapter.json (une seule fois)
    if n:
        print(f"[scanfr] {n} manga(s) repris dans la base {LIB / 'scanfr.db'}")
    threading.Thread(target=backfill_meta, daemon=True).start()
    threading.Thread(target=download_worker, daemon=True).start()
    threading.Thread(target=translate_worker, daemon=True).start()


# ---------------- API ----------------
class InspectIn(BaseModel):
    url: str
    js: bool = False


class ImportIn(BaseModel):
    url: str
    title: str
    chapters: list[dict]  # [{url,title,number,index}]
    translate: bool = True
    src: str = "en"
    tgt: str = "fr"


@app.post("/api/inspect")
def api_inspect(body: InspectIn):
    try:
        return scraper.inspect(body.url.strip(), body.js)
    except Exception as e:
        raise HTTPException(400, f"Impossible de lire cette page : {e}")


@app.post("/api/import")
def api_import(body: ImportIn):
    s = slug(body.title)
    sdir = LIB / s
    sdir.mkdir(parents=True, exist_ok=True)
    sm = db.load_series(s)
    if not sm:
        db.series_upsert(s, title=body.title, source=body.url, orig_source=body.url)
        sm = db.load_series(s)
    if not sm["meta"]:
        db.series_upsert(s, meta=fetch_meta(body.title, sdir))
    known = {}
    for c0 in sm["chapters"]:   # retrouvé par son lien actuel OU par son lien d'origine (si l'utilisateur l'a changé)
        known[c0["url"]] = c0
        known.setdefault(c0.get("orig_url") or c0["url"], c0)
    for c in body.chapters:
        dname = f"{int(c.get('index') or len(known) + 1):04d}"
        entry = known.get(c["url"]) or {"url": c["url"], "dir": dname}
        entry.setdefault("orig_url", entry["url"])
        entry.update(title=c.get("title") or f"Chapitre {dname}", number=c.get("number"), index=c.get("index"))
        known[c["url"]] = entry
        (sdir / entry["dir"]).mkdir(exist_ok=True)
        db.entry_upsert(s, entry["dir"], url=entry["url"], orig_url=entry["orig_url"], title=entry["title"],
                        number=entry["number"], idx=entry["index"])
        db.chapter_update(s, entry["dir"], want_translate=body.translate, src=body.src, tgt=body.tgt)
        cm = chapter_meta(s, entry["dir"])
        if not cm["downloaded"]:
            enqueue_dl(s, entry["dir"], entry["url"], entry["url"])
        elif body.translate and not cm["translated"]:
            enqueue_tr(s, entry["dir"], body.src, body.tgt, len(cm["pages"]))
    return {"slug": s, "count": len(body.chapters)}


@app.get("/api/library")
def api_library():
    out = []
    for r in db.library():
        meta = r["meta"] or {}
        out.append({"slug": r["slug"], "title": r["title"], "chapters": r["chapters"], "translated": int(r["translated"]),
                    "cover": f"/library/{r['slug']}/{meta['cover']}" if meta.get("cover") else None,
                    "color": meta.get("color")})
    return out


@app.get("/api/series/{s}")
def api_series(s: str):
    m = db.load_series(s)
    if not m:
        raise HTTPException(404)
    for c in m["chapters"]:
        cm = chapter_meta(s, c["dir"]) or {}
        c.update(downloaded=bool(cm.get("downloaded")), translated=bool(cm.get("translated")),
                 pages=len(cm.get("pages", [])), status=status.get(f"{s}/{c['dir']}"))
    meta = m.get("meta") or {}
    for k in ("cover", "banner"):
        if meta.get(k):
            meta[k] = f"/library/{s}/{meta[k]}"
    m["meta"] = meta
    return m


class MetaIn(BaseModel):
    query: str


@app.post("/api/series/{s}/meta")
def api_meta(s: str, body: MetaIn):
    """Relance la recherche de couverture avec un autre nom (si le premier résultat était faux)."""
    if not db.series_exists(s):
        raise HTTPException(404)
    meta = fetch_meta(body.query, LIB / s)
    if not meta:
        raise HTTPException(404, "Aucun résultat")
    db.series_upsert(s, meta=meta)
    return {"ok": True}


class GlossaryIn(BaseModel):
    entries: list[str]


@app.post("/api/series/{s}/glossary")
def api_glossary(s: str, body: GlossaryIn):
    if not db.series_exists(s):
        raise HTTPException(404)
    db.series_upsert(s, glossary=[e.strip() for e in body.entries if e.strip()][:200])
    return {"ok": True}


@app.post("/api/chapter/{s}/{c}/retranslate")
def api_chapter_retranslate(s: str, c: str):
    """Efface la version française et la refait (ex. après avoir ajouté des noms au glossaire)."""
    import shutil
    cm = chapter_meta(s, c)
    if not cm or not cm["downloaded"]:
        raise HTTPException(404)
    key = f"{s}/{c}"
    if (status.get(key) or {}).get("stage") in ACTIVE:
        raise HTTPException(409, "Une tâche est déjà en cours sur ce chapitre")
    shutil.rmtree(LIB / s / c / "fr", ignore_errors=True)
    db.chapter_update(s, c, translated=False, fr_pages=[], want_translate=True)
    enqueue_tr(s, c, cm["src"], cm["tgt"], len(cm["pages"]))
    return {"ok": True}


@app.get("/api/chapter/{s}/{c}")
def api_chapter(s: str, c: str):
    cm = chapter_meta(s, c)
    if not cm:
        raise HTTPException(404, "Chapitre inconnu")
    base = f"/library/{s}/{c}"
    return {
        "title": cm.get("title"),
        "orig": [f"{base}/orig/{p}" for p in cm.get("pages", [])],
        "fr": ([f"{base}/fr/{Path(p).stem}.png" if (LIB / s / c / "fr" / f"{Path(p).stem}.png").exists()
                else f"{base}/orig/{p}" for p in cm.get("pages", [])] if cm.get("fr_pages") else []),
        "translated": bool(cm.get("translated")),
    }


def _check_url(url: str) -> str:
    url = (url or "").strip()
    if not re.match(r"^https?://[^\s]+$", url):
        raise HTTPException(400, "Le lien doit commencer par http:// ou https://")
    return url


class TestIn(BaseModel):
    url: str


@app.post("/api/test_link")
def api_test_link(body: TestIn):
    """Vérifie qu'un lien de chapitre donne bien des pages (sans rien enregistrer)."""
    url = _check_url(body.url)
    try:
        pages = scraper.chapter_pages(url)
    except Exception as e:
        raise HTTPException(400, f"Lien illisible : {e}")
    if not pages:
        raise HTTPException(400, "Aucune image trouvée sur cette page")
    return {"pages": len(pages), "first": pages[0]}


class LinkIn(BaseModel):
    url: str
    restart: bool = False


@app.post("/api/chapter/{s}/{c}/link")
def api_chapter_link(s: str, c: str, body: LinkIn):
    """Change le lien source d'un chapitre. L'ancien lien d'origine est conservé pour pouvoir le rétablir."""
    import shutil
    url = _check_url(body.url)
    sm = db.load_series(s)
    entry = next((e for e in (sm or {}).get("chapters", []) if e.get("dir") == c), None)
    if not entry:
        raise HTTPException(404, "Chapitre inconnu")
    orig = entry.get("orig_url") or entry["url"]
    db.entry_upsert(s, c, url=url, orig_url=orig)
    cm = chapter_meta(s, c) or {}
    cdir, key = LIB / s / c, f"{s}/{c}"
    if body.restart or not cm.get("downloaded"):
        cancel(key)
        shutil.rmtree(cdir / "orig", ignore_errors=True)
        shutil.rmtree(cdir / "fr", ignore_errors=True)
        db.chapter_update(s, c, pages=[], fr_pages=[], downloaded=False, translated=False)
        enqueue_dl(s, c, url, url)
    return {"ok": True, "url": url, "orig_url": orig}


class SourceIn(BaseModel):
    url: str


@app.post("/api/series/{s}/source")
def api_series_source(s: str, body: SourceIn):
    """Change le lien du manga (utilisé par « Ajouter des chapitres »). L'ancien est conservé."""
    url = _check_url(body.url)
    sm = db.load_series(s)
    if not sm:
        raise HTTPException(404)
    orig = sm.get("orig_source") or sm.get("source")
    db.series_upsert(s, source=url, orig_source=orig)
    return {"ok": True, "source": url, "orig_source": orig}


@app.post("/api/series/{s}/resume_all")
def api_resume_all(s: str):
    """Relance tous les chapitres de la série qui ne sont pas (entièrement) téléchargés ou traduits."""
    sm = db.load_series(s)
    if not sm:
        raise HTTPException(404)
    n = 0
    for c in sm["chapters"]:
        key = f"{s}/{c['dir']}"
        if (status.get(key) or {}).get("stage") in ACTIVE:
            continue
        cm = chapter_meta(s, c["dir"])
        if not cm:
            continue
        if not cm["downloaded"]:
            enqueue_dl(s, c["dir"], cm["url"], cm["url"]); n += 1
        elif cm["want_translate"] and not cm["translated"]:
            enqueue_tr(s, c["dir"], cm["src"], cm["tgt"], len(cm["pages"])); n += 1
    return {"queued": n}


@app.get("/api/state")
def api_state():
    with state_lock:
        return {"paused": paused.is_set(), "active": sum(1 for v in status.values() if v.get("stage") in ACTIVE)}


class CtlIn(BaseModel):
    action: str  # pause | resume | cancel_all


@app.post("/api/control")
def api_control(body: CtlIn):
    if body.action == "pause":
        paused.set()
    elif body.action == "resume":
        paused.clear()
    elif body.action == "cancel_all":
        for key in list(status):
            cancel(key)
        paused.clear()
    else:
        raise HTTPException(400, "action inconnue")
    return api_state()


@app.post("/api/chapter/{s}/{c}/cancel")
def api_chapter_cancel(s: str, c: str):
    cancel(f"{s}/{c}")
    return {"ok": True}


@app.post("/api/chapter/{s}/{c}/resume")
def api_chapter_resume(s: str, c: str):
    """Relance un chapitre annulé / en erreur / interrompu, ou lance la traduction d'un chapitre en VO."""
    cm = chapter_meta(s, c)
    if not cm:
        raise HTTPException(404, "Chapitre inconnu de cette série")
    key = f"{s}/{c}"
    if (status.get(key) or {}).get("stage") in ACTIVE:
        return {"ok": True}
    if not cm["downloaded"]:
        enqueue_dl(s, c, cm["url"], cm["url"])
    elif not cm["translated"]:
        db.chapter_update(s, c, want_translate=True)
        enqueue_tr(s, c, cm["src"], cm["tgt"], len(cm["pages"]))
    return {"ok": True}


@app.get("/api/jobs")
def api_jobs():
    with state_lock:
        return {k: v for k, v in status.items() if v.get("stage") not in ("done", "downloaded") or True}


@app.delete("/api/series/{s}")
def api_delete(s: str):
    import shutil
    if not re.fullmatch(r"[a-z0-9-]+", s) or not (db.series_exists(s) or (LIB / s).is_dir()):
        raise HTTPException(404)
    shutil.rmtree(LIB / s, ignore_errors=True)
    db.delete_series(s)
    return {"ok": True}


# ---------------- progression de lecture (dans la base : partagée entre appareils) ----------------
def _ids(s: str, c: str):
    if not (re.fullmatch(r"[a-z0-9-]+", s) and re.fullmatch(r"[0-9]{1,6}", c)):
        raise HTTPException(400, "Identifiant invalide")


def me(request: Request) -> dict:
    u = getattr(request.state, "user", None)
    if not u:
        raise HTTPException(401, "Connexion requise")
    return u


@app.get("/api/progress")
def api_progress(request: Request):
    return db.progress_all(me(request)["id"])


@app.get("/api/progress/{s}/{c}")
def api_progress_get(s: str, c: str, request: Request):
    _ids(s, c)
    return db.progress_get(me(request)["id"], s, c)


class ProgIn(BaseModel):
    s: str
    c: str
    pos: float | None = None
    read: bool | None = None


@app.post("/api/progress")
def api_progress_set(body: ProgIn, request: Request):
    _ids(body.s, body.c)
    db.progress_set(me(request)["id"], body.s, body.c, pos=body.pos, read=body.read)
    return {"ok": True}


class ProgImport(BaseModel):
    read: dict = {}
    last: str | None = None


@app.post("/api/progress/import")
def api_progress_import(body: ProgImport, request: Request):
    db.progress_import(me(request)["id"], body.read, body.last)
    return {"ok": True}


# ---------------- comptes ----------------
COOKIE = "scanfr_session"
_fails: dict[str, list[float]] = {}


@app.middleware("http")
async def auth_mw(request: Request, call_next):
    p = request.url.path
    request.state.user = db.session_user(request.cookies.get(COOKIE))
    public = p.startswith("/fonts/") or p in ("/", "/reader", "/manifest.webmanifest", "/icon.svg") or p.startswith("/api/auth/") or p in ("/favicon.ico",)
    if not public and not request.state.user:
        return JSONResponse({"detail": "Connexion requise"}, status_code=401)
    return await call_next(request)


class AuthIn(BaseModel):
    name: str
    password: str


def _client_key(request: Request, name: str) -> str:
    return f"{request.client.host if request.client else '?'}|{name.lower()}"


def _set_cookie(resp: JSONResponse, tok: str) -> None:
    resp.set_cookie(COOKIE, tok, max_age=90 * 86400, httponly=True, samesite="lax", path="/")


@app.get("/api/auth/me")
def auth_me(request: Request):
    u = request.state.user
    return {"user": u, "users": db.user_count(), "signup": db.user_count() == 0 or os.environ.get("SCANFR_SIGNUP", "1") != "0"}


@app.post("/api/auth/register")
def auth_register(body: AuthIn, request: Request):
    name = body.name.strip()
    if not re.fullmatch(r"[\w .@-]{2,32}", name):
        raise HTTPException(400, "Nom : 2 à 32 caractères (lettres, chiffres, espace, . - _ @)")
    if len(body.password) < 6:
        raise HTTPException(400, "Mot de passe : 6 caractères minimum")
    if db.user_count() and os.environ.get("SCANFR_SIGNUP", "1") == "0":
        raise HTTPException(403, "Les inscriptions sont désactivées")
    try:
        uid = db.user_create(name, body.password)
    except ValueError as e:
        raise HTTPException(409, str(e))
    resp = JSONResponse({"user": {"id": uid, "name": name}})
    _set_cookie(resp, db.session_new(uid))
    return resp


@app.post("/api/auth/login")
def auth_login(body: AuthIn, request: Request):
    k = _client_key(request, body.name)
    now = time.time()
    f = [t for t in _fails.get(k, []) if now - t < 60]
    if len(f) >= 5:
        raise HTTPException(429, "Trop d'essais : réessayez dans une minute")
    uid = db.user_login(body.name.strip(), body.password)
    if uid is None:
        _fails[k] = f + [now]
        raise HTTPException(401, "Nom ou mot de passe incorrect")
    _fails.pop(k, None)
    with db.tx() as c:
        name = c.execute("SELECT name FROM users WHERE id=?", (uid,)).fetchone()["name"]
    resp = JSONResponse({"user": {"id": uid, "name": name}})
    _set_cookie(resp, db.session_new(uid))
    return resp


@app.post("/api/auth/logout")
def auth_logout(request: Request):
    db.session_end(request.cookies.get(COOKIE))
    resp = JSONResponse({"ok": True})
    resp.delete_cookie(COOKIE, path="/")
    return resp


class PwIn(BaseModel):
    old: str
    new: str


@app.post("/api/auth/password")
def auth_password(body: PwIn, request: Request):
    if len(body.new) < 6:
        raise HTTPException(400, "Mot de passe : 6 caractères minimum")
    if not db.user_password(me(request)["id"], body.old, body.new):
        raise HTTPException(403, "Ancien mot de passe incorrect")
    resp = JSONResponse({"ok": True})
    _set_cookie(resp, db.session_new(me(request)["id"]))
    return resp


# ---------------- réglages de l'analyse (OCR classique / IA) ----------------
@app.get("/api/settings/ai")
def api_ai_get():
    return ai.settings()


class AiIn(BaseModel):
    enabled: bool | None = None
    key: str | None = None
    model: str | None = None


@app.post("/api/settings/ai")
def api_ai_set(body: AiIn):
    if body.model is not None and body.model.strip() and not re.fullmatch(r"[\w.\-]{3,60}", body.model.strip()):
        raise HTTPException(400, "Nom de modèle invalide")
    if body.key and not re.fullmatch(r"[\w\-]{20,300}", body.key.strip()):
        raise HTTPException(400, "Clé API invalide")
    ai.configure(body.enabled, body.key, body.model)
    return ai.settings()


@app.post("/api/settings/ai/test")
def api_ai_test():
    return ai.test() | {"settings": ai.settings()}


class ImagesOnly(StaticFiles):
    """Ne sert que les images : la base (scanfr.db) et les fichiers de sauvegarde ne sont jamais téléchargeables."""
    async def get_response(self, path, scope):
        if Path(path).suffix.lower() not in {".webp", ".png", ".jpg", ".jpeg", ".avif", ".gif"}:
            raise HTTPException(404)
        return await super().get_response(path, scope)


app.mount("/fonts", StaticFiles(directory=ROOT / "static" / "fonts"), name="fonts")
app.mount("/library", ImagesOnly(directory=LIB), name="library")


@app.get("/manifest.webmanifest")
def manifest():
    return JSONResponse({"name": "Scan FR", "short_name": "Scan FR", "start_url": "/", "display": "standalone",
                         "background_color": "#0f1115", "theme_color": "#0f1115",
                         "icons": [{"src": "/icon.svg", "sizes": "any", "type": "image/svg+xml", "purpose": "any"}]},
                        media_type="application/manifest+json")


@app.get("/icon.svg")
def icon():
    svg = ('<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 100 100"><rect width="100" height="100" rx="22" fill="#0f1115"/>'
           '<text x="50" y="64" font-size="40" font-weight="800" text-anchor="middle" font-family="sans-serif" fill="#eceef4">S<tspan fill="#ff6b4a">F</tspan></text></svg>')
    return Response(svg, media_type="image/svg+xml")


@app.get("/")
def index():
    return FileResponse(ROOT / "static" / "index.html")


@app.get("/reader")
def reader():
    return FileResponse(ROOT / "static" / "reader.html")
