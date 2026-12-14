"""Analyse « IA » optionnelle (API Claude) en plus de l'OCR classique.

Principe : l'OCR classique (EasyOCR) repère toujours les bulles ; si l'interrupteur IA est activé, Claude regarde la page,
corrige la lecture du texte (typos d'OCR, lettrage stylisé) et traduit en tenant compte du contexte.
Si la fonction n'est pas utilisable (pas de clé, crédit épuisé, clé refusée, réseau…), on retombe silencieusement
sur la traduction classique : rien ne casse, l'état est simplement affiché dans l'interface.
"""
from __future__ import annotations

import base64
import io
import json
import os
import re
import threading
import time

import requests
from PIL import Image, ImageDraw

from . import db

API = "https://api.anthropic.com/v1/messages"
DEFAULT_MODEL = "claude-haiku-5-5"
_lock = threading.Lock()
_state = {"disabled": "", "last_error": "", "ok_pages": 0, "fallback_pages": 0}


def _kv_get(k: str, default: str = "") -> str:
    with db.tx() as c:
        r = c.execute("SELECT value FROM kv WHERE key=?", (k,)).fetchone()
    return r["value"] if r else default


def _kv_set(k: str, v: str) -> None:
    with db.tx() as c:
        if v == "":
            c.execute("DELETE FROM kv WHERE key=?", (k,))
        else:
            c.execute("INSERT INTO kv(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value", (k, v))


def _key() -> str:
    return _kv_get("ai_key") or os.environ.get("ANTHROPIC_API_KEY", "")


def settings() -> dict:
    k = _key()
    with _lock:
        st = dict(_state)
    enabled = _kv_get("ai_enabled", "0") == "1"
    return {"enabled": enabled, "has_key": bool(k), "key_hint": ("…" + k[-4:]) if k else "",
            "model": _kv_get("ai_model") or DEFAULT_MODEL,
            "active": enabled and bool(k) and not st["disabled"],
            "disabled_reason": st["disabled"], "last_error": st["last_error"],
            "ok_pages": st["ok_pages"], "fallback_pages": st["fallback_pages"]}


def configure(enabled: bool | None = None, key: str | None = None, model: str | None = None) -> None:
    if enabled is not None:
        _kv_set("ai_enabled", "1" if enabled else "0")
    if key is not None:
        _kv_set("ai_key", key.strip())
    if model is not None:
        _kv_set("ai_model", model.strip())
    with _lock:   # tout changement de réglage redonne sa chance à l'IA
        _state.update(disabled="", last_error="")


def _fail(msg: str, permanent: bool) -> None:
    with _lock:
        _state["last_error"] = msg
        if permanent:
            _state["disabled"] = msg


def _call(payload: dict) -> str:
    """Appelle l'API ; lève RuntimeError(msg, permanent)."""
    key = _key()
    if not key:
        raise _Err("Aucune clé API configurée", True)
    last = None
    for attempt in range(2):
        try:
            r = requests.post(API, json=payload, timeout=90, headers={
                "x-api-key": key, "anthropic-version": "2023-06-01", "content-type": "application/json"})
        except requests.RequestException as e:
            raise _Err(f"Réseau indisponible ({type(e).__name__})", False)
        if r.status_code == 200:
            return "".join(b.get("text", "") for b in r.json().get("content", []) if b.get("type") == "text")
        try:
            msg = r.json().get("error", {}).get("message", "") or r.text[:200]
        except Exception:
            msg = r.text[:200]
        low = msg.lower()
        if r.status_code in (401, 403):
            raise _Err("Clé API refusée : " + msg, True)
        if r.status_code in (402,) or "credit balance" in low or "billing" in low:
            raise _Err("Crédit API épuisé : " + msg, True)
        if r.status_code == 404:
            raise _Err("Modèle introuvable : " + msg, True)
        if r.status_code in (429, 500, 502, 503, 529) and attempt == 0:
            time.sleep(4)
            last = _Err(f"API surchargée ({r.status_code})", False)
            continue
        raise _Err(f"Erreur API {r.status_code} : {msg}", False)
    raise last or _Err("Erreur inconnue", False)


class _Err(Exception):
    def __init__(self, msg: str, permanent: bool):
        super().__init__(msg)
        self.permanent = permanent


