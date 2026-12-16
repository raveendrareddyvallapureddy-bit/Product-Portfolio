"""What applied on a date. Dates live on the links: an instruction applies from its start date
until an approved repeal says otherwise, and a provision with its own start date waits for it."""
from __future__ import annotations

import sqlite3


def start_of(doc) -> str | None:
    return doc["effective_from"] or doc["issued_on"]


def in_force(con: sqlite3.Connection, on: str) -> set[int]:
    rows = con.execute(
        """SELECT d.id FROM documents d
           WHERE d.status='active' AND COALESCE(d.effective_from, d.issued_on) IS NOT NULL
             AND COALESCE(d.effective_from, d.issued_on) <= :on
             AND NOT EXISTS (SELECT 1 FROM links l WHERE l.kind='repeals' AND l.status='approved'
                             AND l.to_doc=d.id AND l.on_date IS NOT NULL AND l.on_date <= :on)""", {"on": on}).fetchall()
    return {r["id"] for r in rows}


def pending_provisions(con: sqlite3.Connection, on: str) -> dict[int, list[tuple[str, str]]]:
    out: dict[int, list[tuple[str, str]]] = {}
    for r in con.execute("SELECT from_doc, para_label, on_date FROM links WHERE kind='provision_from' AND status='approved' AND on_date > ?", (on,)):
        out.setdefault(r["from_doc"], []).append((r["para_label"], r["on_date"]))
    return out


def label_waiting(label: str | None, waiting: list[tuple[str, str]]) -> str | None:
    """The start date if this paragraph belongs to a provision that hasn't started yet."""
    if not label:
        return None
    for l, d in waiting:
        if label == l or label.startswith(l + ".") or label.startswith(l + "("):
            return d
    return None


def status(con: sqlite3.Connection, doc_id: int, on: str) -> dict:
    d = con.execute("SELECT * FROM documents WHERE id=?", (doc_id,)).fetchone()
    start = start_of(d)
    rep = con.execute(
        """SELECT l.on_date, f.id, f.title FROM links l JOIN documents f ON f.id=l.from_doc
           WHERE l.kind='repeals' AND l.status='approved' AND l.to_doc=? ORDER BY l.on_date LIMIT 1""", (doc_id,)).fetchone()
    if not start:
        return {"state": "undated", "label": "Needs a date", "since": None, "until": None, "by": None}
    if d["status"] != "active":
        return {"state": "hidden", "label": "Hidden", "since": start, "until": None, "by": None}
    if on < start:
        return {"state": "future", "label": "Not yet in force", "since": start, "until": None, "by": None}
    if rep and rep["on_date"] and rep["on_date"] <= on:
        return {"state": "replaced", "label": "No longer in force", "since": start, "until": rep["on_date"], "by": (rep["id"], rep["title"])}
    return {"state": "in_force", "label": "In force", "since": start,
            "until": rep["on_date"] if rep else None, "by": (rep["id"], rep["title"]) if rep else None}


def changes(con: sqlite3.Connection, a: str, b: str) -> dict:
    started = con.execute(
        """SELECT id, title, kind, COALESCE(effective_from, issued_on) AS d FROM documents
           WHERE status='active' AND COALESCE(effective_from, issued_on) > ? AND COALESCE(effective_from, issued_on) <= ?
           ORDER BY d""", (a, b)).fetchall()
    stopped = con.execute(
        """SELECT l.on_date AS d, t.id, t.title, f.id AS by_id, f.title AS by_title FROM links l
           JOIN documents t ON t.id=l.to_doc JOIN documents f ON f.id=l.from_doc
           WHERE l.kind='repeals' AND l.status='approved' AND l.on_date > ? AND l.on_date <= ? ORDER BY l.on_date""", (a, b)).fetchall()
    provisions = con.execute(
        """SELECT l.on_date AS d, l.para_label, f.id, f.title FROM links l JOIN documents f ON f.id=l.from_doc
           WHERE l.kind='provision_from' AND l.status='approved' AND l.on_date > ? AND l.on_date <= ? ORDER BY l.on_date""", (a, b)).fetchall()
    amended = con.execute(
        """SELECT l.on_date AS d, t.id, t.title, f.id AS by_id, f.title AS by_title FROM links l
           JOIN documents t ON t.id=l.to_doc JOIN documents f ON f.id=l.from_doc
           WHERE l.kind='amends' AND l.status='approved' AND l.on_date > ? AND l.on_date <= ? ORDER BY l.on_date""", (a, b)).fetchall()
    return {"started": started, "stopped": stopped, "provisions": provisions, "amended": amended}


def timeline(con: sqlite3.Connection, doc_id: int) -> list[dict]:
    d = con.execute("SELECT * FROM documents WHERE id=?", (doc_id,)).fetchone()
    ev = []
    if d["issued_on"]:
        ev.append({"date": d["issued_on"], "what": "Issued"})
    if d["effective_from"] and d["effective_from"] != d["issued_on"]:
        ev.append({"date": d["effective_from"], "what": "Starts to apply"})
    q = """SELECT l.*, f.title AS from_title, t.title AS to_title FROM links l
           JOIN documents f ON f.id=l.from_doc LEFT JOIN documents t ON t.id=l.to_doc
           WHERE l.status='approved' AND (l.from_doc=? OR l.to_doc=?) ORDER BY l.on_date"""
    for l in con.execute(q, (doc_id, doc_id)):
        if l["kind"] == "provision_from" and l["from_doc"] == doc_id:
            ev.append({"date": l["on_date"], "what": f"Para {l['para_label']} starts to apply"})
        elif l["kind"] == "repeals" and l["to_doc"] == doc_id:
            ev.append({"date": l["on_date"], "what": "Replaced by", "doc": (l["from_doc"], l["from_title"])})
        elif l["kind"] == "repeals" and l["from_doc"] == doc_id:
            ev.append({"date": l["on_date"], "what": "Replaces", "doc": (l["to_doc"], l["to_title"]) if l["to_doc"] else None, "ref": l["to_ref"]})
        elif l["kind"] == "amends" and l["to_doc"] == doc_id:
            ev.append({"date": l["on_date"], "what": "Amended by", "doc": (l["from_doc"], l["from_title"])})
        elif l["kind"] == "amends" and l["from_doc"] == doc_id:
            ev.append({"date": l["on_date"], "what": "Amends", "doc": (l["to_doc"], l["to_title"]) if l["to_doc"] else None, "ref": l["to_ref"]})
    return sorted(ev, key=lambda e: e["date"] or "")
