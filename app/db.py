"""Base SQLite : mangas, chapitres, liens, glossaire, progression de lecture.

Les images restent des fichiers dans library/<manga>/<chapitre>/orig|fr ; la base ne contient que les informations.
Fichier : library/scanfr.db (un seul fichier, se copie avec le dossier library).
"""
from __future__ import annotations

import json
import sqlite3
import hashlib
import hmac
import secrets
import time
from contextlib import contextmanager
from pathlib import Path

_path: Path | None = None

SCHEMA = """
CREATE TABLE IF NOT EXISTS series(
  slug TEXT PRIMARY KEY, title TEXT NOT NULL DEFAULT '', source TEXT, orig_source TEXT,
  meta TEXT NOT NULL DEFAULT '{}', glossary TEXT NOT NULL DEFAULT '[]', created_at REAL);
CREATE TABLE IF NOT EXISTS chapters(
  series_slug TEXT NOT NULL, dir TEXT NOT NULL, idx INTEGER, number REAL, title TEXT, url TEXT, orig_url TEXT,
  src TEXT NOT NULL DEFAULT 'en', tgt TEXT NOT NULL DEFAULT 'fr', want_translate INTEGER NOT NULL DEFAULT 1,
  downloaded INTEGER NOT NULL DEFAULT 0, translated INTEGER NOT NULL DEFAULT 0,
  pages TEXT NOT NULL DEFAULT '[]', fr_pages TEXT NOT NULL DEFAULT '[]', extra TEXT NOT NULL DEFAULT '{}',
  PRIMARY KEY(series_slug, dir));
CREATE TABLE IF NOT EXISTS progress(
  series_slug TEXT NOT NULL, chapter_dir TEXT NOT NULL, read INTEGER NOT NULL DEFAULT 0, pos REAL NOT NULL DEFAULT 0,
  updated_at REAL, PRIMARY KEY(series_slug, chapter_dir));
CREATE TABLE IF NOT EXISTS kv(key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE IF NOT EXISTS users(id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT NOT NULL UNIQUE COLLATE NOCASE, pw TEXT NOT NULL, created_at REAL);
CREATE TABLE IF NOT EXISTS sessions(token TEXT PRIMARY KEY, user_id INTEGER NOT NULL, expires REAL NOT NULL);
CREATE TABLE IF NOT EXISTS uprogress(
  user_id INTEGER NOT NULL, series_slug TEXT NOT NULL, chapter_dir TEXT NOT NULL, read INTEGER NOT NULL DEFAULT 0,
  pos REAL NOT NULL DEFAULT 0, updated_at REAL, PRIMARY KEY(user_id, series_slug, chapter_dir));
"""
_ENTRY = {"idx", "number", "title", "url", "orig_url"}
_STATE = {"title", "url", "want_translate", "src", "tgt", "pages", "fr_pages", "downloaded", "translated"}
_JSON = {"pages", "fr_pages"}
_BOOL = {"want_translate", "downloaded", "translated"}


def init(path: Path) -> None:
    global _path
    _path = Path(path)
    with tx() as c:
        c.execute("PRAGMA journal_mode=WAL")
        c.executescript(SCHEMA)
        # progression d'avant les comptes -> user_id 0, rattachée au premier compte créé
        c.execute("""INSERT OR IGNORE INTO uprogress(user_id, series_slug, chapter_dir, read, pos, updated_at)
                     SELECT 0, series_slug, chapter_dir, read, pos, updated_at FROM progress""")
        c.execute("DELETE FROM progress")
        c.execute("UPDATE kv SET key='last:0' WHERE key='last'")


@contextmanager
def tx():
    c = sqlite3.connect(_path, timeout=30)
    c.row_factory = sqlite3.Row
    try:
        yield c
        c.commit()
    except Exception:
        c.rollback()
        raise
    finally:
        c.close()


# ---------------- mangas ----------------
def series_exists(slug: str) -> bool:
    with tx() as c:
        return c.execute("SELECT 1 FROM series WHERE slug=?", (slug,)).fetchone() is not None


