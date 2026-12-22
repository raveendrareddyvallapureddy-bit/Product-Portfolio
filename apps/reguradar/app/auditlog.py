"""A tamper-evident audit trail. Every audit row is chained to the one before it with SHA-256, in id order.

Rows are written by db.audit() inside whatever transaction is running; seal() then hashes any rows not yet sealed,
one at a time and in order, under a write lock. Changing, deleting or re-ordering a sealed row breaks the chain
from that row on, and verify() says where.
"""
from __future__ import annotations

import hashlib
import sqlite3

GENESIS = "0" * 64


def _digest(prev: str, r) -> str:
    body = "|".join([prev, str(r["id"]), r["at"] or "", "" if r["user_id"] is None else str(r["user_id"]),
                     r["action"] or "", r["detail"] or ""])
    return hashlib.sha256(body.encode("utf-8")).hexdigest()


def seal(con: sqlite3.Connection) -> int:
    """Hash every unsealed row. Returns how many were sealed. Safe to call often and from several processes."""
    con.execute("BEGIN IMMEDIATE")
    try:
        last = con.execute("SELECT hash FROM audit WHERE hash IS NOT NULL ORDER BY id DESC LIMIT 1").fetchone()
        prev = last["hash"] if last else GENESIS
        rows = con.execute("SELECT * FROM audit WHERE hash IS NULL ORDER BY id").fetchall()
        for r in rows:
            h = _digest(prev, r)
            con.execute("UPDATE audit SET prev_hash=?, hash=? WHERE id=?", (prev, h, r["id"]))
            prev = h
        con.execute("COMMIT")
        return len(rows)
    except Exception:
        con.execute("ROLLBACK")
        raise


def verify(con: sqlite3.Connection) -> dict:
    """Recompute the chain. {'ok', 'checked', 'broken_at' (row id or None), 'unsealed'}."""
    prev, checked = GENESIS, 0
    for r in con.execute("SELECT * FROM audit WHERE hash IS NOT NULL ORDER BY id"):
        if r["prev_hash"] != prev or _digest(prev, r) != r["hash"]:
            return {"ok": False, "checked": checked, "broken_at": r["id"], "unsealed": None}
        prev, checked = r["hash"], checked + 1
    unsealed = con.execute("SELECT COUNT(*) FROM audit WHERE hash IS NULL").fetchone()[0]
    return {"ok": True, "checked": checked, "broken_at": None, "unsealed": unsealed}
