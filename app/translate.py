"""Traduction d'une page : OCR -> regroupement en bulles -> traduction hors-ligne
-> effacement du texte d'origine -> réécriture en français.

Dépendances lourdes (easyocr, argostranslate) chargées à la demande.
Sortie en PNG (sans perte) ; l'original n'est jamais modifié.
"""
from __future__ import annotations

import os
import re
import threading
from dataclasses import dataclass, field

import cv2
import numpy as np
from PIL import Image, ImageDraw, ImageFont

Image.MAX_IMAGE_PIXELS = None

FONT_CANDIDATES = [
    os.path.join(os.path.dirname(__file__), "fonts", "comic.ttf"),  # police perso (optionnelle)
    "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
    "/usr/share/fonts/TTF/DejaVuSans-Bold.ttf",
    "C:/Windows/Fonts/comicbd.ttf",
    "C:/Windows/Fonts/arialbd.ttf",
    "/System/Library/Fonts/Supplemental/Comic Sans MS Bold.ttf",
    "/System/Library/Fonts/Supplemental/Arial Bold.ttf",
]
EASYOCR_LANGS = {"en": ["en"], "ko": ["ko", "en"], "ja": ["ja", "en"], "zh": ["ch_sim", "en"], "es": ["es", "en"]}

_lock = threading.Lock()
_readers: dict[str, object] = {}
_translators: dict[tuple[str, str], object] = {}


@dataclass
class Bubble:
    boxes: list = field(default_factory=list)  # [(x0,y0,x1,y1, text)]
    polys: list = field(default_factory=list)

    @property
    def rect(self):
        xs0 = [b[0] for b in self.boxes]; ys0 = [b[1] for b in self.boxes]
        xs1 = [b[2] for b in self.boxes]; ys1 = [b[3] for b in self.boxes]
        return min(xs0), min(ys0), max(xs1), max(ys1)

    @property
    def text(self) -> str:
        lines = sorted(self.boxes, key=lambda b: (round(b[1] / 12), b[0]))
        out = ""
        for b in lines:
            t = b[4].strip()
            if out.endswith("-") and t[:1].islower():
                out = out[:-1] + t
            else:
                out += (" " if out else "") + t
        return out.strip()


# ---------- OCR ----------
def _reader(src: str):
    with _lock:
        if src not in _readers:
            import easyocr  # noqa: WPS433
            _readers[src] = easyocr.Reader(EASYOCR_LANGS.get(src, ["en"]), gpu=_has_gpu(), verbose=False)
        return _readers[src]


def _has_gpu() -> bool:
    try:
        import torch
        return torch.cuda.is_available()
    except Exception:
        return False


def ocr_lines(img_bgr: np.ndarray, src: str, tile_h: int = 1600, overlap: int = 160):
    """Retourne [(x0,y0,x1,y1,text)] ; découpe les bandes verticales (webtoons) en tuiles."""
    reader = _reader(src)
    h = img_bgr.shape[0]
    res, y = [], 0
    while y < h:
        y1 = min(h, y + tile_h)
        tile = img_bgr[y:y1]
        found = _read(reader, tile, y)
        if any(b[5] < 0.5 for b in found):  # texte stylisé / sur trame : 2e passe adoucie, on garde le mieux lu
            blurred = cv2.GaussianBlur(tile, (0, 0), 1.2)
            found = _merge_best(found, _read(reader, blurred, y, mag=1.5))
        res.extend(found)
        if y1 >= h:
            break
        y = y1 - overlap
    res = _dedupe(res)
    if res:  # écarte les gros lettrages (onomatopées/titres) : on ne les efface pas
        med = float(np.median([b[3] - b[1] for b in res]))
        res = [b for b in res if (b[3] - b[1]) <= max(2.2 * med, 40) or _wordlike(b[4], b[5])]
    return res


def _wordlike(text: str, conf: float) -> bool:
    t = text.strip()
    letters = sum(c.isalpha() for c in t)
    return conf >= 0.5 and letters >= 3 and letters >= 0.8 * len(re.sub(r"[\s.,!?'’\-\"“”…]", "", t)) \
        and bool(re.search(r"[aeiouyAEIOUY]", t))


