# PDF Edit Master — Render-deployable (full server version)

The **same** PDF Edit Master tool as the live Space, rebuilt as a standalone
Python web service so it can be hosted on Render with a public link.
**Not a static version** — the full server is here: real PyMuPDF
extraction, pure-copy editing, cmap recovery, KHARAB LINE flow,
Download / Share / Print — everything, with the Python backend.

## What it does

- **Upload a PDF** (up to 50 pages, 20 MB). Every extractable text becomes
  a word-wise editable line in the TXT panel: body text, table text,
  form fields (filled **and** empty, with labels) and notes/annotations.
  A coverage pass guarantees no extractable character hides from the panel.
- **Edit only through TXT** — never by clicking the PDF page. Words and
  lines, never single characters, never glued words.
- **Hindi / Devanagari exact** — words never break, no extra space, no
  extra character. PyMuPDF already returns logical Indic order.
- **Garbled text recovery** — PDFs with a broken ToUnicode map (text stored
  as private-use-area codes) are recovered from the embedded font's real
  cmap (format 4/12 parser, PUA bases E000/F000/E100/F100). Lines that
  cannot be recovered are flagged **KHARAB LINE** with a banner, jump
  button and retype-and-Save path — never silent garbage.
- **Pure-copy Save** — edits apply via PyMuPDF redaction + insert in the
  **original font** at the original origin / size / colour. Page size,
  page count and images stay intact; untouched lines stay identical.
  If the original font cannot be reused (e.g. a subset font that yields
  `\x00` codes) it falls back to a standard font at the same size/colour
  and **reports the fallback** in the Save result.
- **Bundled Devanagari fonts** — `fonts/NotoSansDevanagari-Regular.ttf`
  and `-Bold.ttf` are bundled with the project. New text is inserted as
  font *runs*: Latin runs use the original font (or Helvetica), Devanagari
  / ₹ runs use the bundled Noto font, so Hindi edits render and extract
  correctly instead of turning into middle dots (see Honest limits).
  Every character is checked for font coverage *before* redacting — if a
  character cannot be rendered in any available font, that edit is
  refused with a clear error and the original text stays intact. If an
  edit still fails final verification, the save is retried without it on
  the original bytes, so the returned PDF never contains dots/garbage
  for a failed edit.
- **Real Hindi shaping (HarfBuzz)** — PyMuPDF's `insert_text` does NOT do
  complex-text (Indic) shaping: a Devanagari line re-inserted that way
  renders unshaped ("हिंदी"→"हदी", "ज्ञान"→"ज्ान") even though its text
  layer is correct. Devanagari runs are therefore shaped with HarfBuzz
  (`uharfbuzz`) and written glyph-by-glyph at their visual positions
  (per-glyph Tm), with a custom ToUnicode built from the font's cmap +
  GSUB ligatures/substitutions (`glyphmap.py`, fontTools) so the text
  layer stays exact and copyable. A line that cannot be shaped (e.g. the
  rare र+ृ sequence) fails loudly before redaction — original kept,
  error reported. The redaction rect is neighbour-clamped (0.5pt pad
  to catch a zero-width mark on the bbox edge, trimmed where a
  tightly-set neighbour's em box begins) so editing one line never
  eats the line above or below it — the salary-slip title/subtitle
  bboxes overlap by ~2pt, and an unclamped rect deleted the subtitle.
- **AI fix for KHARAB lines (optional)** — per-line and "fix all" buttons
  suggest corrections from the surrounding clean text. The user checks the
  suggestion, then Saves. Active only when `LLM_API_KEY` is set; otherwise
  the buttons are hidden with a short note. No key is hardcoded.
- **Three ways to get the file** — Download (share-sheet first, then a real
  tappable link in the Download help panel), Share, and Print
  (`window.print()` → "Save as PDF"; the print sheet contains only the
  PDF pages, not the app UI). Built for Android WebViews, where synthetic
  anchor clicks and `display:none` file inputs silently fail.
- **"PDF theek karo" (repair broken rendering)** — some PDFs have a
  perfect text layer but render Hindi broken: the embedded subset font
  lost its shaping tables, so conjuncts don't form ("हिंदी"→"हदी",
  "ज्ञान"→"ज्ान") and i-matras drop ("किताब"→"कताब"). The Edit screen's
  "PDF theek karo" button re-inserts **every** text line with its
  current text (`POST /api/repair/<sid>`) — Devanagari runs go through
  the bundled Noto font, so the whole PDF renders correctly. **Text
  content is unchanged** (verified byte-identical after repair); the
  Devanagari lines just look slightly different, in Noto instead of the
  original Lohit, because that is what shapes correctly. Form fields
  and annotations are not rewritten. If a line fails verification it
  keeps its original rendering and the failure is reported, never left
  half-redacted. Repair is disabled while a TXT change is pending —
  Save first, then repair, so no unsaved edit is lost.
- **CSV export / import** — in the Edit screen, "CSV download karo" gives
  the session's lines as a CSV (`line_id,page,line_no,kind,label,text`,
  UTF-8 with BOM so Excel/Sheets on phones open Hindi correctly). Edit
  the whole CSV in a spreadsheet, then "CSV upload karo" — rows match by
  `line_id` only, unknown rows are skipped and reported, empty text
  deletes that text, and the result refreshes exactly like a Save.
