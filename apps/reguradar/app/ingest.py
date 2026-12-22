"""Read an instruction from a link or an uploaded file, split it into paragraphs and store it.

Works from the text, not from any one page layout, so a change to RBI's website does not break it.
When a page needs a browser to load, the analyst downloads the PDF and uploads it instead.
"""
from __future__ import annotations

import hashlib
import io
import re
import sqlite3
from collections import Counter
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path

import httpx

from . import textutil as T
from .db import audit, now

MAX_BYTES = 25 * 1024 * 1024
MIN_TEXT = 1200
UA = "ReguRadar/1.0 (regulatory research; contact via site)"


class IngestError(Exception):
    """A problem the analyst can act on; the message says what to do."""


@dataclass
class Parsed:
    title: str
    kind: str
    text: str
    paragraphs: list[dict]
    rbi_ref: str | None = None
    dept_ref: str | None = None
    issued_on: date | None = None
    notes: list[str] = field(default_factory=list)


@dataclass
class Result:
    document_id: int
    duplicate: bool
    title: str
    paragraphs: int
    proposals: int
    notes: list[str]


# ---------- getting text ----------

def fetch(url: str) -> tuple[bytes, str]:
    if not re.match(r"^https://", url):
        raise IngestError("Use an https:// link to the instruction.")
    try:
        with httpx.Client(follow_redirects=True, timeout=40, headers={"User-Agent": UA}) as c:
            with c.stream("GET", url) as r:
                if r.status_code >= 400:
                    raise IngestError(f"The site answered {r.status_code}. Check the link, or download the file and upload it.")
                chunks, size = [], 0
                for chunk in r.iter_bytes():
                    size += len(chunk)
                    if size > MAX_BYTES:
                        raise IngestError("The file is over 25 MB. Upload a smaller copy.")
                    chunks.append(chunk)
                ctype = r.headers.get("content-type", "").lower()
                final = str(r.url)
    except httpx.HTTPError as e:
        raise IngestError(f"Couldn't reach the site ({type(e).__name__}). Download the file and upload it instead.") from e
    body = b"".join(chunks)
    kind = "pdf" if ("pdf" in ctype or body[:5] == b"%PDF-" or final.lower().endswith(".pdf")) else "html"
    return body, kind


_BLOCK_TAGS = {"p", "div", "h1", "h2", "h3", "h4", "h5", "h6", "li", "ul", "ol", "table", "tbody", "thead", "tr",
               "blockquote", "center", "section", "article", "dl", "dt", "dd", "pre", "hr"}
# Where RBI's notification and master-direction pages keep the instruction itself.
_RBI_CONTENT = ('//div[@id="doublescroll"]', '//div[@id="NotificationUser"]', '//div[@id="pnlDetails"]')


def _block_text(root) -> str:
    """Visible text with one blank line between blocks, so each paragraph of the page stays a paragraph.
    Table cells in a row share a line ("1.  text"), which keeps RBI's numbered rows intact."""
    out: list[str] = []

    def walk(el) -> None:
        tag = el.tag.lower() if isinstance(el.tag, str) else ""
        if tag == "br":
            out.append("\n")
        elif tag in _BLOCK_TAGS:
            out.append("\n\n")
        elif tag in ("td", "th"):
            out.append("  ")
        if el.text and tag:
            out.append(el.text)
        for ch in el:
            walk(ch)
            if ch.tail:
                out.append(ch.tail)
        if tag in _BLOCK_TAGS:
            out.append("\n\n")

    walk(root)
    text = "".join(out).replace("\xa0", " ").replace("\u200b", "")
    text = re.sub(r"\(\s*\d+(?:\.\d+)?\s*[kKmM][bB]\s*\)", " ", text)  # file sizes beside RBI's PDF links
    lines = [re.sub(r"[ \t\f\v]+", " ", l).strip() for l in text.split("\n")]
    return re.sub(r"\n{3,}", "\n\n", "\n".join(lines)).strip()


