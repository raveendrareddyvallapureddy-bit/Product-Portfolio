"""The obligations register: what each instruction requires of the regulated entity, paragraph by paragraph.

Obligations are read from the text by rule (sentences that say an entity shall / must / is required to do something),
kept verbatim with their paragraph number, and then owned by people: applicability, status, owner, due date, evidence.
When an approved link changes an instruction (repeal, amendment, a provision with its own start date), the affected
obligations are flagged for a fresh look or get their due date.
"""
from __future__ import annotations

import re
import sqlite3
from datetime import date

from . import db

MARKER = re.compile(
    r"\b(shall|must|should|is required to|are required to|is mandated to|are mandated to|is prohibited|are prohibited|"
    r"is not permitted|are not permitted|cannot|may not)\b", re.IGNORECASE)
# Sentences that use "shall" without placing a duty on anyone.
NOT_A_DUTY = re.compile(
    r"shall (?:be called|mean|have the (?:same )?meaning|bear the meaning|come into (?:force|effect)|be effective|"
    r"be deemed|be construed|apply to the following|stand repealed|stand withdrawn|be read|include|"
    r"(?:also )?be covered under the definition|be treated as|be referred to as)|"
    r"\b(?:hereinafter|unless the context otherwise requires)\b", re.IGNORECASE)
NEGATIVE = re.compile(r"\b(shall not|must not|should not|cannot|may not|is prohibited|are prohibited|not permitted|no \w+ shall)\b", re.IGNORECASE)

KINDS = {
    "prohibition": "Must not",
    "policy": "Board policy",
    "disclosure": "Disclose",
    "reporting": "Report",
    "duty": "Must",
}
STATUS_LABEL = {"open": "Open", "in_progress": "In progress", "compliant": "Compliant", "not_applicable": "Not applicable"}
APPLIES_LABEL = {"yes": "Applies", "no": "Doesn't apply", "unsure": "Not sure"}

_SENT = re.compile(r"(?<=[.;:])\s+(?=(?:[A-Z(\"'‘“]|[ivx]+\.|\([a-z0-9]+\)))")


def sentences(text: str) -> list[str]:
    return [s.strip() for s in _SENT.split(text) if s.strip()]


def kind_of(text: str) -> str:
    t = text.lower()
    if NEGATIVE.search(text):
        return "prohibition"
    if "policy" in t and ("board" in t or "approved" in t):
        return "policy"
    if re.search(r"\b(disclos|display|inform the borrower|communicat|key fact|kfs|publish|website)", t):
        return "disclosure"
    if re.search(r"\b(report|submit|furnish|credit information compan|cic)", t):
        return "reporting"
    return "duty"


def duty_text(paragraph: str) -> str | None:
    """The sentences of a paragraph that place a duty, verbatim and in order; None if there are none."""
    keep = [s for s in sentences(paragraph) if MARKER.search(s) and not NOT_A_DUTY.search(s)]
    return " ".join(keep) if keep else None


def build(con: sqlite3.Connection, document_id: int) -> int:
    """Read the obligations of one instruction into the register. Existing rows (and their status) are kept."""
    added = 0
    rows = con.execute("SELECT id, label, heading, start, end FROM paragraphs WHERE document_id=? ORDER BY seq", (document_id,)).fetchall()
    doc = con.execute("SELECT text FROM documents WHERE id=?", (document_id,)).fetchone()
    if not doc:
        return 0
    text = doc["text"]
    con.execute("BEGIN")
    try:
        for p in rows:
            body = text[p["start"]:p["end"]]
            if len(body) < 40 or not p["label"]:
                continue  # headings, letters and unnumbered lead-ins are not obligations
            if re.search(r"^\s*\d+[.)]?\s*Definitions?\b", text[max(0, p["start"] - 400):p["start"]].split("\n\n")[-1] or "", re.I) \
                    or re.match(r"[ivx]+\.\s+[A-Z][^:]{2,80}\):|[ivx]+\.\s+[A-Z][^:]{2,80}:", body):
                continue  # entries in a definitions list
            duty = duty_text(body)
            if not duty:
                continue
            cur = con.execute("""INSERT OR IGNORE INTO obligations(document_id, paragraph_id, label, text, kind, created_at)
                                 VALUES (?,?,?,?,?,?)""", (document_id, p["id"], p["label"], duty[:4000], kind_of(duty), db.now()))
            added += cur.rowcount
        _apply_dates(con, document_id)
        con.execute("COMMIT")
    except Exception:
        con.execute("ROLLBACK")
        raise
    return added


