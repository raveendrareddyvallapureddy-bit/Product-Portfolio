from pathlib import Path

import pytest

from app import answer, db, extract, ingest, search, temporal, textutil
from app.redact import redact
from app.security import hash_password, password_problem, verify_password
from tests.conftest import FakeLLM
from tests.fixtures import HTML_2022, NOT_RBI, pdf_2025


@pytest.fixture
def con(tmp_path):
    db.init(tmp_path / "t.db")
    return db.connect(tmp_path / "t.db")


def load_both(con, tmp_path):
    a = ingest.ingest(con, upload=("g.html", HTML_2022.encode()), user_id=None, raw_dir=tmp_path)
    b = ingest.ingest(con, upload=("d.pdf", pdf_2025()), user_id=None, raw_dir=tmp_path)
    return a, b


def test_dates_and_refs():
    assert textutil.parse_date("dated May 8, 2025 and") .isoformat() == "2025-05-08"
    assert textutil.parse_date("the 1st November 2025").isoformat() == "2025-11-01"
    assert textutil.parse_date("Sept 2, 2022").isoformat() == "2022-09-02"
    refs = [r[0] for r in textutil.refs_in("RBI/DOR/2025-26/347 DOR.CRE.REC.No.266/07-01-008/2025-26 and DoR.FIN.REC.95/03.10.038/2021-22")]
    assert refs == ["RBI/DOR/2025-26/347", "DOR.CRE.REC.No.266/07-01-008/2025-26", "DoR.FIN.REC.95/03.10.038/2021-22"]
    assert textutil.norm_ref("DOR.CRE.REC.No.266/07-01-008/2025-26") == textutil.norm_ref("dor.cre.rec.266/07-01-008/2025-26")


def test_parse_html_and_pdf():
    t, title = ingest.text_from_html(HTML_2022)
    p = ingest.parse(t, title)
    assert (p.title, p.kind, p.rbi_ref, p.dept_ref, str(p.issued_on)) == (
        "Guidelines on Sample Lending", "Guidelines", "RBI/2022-23/111", "DOR.CRE.REC.66/21.07.001/2022-23", "2022-09-02")
    assert [x["label"] for x in p.paragraphs if x["label"]] == ["1", "2", "3", "4"]
    raw, notes = ingest.text_from_pdf(pdf_2025())
    q = ingest.parse(raw, None, notes)
    assert q.title == "Reserve Bank of India (Sample Lending) Directions, 2025" and str(q.issued_on) == "2025-05-08"
    labels = [x["label"] for x in q.paragraphs if x["label"]]
    assert {"1", "2", "2(i)", "2(ii)", "6", "9", "17"} <= set(labels)
    for x in q.paragraphs:  # spans are exact
        assert q.text[x["start"]:x["end"]].strip() == q.text[x["start"]:x["end"]]


def test_rejects_non_instruction(con):
    with pytest.raises(ingest.IngestError):
        ingest.ingest(con, upload=("home.html", NOT_RBI.encode()), user_id=None, raw_dir=None)
    assert con.execute("SELECT outcome FROM ingest_runs").fetchone()["outcome"] == "failed"


def test_proposals_dates_and_search(con, tmp_path):
    a, b = load_both(con, tmp_path)
    assert ingest.ingest(con, upload=("d.pdf", pdf_2025()), user_id=None, raw_dir=tmp_path).duplicate
    links = {(l["kind"], l["para_label"], l["on_date"], l["to_doc"]) for l in con.execute("SELECT * FROM links WHERE from_doc=?", (b.document_id,))}
    assert ("effective_from", None, "2025-05-08", None) in links
    assert ("provision_from", "6", "2025-11-01", None) in links
    assert ("provision_from", "17", "2025-06-15", None) in links
    assert ("repeals", None, "2025-05-08", a.document_id) in links
    # Every proposal points at text that exists.
    doc = con.execute("SELECT text FROM documents WHERE id=?", (b.document_id,)).fetchone()["text"]
    for l in con.execute("SELECT * FROM links WHERE from_doc=?", (b.document_id,)):
        assert l["evidence_end"] > l["evidence_start"] and doc[l["evidence_start"]:l["evidence_end"]].strip()
    # Proposals change nothing until approved.
    assert temporal.in_force(con, "2025-12-01") == {a.document_id, b.document_id}
    for l in con.execute("SELECT id FROM links WHERE status='proposed'").fetchall():
        extract.approve(con, l["id"], 1)
    assert temporal.in_force(con, "2023-03-15") == {a.document_id}
    assert temporal.in_force(con, "2025-05-08") == {b.document_id}
    assert temporal.in_force(con, "2020-01-01") == set()
    hits = search.search(con, "multiple lenders", "2025-07-01")
    assert hits and hits[0]["label"] == "6" and hits[0]["waits_until"] == "2025-11-01"
    assert search.search(con, "multiple lenders", "2025-12-01")[0]["waits_until"] is None
    assert all(h["did"] == a.document_id for h in search.search(con, "pass-through account", "2023-03-15"))
    st = temporal.status(con, a.document_id, "2025-12-01")
    assert st["state"] == "replaced" and st["until"] == "2025-05-08" and st["by"][0] == b.document_id
    ch = temporal.changes(con, "2025-01-01", "2025-12-31")
    assert [r["id"] for r in ch["stopped"]] == [a.document_id] and [r["para_label"] for r in ch["provisions"]] == ["17", "6"]
    # Rejecting an approved start date falls back to the issue date.
    eff = con.execute("SELECT id FROM links WHERE kind='effective_from' AND from_doc=?", (b.document_id,)).fetchone()["id"]
    extract.reject(con, eff, 1)
    assert con.execute("SELECT effective_from FROM documents WHERE id=?", (b.document_id,)).fetchone()[0] == "2025-05-08"


