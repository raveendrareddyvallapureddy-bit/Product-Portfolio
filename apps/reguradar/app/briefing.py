"""Daily briefing: what RBI published, how much it matters to this organisation, and why.

Reads RBI's public RSS feeds (notifications and press releases). Each item gets a severity from plain rules that
say why: the organisation's profile (entity type, products, watch words) decides relevance; the kind of item
(directions, amendments, withdrawals, penalties) decides weight. Nothing here is a model's judgement.
"""
from __future__ import annotations

import html as _html
import json
import re
import sqlite3
from datetime import datetime

import httpx

from . import db

FEEDS = {
    "notifications": "https://rbi.org.in/notifications_rss.xml",
    "press": "https://rbi.org.in/pressreleases_rss.xml",
}
FEED_LABEL = {"notifications": "Notification", "press": "Press release"}
SEVERITY_ORDER = ["critical", "high", "medium", "low"]
SEVERITY_LABEL = {"critical": "Critical", "high": "High", "medium": "Medium", "low": "Low"}

ENTITY_WORDS = {
    "NBFC": ["non-banking financial compan", "nbfc", "non-banking financial"],
    "NBFC-MFI": ["nbfc-mfi", "microfinance institution", "non-banking financial compan", "nbfc", "microfinance"],
    "HFC": ["housing finance compan", "hfc", "non-banking financial compan", "nbfc"],
    "Bank": ["commercial bank", "scheduled commercial", "all banks", "small finance bank", "regional rural bank"],
    "Co-operative bank": ["co-operative bank", "urban co-operative", "cooperative bank", "ucb"],
}
ENTITIES = list(ENTITY_WORDS)
PRODUCT_WORDS = {
    "Digital lending": ["digital lending", "lending service provider", "lsp", "default loss guarantee", "dlg", "digital lending app"],
    "Microfinance / JLG": ["microfinance", "joint liability", "jlg", "self help group", "shg", "household income"],
    "MSME loans": ["msme", "micro, small and medium", "micro and small", "udyam"],
    "Gold loans": ["gold loan", "gold jewellery", "pledge of gold", "gold ornaments"],
    "Personal / consumer loans": ["personal loan", "consumer credit", "unsecured loan", "consumer loan"],
    "Credit cards": ["credit card"],
    "Housing loans": ["housing loan", "home loan"],
    "Agriculture / KCC": ["kisan credit card", "kcc", "agricultur", "priority sector"],
}
PRODUCTS = list(PRODUCT_WORDS)
DEFAULT_WATCH = ["KYC", "anti-money laundering", "fair practices code", "recovery agent", "penal charges",
                 "key facts statement", "interest rate", "outsourcing", "grievance redressal", "credit information"]

WEIGHTY = re.compile(r"\b(master direction|directions?, 20\d\d|amendment|amended|repeal|withdraw|withdrawal|revis(?:ed|ion)|"
                     r"framework|guidelines)\b", re.IGNORECASE)
ROUTINE = re.compile(r"\b(money market operations|auction|treasury bill|state government securities|weekly statistical|"
                     r"result of|reserve money|lending facility|variable rate|reverse repo|repo auction|cut-off|"
                     r"sovereign gold bond|government stock|forex|exchange rate|ofsi|cash management bill)\b", re.IGNORECASE)
PENALTY = re.compile(r"\b(monetary penalty|imposes penalty|penalty on|cancels the certificate|cancellation of certificate|"
                     r"directions under section 35a|all inclusive directions)\b", re.IGNORECASE)


# ---------- profile ----------
def profile(con: sqlite3.Connection) -> dict:
    r = con.execute("SELECT * FROM profile WHERE id=1").fetchone()
    if not r:
        return {"entity": "NBFC", "products": ["Digital lending", "Microfinance / JLG", "MSME loans", "Gold loans",
                                                "Personal / consumer loans"], "watch": DEFAULT_WATCH, "saved": False}
    return {"entity": r["entity"], "products": [p for p in r["products"].split("|") if p],
            "watch": [w for w in r["watch"].split("|") if w], "saved": True}