def ensure(con: sqlite3.Connection) -> int:
    """Build the register for every active instruction that doesn't have one yet."""
    total = 0
    for d in con.execute("""SELECT d.id FROM documents d WHERE d.status='active'
                            AND NOT EXISTS (SELECT 1 FROM obligations o WHERE o.document_id=d.id)""").fetchall():
        total += build(con, d["id"])
    return total


def _apply_dates(con: sqlite3.Connection, document_id: int) -> None:
    """Due dates from approved start dates: the instruction's own, and provisions that start later."""
    d = con.execute("SELECT COALESCE(effective_from, issued_on) AS start FROM documents WHERE id=?", (document_id,)).fetchone()
    t = date.today().isoformat()
    if d and d["start"] and d["start"] > t:
        con.execute("UPDATE obligations SET due_on=? WHERE document_id=? AND due_on IS NULL", (d["start"], document_id))
    for l in con.execute("""SELECT para_label, on_date FROM links WHERE from_doc=? AND kind='provision_from'
                            AND status='approved' AND on_date IS NOT NULL""", (document_id,)).fetchall():
        lab = l["para_label"]
        con.execute("""UPDATE obligations SET due_on=? WHERE document_id=? AND (label=? OR label LIKE ? OR label LIKE ?)
                       AND (due_on IS NULL OR due_on < ?)""", (l["on_date"], document_id, lab, lab + ".%", lab + "(%", l["on_date"]))


def on_link_approved(con: sqlite3.Connection, link_id: int) -> None:
    """Called after a reviewer approves a link: flag what it changes."""
    l = con.execute("""SELECT l.*, f.title AS from_title FROM links l JOIN documents f ON f.id=l.from_doc WHERE l.id=?""", (link_id,)).fetchone()
    if not l:
        return
    if l["kind"] in ("repeals", "amends") and l["to_doc"]:
        what = "Repealed" if l["kind"] == "repeals" else "Amended"
        why = f"{what} by {l['from_title'][:150]}" + (f" from {l['on_date']}" if l["on_date"] else "")
        con.execute("""UPDATE obligations SET recheck=? WHERE document_id=? AND status!='not_applicable'""", (why, l["to_doc"]))
    if l["kind"] in ("provision_from", "effective_from"):
        _apply_dates(con, l["from_doc"])


def stats(con: sqlite3.Connection, document_id: int | None = None) -> dict:
    t = date.today().isoformat()
    where, args = ("WHERE o.document_id=?", [document_id]) if document_id else ("", [])
    r = con.execute(f"""SELECT
        COUNT(*) AS total,
        SUM(o.applies!='no' AND o.status!='not_applicable') AS applicable,
        SUM(o.status='compliant') AS compliant,
        SUM(o.status='in_progress') AS in_progress,
        SUM(o.status='open' AND o.applies!='no') AS open,
        SUM(o.recheck IS NOT NULL) AS recheck,
        SUM(o.owner_id IS NULL AND o.status IN ('open','in_progress') AND o.applies!='no') AS unowned,
        SUM(o.due_on IS NOT NULL AND o.due_on < ? AND o.status IN ('open','in_progress') AND o.applies!='no') AS overdue,
        MIN(CASE WHEN o.due_on >= ? AND o.status IN ('open','in_progress') THEN o.due_on END) AS next_due
        FROM obligations o {where}""", [t, t, *args]).fetchone()
    out = {k: (r[k] or 0) for k in ("total", "applicable", "compliant", "in_progress", "open", "recheck", "unowned", "overdue")}
    out["next_due"] = r["next_due"]
    out["pct"] = round(100 * out["compliant"] / out["applicable"]) if out["applicable"] else 0
    return out


def paragraph_link(o) -> str:
    return f"/doc/{o['document_id']}?p={o['paragraph_id']}#p{o['paragraph_id']}" if o["paragraph_id"] else f"/doc/{o['document_id']}"


def in_force_ids(con: sqlite3.Connection, on: str) -> set[int]:
    from . import temporal
    return temporal.in_force(con, on)


__all__ = ["build", "ensure", "on_link_approved", "stats", "KINDS", "STATUS_LABEL", "APPLIES_LABEL", "duty_text",
           "kind_of", "paragraph_link", "in_force_ids"]
