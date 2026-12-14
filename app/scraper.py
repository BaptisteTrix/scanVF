"""Récupération de la structure (série -> chapitres -> pages) depuis une page web.

Fonctionne par heuristiques génériques (liens de chapitres, <select> de chapitres,
images lazy-load, URLs d'images dans les scripts). Si le site charge tout en
JavaScript, installer Playwright active automatiquement un rendu navigateur.
"""
from __future__ import annotations

import json
import re
from collections import Counter
from urllib.parse import urljoin, urlparse

import requests
from bs4 import BeautifulSoup

UA = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/124.0 Safari/537.36"
)
IMG_EXT = re.compile(r"\.(jpe?g|png|webp|avif)(\?|#|$)", re.I)
BAD_IMG = re.compile(
    r"(logo|banner|avatar|icon|sprite|favicon|emoji|loading|placeholder|ads?[/_-]|"
    r"thumb|cover|header|footer|button|badge|gravatar)",
    re.I,
)
CHAP_URL = re.compile(
    r"(chapitre|chapter|chap|chapt|ch|episode|ep|scan|volume|vol)[-_/ .]*(\d+(?:[.,-]\d+)?)",
    re.I,
)
NUM = re.compile(r"(\d+(?:[.,]\d+)?)")

_session = requests.Session()
_session.headers.update({"User-Agent": UA, "Accept-Language": "fr,en;q=0.8"})


def fetch_html(url: str, js: bool = False) -> str:
    if js:
        html = _fetch_js(url)
        if html:
            return html
    r = _session.get(url, timeout=30)
    r.raise_for_status()
    r.encoding = r.apparent_encoding if not r.encoding else r.encoding
    return r.text


def _fetch_js(url: str) -> str | None:
    try:
        from playwright.sync_api import sync_playwright
    except Exception:
        return None
    with sync_playwright() as p:
        b = p.chromium.launch()
        page = b.new_page(user_agent=UA)
        page.goto(url, wait_until="networkidle", timeout=60000)
        # scroll pour déclencher le lazy-load
        for _ in range(30):
            page.mouse.wheel(0, 4000)
            page.wait_for_timeout(150)
        html = page.content()
        b.close()
        return html


def _num(text: str) -> float | None:
    m = CHAP_URL.search(text) or NUM.search(text)
    if not m:
        return None
    s = m.group(m.lastindex or 1).replace(",", ".").replace("-", ".")
    try:
        return float(s)
    except ValueError:
        return None


def _is_chapter_href(href: str, text: str) -> bool:
    path = urlparse(href).path
    return bool(CHAP_URL.search(path) or re.search(r"(chapitre|chapter|épisode|episode)\s*\d", text, re.I))


def _clean_title(soup: BeautifulSoup, url: str) -> str:
    for sel in ("h1", "meta[property='og:title']", "title"):
        el = soup.select_one(sel)
        if el:
            t = el.get("content") if el.name == "meta" else el.get_text(" ", strip=True)
            if t:
                t = re.sub(r"\s*[-–|]\s*(chapitre|chapter|scan|lecture|read).*$", "", t, flags=re.I)
                t = re.sub(r"\s*(chapitre|chapter)\s*\d.*$", "", t, flags=re.I)
                return t.strip()[:120] or urlparse(url).netloc
    return urlparse(url).netloc


def find_chapters(soup: BeautifulSoup, base: str) -> list[dict]:
    found: dict[str, dict] = {}
    for a in soup.find_all("a", href=True):
        href = urljoin(base, a["href"]).split("#")[0]
        text = a.get_text(" ", strip=True)
        if urlparse(href).netloc != urlparse(base).netloc:
            continue
        if _is_chapter_href(href, text):
            found.setdefault(href, {"url": href, "title": text or href.rsplit("/", 2)[-2]})
    for opt in soup.select("select option[value]"):
        href = urljoin(base, opt["value"]).split("#")[0]
        text = opt.get_text(" ", strip=True)
        if href.startswith("http") and urlparse(href).netloc == urlparse(base).netloc:
            if _is_chapter_href(href, text):
                found.setdefault(href, {"url": href, "title": text})
    chapters = list(found.values())
    for i, c in enumerate(chapters):
        c["number"] = _num(c["url"].rstrip("/").rsplit("/", 1)[-1]) or _num(c["title"])
    nums = [c["number"] for c in chapters if c["number"] is not None]
    if len(nums) == len(chapters) and len(set(nums)) > 1:
        chapters.sort(key=lambda c: c["number"])
    else:  # ordre du site souvent décroissant -> on inverse
        if len(chapters) > 1 and (chapters[0]["number"] or 0) > (chapters[-1]["number"] or 0):
            chapters.reverse()
    for i, c in enumerate(chapters, 1):
        c["index"] = i
        t = re.sub(r"\s*\d+\s*(second|minute|hour|day|week|month|year|seconde|minute|heure|jour|semaine|mois|an)s?\s*(ago|il y a)?.*$", "", c["title"], flags=re.I)
        mois = r"(janv|févr|fevr|mars|avr|mai|juin|juil|août|aout|sept|oct|nov|déc|dec|jan|feb|mar|apr|may|jun|jul|aug|sep)[a-zéû]*\.?"
        t = re.sub(r"\s+(\d{1,2}\s+" + mois + r"\s+\d{4}|" + mois + r"\s+\d{1,2},?\s+\d{4}|\d{1,4}[/.-]\d{1,2}[/.-]\d{1,4})\s*$", "", t, flags=re.I)
        t = re.sub(r"^(first|last|latest|new)\s+chapter\s+", "", t, flags=re.I)
        c["title"] = t.strip()
        if not c["title"] or len(c["title"]) > 80:
            c["title"] = f"Chapitre {c['number']:g}" if c["number"] is not None else f"Chapitre {i}"
    return chapters