def save_profile(con: sqlite3.Connection, entity: str, products: list[str], watch: list[str], user_id: int) -> None:
    entity = entity if entity in ENTITY_WORDS else "NBFC"
    products = [p for p in products if p in PRODUCT_WORDS]
    watch = [w.strip()[:60] for w in watch if w.strip()][:40]
    con.execute("""INSERT INTO profile(id, entity, products, watch, updated_at, updated_by) VALUES (1,?,?,?,?,?)
                   ON CONFLICT(id) DO UPDATE SET entity=excluded.entity, products=excluded.products, watch=excluded.watch,
                   updated_at=excluded.updated_at, updated_by=excluded.updated_by""",
                (entity, "|".join(products), "|".join(watch), db.now(), user_id))
    rescore(con)


# ---------- scoring ----------
def score(title: str, summary: str, feed: str, prof: dict) -> tuple[str, list[str], bool]:
    """(severity, reasons, relevant) for one item."""
    text = f"{title} {summary}".lower()
    why: list[str] = []
    ent_hits = [w for w in ENTITY_WORDS.get(prof["entity"], []) if w in text]
    if ent_hits:
        why.append(f"addressed to {prof['entity']}s")
    prod_hits = [p for p in prof["products"] if any(w in text for w in PRODUCT_WORDS.get(p, []))]
    if prod_hits:
        why.append("about " + ", ".join(prod_hits))
    watch_hits = [w for w in prof["watch"] if w.lower() in text]
    if watch_hits:
        why.append("mentions " + ", ".join(watch_hits[:4]))
    relevant = bool(ent_hits or prod_hits or watch_hits)
    t = title.lower()
    if ROUTINE.search(t):
        return "low", ["routine market operation"], False
    if feed == "press" and PENALTY.search(t):
        similar = any(w in t for w in ENTITY_WORDS.get(prof["entity"], [])) or ("finance" in t and prof["entity"] != "Bank")
        return ("medium" if similar else "low"), (["enforcement action on a similar entity"] if similar else ["enforcement action"]), similar
    weighty = bool(WEIGHTY.search(title))
    if feed == "notifications":
        if relevant and weighty and (prod_hits or ent_hits):
            return "critical", why + ["changes directions or guidelines"], True
        if relevant:
            return "high", why, True
        return ("medium" if weighty else "low"), (["changes directions or guidelines"] if weighty else ["general notification"]), False
    # other press releases
    if relevant and weighty:
        return "medium", why, True
    return "low", why or ["general press release"], relevant


def rescore(con: sqlite3.Connection) -> None:
    prof = profile(con)
    for r in con.execute("SELECT id, feed, title, summary FROM feed_items").fetchall():
        sev, why, rel = score(r["title"], r["summary"] or "", r["feed"], prof)
        con.execute("UPDATE feed_items SET severity=?, why=?, relevant=? WHERE id=?", (sev, "; ".join(why), int(rel), r["id"]))


# ---------- feeds ----------
def _clean(s: str) -> str:
    s = re.sub(r"^\s*<!\[CDATA\[|\]\]>\s*$", "", s.strip(), flags=re.S)
    return s.strip()


def _text(fragment: str) -> str:
    fragment = re.sub(r"(?is)<(script|style)[^>]*>.*?</\1>", " ", fragment)
    fragment = re.sub(r"(?i)<br\s*/?>|</(p|div|tr|li|td)>", " ", fragment)
    fragment = re.sub(r"<[^>]+>", " ", fragment)
    return re.sub(r"\s+", " ", _html.unescape(fragment)).strip()


def _date(s: str) -> str | None:
    s = re.sub(r"\s+", " ", s.strip())
    for fmt in ("%a, %d %b %Y %H:%M:%S %z", "%a, %d %b %Y %H:%M:%S %Z", "%a, %d %b %Y %H:%M:%S", "%a, %d %b %Y %H:%M"):
        try:
            return datetime.strptime(s, fmt).strftime("%Y-%m-%dT%H:%M")
        except ValueError:
            continue
    return None


def parse_feed(xml: str) -> list[dict]:
    """RSS items as dicts. Read with patterns, not an XML parser: RBI's feeds are not always well-formed."""
    items = []
    for raw in re.findall(r"(?is)<item\b[^>]*>(.*?)</item>", xml):
        def tag(name: str) -> str:
            m = re.search(rf"(?is)<{name}\b[^>]*>(.*?)</{name}>", raw)
            return _clean(m.group(1)) if m else ""
        title = _text(tag("title"))
        link = _html.unescape(_text(tag("link")) or tag("guid")).strip()
        if not title or not link.startswith("http"):
            continue
        link = link.replace("http://", "https://", 1)
        items.append({"title": title[:500], "link": link[:600], "published": _date(tag("pubDate")),
                      "summary": _text(tag("description"))[:1500]})
    return items


