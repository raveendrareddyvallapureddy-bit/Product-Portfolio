"""Gap analysis: does an internal policy cover each obligation in the chosen RBI instructions?

The first pass is lexical and fully explainable: each obligation is compared with every section of the policy
(TF-IDF over stemmed words, plus a bonus for shared defined terms such as "key facts statement"), and the best
section is shown beside it. Strength is reported as strong / weak / none, never as "compliant".
An optional second pass asks Claude for a verdict on the weak and missing ones, and keeps a verdict only when the
quote it gives is found word for word in the policy.
"""
from __future__ import annotations

import io
import json
import math
import re
import sqlite3
import zipfile
from collections import Counter

from . import db, ingest

STRONG, WEAK = 0.30, 0.16

STOP = set("""a an the and or of to in on for by with from at as is are be been being was were shall must should may will can
this that these those it its such any all each every other than into under over within without upon per via not no nor
re res entity entities regulated rbi reserve bank india directions direction para paragraph also ensure including
which who whom whose where when there their them they he she his her our we you your i ii iii iv v vi vii viii ix x""".split())
# Words nearly every lending instruction and policy uses: they say little about which obligation a section covers.
COMMON = set("""lending lend lender service provider provid borrower borrow loan loans digital credit bank banking account company
companies financial finance customer customers agreement applicable guideline guidelines instruction instructions extant time""".split())


def stem(w: str) -> str:
    for suf in ("ations", "ation", "ments", "ment", "ings", "ing", "ies", "ied", "ers", "er", "ed", "es", "s", "ly"):
        if len(w) > len(suf) + 3 and w.endswith(suf):
            return w[: -len(suf)] + ("y" if suf in ("ies", "ied") else "")
    return w


# RBI's abbreviations, so "LSP" in an instruction meets "lending service provider" in a policy.
ABBR = {"lsp": "lending service provider", "lsps": "lending service providers", "dla": "digital lending app",
        "dlas": "digital lending apps", "kfs": "key facts statement", "apr": "annual percentage rate",
        "dlg": "default loss guarantee", "cic": "credit information company", "cics": "credit information companies",
        "nbfc": "non-banking financial company", "nbfcs": "non-banking financial companies", "fpc": "fair practices code",
        "gro": "grievance redressal officer", "emi": "equated monthly instalment", "kyc": "know your customer",
        "mfi": "microfinance institution", "jlg": "joint liability group", "shg": "self help group"}
_ABBR_RE = re.compile(r"\b(" + "|".join(ABBR) + r")\b", re.IGNORECASE)


def expand(text: str) -> str:
    return _ABBR_RE.sub(lambda m: ABBR[m.group(1).lower()], text)


def tokens(text: str) -> list[str]:
    return [stem(w) for w in re.findall(r"[a-z][a-z\-]{1,}", expand(text).lower())
            if w not in STOP and w not in COMMON and len(w) > 2 and stem(w) not in COMMON]


TERMS = ["key facts statement", "key fact statement", "annual percentage rate", "cooling-off", "cooling off", "look-up period",
         "grievance redressal", "nodal officer", "lending service provider", "default loss guarantee", "digital lending app",
         "credit information", "recovery agent", "penal charge", "prepayment", "pre-payment", "foreclosure", "household income",
         "board-approved policy", "board approved policy", "fair practices code", "loan agreement", "sanction letter",
         "data privacy", "consent", "escrow", "pool account", "know your customer", "kyc", "interest rate", "amortisation",
         "loan card", "outsourc", "repayment", "disburs", "collateral", "credit limit", "automatic increase", "privacy policy"]


def term_set(text: str) -> set[str]:
    t = expand(text).lower()
    return {x for x in TERMS if x in t}


