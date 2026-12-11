"""PDF Edit Master — single Python web service (Flask).

Serves the frontend AND the API, so it runs on Render's free web-service
tier with no separate worker. One process, in-memory sessions only:
uploaded PDFs live in RAM for processing and are never written to disk,
never stored, never published.

API:
  GET  /                     -> frontend (static/index.html)
  GET  /api/config           -> {ai_enabled, max_pages, max_mb}
  POST /api/upload           -> multipart PDF -> extraction result
  GET  /api/page/<sid>/<n>   -> PNG preview of page n (150 dpi)
  POST /api/save             -> {session_id, edits:{line_id: text}}
  GET  /api/download/<sid>   -> current PDF bytes (edited if saved)
  GET  /api/csv/<sid>        -> CSV of the session's current lines
  POST /api/csv/<sid>        -> multipart CSV -> apply edits (save shape)
  POST /api/repair/<sid>     -> re-insert every text line with its
                                current text (fixes broken rendering)
  POST /api/ai-fix           -> {session_id, line_ids:[...]} (LLM, optional)
  GET  /api/health           -> {ok: true}

AI fix is OPTIONAL: it only works when the LLM_API_KEY env var is set
(OpenAI-compatible chat-completions API; LLM_BASE_URL / LLM_MODEL
override the endpoint and model). No key is ever hardcoded.
"""

import csv
import io
import json
import os
import time
import urllib.request
import urllib.error
import uuid

from flask import Flask, jsonify, request, Response, send_file

try:
    import pymupdf as fitz
except ImportError:  # pragma: no cover
    import fitz

from engine import extract_document, apply_edits, repair_document, MAX_PAGES, MAX_MB

app = Flask(__name__, static_folder="static", static_url_path="")
app.config["MAX_CONTENT_LENGTH"] = (MAX_MB + 5) * 1024 * 1024

LLM_API_KEY = os.environ.get("LLM_API_KEY", "").strip()
LLM_BASE_URL = os.environ.get("LLM_BASE_URL", "https://api.openai.com/v1").rstrip("/")
LLM_MODEL = os.environ.get("LLM_MODEL", "gpt-4o-mini")

SESSIONS = {}
MAX_SESSIONS = 50
SESSION_TTL = 2 * 3600  # seconds


def _cleanup_sessions():
    now = time.time()
    dead = [sid for sid, s in SESSIONS.items() if now - s["touched"] > SESSION_TTL]
    for sid in dead:
        SESSIONS.pop(sid, None)
    while len(SESSIONS) > MAX_SESSIONS:
        oldest = min(SESSIONS, key=lambda k: SESSIONS[k]["touched"])
        SESSIONS.pop(oldest, None)


def _get_session(sid):
    s = SESSIONS.get(sid)
    if s is None:
        return None
    s["touched"] = time.time()
    return s


def _public_lines(lines):
    """Line dicts as sent to the frontend (geometry kept, internals out)."""
    out = []
    for ln in lines:
        out.append(
            {
                "id": ln["id"],
                "page": ln["page"],
                "kind": ln["kind"],
                "text": ln["text"],
                "label": ln.get("label", ""),
                "broken": ln["broken"],
                "recovered": ln["recovered"],
            }
        )
    return out


@app.route("/")
def index():
    return app.send_static_file("index.html")


@app.route("/api/health")
def health():
    return jsonify({"ok": True})


@app.route("/api/config")
def config():
    return jsonify(
        {
            "ai_enabled": bool(LLM_API_KEY),
            "max_pages": MAX_PAGES,
            "max_mb": MAX_MB,
        }
    )


