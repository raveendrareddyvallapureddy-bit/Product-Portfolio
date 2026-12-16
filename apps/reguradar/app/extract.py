"""Proposed links between instructions: when each starts to apply, what it repeals or amends.

Every proposal carries the exact characters it came from. Nothing here changes what a date query
returns until an analyst approves it on the review screen.
"""
from __future__ import annotations

import json
import re
import sqlite3

from . import textutil as T
from .db import now

COMMENCE_RE = re.compile(r"(?:shall|will)\s+come\s+into\s+(?:force|effect)|shall\s+be(?:come)?\s+effective|with\s+effect\s+from", re.I)
IMMEDIATE_RE = re.compile(r"\bimmediately\b|from the date of (?:its )?issu|upon (?:its )?issu|on the date of issu", re.I)
PROVISION_RE = re.compile(
    r"\bpara(?:graph)?s?\s+(?P<label>\d{1,3}(?:\.\d{1,3})*(?:\s?\([ivxlcdm]+\))?)[^.;]{0,90}?"
    r"(?:come\s+into\s+(?:force|effect)|be(?:come)?\s+effective|apply)\s+(?:from|on|with\s+effect\s+from)\s+", re.I)
REPEAL_HEAD_RE = re.compile(r"repeal|withdrawn|superseded", re.I)
REPEAL_SENT_RE = re.compile(r"\b(?:stand|stands|are|is|shall\s+stand)\s+(?:hereby\s+)?(?:repealed|withdrawn|superseded)\b|\bhereby\s+repeal|\bsupersedes?\b", re.I)
AMEND_RE = re.compile(r"\bamend(?:s|ed|ment)?\b", re.I)
TITLE_DATED_RE = re.compile(r"(?:‘|'|\"|“)?([A-Z][^.;\n‘’'\"“”]{8,150}?)(?:’|'|\"|”)?\s+dated\s+(?=\w)", re.U)


def _sentence(text: str, start: int, end: int, lo: int, hi: int) -> tuple[int, int]:
    """The sentence around [start, end), kept inside the paragraph [lo, hi)."""
    a = max(text.rfind(". ", lo, start), text.rfind("\n", lo, start))
    a = lo if a < lo else a + 1
    while a < start and text[a] == " ":
        a += 1
    b = text.find(". ", end, hi)
    b = hi if b == -1 else b + 1
    return a, b


def _add(con, seen, doc_id, kind, *, to_ref=None, para_label=None, on_date=None, span=None, confidence, source):
    key = (kind, T.norm_ref(to_ref) if to_ref else None, para_label, on_date)
    if key in seen:
        return 0
    seen.add(key)
    con.execute(
        "INSERT INTO links(kind, from_doc, to_ref, para_label, on_date, evidence_start, evidence_end, confidence, source, status, created_at)"
        " VALUES (?,?,?,?,?,?,?,?,?,?,?)",
        (kind, doc_id, to_ref, para_label, on_date, span[0] if span else None, span[1] if span else None, confidence, source, "proposed", now()))
    return 1


def _existing(con, doc_id) -> set:
    rows = con.execute("SELECT kind, to_ref, para_label, on_date FROM links WHERE from_doc=? AND status!='rejected'", (doc_id,)).fetchall()
    return {(r["kind"], T.norm_ref(r["to_ref"]) if r["to_ref"] else None, r["para_label"], r["on_date"]) for r in rows}