def series_upsert(slug: str, **f) -> None:
    """Crée le manga s'il n'existe pas, puis met à jour les champs donnés (title, source, orig_source, meta, glossary)."""
    with tx() as c:
        c.execute("INSERT OR IGNORE INTO series(slug, title, created_at) VALUES(?,?,?)", (slug, f.get("title", ""), time.time()))
        cols, vals = [], []
        for k, v in f.items():
            if k not in {"title", "source", "orig_source", "meta", "glossary"}:
                continue
            cols.append(f"{k}=?")
            vals.append(json.dumps(v, ensure_ascii=False) if k in {"meta", "glossary"} else v)
        if cols:
            c.execute(f"UPDATE series SET {','.join(cols)} WHERE slug=?", [*vals, slug])


def load_series(slug: str) -> dict | None:
    with tx() as c:
        r = c.execute("SELECT * FROM series WHERE slug=?", (slug,)).fetchone()
        if not r:
            return None
        chs = c.execute("SELECT dir, idx, number, title, url, orig_url FROM chapters WHERE series_slug=? ORDER BY COALESCE(idx, 0), dir", (slug,)).fetchall()
    return {"title": r["title"], "source": r["source"], "orig_source": r["orig_source"],
            "meta": json.loads(r["meta"]), "glossary": json.loads(r["glossary"]),
            "chapters": [{"dir": x["dir"], "index": x["idx"], "number": x["number"], "title": x["title"],
                          "url": x["url"], "orig_url": x["orig_url"] or x["url"]} for x in chs]}


def slugs() -> list[str]:
    with tx() as c:
        return [r["slug"] for r in c.execute("SELECT slug FROM series ORDER BY title COLLATE NOCASE")]


def library() -> list[dict]:
    with tx() as c:
        rows = c.execute("""SELECT s.slug, s.title, s.meta,
            (SELECT COUNT(*) FROM chapters k WHERE k.series_slug=s.slug) AS n,
            (SELECT COALESCE(SUM(translated),0) FROM chapters k WHERE k.series_slug=s.slug) AS t
            FROM series s ORDER BY s.title COLLATE NOCASE""").fetchall()
    return [{"slug": r["slug"], "title": r["title"], "meta": json.loads(r["meta"]), "chapters": r["n"], "translated": r["t"]} for r in rows]


def delete_series(slug: str) -> None:
    with tx() as c:
        for t, col in (("chapters", "series_slug"), ("uprogress", "series_slug"), ("series", "slug")):
            c.execute(f"DELETE FROM {t} WHERE {col}=?", (slug,))


# ---------------- chapitres ----------------
def _ensure(c, slug: str, d: str) -> None:
    c.execute("INSERT OR IGNORE INTO chapters(series_slug, dir) VALUES(?,?)", (slug, d))


def entry_upsert(slug: str, d: str, **f) -> None:
    """Informations « liste » d'un chapitre : idx, number, title, url, orig_url."""
    with tx() as c:
        _ensure(c, slug, d)
        cols = {k: v for k, v in f.items() if k in _ENTRY}
        if cols:
            c.execute(f"UPDATE chapters SET {','.join(k + '=?' for k in cols)} WHERE series_slug=? AND dir=?", [*cols.values(), slug, d])


def chapter_update(slug: str, d: str, **f) -> None:
    """État d'un chapitre : want_translate, src, tgt, pages, fr_pages, downloaded, translated (+ clés libres)."""
    with tx() as c:
        _ensure(c, slug, d)
        cols, extra = {}, {}
        for k, v in f.items():
            if k in _STATE:
                cols[k] = json.dumps(v, ensure_ascii=False) if k in _JSON else (int(bool(v)) if k in _BOOL else v)
            else:
                extra[k] = v
        if extra:
            cur = json.loads(c.execute("SELECT extra FROM chapters WHERE series_slug=? AND dir=?", (slug, d)).fetchone()["extra"])
            cols["extra"] = json.dumps({**cur, **extra}, ensure_ascii=False)
        if cols:
            c.execute(f"UPDATE chapters SET {','.join(k + '=?' for k in cols)} WHERE series_slug=? AND dir=?", [*cols.values(), slug, d])