def text_from_html(html: bytes | str) -> tuple[str, str | None]:
    if isinstance(html, bytes):
        html = html.decode("utf-8", errors="replace")
    title = None
    text = ""
    try:
        import lxml.html

        doc = lxml.html.fromstring(html)
        title = (doc.findtext(".//title") or "").strip() or None
        for bad in doc.xpath("//script|//style|//noscript|//nav|//header|//footer|//select|//input|//button|//iframe"):
            bad.drop_tree()
        root = next((hits[0] for xp in _RBI_CONTENT if (hits := doc.xpath(xp))), None)
        if root is None:
            body = doc.find("body")
            root = body if body is not None else doc
        # The index at the top of long instructions repeats every heading as a link: leave it out.
        for t in root.xpath(".//table[not(.//table)]"):  # innermost tables only: outer ones are page layout
            words = re.sub(r"\s+", "", t.text_content())
            jump = "".join(re.sub(r"\s+", "", a.text_content()) for a in t.xpath('.//a[starts-with(@href, "#")]'))
            if words and (words.lower().startswith("index") or len(jump) > 0.5 * len(words)):
                t.drop_tree()
        text = _block_text(root)
    except Exception:  # malformed markup: fall back to the general extractor below
        text = ""
    if len(text) < MIN_TEXT:
        import trafilatura

        d = trafilatura.bare_extraction(html, include_tables=False, include_formatting=False, favor_recall=True, with_metadata=True)
        get = (lambda k: getattr(d, k, None)) if d is not None and not isinstance(d, dict) else (lambda k: (d or {}).get(k))
        alt = get("text") or ""
        if len(alt) > len(text):
            text, title = alt, get("title") or title
    return text, title


def text_from_pdf(data: bytes) -> tuple[str, list[str]]:
    from pypdf import PdfReader

    notes = []
    try:
        reader = PdfReader(io.BytesIO(data))
        pages = [(p.extract_text() or "") for p in reader.pages]
    except Exception as e:  # pypdf raises many types on damaged files
        raise IngestError("This PDF couldn't be read. Try the HTML page of the instruction instead.") from e
    if not any(p.strip() for p in pages):
        raise IngestError("This PDF has no text layer (it's a scan). Upload a version with selectable text.")
    # Lines that repeat on most pages are headers, footers or a watermark.
    if len(pages) >= 3:
        counts = Counter(l.strip() for p in pages for l in set(p.splitlines()) if l.strip())
        repeated = {l for l, n in counts.items() if n >= max(3, len(pages) * 0.5) and len(l) < 80}
        if {"With", "dra", "wn"} <= repeated or "Withdrawn" in repeated:
            notes.append("RBI marks this copy as withdrawn.")
        pages = ["\n".join(l for l in p.splitlines() if l.strip() not in repeated) for p in pages]
    return "\n\n".join(pages), notes


# ---------- structure ----------

def split(raw: str) -> tuple[str, list[dict]]:
    """Normalised text and its paragraphs, each with a label, the heading it sits under and its exact span."""
    raw = raw.replace("\r", "").replace("\t", " ").replace(" ", " ")
    lines = [re.sub(r"[ ]{2,}", " ", l).strip() for l in raw.split("\n")]
    blocks: list[list[str]] = []
    cur: list[str] = []
    for line in lines:
        if not line:
            if cur:
                blocks.append(cur)
                cur = []
            continue
        if re.fullmatch(r"\d{1,3}|Page \d+( of \d+)?|-\s*\d+\s*-", line) or (len(line) <= 4 and line.isalpha() and line[0].islower()):
            continue  # page numbers and watermark fragments
        if cur and T.starts_block(line):
            blocks.append(cur)
            cur = []
        cur.append(line)
    if cur:
        blocks.append(cur)

    def join(parts: list[str]) -> str:
        out = parts[0]
        for p in parts[1:]:
            out = out[:-1] + p if (out.endswith("-") and p[:1].islower()) else out + " " + p
        return out

    texts = [join(b) for b in blocks]

    def looks_like_heading(t: str) -> bool:
        return len(t) <= 90 and len(t.split()) <= 12 and t[:1].isupper() and not re.search(r"[.;:,]$", t)

    # Fold tiny lower-case fragments into the next block; keep short title-like lines as headings.
    merged: list[str] = []
    carry = ""
    for t in texts:
        t = (carry + " " + t).strip() if carry else t
        carry = ""
        if len(t) < 25 and not T.starts_block(t) and not looks_like_heading(t):
            carry = t
            continue
        merged.append(t)
    if carry:
        merged.append(carry)

    doc_parts, paras, pos = [], [], 0
    current, heading = None, None
    for i, t in enumerate(merged):
        label, is_heading = T.label_of(t, current)
        if not label and not is_heading and looks_like_heading(t):
            is_heading = True
        if is_heading:
            heading = t[:160]
        elif label and not label.startswith("("):
            current = label
        start = pos
        doc_parts.append(t)
        pos += len(t)
        paras.append({"seq": i, "label": label, "heading": heading if not is_heading else None, "is_heading": is_heading, "start": start, "end": pos})
        pos += 2
    return "\n\n".join(doc_parts), paras


