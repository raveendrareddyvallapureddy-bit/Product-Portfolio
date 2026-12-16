"""Full-text search over paragraphs, filtered by date before anything else."""
from __future__ import annotations

import html
import re
import sqlite3

from . import temporal

STOP = set("a an and are as at be by can do does for from has have how i if in is it its may of on or our shall should "
           "so than that the their there these this to under was we what when where which who will with would".split())


def fts_terms(q: str) -> list[str]:
    words = re.findall(r"[A-Za-z0-9]+", q.lower())
    return [w for w in words if w not in STOP and len(w) > 1][:16]


def snippet_html(s: str) -> str:
    return html.escape(s).replace("\x02", "<mark>").replace("\x03", "</mark>")


def search(con: sqlite3.Connection, q: str, on: str | None, limit: int = 20) -> list[dict]:
    terms = fts_terms(q)
    if not terms:
        return []
    if on:
        ids = temporal.in_force(con, on)
    else:
        ids = {r["id"] for r in con.execute("SELECT id FROM documents WHERE status='active'")}
    if not ids:
        return []
    con.execute("CREATE TEMP TABLE IF NOT EXISTS scope(id INTEGER PRIMARY KEY)")
    con.execute("DELETE FROM scope")
    con.executemany("INSERT INTO scope(id) VALUES (?)", [(i,) for i in ids])
    rows = []
    for joiner in (" AND ", " OR "):
        match = joiner.join(f'"{t}"' for t in terms)
        rows = con.execute(
            """SELECT p.id AS pid, p.document_id AS did, p.label, p.heading, p.start, p.end, d.title, d.kind, d.issued_on,
                      bm25(para_fts, 1.0, 0.4) AS score, snippet(para_fts, 0, char(2), char(3), '…', 30) AS snip
               FROM para_fts JOIN paragraphs p ON p.id = para_fts.rowid JOIN documents d ON d.id = p.document_id
               WHERE para_fts MATCH ? AND p.document_id IN (SELECT id FROM scope)
               ORDER BY score LIMIT ?""", (match, limit)).fetchall()
        if rows or len(terms) == 1:
            break
    waiting = temporal.pending_provisions(con, on) if on else {}
    out = []
    for r in rows:
        out.append({
            "pid": r["pid"], "did": r["did"], "label": r["label"], "heading": r["heading"], "title": r["title"],
            "kind": r["kind"], "issued_on": r["issued_on"], "start": r["start"], "end": r["end"],
            "snippet": snippet_html(r["snip"]), "waits_until": temporal.label_waiting(r["label"], waiting.get(r["did"], [])),
        })
    return out


def paragraph_text(con: sqlite3.Connection, pid: int) -> tuple[str, dict]:
    p = con.execute("SELECT p.*, d.text, d.title, d.issued_on FROM paragraphs p JOIN documents d ON d.id=p.document_id WHERE p.id=?", (pid,)).fetchone()
    return p["text"][p["start"]:p["end"]], p