# ---------- reading the policy ----------
def policy_text(filename: str, data: bytes) -> str:
    name = filename.lower()
    if name.endswith(".pdf") or data[:5] == b"%PDF-":
        text, _ = ingest.text_from_pdf(data)
        return text
    if name.endswith(".docx") or data[:2] == b"PK":
        try:
            with zipfile.ZipFile(io.BytesIO(data)) as z:
                xml = z.read("word/document.xml").decode("utf-8", errors="replace")
        except (zipfile.BadZipFile, KeyError) as e:
            raise ValueError("That Word file couldn't be read. Save it again as .docx or PDF and retry.") from e
        paras = []
        for p in re.findall(r"(?s)<w:p\b.*?</w:p>", xml):
            p = re.sub(r"<w:tab/>", " ", p)
            p = re.sub(r"<w:br/>", "\n", p)
            words = "".join(re.findall(r"(?s)<w:t\b[^>]*>(.*?)</w:t>", p))
            paras.append(re.sub(r"&amp;", "&", re.sub(r"&lt;", "<", re.sub(r"&gt;", ">", words))))
        return "\n\n".join(x.strip() for x in paras if x.strip())
    if name.endswith((".html", ".htm")) or b"<html" in data[:2000].lower():
        text, _ = ingest.text_from_html(data)
        return text
    if name.endswith(".doc"):
        raise ValueError("Old .doc files can't be read. Save the policy as .docx or PDF and upload that.")
    return data.decode("utf-8", errors="replace")


def sections(text: str) -> list[tuple[int, int]]:
    """Spans of the policy's paragraphs, merging very short ones (headings) into the next."""
    spans, pos = [], 0
    for block in re.split(r"\n\s*\n", text):
        start = text.find(block, pos)
        if start < 0:
            continue
        end = start + len(block)
        pos = end
        if block.strip():
            spans.append((start, end))
    merged: list[tuple[int, int]] = []
    carry = None
    for s, e in spans:
        if carry is not None:
            s = carry
            carry = None
        if e - s < 60:
            carry = s
            continue
        merged.append((s, e))
    if carry is not None:
        merged.append((carry, spans[-1][1] if spans else len(text)))
    return merged or [(0, len(text))]


# ---------- matching ----------
class Index:
    """TF-IDF over the policy's sections, with a bonus for shared defined terms."""

    def __init__(self, text: str):
        self.text = text
        self.secs = sections(text)
        sec_tokens = [Counter(tokens(text[s:e])) for s, e in self.secs]
        self.terms = [term_set(text[s:e]) for s, e in self.secs]
        n = len(self.secs)
        df = Counter()
        for c in sec_tokens:
            df.update(c.keys())
        self.default_idf = math.log(n + 1) + 1
        self.idf = {w: math.log((n + 1) / (df[w] + 0.5)) + 1 for w in df}
        self.vecs = [self.vec(c) for c in sec_tokens]

    def vec(self, c: Counter) -> dict:
        v = {w: (1 + math.log(f)) * self.idf.get(w, self.default_idf) for w, f in c.items()}
        norm = math.sqrt(sum(x * x for x in v.values())) or 1.0
        return {w: x / norm for w, x in v.items()}

    def rank(self, query: str) -> list[tuple[float, int]]:
        qv = self.vec(Counter(tokens(query)))
        qterms = term_set(query)
        out = []
        for i, sv in enumerate(self.vecs):
            cos = sum(x * sv.get(w, 0.0) for w, x in qv.items())
            bonus = 0.08 * len(qterms & self.terms[i]) if qterms else 0.0
            out.append((min(1.0, cos + bonus), i))
        return sorted(out, reverse=True)


def match(obligations: list[dict], text: str) -> list[dict]:
    idx = Index(text)
    out = []
    for ob in obligations:
        ranked = idx.rank(ob["text"])
        best, best_i = ranked[0] if ranked else (0.0, None)
        strength = "strong" if best >= STRONG else "weak" if best >= WEAK else "none"
        span = idx.secs[best_i] if best_i is not None and strength != "none" else (None, None)
        out.append({**ob, "match": strength, "score": round(best, 3), "policy_start": span[0], "policy_end": span[1]})
    return out