def detect(text: str, html_title: str | None) -> tuple[str, str, str | None, str | None, date | None]:
    head = text[:3000]
    title = None
    for pattern in (r"Reserve Bank of India \([^)]{4,160}\) Directions, \d{4}[^\n]{0,60}",
                    r"Master Direction[^\n]{5,200}", r"Guidelines on [^\n]{5,160}", r"[^\n]{5,160}Directions, \d{4}"):
        m = re.search(pattern, head)
        if m:
            title = m.group(0).strip(" -–")
            break
    if not title and html_title and not re.search(r"official website|^notifications?$|^home\b", html_title, re.I):
        title = html_title.strip()
    if not title:
        for line in head.split("\n\n")[:15]:
            l = line.strip()
            if 15 <= len(l) <= 200 and not T.RBI_REF_RE.search(l) and not T.DEPT_REF_RE.search(l) and not T.DATE_RE.fullmatch(l):
                title = l
                break
    title = (title or "Untitled instruction")[:240]
    kind = ("Master Direction" if re.search(r"master direction", title, re.I) else
            "Directions" if re.search(r"directions", title, re.I) else
            "Guidelines" if re.search(r"guidelines", title, re.I) else
            "FAQs" if re.search(r"\bFAQ|frequently asked", title, re.I) else "Circular")
    rbi = T.RBI_REF_RE.search(head)
    dept = T.DEPT_REF_RE.search(head)
    # The issue date is the first date after the references, or else the first date on the page.
    anchor = max((m.end() for m in (rbi, dept) if m), default=0)
    issued = T.parse_date(head[anchor:anchor + 400]) if anchor else None
    issued = issued or T.parse_date(head)
    return title, kind, (rbi.group(0) if rbi else None), (re.sub(r"\s+", "", dept.group(0)) if dept else None), issued


def parse(raw: str, html_title: str | None = None, notes: list[str] | None = None) -> Parsed:
    text, paras = split(raw)
    if len(text) < MIN_TEXT:
        raise IngestError(f"Only {len(text)} characters of text came back, which is too little for an instruction. "
                          "The page may need a browser to load: download the PDF from RBI and upload it here.")
    title, kind, rbi, dept, issued = detect(text, html_title)
    if re.search(r"official website of reserve bank", title, re.I) or (not rbi and not dept and "Reserve Bank" not in text[:5000]):
        raise IngestError("This doesn't look like an RBI instruction (no RBI reference found). If RBI sent its home page instead, "
                          "download the PDF of the instruction and upload it.")
    n = list(notes or [])
    m = re.search(r"\(?\s*updated as on ([^)]{6,30})\)?", text[:3000], re.I)
    if m:
        n.append(f"Consolidated text, updated as on {m.group(1).strip()}.")
    return Parsed(title=title, kind=kind, text=text, paragraphs=paras, rbi_ref=rbi, dept_ref=dept, issued_on=issued, notes=n)


# ---------- storing ----------

