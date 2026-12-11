"""PDF Edit Master — extraction + pure-copy edit engine (real PyMuPDF, no jugaad).

Behaviour (rebuilt from the documented behaviour of the live tool):
- Upload a PDF (max 50 pages, 20 MB). Every extractable text becomes a
  word-wise editable line in the TXT panel: body text, table text, form
  fields (filled AND empty, with labels) and notes/annotations.
- Hindi / Devanagari comes out exactly as stored (PyMuPDF returns logical
  Indic order; no visual-order repair — an earlier repair corrupted words
  like "nigam" and was removed).
- Garbled text (broken ToUnicode map -> private-use-area codes) is recovered
  from the embedded font's real cmap (format 4 / 12 parser, PUA bases
  0xE000 / 0xF000 / 0xE100 / 0xF100). Lines that cannot be recovered are
  flagged KHARAB, never silently shown as garbage.
- Save applies edits as a PURE COPY: redaction + insert in the ORIGINAL
  font at the original origin / size / colour. Page size, page count and
  images stay intact; untouched lines stay byte-identical. If the original
  font cannot be reused (e.g. a subset font that yields \\x00 codes) the
  engine falls back to a standard font at the same size/colour and REPORTS
  the fallback — it never pretends the original font was used.
- A coverage pass guarantees no extractable character hides from the panel.
- Files are handled in memory only; nothing is written to disk.
"""

import os
import re
import struct

try:
    import pymupdf as fitz  # PyMuPDF >= 1.24 (preferred import)
except ImportError:  # pragma: no cover
    import fitz  # PyMuPDF (legacy import)

MAX_PAGES = 50
MAX_MB = 20
PUA_BASES = (0xE000, 0xF000, 0xE100, 0xF100)

# Base-14 fonts PyMuPDF can insert by name (name -> (fontname, bold, italic)).
BASE14 = {
    "helvetica": ("helv", False, False),
    "helvetica-bold": ("hebo", True, False),
    "helvetica-oblique": ("heit", False, True),
    "helvetica-boldoblique": ("hebi", True, True),
    "times-roman": ("tiro", False, False),
    "times-bold": ("tibo", True, False),
    "times-italic": ("tiit", False, True),
    "times-bolditalic": ("tibi", True, True),
    "courier": ("cour", False, False),
    "courier-bold": ("cobo", True, False),
    "courier-oblique": ("coit", False, True),
    "courier-boldoblique": ("cobi", True, True),
    "symbol": ("symb", False, False),
    "zapfdingbats": ("zadb", False, False),
}


def _is_broken_char(ch):
    o = ord(ch)
    return (0xE000 <= o <= 0xF8FF) or o == 0xFFFD or (o < 0x20 and ch not in "\t\n")


def _has_broken(text):
    return any(_is_broken_char(c) for c in text)


# --------------------------------------------------------------------------
# Minimal TrueType / OpenType cmap parser: glyph id -> unicode codepoint.
# --------------------------------------------------------------------------
def parse_cmap_glyph_to_unicode(buf):
    """Return {glyph_id: unicode_codepoint} from a font buffer.

    Prefers cmap format 12, falls back to format 4. Returns {} on failure
    (e.g. CFF/Type1 fonts, TTC collections).
    """
    try:
        if not buf or len(buf) < 12 or buf[:4] == b"ttcf":
            return {}
        num_tables = struct.unpack(">H", buf[4:6])[0]
        cmap_off = None
        for i in range(num_tables):
            rec = 12 + i * 16
            if buf[rec:rec + 4] == b"cmap":
                cmap_off = struct.unpack(">I", buf[rec + 8:rec + 12])[0]
                break
        if cmap_off is None:
            return {}
        n_sub = struct.unpack(">H", buf[cmap_off + 2:cmap_off + 4])[0]
        subs = []
        for i in range(n_sub):
            off = cmap_off + 4 + i * 8
            _plat, _enc, sub_off = struct.unpack(">HHI", buf[off:off + 8])
            subs.append(cmap_off + sub_off)

        def fmt_at(o):
            return struct.unpack(">H", buf[o:o + 2])[0]

        chosen = None
        for pref in (12, 4):
            for o in subs:
                if fmt_at(o) == pref:
                    chosen = (pref, o)
                    break
            if chosen:
                break
        if not chosen:
            return {}
        fmt, o = chosen
        mapping = {}
        if fmt == 12:
            n_groups = struct.unpack(">I", buf[o + 12:o + 16])[0]
            for i in range(n_groups):
                go = o + 16 + i * 12
                start_c, end_c, start_g = struct.unpack(">III", buf[go:go + 12])
                for code in range(start_c, end_c + 1):
                    mapping[start_g + (code - start_c)] = code
        else:  # format 4
            seg_count = struct.unpack(">H", buf[o + 6:o + 8])[0] // 2
            end_off = o + 14
            start_off = end_off + 2 * seg_count + 2
            delta_off = start_off + 2 * seg_count
            range_off = delta_off + 2 * seg_count
            for i in range(seg_count):
                end_c = struct.unpack(">H", buf[end_off + 2 * i:end_off + 2 * i + 2])[0]
                start_c = struct.unpack(">H", buf[start_off + 2 * i:start_off + 2 * i + 2])[0]
                delta = struct.unpack(">h", buf[delta_off + 2 * i:delta_off + 2 * i + 2])[0]
                ro = struct.unpack(">H", buf[range_off + 2 * i:range_off + 2 * i + 2])[0]
                if start_c == 0xFFFF and end_c == 0xFFFF:
                    continue
                for code in range(start_c, end_c + 1):
                    if ro == 0:
                        gid = (code + delta) % 65536
                    else:
                        goff = range_off + 2 * i + ro + 2 * (code - start_c)
                        gid = struct.unpack(">H", buf[goff:goff + 2])[0]
                        if gid != 0:
                            gid = (gid + delta) % 65536
                    if gid:
                        mapping[gid] = code
        return mapping
    except Exception:
        return {}