@app.route("/api/upload", methods=["POST"])
def upload():
    _cleanup_sessions()
    f = request.files.get("file")
    if f is None or not f.filename:
        return jsonify({"error": "Koi PDF file nahi mili."}), 400
    pdf_bytes = f.read()
    if len(pdf_bytes) > MAX_MB * 1024 * 1024:
        return jsonify({"error": f"PDF {MAX_MB} MB se badi hai."}), 400
    if not pdf_bytes[:5] == b"%PDF-":
        return jsonify({"error": "Ye valid PDF file nahi lagti."}), 400
    try:
        # Cross-check readability with pypdf (second opinion on the file).
        try:
            from pypdf import PdfReader

            reader = PdfReader(io.BytesIO(pdf_bytes))
            pypdf_pages = len(reader.pages)
        except Exception:
            pypdf_pages = None
        result = extract_document(pdf_bytes)
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400
    except Exception as exc:  # noqa: BLE001
        return jsonify({"error": f"PDF kholne me dikkat: {exc}"}), 400
    if pypdf_pages is not None and pypdf_pages != result["page_count"]:
        # PyMuPDF is authoritative; just note the mismatch, don't fail.
        result["pypdf_page_mismatch"] = True
    sid = uuid.uuid4().hex
    SESSIONS[sid] = {
        "pdf": pdf_bytes,
        "filename": f.filename,
        "lines": result["lines"],
        "pages": result["pages"],
        "page_count": result["page_count"],
        "version": 0,
        "edited": False,
        "previews": {},
        "touched": time.time(),
    }
    return jsonify(
        {
            "session_id": sid,
            "filename": f.filename,
            "page_count": result["page_count"],
            "pages": result["pages"],
            "lines": _public_lines(result["lines"]),
            "broken_count": result["broken_count"],
            "recovered_count": result["recovered_count"],
            "coverage": result["coverage"],
            "version": 0,
        }
    )


@app.route("/api/page/<sid>/<int:pno>")
def page_preview(sid, pno):
    s = _get_session(sid)
    if s is None:
        return jsonify({"error": "Session khatam ho gaya — PDF dobara upload karo."}), 404
    if pno < 0 or pno >= s["page_count"]:
        return jsonify({"error": "Galat page number."}), 404
    key = (pno, s["version"])
    png = s["previews"].get(key)
    if png is None:
        doc = fitz.open(stream=s["pdf"], filetype="pdf")
        page = doc[pno]
        pix = page.get_pixmap(dpi=150)
        png = pix.tobytes("png")
        s["previews"][key] = png
    return Response(png, mimetype="image/png")


def _refresh_session(s, new_bytes, report):
    """Store new PDF bytes in the session and re-extract, so the panel
    reflects the saved/repaired PDF. Returns (http_status, payload)."""
    s["pdf"] = new_bytes
    s["edited"] = True
    s["version"] += 1
    s["previews"] = {}
    # Re-extract so the panel reflects the new PDF.
    try:
        result = extract_document(new_bytes)
        s["lines"] = result["lines"]
        s["pages"] = result["pages"]
        s["page_count"] = result["page_count"]
        fresh = {
            "lines": _public_lines(result["lines"]),
            "broken_count": result["broken_count"],
            "recovered_count": result["recovered_count"],
            "coverage": result["coverage"],
        }
    except Exception:  # noqa: BLE001
        fresh = {"lines": _public_lines(s["lines"]), "broken_count": 0,
                 "recovered_count": 0, "coverage": {"covered": 0, "total": 0}}
    return 200, {
        "ok": True,
        "report": report,
        "version": s["version"],
        **fresh,
    }


def _apply_edits_to_session(s, edits):
    """Shared by /api/save and /api/csv: apply {line_id: text} to a
    session, refresh its extraction. Returns (http_status, payload)."""
    line_by_id = {ln["id"]: ln for ln in s["lines"]}
    clean = {k: str(v) for k, v in edits.items() if k in line_by_id}
    if not clean:
        return 400, {"error": "Koi valid line nahi mili."}
    try:
        new_bytes, report = apply_edits(s["pdf"], line_by_id, clean)
    except Exception as exc:  # noqa: BLE001
        return 500, {"error": f"Save karte waqt dikkat: {exc}"}
    return _refresh_session(s, new_bytes, report)


@app.route("/api/save", methods=["POST"])
def save():
    data = request.get_json(silent=True) or {}
    sid = data.get("session_id")
    edits = data.get("edits") or {}
    s = _get_session(sid)
    if s is None:
        return jsonify({"error": "Session khatam ho gaya — PDF dobara upload karo."}), 404
    if not isinstance(edits, dict) or not edits:
        return jsonify({"error": "Koi change nahi mila."}), 400
    status, payload = _apply_edits_to_session(s, edits)
    return jsonify(payload), status


@app.route("/api/repair/<sid>", methods=["POST"])
def repair(sid):
    """Re-insert every text line with its current text, so a PDF whose
    embedded font renders Devanagari broken (conjuncts don't form,
    i-matras drop) comes out rendering correctly — text content is
    unchanged. Same response shape as /api/save. Only text lines are
    rewritten; form fields and annotations are left as-is."""
    s = _get_session(sid)
    if s is None:
        return jsonify({"error": "Session khatam ho gaya — PDF dobara upload karo."}), 404
    line_by_id = {ln["id"]: ln for ln in s["lines"]}
    try:
        new_bytes, report = repair_document(s["pdf"], line_by_id)
    except Exception as exc:  # noqa: BLE001
        return jsonify({"error": f"Repair nahi ho paya: {exc}"}), 500
    status, payload = _refresh_session(s, new_bytes, report)
    return jsonify(payload), status