def load_chapter(slug: str, d: str) -> dict | None:
    with tx() as c:
        r = c.execute("SELECT * FROM chapters WHERE series_slug=? AND dir=?", (slug, d)).fetchone()
    if not r:
        return None
    out = {"title": r["title"], "url": r["url"], "orig_url": r["orig_url"] or r["url"], "src": r["src"], "tgt": r["tgt"],
           "want_translate": bool(r["want_translate"]), "downloaded": bool(r["downloaded"]), "translated": bool(r["translated"]),
           "pages": json.loads(r["pages"]), "fr_pages": json.loads(r["fr_pages"])}
    out.update(json.loads(r["extra"]))
    return out


# ---------------- comptes ----------------
def _hash(pw: str, salt: bytes | None = None) -> str:
    salt = salt or secrets.token_bytes(16)
    h = hashlib.scrypt(pw.encode(), salt=salt, n=2**14, r=8, p=1, dklen=32)
    return salt.hex() + "$" + h.hex()


def _check(pw: str, stored: str) -> bool:
    try:
        salt, h = stored.split("$")
        return hmac.compare_digest(_hash(pw, bytes.fromhex(salt)).split("$")[1], h)
    except Exception:
        return False


def user_count() -> int:
    with tx() as c:
        return c.execute("SELECT COUNT(*) FROM users").fetchone()[0]


def user_create(name: str, pw: str) -> int:
    """Crée un compte. Le tout premier récupère la progression existante (avant les comptes)."""
    with tx() as c:
        first = c.execute("SELECT COUNT(*) FROM users").fetchone()[0] == 0
        try:
            cur = c.execute("INSERT INTO users(name, pw, created_at) VALUES(?,?,?)", (name, _hash(pw), time.time()))
        except sqlite3.IntegrityError:
            raise ValueError("Ce nom est déjà pris")
        uid = cur.lastrowid
        if first:
            c.execute("UPDATE uprogress SET user_id=? WHERE user_id=0", (uid,))
            c.execute("UPDATE kv SET key=? WHERE key='last:0'", (f"last:{uid}",))
    return uid


def user_login(name: str, pw: str) -> int | None:
    with tx() as c:
        r = c.execute("SELECT id, pw FROM users WHERE name=? COLLATE NOCASE", (name,)).fetchone()
    ok = _check(pw, r["pw"] if r else _hash("x"))
    return r["id"] if r and ok else None


def session_new(uid: int, days: int = 90) -> str:
    tok = secrets.token_urlsafe(32)
    now = time.time()
    with tx() as c:
        c.execute("DELETE FROM sessions WHERE expires<?", (now,))
        c.execute("INSERT INTO sessions(token, user_id, expires) VALUES(?,?,?)",
                  (hashlib.sha256(tok.encode()).hexdigest(), uid, now + days * 86400))
    return tok


def session_user(tok: str | None) -> dict | None:
    if not tok:
        return None
    with tx() as c:
        r = c.execute("SELECT u.id, u.name FROM sessions s JOIN users u ON u.id=s.user_id WHERE s.token=? AND s.expires>?",
                      (hashlib.sha256(tok.encode()).hexdigest(), time.time())).fetchone()
    return {"id": r["id"], "name": r["name"]} if r else None


def session_end(tok: str | None) -> None:
    if tok:
        with tx() as c:
            c.execute("DELETE FROM sessions WHERE token=?", (hashlib.sha256(tok.encode()).hexdigest(),))


def user_password(uid: int, old: str, new: str) -> bool:
    with tx() as c:
        r = c.execute("SELECT pw FROM users WHERE id=?", (uid,)).fetchone()
        if not r or not _check(old, r["pw"]):
            return False
        c.execute("UPDATE users SET pw=? WHERE id=?", (_hash(new), uid))
        c.execute("DELETE FROM sessions WHERE user_id=?", (uid,))
    return True