- **Auto-save / restore** — every edit and every Save is auto-saved in the
  phone's IndexedDB (never on the server). If the session ends or the
  tab closes, the restore card ("Pichla kaam wapas lao") brings the work
  back. A generation token + serialized writes prevent a stale pre-Save
  edits map from overwriting the cleared one, and restore never re-applies
  an edit that is already baked into the saved bytes.
- **Privacy** — files live in server memory only for processing. Nothing
  is written to disk, stored, or published.

## Stack

- Python 3.12, Flask, gunicorn (single process — frontend + API together)
- PyMuPDF 1.28.2 (extraction + editing), pdfplumber 0.11.11 (coverage
  cross-check), pypdf 7.3.1 (readability cross-check), pdfminer.six
  20260107 (fallback extraction)
- uharfbuzz 0.57.0 + fontTools 4.69.1 (HarfBuzz Devanagari shaping and the
  GSUB/cmap glyph→Unicode map in `glyphmap.py`)

> **Version note:** PyMuPDF 1.28.6 does not exist on PyPI — 1.28.2 is the
> latest 1.x release there (the series then jumps to 2.x). 1.28.2 is the
> same 1.28 engine line, so it is pinned here.

## Run locally

```bash
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
.venv/bin/python app.py        # http://localhost:5000
```

Optional: `LLM_API_KEY=... LLM_BASE_URL=https://api.openai.com/v1 LLM_MODEL=gpt-4o-mini`
to enable the AI fix (OpenAI-compatible chat-completions API).

## Deploy on Render (public link)

1. Push this repo to GitHub (it is the `pdf-edit-master` repo).
2. Render Dashboard → **New → Blueprint** → connect the repo.
   Render reads `render.yaml` and creates one **free** Python web service
   (`pdf-edit-master`): build `pip install -r requirements.txt`, start
   `gunicorn app:app --bind 0.0.0.0:$PORT --workers 1 --threads 4 --timeout 120`.
3. Or manually: **New → Web Service** → same repo → Runtime `Python` →
   same build/start commands → Environment `Python 3.12`.
4. Optional env vars in Render → Environment: `LLM_API_KEY` (secret, only
   if you want the AI fix), `LLM_BASE_URL`, `LLM_MODEL`.
5. Open the service URL — that is the public link.

Notes:
- **Free tier**: 512 MB RAM, spins down after inactivity (first load after
  idle takes ~30–60 s). Sessions are in-memory, so a spin-down or restart
  clears the currently open PDF — upload again.
- **No Render API key is needed** for the dashboard deploy above. Deploying
  from the command line / API would need one (not included here).

## API (for reference)

| Method | Path | What it does |
|---|---|---|
| GET | `/` | Frontend |
| GET | `/api/config` | `{ai_enabled, max_pages, max_mb}` |
| POST | `/api/upload` | multipart `file` → extraction result |
| GET | `/api/page/<sid>/<n>` | PNG preview of page n (150 dpi) |
| POST | `/api/save` | `{session_id, edits:{line_id: text}}` |
| GET | `/api/download/<sid>` | current PDF bytes (edited if saved) |
| GET | `/api/csv/<sid>` | CSV of the session's current lines |
| POST | `/api/csv/<sid>` | multipart `file` (.csv) → apply edits (save shape + `skipped`, `unchanged`) |
| POST | `/api/repair/<sid>` | re-insert every text line with current text (fix broken rendering; save shape) |
| POST | `/api/ai-fix` | `{session_id, line_ids:[...]}` (needs key) |
| GET | `/api/health` | `{ok: true}` |

## Honest limits

- **No OCR** — scanned / photo PDFs have no text layer and cannot be read.
- Broken-ToUnicode text whose glyph scheme is not PUA+glyph-id cannot be
  auto-recovered; those lines land on the KHARAB LINE retype path, and the
  AI fix on pure garbage is a best-guess suggestion to check first.
- Edited Devanagari in subset-font PDFs may fall back to a standard font;
  the Save result always says so when it happens.
- **Shaping honest limits** — re-inserted Devanagari uses the bundled
  Noto Sans Devanagari (shaped, correct) instead of the original font, so
  it looks slightly different from the original Lohit. The rare र+ृ
  sequence (र + ृ vowel sign; real Hindi uses ऋ U+090B instead) cannot be
  shaped — such an edit fails loudly and the original text is kept.
  Nukta letters may change Unicode normalisation between precomposed
  (ढ़ U+095D) and decomposed (ढ + ़) forms — same characters, canonically
  equivalent, verified with NFC comparison.
- **Dots bug, fixed (2026-12-11)** — PyMuPDF's `insert_text` silently
  writes U+00B7 (middle dot) per character when the target font cannot
  encode it (Devanagari / ₹ in Helvetica). The old code only ever retried
  with the same incapable Helvetica, so a Hindi edit came back as
  "····· ·····". Fixed with coverage-checked font runs + pre-redaction
  validation + a verification backstop; if a Save still cannot verify, the
  UI stays in the Edit screen with a warning instead of silently showing
  corrupted bytes. A character no font can render (e.g. CJK) is refused
  before redaction, original text intact.
- **Session data-loss** — server sessions live in RAM (2 h TTL) and the
  Render free tier sleeps after ~15 min idle, which used to lose the open
  PDF. The phone-side IndexedDB auto-save/restore above covers this; the
  server still stores nothing beyond the live session.