def _img_candidates(tag, base: str) -> list[str]:
    urls = []
    for attr in ("data-src", "data-lazy-src", "data-original", "data-url", "data-cfsrc", "src"):
        v = tag.get(attr)
        if v and not v.startswith("data:"):
            urls.append(urljoin(base, v.strip()))
    ss = tag.get("srcset") or tag.get("data-srcset")
    if ss:
        best = max(
            (p.strip().split() for p in ss.split(",") if p.strip()),
            key=lambda x: float(re.sub(r"\D", "", x[1]) or 0) if len(x) > 1 else 0,
        )
        urls.insert(0, urljoin(base, best[0]))
    return urls


def find_images(soup: BeautifulSoup, base: str) -> list[str]:
    # 1) ancêtre contenant le plus d'<img> valides (= la zone de lecture), tolérant au HTML mal imbriqué
    valid: list[tuple[object, str]] = []
    for img in soup.find_all("img"):
        if img.find_parent(["header", "footer", "nav", "aside"]):
            continue
        cand = next((u for u in _img_candidates(img, base) if IMG_EXT.search(u) and not BAD_IMG.search(u)), None)
        if cand:
            valid.append((img, cand))
    counts: dict[int, int] = {}
    depth: dict[int, int] = {}
    node: dict[int, object] = {}
    for img, _ in valid:
        for d, anc in enumerate(reversed(list(img.parents))):
            counts[id(anc)] = counts.get(id(anc), 0) + 1
            depth[id(anc)] = d
            node[id(anc)] = anc
    best: list[str] = []
    if counts:
        top = max(counts, key=lambda k: (counts[k], depth[k]))
        best = [u for img, u in valid if any(a is node[top] for a in img.parents)]
    # 2) sinon, URLs d'images dans les scripts (ts_reader, JSON, ...)
    if len(best) < 3:
        script_urls: list[str] = []
        for s in soup.find_all("script"):
            txt = s.string or s.get_text() or ""
            for m in re.finditer(r"https?:\\?/\\?/[^\s\"'<>\\]+?\.(?:jpe?g|png|webp|avif)", txt.replace("\\/", "/"), re.I):
                u = m.group(0)
                if not BAD_IMG.search(u):
                    script_urls.append(u)
        if len(script_urls) > len(best):
            best = script_urls
    seen, out = set(), []
    for u in best:
        if u not in seen:
            seen.add(u)
            out.append(u)
    return out


def inspect(url: str, js: bool = False) -> dict:
    """Retourne {title, url, kind: 'series'|'chapter', chapters:[...], pages:[...]}"""
    html = fetch_html(url, js)
    soup = BeautifulSoup(html, "html.parser")
    chapters = find_chapters(soup, url)
    images = find_images(soup, url)
    title = _clean_title(soup, url)
    if len(images) >= 3 and chapters:
        kind = "chapter"
    elif len(chapters) >= 2:
        kind = "series"
    elif len(images) >= 1:
        kind = "chapter"
    else:
        kind = "unknown"
    if kind == "unknown" and not js:
        return inspect(url, js=True) if _fetch_js_available() else {"title": title, "url": url, "kind": kind, "chapters": [], "pages": []}
    return {"title": title, "url": url, "kind": kind, "chapters": chapters, "pages": images}


def _fetch_js_available() -> bool:
    try:
        import playwright  # noqa: F401
        return True
    except Exception:
        return False


def chapter_pages(url: str, js: bool = False) -> list[str]:
    html = fetch_html(url, js)
    pages = find_images(BeautifulSoup(html, "html.parser"), url)
    if len(pages) < 2 and not js and _fetch_js_available():
        return chapter_pages(url, js=True)
    return pages


def download(url: str, referer: str, dest_stem: str) -> str:
    """Télécharge l'octet brut (aucune recompression). Retourne le chemin final."""
    r = _session.get(url, headers={"Referer": referer}, timeout=60, stream=True)
    r.raise_for_status()
    ctype = r.headers.get("content-type", "")
    ext = {"image/jpeg": ".jpg", "image/png": ".png", "image/webp": ".webp", "image/avif": ".avif"}.get(
        ctype.split(";")[0].strip()
    )
    if not ext:
        m = IMG_EXT.search(urlparse(url).path + "?")
        ext = "." + m.group(1).lower().replace("jpeg", "jpg") if m else ".jpg"
    path = dest_stem + ext
    tmp = path + ".part"  # écriture atomique : un téléchargement coupé ne laisse pas de page tronquée
    with open(tmp, "wb") as f:
        for chunk in r.iter_content(65536):
            f.write(chunk)
    import os
    os.replace(tmp, path)
    return path