@app.route("/api/csv/<sid>")
def csv_download(sid):
    """Download the session's current lines as CSV (UTF-8 with BOM so
    Excel/Sheets on phones open Hindi correctly). Columns:
    line_id,page,line_no,kind,label,text — text last so commas/quotes
    inside text are safely quoted by the csv module."""
    s = _get_session(sid)
    if s is None:
        return jsonify({"error": "Session khatam ho gaya — PDF dobara upload karo."}), 404
    buf = io.StringIO(newline="")
    buf.write("\ufeff")  # BOM
    w = csv.writer(buf)
    w.writerow(["line_id", "page", "line_no", "kind", "label", "text"])
    per_page = {}
    for ln in s["lines"]:
        n = per_page.get(ln["page"], 0) + 1
        per_page[ln["page"]] = n
        w.writerow(
            [ln["id"], ln["page"] + 1, n, ln["kind"], ln.get("label", ""), ln["text"]]
        )
    name = s["filename"]
    base = name[:-4] if name.lower().endswith(".pdf") else name
    return Response(
        buf.getvalue().encode("utf-8"),
        mimetype="text/csv; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="{base}.csv"'},
    )


@app.route("/api/csv/<sid>", methods=["POST"])
def csv_upload(sid):
    """Upload an edited CSV (multipart field `file`) and apply its rows
    via the same engine as /api/save. Rows are matched by line_id only;
    unknown line_ids are listed in `skipped` (not an error); rows whose
    text equals the current text are counted in `unchanged`; empty text
    deletes that text, same as the TXT panel. All rows are validated
    before anything is applied; a bad file applies nothing (400)."""
    s = _get_session(sid)
    if s is None:
        return jsonify({"error": "Session khatam ho gaya — PDF dobara upload karo."}), 404
    f = request.files.get("file")
    if f is None or not f.filename:
        return jsonify({"error": "Koi CSV file nahi mili."}), 400
    raw = f.read()
    if len(raw) > 5 * 1024 * 1024:
        return jsonify({"error": "CSV 5 MB se badi hai."}), 400
    try:
        text = raw.decode("utf-8-sig")  # swallows the BOM
    except UnicodeDecodeError:
        return jsonify({"error": "Ye CSV file nahi lagti — UTF-8 CSV chahiye."}), 400
    # Headers may be English (site download) or Hindi (user renamed them
    # in Excel/Sheets: पंक्ति_पहचान = line_id, पाठ = text, ...). Map
    # either spelling to the canonical column names before matching rows.
    try:
        reader = csv.reader(io.StringIO(text))
        raw_header = next(reader, None)
        if raw_header is None:
            return jsonify({"error": "CSV khaali hai — koi row nahi mili."}), 400
        header_map = {
            "line_id": "line_id", "page": "page", "line_no": "line_no",
            "kind": "kind", "label": "label", "text": "text",
            "पंक्ति_पहचान": "line_id", "पृष्ठ": "page",
            "पंक्ति_संख्या": "line_no", "प्रकार": "kind",
            "शीर्षक": "label", "पाठ": "text",
        }
        fieldnames = [
            header_map.get((h or "").strip().lstrip("\ufeff"),
                           (h or "").strip().lstrip("\ufeff"))
            for h in raw_header
        ]
        rows = [dict(zip(fieldnames, row)) for row in reader if row]
    except Exception:  # noqa: BLE001
        return jsonify({"error": "CSV padhi nahi gayi — file kharab lagti hai."}), 400
    if not rows:
        return jsonify({"error": "CSV khaali hai — koi row nahi mili."}), 400
    header = set(fieldnames)
    if "line_id" not in header or "text" not in header:
        return (
            jsonify(
                {
                    "error": "CSV me line_id aur text column nahi mile — "
                    "site se download ki hui CSV hi upload karo."
                }
            ),
            400,
        )
    by_id = {ln["id"]: ln for ln in s["lines"]}
    edits = {}
    skipped = []
    unchanged = 0
    for row in rows:
        lid = (row.get("line_id") or "").strip()
        if not lid:
            continue
        if lid not in by_id:
            skipped.append(lid)
            continue
        new_text = row.get("text")
        if new_text is None:
            continue
        if new_text == by_id[lid]["text"]:
            unchanged += 1
            continue
        edits[lid] = new_text
    if not edits:
        # Nothing to change — report counts, apply nothing.
        try:
            result = extract_document(s["pdf"])
            fresh = {
                "lines": _public_lines(result["lines"]),
                "broken_count": result["broken_count"],
                "recovered_count": result["recovered_count"],
                "coverage": result["coverage"],
            }
        except Exception:  # noqa: BLE001
            fresh = {"lines": _public_lines(s["lines"]), "broken_count": 0,
                     "recovered_count": 0, "coverage": {"covered": 0, "total": 0}}
        return jsonify(
            {
                "ok": True,
                "report": {"applied": 0, "verified": True, "fallbacks": 0,
                           "collateral_damaged": [], "errors": []},
                "version": s["version"],
                **fresh,
                "skipped": skipped,
                "unchanged": unchanged,
            }
        )
    status, payload = _apply_edits_to_session(s, edits)
    if status != 200:
        return jsonify(payload), status
    payload["skipped"] = skipped
    payload["unchanged"] = unchanged
    return jsonify(payload)