def _recover_span_text(text, glyph_map):
    """Recover PUA text using a glyph-id -> unicode map.

    The broken ToUnicode map stored glyph ids as PUA codes on ONE base
    (0xE000 / 0xF000 / 0xE100 / 0xF100); glyph id = PUA code - base.
    A span recovers only if a SINGLE base recovers ALL of its broken
    characters — mixing bases per character produces false "recoveries"
    (e.g. Vedic characters from a wrong base). Returns the recovered
    text, or None if no single base recovers the whole span.
    """
    if not glyph_map:
        return None
    if not any(_is_broken_char(ch) for ch in text):
        return text
    for base in PUA_BASES:
        out = []
        ok = True
        for ch in text:
            if _is_broken_char(ch):
                gid = ord(ch) - base
                if gid in glyph_map:
                    out.append(chr(glyph_map[gid]))
                else:
                    ok = False
                    break
            else:
                out.append(ch)
        if ok:
            return "".join(out)
    return None


# --------------------------------------------------------------------------
# Extraction
# --------------------------------------------------------------------------
def _base14_fontname(font_name):
    """Map an embedded/base font name to a PyMuPDF base-14 fontname, or None."""
    name = font_name or ""
    # strip subset prefix like "ABCDEF+Helvetica-Bold"
    if "+" in name:
        name = name.split("+", 1)[1]
    key = name.strip().lower().replace(" ", "")
    # PyMuPDF base-14 names are stored as e.g. "Helvetica", "Times-Roman"
    alias = {
        "arial": "helvetica",
        "arial-bold": "helvetica-bold",
        "arial-italic": "helvetica-oblique",
        "arial-bolditalic": "helvetica-boldoblique",
        "timesnewroman": "times-roman",
        "timesnewroman-bold": "times-bold",
        "timesnewroman-italic": "times-italic",
        "timesnewroman-bolditalic": "times-bolditalic",
        "couriernew": "courier",
        "couriernew-bold": "courier-bold",
        "couriernew-italic": "courier-oblique",
        "couriernew-bolditalic": "courier-boldoblique",
    }
    key = alias.get(key, key)
    hit = BASE14.get(key)
    return hit[0] if hit else None


def _font_buffer_for_xref(doc, xref):
    """Font file bytes for a font xref (incl. Type0 -> descendant CIDFont)."""
    try:
        _n, _ext, _typ, buf = doc.extract_font(xref)
        if buf:
            return buf
    except Exception:
        pass
    # Type0 fonts: follow DescendantFonts -> FontDescriptor -> FontFile2/3.
    try:
        _t, desc = doc.xref_get_key(xref, "DescendantFonts")
        m = re.search(r"(\d+)\s+\d+\s+R", desc or "")
        if not m:
            return None
        dxref = int(m.group(1))
        _t, fdref = doc.xref_get_key(dxref, "FontDescriptor")
        m = re.search(r"(\d+)\s+\d+\s+R", fdref or "")
        if not m:
            return None
        fdxref = int(m.group(1))
        for key in ("FontFile2", "FontFile3", "FontFile"):
            _t, ref = doc.xref_get_key(fdxref, key)
            m = re.search(r"(\d+)\s+\d+\s+R", ref or "")
            if m:
                data = doc.xref_stream(int(m.group(1)))
                if data:
                    return data
    except Exception:
        pass
    return None