def propose_rules(con: sqlite3.Connection, doc_id: int) -> int:
    doc = con.execute("SELECT * FROM documents WHERE id=?", (doc_id,)).fetchone()
    text = doc["text"]
    paras = con.execute("SELECT * FROM paragraphs WHERE document_id=? ORDER BY seq", (doc_id,)).fetchall()
    seen = _existing(con, doc_id)
    added = 0
    issued = doc["issued_on"]
    start_date = issued

    # When it starts to apply, and provisions with their own dates. Only near the start or under a commencement heading,
    # so a quoted date from another circular isn't picked up.
    for p in paras:
        if p["seq"] > 40 and not re.search(r"commencement|effective|short title", p["heading"] or "", re.I):
            continue
        body = text[p["start"]:p["end"]]
        if not COMMENCE_RE.search(body):
            continue
        rest = body
        for m in PROVISION_RE.finditer(body):
            d = T.parse_date(body[m.end():m.end() + 40])
            if d:
                s = _sentence(text, p["start"] + m.start(), p["start"] + m.end(), p["start"], p["end"])
                label = re.sub(r"\s+", "", m.group("label"))
                added += _add(con, seen, doc_id, "provision_from", para_label=label, on_date=d.isoformat(), span=s, confidence=0.85, source="rule")
                rest = rest.replace(m.group(0), " ")
        cm = COMMENCE_RE.search(rest)
        if cm:
            window = rest[cm.start():cm.start() + 160]
            m0 = COMMENCE_RE.search(body)
            s = _sentence(text, p["start"] + m0.start(), p["start"] + m0.end(), p["start"], p["end"])
            if IMMEDIATE_RE.search(window) and issued:
                added += _add(con, seen, doc_id, "effective_from", on_date=issued, span=s, confidence=0.9, source="rule")
            else:
                d = T.parse_date(window)
                if d:
                    start_date = d.isoformat()
                    added += _add(con, seen, doc_id, "effective_from", on_date=start_date, span=s, confidence=0.85, source="rule")
            break

    # What it repeals: everything referenced under a repeal heading, plus "stand repealed" sentences anywhere.
    for p in paras:
        body = text[p["start"]:p["end"]]
        in_region = bool(REPEAL_HEAD_RE.search(p["heading"] or ""))
        sentence_hit = bool(REPEAL_SENT_RE.search(body))
        if not (in_region or sentence_hit):
            if AMEND_RE.search(body):
                for ref, a, b in T.refs_in(body):
                    if ref in (doc["rbi_ref"] or "", doc["dept_ref"] or ""):
                        continue
                    s = _sentence(text, p["start"] + a, p["start"] + b, p["start"], p["end"])
                    added += _add(con, seen, doc_id, "amends", to_ref=ref, on_date=start_date, span=s, confidence=0.55, source="rule")
            continue
        refs = [r for r in T.refs_in(body) if T.norm_ref(r[0]) not in {T.norm_ref(doc["rbi_ref"] or "-"), T.norm_ref(doc["dept_ref"] or "-")}]
        conf = 0.85 if in_region else 0.7
        for ref, a, b in refs:
            s = _sentence(text, p["start"] + a, p["start"] + b, p["start"], p["end"]) if not in_region else (p["start"], p["end"])
            added += _add(con, seen, doc_id, "repeals", to_ref=ref, on_date=start_date, span=s, confidence=conf, source="rule")
        if in_region and not refs:
            for m in TITLE_DATED_RE.finditer(body):
                d = T.parse_date(body[m.end():m.end() + 30])
                if not d:
                    continue
                title = m.group(1).strip(" ,-–:")
                if len(title) < 10 or re.match(r"(?i)(the|this|these|circular|notification)\b", title) and len(title) < 25:
                    continue
                added += _add(con, seen, doc_id, "repeals", to_ref=f"{title} dated {d.isoformat()}", on_date=start_date,
                              span=(p["start"], p["end"]), confidence=0.6, source="rule")
    return added


MODEL_SYSTEM = """You read Indian financial regulations and record how one instruction relates to others in time.
Return only a JSON array. Each item:
{"kind": "effective_from" | "provision_from" | "repeals" | "amends",
 "date": "YYYY-MM-DD" or null,
 "para_label": the paragraph number for provision_from, else null,
 "target": for repeals or amends, the reference number or title of the other instruction, else null,
 "quote": the exact words from the text that support this item, copied character for character}
Include an item only if the text states it. If nothing applies, return []."""


def propose_model(con: sqlite3.Connection, doc_id: int, llm) -> int:
    doc = con.execute("SELECT * FROM documents WHERE id=?", (doc_id,)).fetchone()
    text = doc["text"]
    paras = con.execute("SELECT * FROM paragraphs WHERE document_id=? ORDER BY seq", (doc_id,)).fetchall()
    keep = [p for p in paras if p["seq"] < 25 or REPEAL_HEAD_RE.search(p["heading"] or "") or COMMENCE_RE.search(text[p["start"]:p["end"]])
            or REPEAL_SENT_RE.search(text[p["start"]:p["end"]])]
    excerpt, size = [], 0
    for p in keep:
        chunk = text[p["start"]:p["end"]]
        if size + len(chunk) > 30000:
            break
        excerpt.append(chunk)
        size += len(chunk)
    prompt = (f"Instruction: {doc['title']}\nIssued: {doc['issued_on'] or 'unknown'}\n"
              f"References: {doc['rbi_ref'] or '-'}; {doc['dept_ref'] or '-'}\n\nText:\n" + "\n\n".join(excerpt))
    raw = llm.complete(MODEL_SYSTEM, prompt, max_tokens=1500)
    items = _json_list(raw)
    seen = _existing(con, doc_id)
    flat = re.sub(r"\s+", " ", text)
    # Map positions in the whitespace-collapsed text back to the stored text.
    back = [i for i, ch in enumerate(text) if not (ch.isspace() and i > 0 and text[i - 1].isspace())]
    added = 0
    for it in items[:40]:
        kind = it.get("kind")
        quote = re.sub(r"\s+", " ", str(it.get("quote") or "")).strip()
        if kind not in ("effective_from", "provision_from", "repeals", "amends") or len(quote) < 12:
            continue
        pos = flat.find(quote)
        if pos < 0:
            continue  # no anchor, no proposal
        span = (back[pos], back[min(pos + len(quote), len(back) - 1)])
        d = it.get("date")
        if d and not re.fullmatch(r"\d{4}-\d{2}-\d{2}", str(d)):
            d = None
        if kind in ("effective_from", "provision_from") and not d:
            continue
        if kind == "provision_from" and not it.get("para_label"):
            continue
        if kind in ("repeals", "amends") and not it.get("target"):
            continue
        added += _add(con, seen, doc_id, kind, to_ref=(str(it["target"])[:300] if it.get("target") else None),
                      para_label=(str(it["para_label"])[:20] if it.get("para_label") else None),
                      on_date=d or doc["effective_from"] or doc["issued_on"], span=span, confidence=0.7, source="model")
    return added