def _read(reader, img, y_off, mag=1.0):
    out = []
    for pts, text, conf in reader.readtext(img, paragraph=False, min_size=12, text_threshold=0.6, mag_ratio=mag):
        if conf < 0.25 or not re.search(r"\w", text):
            continue
        if conf < 0.5 and not _wordlike(_segment(text), conf + 0.25):  # peu sûr : doit ressembler à des mots
            continue
        xs = [p[0] for p in pts]; ys = [p[1] for p in pts]
        out.append((int(min(xs)), int(min(ys)) + y_off, int(max(xs)), int(max(ys)) + y_off, text, float(conf)))
    return out


def _merge_best(a, b):
    out = list(a)
    for nb in b:
        hit = [i for i, o in enumerate(out) if _iou(nb, o) > 0.3]
        if not hit:
            out.append(nb)
        elif all(nb[5] > out[i][5] + 0.05 for i in hit):
            for i in sorted(hit, reverse=True):
                out.pop(i)
            out.append(nb)
    return out


def _segment(text: str) -> str:
    """Recolle/sépare les mots lus sans espaces (« ONCEWECONFESSOUR » -> « once we confess our »)."""
    try:
        import wordninja
    except Exception:
        return text
    words = []
    for w in text.split():
        core = re.sub(r"[^A-Za-z]", "", w)
        words.extend(wordninja.split(core.lower()) if len(core) >= 11 else [w])
    return " ".join(words)


def _iou(a, b):
    ix = max(0, min(a[2], b[2]) - max(a[0], b[0])); iy = max(0, min(a[3], b[3]) - max(a[1], b[1]))
    inter = ix * iy
    ua = (a[2] - a[0]) * (a[3] - a[1]) + (b[2] - b[0]) * (b[3] - b[1]) - inter
    return inter / ua if ua else 0


def _dedupe(boxes):
    out = []
    for b in boxes:
        if not any(_iou(b, o) > 0.5 for o in out):
            out.append(b)
    return out


def group_bubbles(lines, gap_ratio: float = 1.5) -> list[Bubble]:
    """Fusionne les lignes proches (même bulle) par union-find."""
    n = len(lines)
    parent = list(range(n))

    def find(i):
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i

    for i in range(n):
        for j in range(i + 1, n):
            a, b = lines[i], lines[j]
            lh = min(a[3] - a[1], b[3] - b[1])
            g = max(lh * gap_ratio, 6)
            if (a[0] - g < b[2] and b[0] - g < a[2]) and (a[1] - g < b[3] and b[1] - g < a[3]):
                parent[find(i)] = find(j)
    groups: dict[int, Bubble] = {}
    for i, l in enumerate(lines):
        groups.setdefault(find(i), Bubble()).boxes.append(l)
    return list(groups.values())


# ---------- Traduction ----------
def _translator(src: str, tgt: str):
    key = (src, tgt)
    with _lock:
        if key in _translators:
            return _translators[key]
        import argostranslate.package as pkg
        import argostranslate.translate as tr

        def installed(a, b):
            langs = {l.code: l for l in tr.get_installed_languages()}
            return a in langs and b in langs and langs[a].get_translation(langs[b]) is not None

        needed = [(src, "en"), ("en", tgt)] if src != "en" else [("en", tgt)]
        if tgt == "en":
            needed = [(src, "en")]
        if not all(installed(a, b) for a, b in needed):
            pkg.update_package_index()
            avail = pkg.get_available_packages()
            for a, b in needed:
                if installed(a, b):
                    continue
                p = next((p for p in avail if p.from_code == a and p.to_code == b), None)
                if p is None:
                    raise RuntimeError(f"Aucun modèle de traduction hors-ligne {a}->{b}")
                pkg.install_from_path(p.download())

        def run(text: str) -> str:
            return tr.translate(text, src, tgt)

        _translators[key] = run
        return run