def _norm_font_name(name):
    """Strip a subset prefix ('ABCDEF+Calibri' -> 'Calibri')."""
    name = name or ""
    if "+" in name:
        name = name.split("+", 1)[1]
    return name.strip()


def _font_key(name):
    """Comparable font key: subset prefix, spaces, hyphens removed, lower."""
    return re.sub(r"[\s\-_]", "", _norm_font_name(name or "")).lower()


def _fonts_match(a, b):
    ka, kb = _font_key(a), _font_key(b)
    return bool(ka) and ka == kb


def _font_maps_for_page(doc, page):
    """{font name -> glyph_id->unicode map} for the fonts used on this page.

    Keyed by BOTH the base font name (what text spans report) and the
    resource name, with subset prefixes stripped — get_fonts()[4] is the
    resource name (e.g. 'F1'), while spans carry the base font name.
    """
    maps = {}
    try:
        fonts = page.get_fonts(full=True)
    except Exception:
        return maps
    for f in fonts:
        xref = f[0]
        if not xref:
            continue
        buf = _font_buffer_for_xref(doc, xref)
        if not buf:
            continue
        cmap = parse_cmap_glyph_to_unicode(buf)
        for key in {_norm_font_name(f[3]), _norm_font_name(f[4]), f[3], f[4]}:
            if key:
                maps.setdefault(key, cmap)
    return maps


def _extract_page_lines(doc, page, pno, font_maps):
    """Word-wise lines for one page from the text dict."""
    d = page.get_text("dict")
    spans = []
    for block in d.get("blocks", []):
        if block.get("type") != 0:
            continue
        for line in block.get("lines", []):
            for sp in line.get("spans", []):
                text = sp.get("text", "")
                if not text.strip():
                    continue
                spans.append(
                    {
                        "text": text,
                        "bbox": sp["bbox"],
                        "origin": sp["origin"],
                        "size": sp["size"],
                        "font": sp["font"],
                        "color": sp["color"],
                    }
                )
    if not spans:
        return []

    # Original span texts (pre-recovery) — the coverage pass must compare
    # raw words against these too, or it re-adds recovered lines as
    # duplicates of their own garbled originals.
    orig_texts = [sp["text"] for sp in spans]

    # Recover garbled spans via the embedded font's real cmap.
    for sp in spans:
        sp["recovered"] = False
        if _has_broken(sp["text"]):
            gmap = font_maps.get(
                _norm_font_name(sp["font"]),
                font_maps.get(sp["font"], {}),
            )
            fixed = _recover_span_text(sp["text"], gmap)
            if fixed is not None and not _has_broken(fixed):
                sp["text"] = fixed
                sp["recovered"] = True

    # Group spans into visual lines by baseline (y), then by x.
    spans.sort(key=lambda s: (round(s["bbox"][1], 1), s["bbox"][0]))
    visual = []  # list of [y0, [spans]]
    for sp in spans:
        y0 = sp["bbox"][1]
        size = sp["size"]
        placed = False
        for vy, group in visual:
            if abs(y0 - vy) <= max(2.0, 0.35 * size):
                group.append(sp)
                placed = True
                break
        if not placed:
            visual.append([y0, [sp]])
    visual.sort(key=lambda vg: (vg[0], min(s["bbox"][0] for s in vg[1])))

    lines = []
    for _y0, group in visual:
        group.sort(key=lambda s: s["bbox"][0])
        # Merge spans left-to-right. A gap wider than 0.9em is a column
        # break (table columns stay separate); a tiny gap is letter
        # spacing (join with no space); a normal gap is one space.
        cur = None
        for sp in group:
            size = sp["size"]
            if cur is None:
                cur = {
                    "spans": [sp],
                    "text": sp["text"],
                    "bbox": list(sp["bbox"]),
                    "origin": sp["origin"],
                    "size": size,
                    "font": sp["font"],
                    "color": sp["color"],
                    "recovered": sp["recovered"],
                }
                continue
            prev = cur["spans"][-1]
            gap = sp["bbox"][0] - prev["bbox"][2]
            if gap > 0.9 * size:
                lines.append(cur)
                cur = {
                    "spans": [sp],
                    "text": sp["text"],
                    "bbox": list(sp["bbox"]),
                    "origin": sp["origin"],
                    "size": size,
                    "font": sp["font"],
                    "color": sp["color"],
                    "recovered": sp["recovered"],
                }
            else:
                joiner = " " if gap > 0.15 * size else ""
                cur["text"] += joiner + sp["text"]
                cur["spans"].append(sp)
                cur["bbox"][0] = min(cur["bbox"][0], sp["bbox"][0])
                cur["bbox"][1] = min(cur["bbox"][1], sp["bbox"][1])
                cur["bbox"][2] = max(cur["bbox"][2], sp["bbox"][2])
                cur["bbox"][3] = max(cur["bbox"][3], sp["bbox"][3])
                cur["size"] = max(cur["size"], size)
                cur["recovered"] = cur["recovered"] or sp["recovered"]
        if cur is not None:
            lines.append(cur)

    out = []
    for ln in lines:
        out.append(
            {
                "page": pno,
                "kind": "text",
                "text": ln["text"],
                "bbox": [round(v, 2) for v in ln["bbox"]],
                "origin": [round(ln["origin"][0], 2), round(ln["origin"][1], 2)],
                "size": round(ln["size"], 2),
                "font": ln["font"],
                "color": ln["color"],
                "broken": _has_broken(ln["text"]),
                "recovered": ln["recovered"],
            }
        )
    return out, orig_texts