# ---------------- progression de lecture (par compte) ----------------
def progress_all(uid: int) -> dict:
    with tx() as c:
        rows = c.execute("SELECT series_slug, chapter_dir FROM uprogress WHERE user_id=? AND read=1", (uid,)).fetchall()
        last = c.execute("SELECT value FROM kv WHERE key=?", (f"last:{uid}",)).fetchone()
    read: dict = {}
    for r in rows:
        read.setdefault(r["series_slug"], {})[r["chapter_dir"]] = 1
    return {"last": last["value"] if last else None, "read": read}


def progress_get(uid: int, slug: str, d: str) -> dict:
    with tx() as c:
        r = c.execute("SELECT read, pos FROM uprogress WHERE user_id=? AND series_slug=? AND chapter_dir=?", (uid, slug, d)).fetchone()
    return {"pos": r["pos"] if r else 0.0, "read": bool(r["read"]) if r else False}


def progress_set(uid: int, slug: str, d: str, pos: float | None = None, read: bool | None = None) -> None:
    with tx() as c:
        c.execute("INSERT OR IGNORE INTO uprogress(user_id, series_slug, chapter_dir) VALUES(?,?,?)", (uid, slug, d))
        k = (uid, slug, d)
        if pos is not None:
            c.execute("UPDATE uprogress SET pos=?, updated_at=? WHERE user_id=? AND series_slug=? AND chapter_dir=?", (float(pos), time.time(), *k))
        if read:
            c.execute("UPDATE uprogress SET read=1, updated_at=? WHERE user_id=? AND series_slug=? AND chapter_dir=?", (time.time(), *k))
        c.execute("INSERT INTO kv(key, value) VALUES(?, ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value", (f"last:{uid}", f"{slug}/{d}"))


def progress_import(uid: int, read: dict, last: str | None) -> None:
    """Reprend la progression qui était mémorisée dans le navigateur (localStorage)."""
    with tx() as c:
        for slug, chs in (read or {}).items():
            for d in (chs or {}):
                c.execute("INSERT OR IGNORE INTO uprogress(user_id, series_slug, chapter_dir) VALUES(?,?,?)", (uid, slug, d))
                c.execute("UPDATE uprogress SET read=1 WHERE user_id=? AND series_slug=? AND chapter_dir=?", (uid, slug, d))
        if last and not c.execute("SELECT 1 FROM kv WHERE key=?", (f"last:{uid}",)).fetchone():
            c.execute("INSERT INTO kv(key, value) VALUES(?, ?)", (f"last:{uid}", last))


# ---------------- reprise des anciens fichiers JSON ----------------
def import_legacy(lib: Path) -> int:
    """Importe series.json / chapter.json des versions précédentes (une seule fois, les fichiers sont renommés en .migrated)."""
    n = 0
    for d in sorted(Path(lib).iterdir()):
        sj = d / "series.json"
        if not d.is_dir() or not sj.exists():
            continue
        try:
            sm = json.loads(sj.read_text("utf-8"))
        except Exception:
            continue
        slug = d.name
        series_upsert(slug, title=sm.get("title", slug), source=sm.get("source"), orig_source=sm.get("orig_source"),
                      meta=sm.get("meta") or {}, glossary=sm.get("glossary") or [])
        for e in sm.get("chapters", []):
            entry_upsert(slug, e["dir"], idx=e.get("index"), number=e.get("number"), title=e.get("title"),
                         url=e.get("url"), orig_url=e.get("orig_url") or e.get("url"))
            cj = d / e["dir"] / "chapter.json"
            if cj.exists():
                try:
                    cm = json.loads(cj.read_text("utf-8"))
                    for k in ("orig_url", "url", "title"):   # la fiche du manga fait foi pour ces champs
                        if k in cm and (e.get(k) or k == "orig_url"):
                            cm.pop(k)
                    chapter_update(slug, e["dir"], **cm)
                    cj.rename(cj.with_name("chapter.json.migrated"))
                except Exception:
                    pass
        sj.rename(sj.with_name("series.json.migrated"))
        n += 1
    return n