HONORIFICS = {"san", "kun", "chan", "sama", "sensei", "senpai", "dono", "tan", "nii", "nee", "oniisan", "oneesan"}
PLACEHOLDERS = ["Qorvak", "Velzun", "Xandor", "Pyrlon", "Zephrik", "Mordal", "Tavrin", "Kelzar", "Jorvik", "Brenzo",
                "Quillon", "Draskel", "Ombrix", "Valtor", "Nurzak", "Hexil"]
_common_words: set[str] | None = None


def _common() -> set[str]:
    """Mots anglais courants : un prénom qui en est un (Will, Rose…) n'est protégé que s'il est écrit avec une majuscule."""
    global _common_words
    if _common_words is None:
        try:
            import wordninja
            wc = wordninja.DEFAULT_LANGUAGE_MODEL._wordcost
            _common_words = set(sorted(wc, key=wc.get)[:6000])
        except Exception:
            _common_words = set()
    return _common_words


def _protect(text: str, entries: list[dict], was_caps: bool) -> tuple[str, dict]:
    """Remplace les noms par des mots inventés que le traducteur laisse intacts. -> (texte, {mot: nom_final})"""
    if not entries:
        return text, {}
    import difflib
    mapping: dict[str, str] = {}
    by_src: dict[str, tuple[str, bool]] = {}   # nom en minuscules -> (rendu final, toujours protégé ?)
    for e in entries:
        by_src.setdefault(e["src"].lower(), (e.get("dst") or e["src"], bool(e.get("strong"))))
    pool = list(PLACEHOLDERS)

    def ph_for(final: str) -> str:
        for k, v in mapping.items():
            if v == final:
                return k
        ph = pool.pop(0) if pool else f"Zxq{len(mapping)}"
        mapping[ph] = final
        return ph

    # expressions de plusieurs mots (glossaire personnel) : remplacement direct
    for src, (final, _) in sorted(by_src.items(), key=lambda kv: -len(kv[0])):
        if " " in src:
            text = re.sub(r"(?<!\w)" + re.escape(src) + r"(?!\w)", lambda m: ph_for(final), text, flags=re.I)
    common = _common()
    singles = {k: v for k, v in by_src.items() if " " not in k}

    def sub(m):
        tok = m.group(0)
        base, suf = tok, ""
        if "-" in tok:
            b, _, rest = tok.partition("-")
            if rest.lower() in HONORIFICS:
                base, suf = b, "-" + rest
        low = base.lower()
        sentence_start = m.start() == 0 or text[:m.start()].rstrip().endswith((".", "!", "?", "…", '"', "“"))
        hit = singles.get(low)
        if hit:
            final, strong = hit
            if strong or low not in common or (not was_caps and base[:1].isupper() and not sentence_start):
                return ph_for(final) + suf
            return tok
        if len(low) >= 5 and low not in common:     # coquille d'OCR sur un nom (SAT0KO, SATOKQ…)
            close = difflib.get_close_matches(low, [k for k in singles if k not in common], n=1, cutoff=0.85)
            if close:
                return ph_for(singles[close[0]][0]) + suf
        return tok

    return re.sub(r"[A-Za-z][A-Za-z'’\-]*", sub, text), mapping


def _restore(fr: str, mapping: dict, prepared: str = "") -> str:
    for ph, final in mapping.items():
        pat = r"(?<!\w)" + re.escape(ph) + r"(?!\w)"
        if re.search(pat, fr, flags=re.I):
            fr = re.sub(pat, lambda m: final, fr, flags=re.I)
        elif prepared.startswith(ph):                  # nom en début de phrase (apostrophe) supprimé par le modèle
            fr = f"{final}, {fr}"
        elif re.search(re.escape(ph) + r"\W*$", prepared):  # nom en fin de phrase
            m = re.search(r"[.!?…]+$", fr)
            fr = (fr[:m.start()] if m else fr).rstrip(" ,") + f", {final}" + (m.group(0) if m else "")
    return fr