def _extract_form_fields(page, pno):
    """Form widgets as editable lines (filled and empty, with labels)."""
    out = []
    try:
        widgets = list(page.widgets() or [])
    except Exception:
        return out
    for w in widgets:
        try:
            if w.field_type_string not in ("Text", "ComboBox", "ListBox"):
                continue
            label = (w.field_label or w.field_name or "").strip()
            value = w.field_value
            if value is None:
                value = ""
            value = str(value)
            out.append(
                {
                    "page": pno,
                    "kind": "field",
                    "text": value,
                    "label": label,
                    "field_name": w.field_name,
                    "bbox": [round(v, 2) for v in w.rect],
                    "origin": [round(w.rect.x0, 2), round(w.rect.y0 + 10, 2)],
                    "size": 11,
                    "font": "Helvetica",
                    "color": 0,
                    "broken": _has_broken(value),
                    "recovered": False,
                }
            )
        except Exception:
            continue
    return out


def _extract_annotations(page, pno, existing_texts):
    """FreeText / Text annotations as editable lines (de-duplicated)."""
    out = []
    try:
        annots = list(page.annots() or [])
    except Exception:
        return out
    for a in annots:
        try:
            info = a.info or {}
            content = (info.get("content") or "").strip()
            if not content:
                continue
            if any(content in t for t in existing_texts):
                continue  # appearance text already extracted
            out.append(
                {
                    "page": pno,
                    "kind": "annot",
                    "text": content,
                    "label": "Note (annotation) ka text hai",
                    "annot_xref": a.xref,
                    "bbox": [round(v, 2) for v in a.rect],
                    "origin": [round(a.rect.x0, 2), round(a.rect.y0 + 11, 2)],
                    "size": 11,
                    "font": "Helvetica",
                    "color": 0,
                    "broken": _has_broken(content),
                    "recovered": False,
                }
            )
        except Exception:
            continue
    return out