def fetch_all(con: sqlite3.Connection, timeout: float = 30) -> dict:
    """Fetch both feeds and store new items. Returns {feed: (outcome, message, new)}."""
    prof = profile(con)
    out = {}
    for feed, url in FEEDS.items():
        try:
            r = httpx.get(url, timeout=timeout, follow_redirects=True, headers={"User-Agent": "ReguRadar/1.0 (+RSS reader)"})
            r.raise_for_status()
            items = parse_feed(r.text[:5_000_000])
            if not items:
                raise ValueError("the feed had no items")
            new = 0
            for it in items:
                sev, why, rel = score(it["title"], it["summary"], feed, prof)
                cur = con.execute("""INSERT OR IGNORE INTO feed_items(feed, link, title, published, summary, severity, why, relevant, fetched_at)
                                     VALUES (?,?,?,?,?,?,?,?,?)""",
                                  (feed, it["link"], it["title"], it["published"], it["summary"], sev, "; ".join(why), int(rel), db.now()))
                new += cur.rowcount
            con.execute("INSERT INTO feed_runs(at, feed, outcome, message, new_items) VALUES (?,?,?,?,?)",
                        (db.now(), feed, "ok", f"{len(items)} items read", new))
            out[feed] = ("ok", f"{len(items)} items read", new)
        except Exception as e:  # network, HTTP or parsing: record it and show it on the page
            msg = f"{e.__class__.__name__}: {str(e)[:200]}"
            con.execute("INSERT INTO feed_runs(at, feed, outcome, message, new_items) VALUES (?,?,?,?,?)", (db.now(), feed, "failed", msg, 0))
            out[feed] = ("failed", msg, 0)
    return out


def last_runs(con: sqlite3.Connection) -> dict:
    out = {}
    for feed in FEEDS:
        out[feed] = con.execute("SELECT * FROM feed_runs WHERE feed=? ORDER BY id DESC LIMIT 1", (feed,)).fetchone()
    return out


# ---------- leader summary (needs the model; every sentence must cite a paragraph) ----------
SUMMARY_SYSTEM = """You brief the leadership of an Indian lender on a new RBI instruction.
You get numbered paragraphs from the instruction. Write exactly three short sentences: what changes, who and which
products it affects, and from when. Use only the paragraphs. Return only JSON:
{"sentences": [{"text": "...", "cites": ["P1"]}]}
Every sentence cites the paragraph or paragraphs that state it. No preamble, no advice, no legal disclaimers."""


def leader_summary(con: sqlite3.Connection, llm, document_id: int, limit: int = 30) -> dict:
    from . import answer as answer_mod
    doc = con.execute("SELECT id, title, text FROM documents WHERE id=?", (document_id,)).fetchone()
    paras = con.execute("SELECT id, label, start, end FROM paragraphs WHERE document_id=? ORDER BY seq LIMIT ?", (document_id, limit)).fetchall()
    passages = []
    for i, p in enumerate(paras, 1):
        body = doc["text"][p["start"]:p["end"]]
        if len(body) < 30:
            continue
        passages.append({"ref": f"P{i}", "pid": p["id"], "label": p["label"], "text": body[:1500]})
    prompt = f"Instruction: {doc['title']}\n\n" + "\n".join(
        f"[{p['ref']}] ({'para ' + p['label'] if p['label'] else 'paragraph'}): {p['text']}" for p in passages)
    sents, _ = answer_mod.parse(llm.complete(SUMMARY_SYSTEM, prompt, max_tokens=600))
    refs = {p["ref"]: p for p in passages}
    kept = []
    for s in sents[:3]:
        if not isinstance(s, dict):
            continue
        text = str(s.get("text") or "").strip()
        cites = [refs[c] for c in (s.get("cites") or []) if isinstance(c, str) and c in refs]
        if text and cites:
            kept.append({"text": text, "cites": [{"pid": c["pid"], "label": c["label"]} for c in cites]})
    return {"sentences": kept, "made_at": db.now()}


def dumps(x) -> str:
    return json.dumps(x, ensure_ascii=False)
