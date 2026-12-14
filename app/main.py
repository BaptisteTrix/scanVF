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

from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel
import requests

from . import scraper

ROOT = Path(__file__).resolve().parent
LIB = Path(os.environ.get("SCANFR_LIBRARY", ROOT.parent / "library")).resolve()
LIB.mkdir(parents=True, exist_ok=True)

app = FastAPI(title="Scan FR")
dl_q: "queue.Queue[tuple]" = queue.Queue()
tr_q: "queue.Queue[tuple]" = queue.Queue()
state_lock = threading.Lock()
status: dict[str, dict] = {}  # "serie/chap" -> {stage, done, total, error}


def slug(s: str) -> str:
    s = unicodedata.normalize("NFKD", s).encode("ascii", "ignore").decode()
    return re.sub(r"[^a-z0-9]+", "-", s.lower()).strip("-")[:60] or "serie"


def jload(p: Path, default=None):
    try:
        return json.loads(p.read_text("utf-8"))
    except Exception:
        return default


def jsave(p: Path, data):
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1), "utf-8")
    tmp.replace(p)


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
    sm = jload(LIB / serie / "series.json", {}) or {}
    meta = sm.get("meta") or {}
    if "characters" not in meta:  # séries importées avant cette fonction : on récupère les personnages une fois
        try:
            r = requests.post("https://graphql.anilist.co", json={"query": ANILIST_Q, "variables": {"s": meta.get("query") or sm.get("title", "")}}, timeout=15)
            meta["characters"] = _char_names(r.json()["data"]["Media"])
            sm["meta"] = meta
            jsave(LIB / serie / "series.json", sm)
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
    """Lit chapter.json ; s'il manque, le reconstruit depuis la fiche du manga (lien) et les images déjà présentes."""
    cdir = LIB / serie / cdir_name
    cm = jload(cdir / "chapter.json")
    if cm:
        return cm
    sm = jload(LIB / serie / "series.json") or {}
    entry = next((c for c in sm.get("chapters", []) if c.get("dir") == cdir_name), None)
    if not entry:
        return None
    files = sorted(f.name for f in (cdir / "orig").glob("*") if f.is_file() and f.suffix != ".part") if (cdir / "orig").is_dir() else []
    cm = {"title": entry.get("title"), "url": entry["url"], "want_translate": True, "src": "en", "tgt": "fr",
          "pages": files, "downloaded": False}   # « downloaded » repasse à vrai après une reprise (les pages existantes sont réutilisées)
    if create:
        cdir.mkdir(parents=True, exist_ok=True)
        jsave(cdir / "chapter.json", cm)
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
            meta.update(pages=files, downloaded=True)
            jsave(cdir / "chapter.json", meta)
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
                meta["fr_pages"] = out
                jsave(cdir / "chapter.json", meta)
                set_status(key, done=i)
            meta["translated"] = True
            jsave(cdir / "chapter.json", meta)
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
    for d in sorted(LIB.iterdir()):
        sm = jload(d / "series.json") if d.is_dir() else None
        if not sm or (sm.get("meta") or {}).get("cover"):
            continue
        new = fetch_meta(sm.get("title", ""), d)
        if new:
            sm = jload(d / "series.json") or sm
            sm["meta"] = new
            jsave(d / "series.json", sm)


@app.on_event("startup")
def start_workers():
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
    smeta = jload(sdir / "series.json", {"title": body.title, "source": body.url, "chapters": []})
    if not smeta.get("meta"):
        smeta["meta"] = fetch_meta(body.title, sdir)
    known = {}
    for c0 in smeta["chapters"]:   # retrouvé par son lien actuel OU par son lien d'origine (si l'utilisateur l'a changé)
        known[c0["url"]] = c0
        known.setdefault(c0.get("orig_url") or c0["url"], c0)
    for c in body.chapters:
        dname = f"{int(c.get('index') or len(known) + 1):04d}"
        entry = known.get(c["url"]) or {"url": c["url"], "dir": dname}
        entry.setdefault("orig_url", entry["url"])
        entry.update(title=c.get("title") or f"Chapitre {dname}", number=c.get("number"), index=c.get("index"))
        known[c["url"]] = entry
        cdir = sdir / entry["dir"]
        cdir.mkdir(exist_ok=True)
        cm = jload(cdir / "chapter.json", {})
        cm.update(title=entry["title"], url=entry["url"], want_translate=body.translate, src=body.src, tgt=body.tgt)
        jsave(cdir / "chapter.json", cm)
        if not cm.get("downloaded"):
            enqueue_dl(s, entry["dir"], entry["url"], entry["url"])
        elif body.translate and not cm.get("translated"):
            enqueue_tr(s, entry["dir"], body.src, body.tgt, len(cm["pages"]))
    smeta["chapters"] = sorted({c["dir"]: c for c in known.values()}.values(), key=lambda c: c.get("index") or 0)
    jsave(sdir / "series.json", smeta)
    return {"slug": s, "count": len(body.chapters)}


@app.get("/api/library")
def api_library():
    out = []
    for d in sorted(LIB.iterdir()):
        m = jload(d / "series.json") if d.is_dir() else None
        if m:
            meta = m.get("meta") or {}
            done = sum(1 for c in m["chapters"] if (jload(d / c["dir"] / "chapter.json", {}) or {}).get("translated"))
            out.append({"slug": d.name, "title": m["title"], "chapters": len(m["chapters"]), "translated": done,
                        "cover": f"/library/{d.name}/{meta['cover']}" if meta.get("cover") else None,
                        "color": meta.get("color")})
    return out