def _coverage_pass(doc, page, pno, lines, orig_texts):
    """Ensure no extractable word hides from the panel.

    Compares the page's raw words against the panel lines AND the
    pre-recovery span texts (a recovered line's garbled original must not
    count as "missing"). Any genuinely missing word is appended as its
    own line; a missing garbled word becomes a KHARAB line so the user
    can retype it. Returns (lines, covered, total).
    """
    panel_text = " ".join(ln["text"] for ln in lines)
    known_text = panel_text + " " + " ".join(orig_texts)
    try:
        words = page.get_text("words")  # x0,y0,x1,y1,word,block,line,word_no
    except Exception:
        words = []
    total = 0
    covered = 0
    missing = []
    for w in words:
        word = w[4]
        if not word.strip():
            continue
        total += 1
        if word in known_text:
            covered += 1
        else:
            missing.append(w)
    for w in missing:
        x0, y0, x1, y1, word = w[0], w[1], w[2], w[3], w[4]
        size = round(max(6.0, y1 - y0), 2)
        lines.append(
            {
                "page": pno,
                "kind": "text",
                "text": word,
                "bbox": [round(x0, 2), round(y0, 2), round(x1, 2), round(y1, 2)],
                "origin": [round(x0, 2), round(y1, 2)],
                "size": size,
                "font": "Helvetica",
                "color": 0,
                "broken": _has_broken(word),
                "recovered": False,
            }
        )
        covered += 1
    # pdfplumber cross-check: any word it sees that we still miss gets added.
    try:
        import pdfplumber

        with pdfplumber.open(stream=doc.tobytes(), pages=[pno]) as pdf:
            pwords = pdf.pages[0].extract_words() or []
        for pw in pwords:
            word = pw["text"]
            if word and word not in known_text and not any(
                word == ln["text"] for ln in lines
            ):
                x0, y0, x1, y1 = pw["x0"], pw["top"], pw["x1"], pw["bottom"]
                size = round(max(6.0, y1 - y0), 2)
                lines.append(
                    {
                        "page": pno,
                        "kind": "text",
                        "text": word,
                        "bbox": [round(x0, 2), round(y0, 2), round(x1, 2), round(y1, 2)],
                        "origin": [round(x0, 2), round(y1, 2)],
                        "size": size,
                        "font": "Helvetica",
                        "color": 0,
                        "broken": _has_broken(word),
                        "recovered": False,
                    }
                )
                total += 1
                covered += 1
    except Exception:
        pass
    return lines, covered, total


def extract_document(pdf_bytes):
    """Extract everything editable from a PDF.

    Returns a dict: {page_count, pages:[{page,width,height}],
    lines:[...], broken_count, recovered_count, coverage:{covered,total}}.
    Line dicts carry ids assigned here (p{page}l{index}).
    """
    if len(pdf_bytes) > MAX_MB * 1024 * 1024:
        raise ValueError(f"PDF {MAX_MB} MB se badi hai.")
    doc = fitz.open(stream=pdf_bytes, filetype="pdf")
    if doc.page_count > MAX_PAGES:
        raise ValueError(f"PDF me {doc.page_count} pages hain — max {MAX_PAGES}.")
    pages_meta = []
    all_lines = []
    cov_covered = 0
    cov_total = 0
    for pno in range(doc.page_count):
        page = doc[pno]
        rect = page.rect
        pages_meta.append(
            {"page": pno, "width": round(rect.width, 2), "height": round(rect.height, 2)}
        )
        font_maps = _font_maps_for_page(doc, page)
        lines, orig_texts = _extract_page_lines(doc, page, pno, font_maps)
        existing = [ln["text"] for ln in lines]
        lines.extend(_extract_form_fields(page, pno))
        lines.extend(_extract_annotations(page, pno, existing))
        lines, covered, total = _coverage_pass(doc, page, pno, lines, orig_texts)
        cov_covered += covered
        cov_total += total
        all_lines.extend(lines)
    # pdfminer fallback: if PyMuPDF found nothing at all but text exists.
    if not all_lines:
        try:
            from pdfminer.high_level import extract_text
            import io as _io

            raw = extract_text(_io.BytesIO(pdf_bytes))
            if raw and raw.strip():
                all_lines.append(
                    {
                        "page": 0,
                        "kind": "text",
                        "text": " ".join(raw.split()),
                        "bbox": [36, 36, 559, 60],
                        "origin": [36, 60],
                        "size": 11,
                        "font": "Helvetica",
                        "color": 0,
                        "broken": False,
                        "recovered": False,
                    }
                )
        except Exception:
            pass
    for i, ln in enumerate(all_lines):
        ln["id"] = f"p{ln['page']}l{i}"
    broken = sum(1 for ln in all_lines if ln["broken"])
    recovered = sum(1 for ln in all_lines if ln["recovered"])
    return {
        "page_count": doc.page_count,
        "pages": pages_meta,
        "lines": all_lines,
        "broken_count": broken,
        "recovered_count": recovered,
        "coverage": {"covered": cov_covered, "total": cov_total},
    }