def test_model_proposals_need_an_exact_quote(con, tmp_path):
    _, b = load_both(con, tmp_path)

    class M:
        def complete(self, s, p, max_tokens=0):
            return ('[{"kind":"amends","target":"Some circular","quote":"These Directions shall be called the Reserve Bank of India (Sample Lending) Directions, 2025."},'
                    '{"kind":"repeals","target":"Invented","quote":"This sentence is not in the document at all."}]')
    n = extract.propose_model(con, b.document_id, M())
    assert n == 1


def test_answer_drops_uncited_and_redacts(con, tmp_path):
    load_both(con, tmp_path)
    for l in con.execute("SELECT id FROM links").fetchall():
        extract.approve(con, l["id"], 1)
    llm = FakeLLM()
    a = answer.answer(con, llm, "Can the loan go via the partner's account? PAN ABCDE1234F, call 9876543210", "2025-07-01")
    assert a["outcome"] == "ok" and len(a["sentences"]) == 1 and a["dropped"] == 1
    assert set(a["removed"]) == {"PAN", "PHONE"} and "ABCDE1234F" not in llm.prompts[-1] and "9876543210" not in llm.prompts[-1]
    assert answer.answer(con, llm, "zebra crossing", "2025-07-01")["outcome"] == "gap"
    # Paragraphs that haven't started are not given to the model.
    a2 = answer.answer(con, llm, "multiple lenders offers", "2025-07-01")
    assert all(p["label"] != "6" for p in a2["passages"])


def test_redact_and_passwords():
    text, found = redact("Mail a.b@bank.in, Aadhaar 2345 6789 0123, IFSC HDFC0001234, key sk-abcdefghijklmnopqrstu")
    assert set(found) == {"EMAIL", "AADHAAR", "IFSC", "KEY"} and "@" not in text
    h = hash_password("Correct-Horse-9")
    assert verify_password("Correct-Horse-9", h) and not verify_password("wrong", h) and not verify_password("x", None)
    assert password_problem("short") and password_problem("alllowercase123") and not password_problem("Good-Password-123")


def test_html_reader_keeps_paragraphs_inside_layout_tables():
    from app.ingest import text_from_html
    page = ("<html><head><title>Notifications</title></head><body><div id='nav'><a href='/'>Home</a></div>"
            "<div id='doublescroll'><table><tr><td>"
            "<table class='tablebg'><tr><td>Index</td></tr><tr><td><a href='#1'>Preamble</a></td></tr></table>"
            "<p>RBI/2025-26/36<br>DOR.STR.REC.19/21.07.001/2025-26</p><p>May 8, 2025</p>"
            "<p class='head'>2. Short title and commencement</p><p>i. These Directions shall be called the Sample Directions.</p>"
            "<p>ii. These Directions shall come into force immediately.</p>"
            "<table><tr><td>3.</td><td>Applicability to all regulated entities.</td></tr></table>"
            "</td></tr></table></div></body></html>")
    text, _ = text_from_html(page)
    lines = [l for l in text.split("\n") if l]
    assert "2. Short title and commencement" in lines
    assert "i. These Directions shall be called the Sample Directions." in lines
    assert "3. Applicability to all regulated entities." in lines
    assert "Preamble" not in text and "Home" not in text