@app.route("/api/download/<sid>")
def download(sid):
    s = _get_session(sid)
    if s is None:
        return jsonify({"error": "Session khatam ho gaya — PDF dobara upload karo."}), 404
    name = s["filename"]
    if s["edited"]:
        base = name[:-4] if name.lower().endswith(".pdf") else name
        name = f"{base}_edited.pdf"
    return send_file(
        io.BytesIO(s["pdf"]),
        mimetype="application/pdf",
        as_attachment=True,
        download_name=name,
    )


@app.route("/api/ai-fix", methods=["POST"])
def ai_fix():
    if not LLM_API_KEY:
        return (
            jsonify(
                {
                    "error": "AI fix band hai — server par LLM_API_KEY set nahi hai. "
                    "Kharab line ko haath se theek karke Save karo."
                }
            ),
            503,
        )
    data = request.get_json(silent=True) or {}
    sid = data.get("session_id")
    line_ids = data.get("line_ids") or []
    s = _get_session(sid)
    if s is None:
        return jsonify({"error": "Session khatam ho gaya — PDF dobara upload karo."}), 404
    by_id = {ln["id"]: ln for ln in s["lines"]}
    targets = [by_id[i] for i in line_ids if i in by_id]
    if not targets:
        return jsonify({"error": "Koi kharab line nahi mili."}), 400
    # Context: clean lines around each broken line, so the model can guess
    # from the surrounding text. Suggestions only — user checks, then Saves.
    context_lines = []
    for ln in s["lines"]:
        if not ln["broken"]:
            context_lines.append(ln["text"])
    broken_desc = "\n".join(
        f"[{ln['id']}] {ln['text']}" for ln in targets
    )
    prompt = (
        "Ye ek PDF se nikla hua toota hua (garbled) text hai. Har line ko "
        "sahi karke likho — aas-paas ka saaf text context hai. Sirf JSON "
        "object do: {\"line_id\": \"sahi text\"}. Koi aur baat mat likho. "
        "Agar koi line samajh na aaye to usko waise ka waisa chhod do.\n\n"
        f"Saaf context:\n{' '.join(context_lines[:60])}\n\n"
        f"Tooti lines:\n{broken_desc}"
    )
    body = json.dumps(
        {
            "model": LLM_MODEL,
            "messages": [
                {"role": "system", "content": "You repair garbled PDF text. Reply with JSON only."},
                {"role": "user", "content": prompt},
            ],
            "temperature": 0.2,
        }
    ).encode("utf-8")
    req = urllib.request.Request(
        f"{LLM_BASE_URL}/chat/completions",
        data=body,
        headers={
            "Content-Type": "application/json",
            "Authorization": f"Bearer {LLM_API_KEY}",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=60) as resp:
            payload = json.loads(resp.read().decode("utf-8"))
        content = payload["choices"][0]["message"]["content"]
        start, end = content.find("{"), content.rfind("}")
        suggestions = json.loads(content[start : end + 1]) if start >= 0 else {}
    except urllib.error.HTTPError as exc:
        return jsonify({"error": f"AI service error: {exc.code}"}), 502
    except Exception as exc:  # noqa: BLE001
        return jsonify({"error": f"AI fix nahi ho paya: {exc}"}), 502
    clean = {k: str(v) for k, v in suggestions.items() if k in by_id and v}
    return jsonify({"suggestions": clean})


if __name__ == "__main__":
    port = int(os.environ.get("PORT", "5000"))
    app.run(host="0.0.0.0", port=port)