# --------------------------------------------------------------------------
# Pure-copy edit: redaction + insert in the original font.
#
# DOTS BUG (2026-12-11): PyMuPDF's insert_text silently writes U+00B7
# (middle dot) for EVERY character the target font cannot encode — no
# exception. A Devanagari word or a rupee sign inserted with Helvetica
# becomes "····· ·····" / "·25,000" in the PDF bytes. The old code only
# ever retried with the same incapable Helvetica, so the dots survived.
# The fix: plan the insert as font RUNS (Latin runs in the original /
# Helvetica font, Devanagari runs in a bundled Noto Sans Devanagari
# font), check BEFORE redacting that every character is covered by some
# available font, and refuse the edit (original text intact) if not.
# --------------------------------------------------------------------------
_FONTS_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "fonts")
_NOTO_DEV_REG = os.path.join(_FONTS_DIR, "NotoSansDevanagari-Regular.ttf")
_NOTO_DEV_BOLD = os.path.join(_FONTS_DIR, "NotoSansDevanagari-Bold.ttf")
_cmap_coverage_cache = {}
_noto_coverage_cache = None


def _latin1_ok(text):
    """True if every char is encodable in WinAnsi (Base-14 fonts)."""
    try:
        text.encode("cp1252")
        return True
    except (UnicodeEncodeError, LookupError):
        return False


def _is_devanagari(ch):
    o = ord(ch)
    return 0x0900 <= o <= 0x097F or 0xA8E0 <= o <= 0xA8FF


def _buffer_covers(buf, text):
    """True if a font buffer's cmap covers every char of text."""
    if not buf:
        return False
    key = hash(buf)
    covered = _cmap_coverage_cache.get(key)
    if covered is None:
        covered = set(parse_cmap_glyph_to_unicode(buf).values())
        _cmap_coverage_cache[key] = covered
    return all(ord(c) in covered for c in text)


def _noto_dev_covers(text):
    """True if the bundled Noto Sans Devanagari covers every char."""
    global _noto_coverage_cache
    if _noto_coverage_cache is None:
        _noto_coverage_cache = set()
        for path in (_NOTO_DEV_REG, _NOTO_DEV_BOLD):
            if os.path.exists(path):
                try:
                    with open(path, "rb") as fh:
                        _noto_coverage_cache |= set(
                            parse_cmap_glyph_to_unicode(fh.read()).values()
                        )
                except Exception:
                    pass
    return bool(_noto_coverage_cache) and all(
        ord(c) in _noto_coverage_cache for c in text
    )


def _noto_dev_path(bold):
    path = _NOTO_DEV_BOLD if bold else _NOTO_DEV_REG
    return path if os.path.exists(path) else None


def _font_covers(kind, key, text):
    """Can this candidate font render `text`? kind is one of
    'orig14' (Base-14 name), 'origbuf' (embedded font buffer),
    'noto' (bundled Devanagari TTF path) or 'helv'."""
    if kind in ("orig14", "helv"):
        return _latin1_ok(text)
    if kind == "origbuf":
        return _buffer_covers(key, text)
    if kind == "noto":
        return _noto_dev_covers(text)
    return False


def _plan_insert_runs(page, doc, line, new_text):
    """Split new_text into font runs, each renderable in one font.

    Preference per run: the line's original font (Base-14 or embedded
    buffer) if it covers the run, then bundled Noto Sans Devanagari,
    then Helvetica (Latin-1 only). Raises ValueError if any character
    cannot be rendered in any available font — the caller must then skip
    the edit BEFORE redacting, so the original text survives intact.
    Returns a list of {"text", "kind", "key"} dicts.
    """
    bold = "bold" in (line.get("font") or "").lower()
    base14 = _base14_fontname(line.get("font", ""))
    font_name = line.get("font", "")
    buf = None
    try:
        for f in page.get_fonts(full=True):
            if f[0] and (_fonts_match(f[3], font_name) or f[4] == font_name):
                buf = _font_buffer_for_xref(doc, f[0])
                if buf:
                    break
    except Exception:
        buf = None
    noto_path = _noto_dev_path(bold)

    candidates = []
    if base14:
        candidates.append(("orig14", base14))
    if buf:
        candidates.append(("origbuf", buf))
    if noto_path:
        candidates.append(("noto", noto_path))
    candidates.append(("helv", "helv"))

    runs = []
    for ch in new_text:
        placed = False
        if runs:
            run = runs[-1]
            if _font_covers(run["kind"], run["key"], run["text"] + ch):
                run["text"] += ch
                placed = True
        if not placed:
            for kind, key in candidates:
                if _font_covers(kind, key, ch):
                    runs.append({"text": ch, "kind": kind, "key": key})
                    placed = True
                    break
        if not placed:
            raise ValueError(
                f"'{ch}' (U+{ord(ch):04X}) ko kisi available font me nahi "
                "likha ja sakta — line waisi ki waisi rakhi."
            )
    return runs