def store(con: sqlite3.Connection, p: Parsed, *, source_url: str | None, source_kind: str, user_id: int | None,
          raw: bytes | None, raw_dir: Path | None) -> tuple[int, bool]:
    sha = hashlib.sha256(p.text.encode()).hexdigest()
    row = con.execute("SELECT id FROM documents WHERE content_sha=?", (sha,)).fetchone()
    if row:
        return row["id"], True
    if raw is not None and raw_dir is not None:
        (raw_dir / f"{sha[:24]}.{'pdf' if source_kind == 'pdf' else 'html'}").write_bytes(raw)
    con.execute("BEGIN")
    try:
        cur = con.execute(
            "INSERT INTO documents(title, kind, rbi_ref, dept_ref, issued_on, effective_from, source_url, source_kind, content_sha, text, note, added_by, added_at)"
            " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (p.title, p.kind, p.rbi_ref, p.dept_ref, p.issued_on.isoformat() if p.issued_on else None,
             p.issued_on.isoformat() if p.issued_on else None, source_url, source_kind, sha, p.text,
             " ".join(p.notes) or None, user_id, now()))
        doc_id = cur.lastrowid
        for para in p.paragraphs:
            c2 = con.execute("INSERT INTO paragraphs(document_id, seq, label, heading, start, end) VALUES (?,?,?,?,?,?)",
                             (doc_id, para["seq"], para["label"], para["heading"], para["start"], para["end"]))
            body = p.text[para["start"]:para["end"]]
            if para["heading"]:
                body = para["heading"] + " " + body
            con.execute("INSERT INTO para_fts(rowid, body, title) VALUES (?,?,?)", (c2.lastrowid, body, p.title))
        con.execute("COMMIT")
    except Exception:
        con.execute("ROLLBACK")
        raise
    return doc_id, False


def ingest(con: sqlite3.Connection, *, url: str | None = None, upload: tuple[str, bytes] | None = None,
           user_id: int | None, raw_dir: Path | None, llm=None, allow_fetch: bool = True) -> Result:
    from . import extract

    source = url or (upload[0] if upload else "?")
    try:
        if url:
            if not allow_fetch:
                raise IngestError("Fetching links is switched off on this server. Upload the file instead.")
            body, kind = fetch(url)
        elif upload:
            name, body = upload
            if len(body) > MAX_BYTES:
                raise IngestError("The file is over 25 MB.")
            kind = "pdf" if (body[:5] == b"%PDF-" or name.lower().endswith(".pdf")) else "html"
        else:
            raise IngestError("Give a link or a file.")
        if kind == "pdf":
            raw_text, notes = text_from_pdf(body)
            parsed = parse(raw_text, None, notes)
        else:
            raw_text, html_title = text_from_html(body)
            parsed = parse(raw_text, html_title)
        doc_id, dup = store(con, parsed, source_url=url, source_kind=kind if url else f"upload-{kind}", user_id=user_id, raw=body, raw_dir=raw_dir)
    except IngestError as e:
        con.execute("INSERT INTO ingest_runs(at, user_id, source, outcome, message) VALUES (?,?,?,?,?)", (now(), user_id, source[:500], "failed", str(e)))
        raise
    proposals = 0
    if not dup:
        proposals = extract.propose_rules(con, doc_id)
        if llm is not None:
            try:
                proposals += extract.propose_model(con, doc_id, llm)
            except Exception as e:  # a model problem shouldn't lose the document
                parsed.notes.append(f"Model extraction didn't run: {e}")
        extract.resolve_targets(con)
    msg = "Already in the library." if dup else f"{len(parsed.paragraphs)} paragraphs, {proposals} links proposed."
    con.execute("INSERT INTO ingest_runs(at, user_id, source, outcome, message, document_id) VALUES (?,?,?,?,?,?)",
                (now(), user_id, source[:500], "duplicate" if dup else "added", msg, doc_id))
    audit(con, user_id, "ingest", f"{source} -> document {doc_id}{' (duplicate)' if dup else ''}")
    return Result(doc_id, dup, parsed.title, len(parsed.paragraphs), proposals, parsed.notes)