def _fix_mixed(w: str, entries) -> str:
    """Mot mêlant chiffres et lettres : corrigé si c'est un nom connu mal lu (SAT0KO), sinon supprimé (« 04R »)."""
    if not (re.search(r"\d", w) and re.search(r"[A-Za-z]", w)):
        return w
    fixed = w.translate(str.maketrans("01584", "OISBA"))
    if entries:
        import difflib
        base = re.sub(r"[^A-Za-z]", "", fixed).lower()
        if difflib.get_close_matches(base, [e["src"].lower() for e in entries], n=1, cutoff=0.8):
            return fixed
    return ""


def _prep_source(t: str, entries: list[dict] | None = None) -> tuple[str, dict]:
    t = _segment(t.replace("@", "O"))
    t = " ".join(_fix_mixed(w, entries) for w in t.split())
    t = re.sub(r"\s+", " ", t).strip()
    was_caps = t.isupper() or sum(c.isupper() for c in t) > 0.7 * max(1, sum(c.isalpha() for c in t))
    if was_caps:
        t = t.lower()
        t = re.sub(r"(^|[.!?]\s+)([a-z])", lambda m: m.group(1) + m.group(2).upper(), t)
        t = re.sub(r"\bi\b", "I", t)
    return _protect(t, entries or [], was_caps)


# ---------- Effacement + rendu ----------
def _find_font(size: int):
    for p in FONT_CANDIDATES:
        if os.path.exists(p):
            return ImageFont.truetype(p, size)
    return ImageFont.load_default()


def _wrap(draw, text, font, max_w):
    words, lines, cur = text.replace(" ?", "\u00a0?").replace(" !", "\u00a0!").replace(" :", "\u00a0:").split(" "), [], ""
    for w in words:
        t = (cur + " " + w).strip()
        if draw.textlength(t, font=font) <= max_w or not cur:
            cur = t
        else:
            lines.append(cur); cur = w
    if cur:
        lines.append(cur)
    return lines


def _fit(draw, text, box_w, box_h, max_size):
    lo, hi, best = 9, max(10, int(max_size)), None
    while lo <= hi:
        mid = (lo + hi) // 2
        f = _find_font(mid)
        lines = _wrap(draw, text, f, box_w)
        lh = int(mid * 1.12)
        ok = len(lines) * lh <= box_h and all(draw.textlength(l, font=f) <= box_w * 1.02 for l in lines)
        if ok:
            best = (f, lines, lh); lo = mid + 1
        else:
            hi = mid - 1
    if best is None:
        f = _find_font(9); lines = _wrap(draw, text, f, box_w); best = (f, lines, 10)
    return best


def erase(img: np.ndarray, bubble: Bubble) -> np.ndarray:
    x0, y0, x1, y1 = bubble.rect
    h, w = img.shape[:2]
    mask = np.zeros((h, w), np.uint8)
    for bx0, by0, bx1, by1, *_ in bubble.boxes:
        pad = max(3, int((by1 - by0) * 0.25))
        cv2.rectangle(mask, (max(0, bx0 - pad), max(0, by0 - pad)), (min(w, bx1 + pad), min(h, by1 + pad)), 255, -1)
    m = 8
    ring = img[max(0, y0 - m):min(h, y1 + m), max(0, x0 - m):min(w, x1 + m)]
    ring_mask = mask[max(0, y0 - m):min(h, y1 + m), max(0, x0 - m):min(w, x1 + m)] == 0
    px = ring[ring_mask]
    bubble.flat = bool(len(px) and px.std(axis=0).mean() < 18)
    if bubble.flat:  # fond quasi uni (bulle) -> aplat de la couleur
        col = np.median(px, axis=0)
        pad = 6
        img[max(0, y0 - pad):min(h, y1 + pad), max(0, x0 - pad):min(w, x1 + pad)][
            mask[max(0, y0 - pad):min(h, y1 + pad), max(0, x0 - pad):min(w, x1 + pad)] > 0] = col
        img[max(0, y0 - 2):min(h, y1 + 2), max(0, x0 - 2):min(w, x1 + 2)] = col
    else:
        # fond texturé : on ne retouche que les pixels des lettres (noyau + contour), pas tout le rectangle
        lh = float(np.median([b[3] - b[1] for b in bubble.boxes]))
        gray = cv2.cvtColor(img, cv2.COLOR_BGR2GRAY)
        bg = float(np.median(gray[max(0, y0 - m):min(h, y1 + m), max(0, x0 - m):min(w, x1 + m)][ring_mask])) if len(px) else 128.0
        ext = ((gray < bg - 65) | (gray > bg + 65)).astype(np.uint8) * 255
        glyph = cv2.bitwise_and(ext, mask)
        if glyph.sum() / 255 < 0.04 * max(1, int(((mask > 0).sum()))):  # peu de pixels extrêmes -> tout le bloc
            glyph = mask
        k = max(3, int(lh * 0.16)) | 1
        glyph = cv2.dilate(glyph, np.ones((k, k), np.uint8))
        sub = img[max(0, y0 - 30):min(h, y1 + 30), max(0, x0 - 30):min(w, x1 + 30)]
        sm = glyph[max(0, y0 - 30):min(h, y1 + 30), max(0, x0 - 30):min(w, x1 + 30)]
        sub[:] = cv2.inpaint(sub, sm, 3, cv2.INPAINT_TELEA)
    return img