def _ensure_run_font(page, run):
    """Fontname to use for one planned run (embeds the font if needed)."""
    kind, key = run["kind"], run["key"]
    if kind in ("orig14", "helv"):
        return key
    if kind == "noto":
        bold = "Bold" in os.path.basename(key)
        fname = "NotoDev-Bold" if bold else "NotoDev"
    else:  # origbuf
        fname = f"F{abs(hash(key)) % 100000}"
    try:
        for f in page.get_fonts(full=True):
            if f[4] == fname:
                return fname
    except Exception:
        pass
    try:
        if kind == "noto":
            page.insert_font(fontname=fname, fontfile=key)
        else:
            page.insert_font(fontname=fname, fontbuffer=key)
    except Exception:
        # Embedding failed (e.g. CFF buffer) — fall through; the insert
        # below will raise and the caller treats the edit as failed.
        pass
    return fname


def _measure_font(run):
    """A fitz.Font object for measuring one planned run's width."""
    kind, key = run["kind"], run["key"]
    if kind in ("orig14", "helv"):
        return fitz.Font(key)
    if kind == "noto":
        return fitz.Font(fontfile=key)
    return fitz.Font(fontbuffer=key)


def _insert_text_with_original_font(page, doc, line, new_text, plan=None):
    """Insert new_text at the line's origin/size/colour, in font runs.

    Returns (used_original_font: bool, total_width: float). `plan` is a
    pre-validated run list from _plan_insert_runs (callers validate
    BEFORE redacting); when omitted it is planned here.
    """
    size = line["size"]
    color_int = line.get("color") or 0
    color = (
        ((color_int >> 16) & 255) / 255.0,
        ((color_int >> 8) & 255) / 255.0,
        (color_int & 255) / 255.0,
    )
    origin = (line["origin"][0], line["origin"][1])
    if plan is None:
        plan = _plan_insert_runs(page, doc, line, new_text)
    used_orig = True
    x = origin[0]
    total_w = 0.0
    for run in plan:
        fname = _ensure_run_font(page, run)
        if run["kind"] not in ("orig14", "origbuf"):
            used_orig = False
        try:
            w = _measure_font(run).text_length(run["text"], fontsize=size)
        except Exception:
            w = len(run["text"]) * size * 0.5
        page.insert_text((x, origin[1]), run["text"], fontsize=size, fontname=fname, color=color)
        x += w
        total_w += w
    return used_orig, total_w