@app.get("/api/series/{s}")
def api_series(s: str):
    m = jload(LIB / s / "series.json")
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
    sdir = LIB / s
    m = jload(sdir / "series.json")
    if not m:
        raise HTTPException(404)
    meta = fetch_meta(body.query, sdir)
    if not meta:
        raise HTTPException(404, "Aucun résultat")
    m["meta"] = meta
    jsave(sdir / "series.json", m)
    return {"ok": True}


class GlossaryIn(BaseModel):
    entries: list[str]


@app.post("/api/series/{s}/glossary")
def api_glossary(s: str, body: GlossaryIn):
    sdir = LIB / s
    m = jload(sdir / "series.json")
    if not m:
        raise HTTPException(404)
    m["glossary"] = [e.strip() for e in body.entries if e.strip()][:200]
    jsave(sdir / "series.json", m)
    return {"ok": True}


@app.post("/api/chapter/{s}/{c}/retranslate")
def api_chapter_retranslate(s: str, c: str):
    """Efface la version française et la refait (ex. après avoir ajouté des noms au glossaire)."""
    import shutil
    cdir = LIB / s / c
    cm = jload(cdir / "chapter.json")
    if not cm or not cm.get("downloaded"):
        raise HTTPException(404)
    key = f"{s}/{c}"
    if (status.get(key) or {}).get("stage") in ACTIVE:
        raise HTTPException(409, "Une tâche est déjà en cours sur ce chapitre")
    shutil.rmtree(cdir / "fr", ignore_errors=True)
    cm.update(translated=False, fr_pages=[], want_translate=True)
    cm.setdefault("src", "en"); cm.setdefault("tgt", "fr")
    jsave(cdir / "chapter.json", cm)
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
    sm = jload(LIB / s / "series.json")
    entry = next((e for e in (sm or {}).get("chapters", []) if e.get("dir") == c), None)
    if not entry:
        raise HTTPException(404, "Chapitre inconnu")
    entry.setdefault("orig_url", entry["url"])
    entry["url"] = url
    jsave(LIB / s / "series.json", sm)
    cm = chapter_meta(s, c) or {}
    cm["url"] = url
    cdir, key = LIB / s / c, f"{s}/{c}"
    if body.restart or not cm.get("downloaded"):
        cancel(key)
        shutil.rmtree(cdir / "orig", ignore_errors=True)
        shutil.rmtree(cdir / "fr", ignore_errors=True)
        cm.update(pages=[], fr_pages=[], downloaded=False, translated=False)
        jsave(cdir / "chapter.json", cm)
        enqueue_dl(s, c, url, url)
    else:
        jsave(cdir / "chapter.json", cm)
    return {"ok": True, "url": url, "orig_url": entry["orig_url"]}


class SourceIn(BaseModel):
    url: str


@app.post("/api/series/{s}/source")
def api_series_source(s: str, body: SourceIn):
    """Change le lien du manga (utilisé par « Ajouter des chapitres »). L'ancien est conservé."""
    url = _check_url(body.url)
    sm = jload(LIB / s / "series.json")
    if not sm:
        raise HTTPException(404)
    sm.setdefault("orig_source", sm.get("source"))
    sm["source"] = url
    jsave(LIB / s / "series.json", sm)
    return {"ok": True, "source": url, "orig_source": sm["orig_source"]}


@app.post("/api/series/{s}/resume_all")
def api_resume_all(s: str):
    """Relance tous les chapitres de la série qui ne sont pas (entièrement) téléchargés ou traduits."""
    sm = jload(LIB / s / "series.json")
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
        cm.setdefault("src", "en"); cm.setdefault("tgt", "fr")
        if not cm.get("downloaded"):
            enqueue_dl(s, c["dir"], cm["url"], cm["url"]); n += 1
        elif cm.get("want_translate") and not cm.get("translated"):
            enqueue_tr(s, c["dir"], cm["src"], cm["tgt"], len(cm.get("pages", []))); n += 1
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
    cdir = LIB / s / c
    cm = chapter_meta(s, c)
    if not cm:
        raise HTTPException(404, "Chapitre inconnu de cette série")
    cm.setdefault("src", "en"); cm.setdefault("tgt", "fr")
    key = f"{s}/{c}"
    if (status.get(key) or {}).get("stage") in ACTIVE:
        return {"ok": True}
    if not cm.get("downloaded"):
        cm["want_translate"] = cm.get("want_translate", True)
        jsave(cdir / "chapter.json", cm)
        enqueue_dl(s, c, cm["url"], cm["url"])
    elif not cm.get("translated"):
        cm["want_translate"] = True
        jsave(cdir / "chapter.json", cm)
        enqueue_tr(s, c, cm["src"], cm["tgt"], len(cm["pages"]))
    return {"ok": True}


@app.get("/api/jobs")
def api_jobs():
    with state_lock:
        return {k: v for k, v in status.items() if v.get("stage") not in ("done", "downloaded") or True}


@app.delete("/api/series/{s}")
def api_delete(s: str):
    import shutil
    if not re.fullmatch(r"[a-z0-9-]+", s) or not (LIB / s).is_dir():
        raise HTTPException(404)
    shutil.rmtree(LIB / s)
    return {"ok": True}


app.mount("/library", StaticFiles(directory=LIB), name="library")


@app.get("/")
def index():
    return FileResponse(ROOT / "static" / "index.html")


@app.get("/reader")
def reader():
    return FileResponse(ROOT / "static" / "reader.html")
