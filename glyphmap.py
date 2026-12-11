"""Build glyph-id -> unicode-string mapping for a font file, using
fontTools: cmap + GSUB LigatureSubst + SingleSubst + name rules.
Used for HarfBuzz-shaped insertion: each shaped glyph needs the exact
logical characters it draws, for the PDF ToUnicode.
"""
import unicodedata
from fontTools.ttLib import TTFont

VIRAMA = "\u094d"
ANUSVARA = "\u0902"
CHANDRABINDU = "\u0901"
NUKTA = "\u093c"


def build_glyph_unicode_map(font_path):
    """Return (gid_to_text, glyph_name_to_text)."""
    tt = TTFont(font_path)
    order = tt.getGlyphOrder()
    name_to_gid = {n: i for i, n in enumerate(order)}

    # 1. cmap: unicode -> glyph name (invert)
    cmap = tt.getBestCmap()  # unicode codepoint -> glyph name
    name_to_text = {}
    for cp, gname in cmap.items():
        # prefer a real (non-PUA) mapping; keep first
        if gname not in name_to_text:
            name_to_text[gname] = chr(cp)

    gsub = tt["GSUB"].table if "GSUB" in tt else None

    def resolve(gname, seen=None):
        """Unicode string for a glyph name, via cmap / GSUB / name rules."""
        if gname in name_to_text:
            return name_to_text[gname]
        if seen is None:
            seen = set()
        if gname in seen:
            return None
        seen = seen | {gname}
        if gsub is not None:
            # LigatureSubst: glyph <- components
            for lk in gsub.LookupList.Lookup:
                if lk.LookupType != 4:
                    continue
                for st in lk.SubTable:
                    for first, ligs in st.ligatures.items():
                        for lig in ligs:
                            if lig.LigGlyph == gname:
                                parts = [first] + list(lig.Component)
                                texts = []
                                ok = True
                                for comp in parts:
                                    t = resolve(comp, seen)
                                    if t is None:
                                        ok = False
                                        break
                                    texts.append(t)
                                if ok:
                                    return "".join(texts)
            # SingleSubst: variant <- base
            for lk in gsub.LookupList.Lookup:
                if lk.LookupType != 1:
                    continue
                for st in lk.SubTable:
                    m = getattr(st, "mapping", {})
                    for src, dst in m.items():
                        if dst == gname:
                            t = resolve(src, seen)
                            if t is not None:
                                return t
        return None

    # Resolve every glyph name.
    for gname in order:
        if gname == ".notdef":
            continue
        if gname not in name_to_text:
            t = resolve(gname)
            if t is not None:
                name_to_text[gname] = t

    # Special cases / name rules.
    for gname in order:
        low = gname.lower()
        if "dummymark" in low:
            name_to_text[gname] = ""
        elif "anusvara" in low:
            t = name_to_text.get(gname, "")
            if not t.endswith(ANUSVARA):
                name_to_text[gname] = t + ANUSVARA
        elif "candrabindu" in low or "chandrabindu" in low:
            t = name_to_text.get(gname, "")
            if not t.endswith(CHANDRABINDU):
                name_to_text[gname] = t + CHANDRABINDU

    gid_to_text = {}
    for gname, t in name_to_text.items():
        if gname in name_to_gid:
            # NFC: decomposed nukta (ड + ़) must match the precomposed
            # char (ड़) the user typed, or extraction differs byte-wise.
            gid_to_text[name_to_gid[gname]] = unicodedata.normalize("NFC", t)
    return gid_to_text, name_to_text


if __name__ == "__main__":
    import sys
    gid_to_text, name_to_text = build_glyph_unicode_map(sys.argv[1])
    print("mapped glyphs:", len(gid_to_text))
    # show the interesting ones
    for gid in sorted(gid_to_text):
        t = gid_to_text[gid]
        if t and (ord(t[0]) >= 0x0900 or len(t) > 1 or t == ""):
            pass
    # print specific targets
    from fontTools.ttLib import TTFont as _TT
    tt = _TT(sys.argv[1])
    order = tt.getGlyphOrder()
    for target in ("ivowelsignanusvara03deva", "dummymarkdeva", "janyadeva",
                   "saprehalfdeva", "rephdeva", "paradeva", "taradeva",
                   "kassadeva", "shanadeva", "ivowelsign05deva",
                   "iivowelsign1deva", "ivowelsign11deva", "anuktadeva",
                   "rephanusvaradeva", "vattudeva", "shaprehalfdeva"):
        if target in order:
            gid = order.index(target)
            print(f"{gid:4d} {target:28s} -> {gid_to_text.get(gid)!r}")
