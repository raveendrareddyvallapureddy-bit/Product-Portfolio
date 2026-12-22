"""Answers built only from paragraphs in force on the date asked. A sentence without a valid citation is dropped."""
from __future__ import annotations

import json
import re
import sqlite3

from . import search
from .redact import redact

SYSTEM = """You help compliance teams at Indian banks and NBFCs read RBI instructions.
You get a question, a date, and numbered passages from instructions that applied on that date.
Answer only from the passages. Return only JSON in this shape:
{"sentences": [{"text": "one point, in plain English", "cites": ["P1"]}], "gaps": "what the passages don't cover, or an empty string"}
Rules: every sentence cites the passage or passages that state it; never cite a passage for something it doesn't say;
if the passages don't answer the question, return no sentences and explain in "gaps"; no preamble, no legal-advice disclaimers."""


def build_prompt(question: str, on: str, passages: list[dict]) -> str:
    lines = [f"Date: {on}", f"Question: {question}", "", "Passages:"]
    for p in passages:
        where = f"para {p['label']}" if p["label"] else "paragraph"
        lines.append(f"[{p['ref']}] {p['title']} ({where}): {p['text']}")
    return "\n".join(lines)


def parse(raw: str) -> tuple[list[dict], str]:
    raw = re.sub(r"^```(?:json)?\s*|\s*```$", "", raw.strip())
    s, e = raw.find("{"), raw.rfind("}")
    if s < 0 or e < s:
        return [], ""
    try:
        data = json.loads(raw[s:e + 1])
    except json.JSONDecodeError:
        return [], ""
    sents = data.get("sentences") if isinstance(data, dict) else None
    gaps = data.get("gaps") if isinstance(data, dict) else ""
    return (sents if isinstance(sents, list) else []), (gaps if isinstance(gaps, str) else "")


STYLE = {
    "product": "Write for a product, policy or credit team: say plainly what the lender must do or must not do.",
    "auditor": "Write for an auditor: state each requirement precisely, staying close to the instruction's own words.",
}
ABSTAIN = "No verified regulatory rule found in the RBI instructions in force on {on} for this question."


def answer(con: sqlite3.Connection, llm, question: str, on: str, k: int = 10, style: str | None = None) -> dict:
    clean, removed = redact(question)
    hits = search.search(con, clean, on, limit=k)
    hits = [h for h in hits if not h["waits_until"]]
    if not hits:
        return {"outcome": "gap", "removed": removed, "sentences": [], "passages": [], "dropped": 0,
                "gaps": "Nothing in the library that applied on this date matches the question."}
    passages = []
    for i, h in enumerate(hits, 1):
        text, _ = search.paragraph_text(con, h["pid"])
        passages.append({**h, "ref": f"P{i}", "text": text[:2500]})
    system = SYSTEM + ("\n" + STYLE[style] if style in STYLE else "")
    raw = llm.complete(system, build_prompt(clean, on, passages), max_tokens=1200)
    sents, gaps = parse(raw)
    valid = {p["ref"] for p in passages}
    kept, dropped = [], 0
    for s in sents:
        if not isinstance(s, dict):
            dropped += 1
            continue
        text = str(s.get("text") or "").strip()
        cites = [c for c in (s.get("cites") or []) if isinstance(c, str) and c in valid]
        if not text or not cites:
            dropped += 1
            continue
        kept.append({"text": text, "cites": list(dict.fromkeys(cites))})
    used = {c for s in kept for c in s["cites"]}
    outcome = "ok" if kept else "unsupported"
    return {"outcome": outcome, "removed": removed, "sentences": kept, "dropped": dropped, "gaps": gaps.strip(),
            "passages": [p for p in passages if p["ref"] in used] if kept else passages[:5]}