def apply_edits(pdf_bytes, line_by_id, edits, _depth=0):
    """Apply {line_id: new_text} edits to a PDF (pure copy).

    line_by_id: {id: line dict} from the extraction stored server-side.
    Returns (new_pdf_bytes, report dict). If an edit does not survive
    verification, the save is retried WITHOUT it on the original bytes
    (one level), so the returned PDF never contains dots/garbage for a
    failed edit — the original text stays intact and the failure is
    reported, not hidden.
    """
    doc = fitz.open(stream=pdf_bytes, filetype="pdf")
    applied = 0
    fallbacks = 0
    errors = []
    edited_ids = set()

    for line_id, new_text in edits.items():
        line = line_by_id.get(line_id)
        if line is None:
            continue
        if new_text == line["text"]:
            continue
        page = doc[line["page"]]
        kind = line["kind"]
        try:
            if kind == "field":
                done = False
                for w in page.widgets() or []:
                    if w.field_name == line.get("field_name"):
                        w.field_value = new_text
                        w.update()
                        done = True
                        break
                if not done:
                    errors.append(f"Field {line.get('label') or line_id} nahi mila.")
                    continue
            elif kind == "annot":
                done = False
                for a in page.annots() or []:
                    if a.xref == line.get("annot_xref"):
                        info = a.info or {}
                        info["content"] = new_text
                        a.set_info(info)
                        a.update()
                        done = True
                        break
                if not done:
                    errors.append(f"Note {line_id} nahi mila.")
                    continue
            else:  # text: plan first, then redact + insert.
                # Plan BEFORE redacting: if the new text cannot be rendered
                # in any available font, skip the edit and keep the original
                # text — never redact-then-fail into middle dots.
                try:
                    plan = _plan_insert_runs(page, doc, line, new_text)
                except ValueError as exc:
                    errors.append(f"{line_id}: {exc}")
                    continue
                rect = fitz.Rect(*line["bbox"])
                page.add_redact_annot(rect)
                page.apply_redactions()
                if new_text.strip():
                    used_orig, total_w = _insert_text_with_original_font(
                        page, doc, line, new_text, plan
                    )
                    if not used_orig:
                        fallbacks += 1
                    # Verify the inserted text is really there. The clip
                    # covers the actual inserted extent (not a fixed +60),
                    # and an empty extraction counts as failure (the old
                    # check treated "" as a substring of everything).
                    # PUA garbage is recovered via the page fonts' cmaps
                    # before comparing, so a legitimate subset-font insert
                    # is not needlessly redone in Helvetica.
                    origin = (line["origin"][0], line["origin"][1])
                    clip = fitz.Rect(
                        rect.x0 - 2, rect.y0 - 2,
                        max(rect.x1, origin[0] + total_w) + 5, rect.y1 + 2,
                    )
                    got = page.get_text("text", clip=clip).strip()
                    if _has_broken(got):
                        for gmap in _font_maps_for_page(doc, page).values():
                            fixed = _recover_span_text(got, gmap)
                            if fixed is not None and not _has_broken(fixed):
                                got = fixed
                                break
                    norm = lambda s: re.sub(r"\s+", " ", s).strip()
                    if not got or (
                        norm(new_text) not in norm(got)
                        and norm(got) not in norm(new_text)
                    ):
                        # Redo with the SAME capable-font plan — never a
                        # bare Helvetica redo: Helvetica cannot encode
                        # Devanagari/rupee and would write dots again.
                        page.add_redact_annot(clip)
                        page.apply_redactions()
                        used_orig2, _w2 = _insert_text_with_original_font(
                            page, doc, line, new_text, plan
                        )
                        if not used_orig2:
                            fallbacks += 1
            applied += 1
            edited_ids.add(line_id)
        except Exception as exc:  # noqa: BLE001 - report, don't crash the save
            errors.append(f"{line_id}: {exc}")

    out_bytes = doc.tobytes(garbage=3, deflate=True)

    # Verification: re-open, re-extract, check edits present and untouched
    # lines intact.
    verified = True
    collateral = []
    failed_ids = []
    try:
        check = extract_document(out_bytes)
        by_id = {ln["id"]: ln for ln in check["lines"]}
        # Edited lines must contain the new text (search by page + text).
        for line_id, new_text in edits.items():
            if line_id not in edited_ids:
                continue
            line = line_by_id[line_id]
            if not new_text.strip():
                continue
            page_lines = [ln for ln in check["lines"] if ln["page"] == line["page"]]
            joined = " ".join(ln["text"] for ln in page_lines)
            if re.sub(r"\s+", " ", new_text).strip() not in re.sub(
                r"\s+", " ", joined
            ):
                verified = False
                failed_ids.append(line_id)
        # Untouched lines must survive byte-identical in text.
        orig_texts = {}
        for ln in line_by_id.values():
            if ln["id"] not in edited_ids and ln["kind"] == "text":
                orig_texts.setdefault(ln["page"], []).append(ln["text"])
        new_texts = {}
        for ln in check["lines"]:
            if ln["kind"] == "text":
                new_texts.setdefault(ln["page"], []).append(ln["text"])
        for pno, texts in orig_texts.items():
            got = new_texts.get(pno, [])
            for t in texts:
                if t not in got:
                    collateral.append(t)
                    verified = False
    except Exception as exc:  # noqa: BLE001
        verified = False
        errors.append(f"Verification nahi ho paya: {exc}")

    # Backstop: if any edit did not survive verification, retry the save
    # WITHOUT those edits on the ORIGINAL bytes, so the returned PDF never
    # contains dots/garbage for a failed edit.
    if not verified and _depth == 0 and failed_ids:
        failed_note = [
            f"Line {lid} save nahi ho payi — original text waisa ka waisa rakha."
            for lid in failed_ids
        ]
        keep = {k: v for k, v in edits.items() if k not in set(failed_ids)}
        if keep:
            rb, rr = apply_edits(pdf_bytes, line_by_id, keep, _depth=1)
            rr["errors"] = errors + failed_note + rr["errors"]
            return rb, rr
        return pdf_bytes, {
            "applied": 0,
            "verified": True,
            "fallbacks": 0,
            "collateral_damaged": [],
            "errors": errors + failed_note,
        }

    report = {
        "applied": applied,
        "verified": verified,
        "fallbacks": fallbacks,
        "collateral_damaged": collateral[:10],
        "errors": errors,
    }
    # Nothing actually changed — return the original bytes untouched
    # (re-serialising would only change bytes, not content).
    if applied == 0:
        return pdf_bytes, report
    return out_bytes, report
