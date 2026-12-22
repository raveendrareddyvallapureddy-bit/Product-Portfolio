"""Drafts built from cited rules.

- Compliance checklist: made from the obligations register, no model needed.
- Board note and policy section: written by Claude from numbered paragraphs; a sentence that doesn't cite a
  paragraph it was given is dropped, the same rule as answers.
"""
from __future__ import annotations

import json
import sqlite3

from . import db
from .answer import parse

KINDS = {
    "checklist": "Compliance checklist",
    "board_note": "Board note",
    "policy": "Policy section",
}
NEEDS_MODEL = {"board_note", "policy"}

BOARD_SYSTEM = """You draft a short note for the board of an Indian lender about an RBI instruction.
You get numbered paragraphs from the instruction. Write 6 to 10 sentences under these headings, in this order:
"What the instruction requires", "Who and what it covers", "Dates", "Points for the board to decide".
Use only the paragraphs. The last heading lists decisions the board must take because of the instruction; do not take
them yourself. Return only JSON:
{"sections": [{"heading": "...", "sentences": [{"text": "...", "cites": ["P3"]}]}]}
Every sentence cites the paragraph or paragraphs that state it. No preamble and no legal disclaimers."""

POLICY_SYSTEM = """You draft a section of an Indian lender's internal policy that implements RBI obligations.
You get numbered obligations, each from a paragraph of an RBI instruction. Write numbered policy clauses in plain,
firm language ("The Company shall ..."). Each clause implements one or more obligations and cites them. Do not add
requirements the obligations don't contain, and do not invent numbers, timelines or names. Return only JSON:
{"sections": [{"heading": "...", "sentences": [{"text": "...", "cites": ["O2"]}]}]}"""


def _passages(con: sqlite3.Connection, doc_id: int, limit: int = 60) -> list[dict]:
    doc = con.execute("SELECT text FROM documents WHERE id=?", (doc_id,)).fetchone()
    out = []
    for p in con.execute("SELECT id, label, start, end FROM paragraphs WHERE document_id=? ORDER BY seq", (doc_id,)):
        body = doc["text"][p["start"]:p["end"]]
        if len(body) < 40:
            continue
        out.append({"ref": f"P{len(out) + 1}", "pid": p["id"], "did": doc_id, "label": p["label"], "text": body[:1200]})
        if len(out) >= limit:
            break
    return out


def _sections(raw: str, refs: dict) -> tuple[list[dict], int]:
    """Keep only sentences that cite something they were given. Returns (sections, dropped)."""
    import re
    raw = re.sub(r"^```(?:json)?\s*|\s*```$", "", raw.strip())
    s, e = raw.find("{"), raw.rfind("}")
    try:
        data = json.loads(raw[s:e + 1]) if s >= 0 else {}
    except json.JSONDecodeError:
        data = {}
    out, dropped = [], 0
    for sec in (data.get("sections") or []) if isinstance(data, dict) else []:
        if not isinstance(sec, dict):
            continue
        kept = []
        for st in sec.get("sentences") or []:
            if not isinstance(st, dict):
                dropped += 1
                continue
            text = str(st.get("text") or "").strip()
            cites = [refs[c] for c in (st.get("cites") or []) if isinstance(c, str) and c in refs]
            if not text or not cites:
                dropped += 1
                continue
            kept.append({"text": text, "cites": [{"pid": c["pid"], "did": c["did"], "label": c["label"]} for c in cites]})
        if kept:
            out.append({"heading": str(sec.get("heading") or "")[:120], "sentences": kept})
    return out, dropped


def checklist(con: sqlite3.Connection, doc_ids: list[int]) -> dict:
    groups = []
    for d in doc_ids:
        doc = con.execute("SELECT id, title FROM documents WHERE id=?", (d,)).fetchone()
        if not doc:
            continue
        rows = con.execute("""SELECT o.*, u.name AS owner FROM obligations o LEFT JOIN users u ON u.id=o.owner_id
                              WHERE o.document_id=? AND o.applies!='no' ORDER BY o.id""", (d,)).fetchall()
        groups.append({"did": d, "title": doc["title"], "rows": [
            {"pid": r["paragraph_id"], "label": r["label"], "text": r["text"], "kind": r["kind"], "status": r["status"],
             "owner": r["owner"], "due_on": r["due_on"], "evidence": r["evidence"]} for r in rows]})
    return {"groups": groups}


def board_note(con: sqlite3.Connection, llm, doc_id: int) -> dict:
    title = con.execute("SELECT title FROM documents WHERE id=?", (doc_id,)).fetchone()["title"]
    ps = _passages(con, doc_id)
    prompt = f"Instruction: {title}\n\n" + "\n".join(f"[{p['ref']}] ({'para ' + p['label'] if p['label'] else 'paragraph'}): {p['text']}" for p in ps)
    secs, dropped = _sections(llm.complete(BOARD_SYSTEM, prompt, max_tokens=1600), {p["ref"]: p for p in ps})
    return {"sections": secs, "dropped": dropped}


def policy_section(con: sqlite3.Connection, llm, doc_id: int, kinds: list[str] | None = None, limit: int = 40) -> dict:
    rows = con.execute("""SELECT id, document_id, paragraph_id, label, text, kind FROM obligations
                          WHERE document_id=? AND applies!='no' ORDER BY id""", (doc_id,)).fetchall()
    rows = [r for r in rows if not kinds or r["kind"] in kinds][:limit]
    obs = [{"ref": f"O{i}", "pid": r["paragraph_id"], "did": r["document_id"], "label": r["label"], "text": r["text"]} for i, r in enumerate(rows, 1)]
    title = con.execute("SELECT title FROM documents WHERE id=?", (doc_id,)).fetchone()["title"]
    prompt = f"Instruction: {title}\n\nObligations:\n" + "\n".join(f"[{o['ref']}] (para {o['label']}): {o['text'][:900]}" for o in obs)
    secs, dropped = _sections(llm.complete(POLICY_SYSTEM, prompt, max_tokens=2000), {o["ref"]: o for o in obs})
    return {"sections": secs, "dropped": dropped}


def save(con: sqlite3.Connection, kind: str, title: str, doc_ids: list[int], body: dict, user_id: int) -> int:
    cur = con.execute("INSERT INTO drafts(kind, title, doc_ids, body, created_by, created_at) VALUES (?,?,?,?,?,?)",
                      (kind, title[:300], json.dumps(doc_ids), json.dumps(body, ensure_ascii=False), user_id, db.now()))
    db.audit(con, user_id, "draft_created", title[:200])
    return cur.lastrowid


__all__ = ["KINDS", "NEEDS_MODEL", "checklist", "board_note", "policy_section", "save", "parse"]