def draw_text(pil: Image.Image, bubble: Bubble, fr: str):
    x0, y0, x1, y1 = bubble.rect
    bw, bh = x1 - x0, y1 - y0
    cx, cy = (x0 + x1) / 2, (y0 + y1) / 2
    d = ImageDraw.Draw(pil)
    avg_line_h = float(np.median([b[3] - b[1] for b in bubble.boxes]))
    box_w, box_h = bw * 1.12, bh * 1.15
    font, lines, lh = _fit(d, fr, max(box_w, avg_line_h * 3), box_h, avg_line_h * 1.4)
    total = lh * len(lines)
    ty = cy - total / 2
    bg = np.array(pil.crop((int(x0), int(y0), int(x1), int(y1))).convert("L")).mean()
    color = (0, 0, 0) if bg > 110 else (255, 255, 255)
    flat = getattr(bubble, "flat", True)
    stroke = 0 if flat else max(2, int(getattr(font, "size", 12) * 0.12))
    sfill = (255, 255, 255) if color == (0, 0, 0) else (0, 0, 0)
    for ln in lines:
        w = d.textlength(ln, font=font)
        d.text((cx - w / 2, ty), ln, font=font, fill=color, stroke_width=stroke, stroke_fill=sfill)
        ty += lh


# ---------- API ----------
def translate_page(src_path: str, dst_path: str, src: str = "en", tgt: str = "fr", names: list[dict] | None = None) -> int:
    """Traduit une page. Retourne le nombre de bulles traduites."""
    pil = Image.open(src_path).convert("RGB")
    bgr = cv2.cvtColor(np.array(pil), cv2.COLOR_RGB2BGR)
    lines = ocr_lines(bgr, src)
    bubbles = [b for b in group_bubbles(lines) if len(re.sub(r"[\W\d_]", "", b.text)) >= 2]
    from . import ai
    ai_res = ai.refine(pil, bubbles, names, tgt) or {}   # {} / None -> OCR + traduction classiques
    tl = None
    work = bgr.copy()
    results = []
    for i, b in enumerate(bubbles):
        r = ai_res.get(i)
        if r and r.get("skip"):
            continue
        if r and r.get("fr"):
            fr = r["fr"]
        else:
            if tl is None:
                tl = _translator(src, tgt)
            prepared, mapping = _prep_source(b.text, names)
            fr = _restore(tl(prepared), mapping, prepared).strip()
        if not fr:
            continue
        work = erase(work, b)
        results.append((b, fr.upper()))
    out = Image.fromarray(cv2.cvtColor(work, cv2.COLOR_BGR2RGB))
    for b, fr in results:
        draw_text(out, b, fr)
    out.save(dst_path, "PNG", compress_level=6)
    return len(results)