def run(con: sqlite3.Connection, name: str, text: str, doc_ids: list[int], user_id: int) -> int:
    from . import obligations as O
    for d in doc_ids:
        if not con.execute("SELECT 1 FROM obligations WHERE document_id=?", (d,)).fetchone():
            O.build(con, d)
    obs = [dict(r) for r in con.execute(
        f"""SELECT o.id, o.document_id, o.label, o.text, d.title AS doc_title FROM obligations o JOIN documents d ON d.id=o.document_id
            WHERE o.document_id IN ({",".join("?" * len(doc_ids))}) AND o.applies!='no' ORDER BY o.document_id, o.id""", doc_ids)]
    results = match(obs, text)
    counts = Counter(r["match"] for r in results)
    con.execute("BEGIN")
    try:
        cur = con.execute("INSERT INTO gap_runs(name, doc_ids, policy_text, counts, created_by, created_at) VALUES (?,?,?,?,?,?)",
                          (name[:200], json.dumps(doc_ids), text, json.dumps(dict(counts)), user_id, db.now()))
        rid = cur.lastrowid
        for r in results:
            con.execute("""INSERT INTO gap_items(run_id, obligation_id, document_id, label, doc_title, obligation, match, score, policy_start, policy_end)
                           VALUES (?,?,?,?,?,?,?,?,?,?)""",
                        (rid, r["id"], r["document_id"], r["label"], r["doc_title"], r["text"], r["match"], r["score"], r["policy_start"], r["policy_end"]))
        db.audit(con, user_id, "gap_check", f"run {rid}: {name[:100]} against {len(doc_ids)} instruction(s)")
        con.execute("COMMIT")
    except Exception:
        con.execute("ROLLBACK")
        raise
    return rid


# ---------- optional second opinion from the model ----------
VERDICT_SYSTEM = """You check whether a company's internal policy covers one obligation from an RBI instruction.
You get the obligation and numbered extracts from the policy. Decide: "covered" (the policy clearly provides for it),
"partly" (it touches the point but misses part of it), or "missing". Return only JSON:
{"verdict": "covered|partly|missing", "quote": "the exact words from one extract that support covered or partly, else empty", "missing": "what is not covered, in one short sentence, or empty"}
Copy the quote character for character from an extract. Do not invent policy text."""


def second_opinion(con: sqlite3.Connection, llm, run_id: int, limit: int = 40) -> int:
    r = con.execute("SELECT policy_text FROM gap_runs WHERE id=?", (run_id,)).fetchone()
    text = r["policy_text"]
    idx = Index(text)
    items = con.execute("""SELECT * FROM gap_items WHERE run_id=? AND match IN ('weak','none') AND verdict IS NULL
                           ORDER BY CASE match WHEN 'none' THEN 0 ELSE 1 END, id LIMIT ?""", (run_id, limit)).fetchall()
    done = 0
    for it in items:
        top = [i for _, i in idx.rank(it["obligation"])[:3]]
        extracts = "\n".join(f"[E{k + 1}] {text[idx.secs[i][0]:idx.secs[i][1]][:1800]}" for k, i in enumerate(top))
        raw = llm.complete(VERDICT_SYSTEM, f"Obligation (para {it['label']}): {it['obligation']}\n\nPolicy extracts:\n{extracts}", max_tokens=400)
        raw = re.sub(r"^```(?:json)?\s*|\s*```$", "", raw.strip())
        s, e = raw.find("{"), raw.rfind("}")
        try:
            data = json.loads(raw[s:e + 1]) if s >= 0 else {}
        except json.JSONDecodeError:
            data = {}
        verdict = str(data.get("verdict", "")).lower()
        quote = str(data.get("quote", "") or "").strip()
        if verdict not in ("covered", "partly", "missing"):
            continue
        if verdict in ("covered", "partly") and (not quote or re.sub(r"\s+", " ", quote) not in re.sub(r"\s+", " ", text)):
            verdict, quote = "unverified", ""  # the model's quote isn't in the policy: don't trust the verdict
        note = str(data.get("missing", "") or "").strip()[:400]
        con.execute("UPDATE gap_items SET verdict=?, verdict_quote=? WHERE id=?", (verdict, (quote or note)[:1200] or None, it["id"]))
        done += 1
    con.execute("UPDATE gap_runs SET checked_by_model=1 WHERE id=?", (run_id,))
    return done