def _json_list(raw: str) -> list[dict]:
    raw = raw.strip()
    raw = re.sub(r"^```(?:json)?\s*|\s*```$", "", raw)
    start, end = raw.find("["), raw.rfind("]")
    if start < 0 or end < start:
        return []
    try:
        data = json.loads(raw[start:end + 1])
    except json.JSONDecodeError:
        return []
    return [d for d in data if isinstance(d, dict)]


def resolve_targets(con: sqlite3.Connection) -> int:
    """Point proposals at documents in the library, by reference number or by title and date."""
    docs = con.execute("SELECT id, title, rbi_ref, dept_ref, issued_on FROM documents").fetchall()
    by_ref = {}
    for d in docs:
        for r in (d["rbi_ref"], d["dept_ref"]):
            if r:
                by_ref[T.norm_ref(r)] = d["id"]
    fixed = 0
    for l in con.execute("SELECT id, from_doc, to_ref FROM links WHERE to_doc IS NULL AND to_ref IS NOT NULL AND kind IN ('repeals','amends')").fetchall():
        target = by_ref.get(T.norm_ref(l["to_ref"]))
        if target is None:
            ref = l["to_ref"].lower()
            for d in docs:
                if d["id"] != l["from_doc"] and len(d["title"]) > 12 and d["title"].lower() in ref and (not d["issued_on"] or d["issued_on"] in ref):
                    target = d["id"]
                    break
        if target is not None and target != l["from_doc"]:
            con.execute("UPDATE links SET to_doc=? WHERE id=?", (target, l["id"]))
            fixed += 1
    return fixed


def approve(con: sqlite3.Connection, link_id: int, user_id: int, *, on_date: str | None = None, to_doc: int | None = None) -> None:
    l = con.execute("SELECT * FROM links WHERE id=?", (link_id,)).fetchone()
    if not l:
        raise ValueError("No such link.")
    on_date = on_date or l["on_date"]
    if l["kind"] in ("effective_from", "provision_from", "repeals") and not on_date:
        raise ValueError("Set the date before approving.")
    con.execute("BEGIN")
    try:
        con.execute("UPDATE links SET status='approved', on_date=?, to_doc=COALESCE(?, to_doc), reviewed_by=?, reviewed_at=? WHERE id=?",
                    (on_date, to_doc, user_id, now(), link_id))
        if l["kind"] == "effective_from":
            con.execute("UPDATE links SET status='rejected', note='Replaced by a later approval', reviewed_by=?, reviewed_at=?"
                        " WHERE from_doc=? AND kind='effective_from' AND status='approved' AND id!=?", (user_id, now(), l["from_doc"], link_id))
            con.execute("UPDATE documents SET effective_from=? WHERE id=?", (on_date, l["from_doc"]))
        con.execute("COMMIT")
    except Exception:
        con.execute("ROLLBACK")
        raise


def reject(con: sqlite3.Connection, link_id: int, user_id: int, note: str = "") -> None:
    l = con.execute("SELECT * FROM links WHERE id=?", (link_id,)).fetchone()
    if not l:
        raise ValueError("No such link.")
    con.execute("UPDATE links SET status='rejected', note=?, reviewed_by=?, reviewed_at=? WHERE id=?", (note[:500] or None, user_id, now(), link_id))
    if l["kind"] == "effective_from" and l["status"] == "approved":
        doc = con.execute("SELECT issued_on FROM documents WHERE id=?", (l["from_doc"],)).fetchone()
        con.execute("UPDATE documents SET effective_from=? WHERE id=?", (doc["issued_on"], l["from_doc"]))