def test() -> dict:
    try:
        _call({"model": settings()["model"], "max_tokens": 5, "messages": [{"role": "user", "content": "ok"}]})
        configure()
        return {"ok": True}
    except _Err as e:
        _fail(str(e), e.permanent)
        return {"ok": False, "error": str(e)}


PROMPT = """You are a manga translator. The image is a manga page (or a slice of one) with red numbered rectangles marking text
regions found by an OCR engine. The OCR text is often wrong (typos, glued words, stylised lettering misread). For each region:
read the real text from the image, then translate it into {tgt_name} naturally, as a native reader would expect, using the
context of the whole page. Keep it short enough to fit in the same area.
Rules:
- Character names and honorifics must NOT be translated; keep them as written. {names}
{forced}
- If a region is not text (artwork, noise, page number, watermark/site name), mark it skip.
- Sound effects: translate if they are words, otherwise skip.
Regions (id: OCR text):
{regions}
Reply with JSON only, no commentary: {{"items":[{{"id":1,"fr":"translation"}},{{"id":2,"skip":true}}]}}"""

LANGS = {"fr": "French", "en": "English", "es": "Spanish"}


def _slices(h: int, w: int):
    step = int(w * 1.8)
    y = 0
    while y < h:
        yield y, min(h, y + step)
        y += step


def refine(pil: Image.Image, bubbles: list, names: list[dict] | None, tgt: str = "fr") -> dict[int, dict] | None:
    """Retourne {index_bulle: {"fr": str} | {"skip": True}} ou None si l'IA n'est pas utilisable (-> OCR classique)."""
    s = settings()
    if not s["active"] or not bubbles:
        return None
    protected = sorted({e["src"] for e in (names or []) if (e.get("dst") or e["src"]) == e["src"]})[:60]
    forced = [f'{e["src"]} → {e["dst"]}' for e in (names or []) if e.get("dst") and e["dst"] != e["src"]][:40]
    names_txt = ("Names to keep: " + ", ".join(protected) + ".") if protected else ""
    forced_txt = ("- Mandatory translations: " + "; ".join(forced) + ".") if forced else ""
    W, H = pil.size
    out: dict[int, dict] = {}
    try:
        for y0, y1 in _slices(H, W):
            idx = [i for i, b in enumerate(bubbles) if y0 <= (b.rect[1] + b.rect[3]) / 2 < y1]
            if not idx:
                continue
            crop = pil.crop((0, y0, W, y1)).copy()
            d = ImageDraw.Draw(crop)
            for i in idx:
                x0, ty0, x1, ty1 = b = bubbles[i].rect
                d.rectangle((x0, ty0 - y0, x1, ty1 - y0), outline=(255, 0, 0), width=2)
                d.text((x0 + 2, max(0, ty0 - y0 - 12)), str(i + 1), fill=(255, 0, 0))
            scale = min(1.0, 1568 / max(crop.size))
            if scale < 1:
                crop = crop.resize((int(crop.width * scale), int(crop.height * scale)), Image.LANCZOS)
            buf = io.BytesIO()
            crop.save(buf, "JPEG", quality=88)
            regions = "\n".join(f"{i + 1}: {bubbles[i].text}" for i in idx)
            prompt = PROMPT.format(tgt_name=LANGS.get(tgt, tgt), names=names_txt, forced=forced_txt, regions=regions)
            txt = _call({"model": s["model"], "max_tokens": 2500, "messages": [{"role": "user", "content": [
                {"type": "image", "source": {"type": "base64", "media_type": "image/jpeg", "data": base64.b64encode(buf.getvalue()).decode()}},
                {"type": "text", "text": prompt}]}]})
            m = re.search(r"\{.*\}", txt, re.S)
            for it in (json.loads(m.group(0)).get("items", []) if m else []):
                i = int(it.get("id", 0)) - 1
                if i in idx:
                    if it.get("skip"):
                        out[i] = {"skip": True}
                    elif isinstance(it.get("fr"), str) and it["fr"].strip():
                        out[i] = {"fr": it["fr"].strip()}
    except _Err as e:
        _fail(str(e), e.permanent)
        with _lock:
            _state["fallback_pages"] += 1
        return out or None
    except Exception as e:  # JSON illisible, etc. : on retombe sur l'OCR pour cette page
        _fail(f"Réponse IA inutilisable ({type(e).__name__})", False)
        with _lock:
            _state["fallback_pages"] += 1
        return out or None
    with _lock:
        _state["ok_pages"] += 1
    return out
