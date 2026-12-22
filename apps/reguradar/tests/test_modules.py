"""The compliance modules: register, briefing, gap check, copilot, drafts, audit trail, Today."""
import json

import pytest

from tests.conftest import csrf, login
from tests.fixtures import HTML_2022, pdf_2025

RSS = """<?xml version="1.0" encoding="utf-8"?><rss version="2.0"><\\channel><title>NOTIFICATIONS FROM RBI</title>
<item><title><![CDATA[Reserve Bank of India (Digital Lending) – Amendment Directions, 2026]]></title>
<description><![CDATA[<table><tr><td><p>All Non-Banking Financial Companies</p><p>Please refer to the Digital Lending Directions on lending service providers.</p></td></tr></table>]]></description>
<link>https://www.rbi.org.in/scripts/NotificationUser.aspx?Id=99901&amp;Mode=0</link><pubDate>Mon, 14 Dec 2026 18:30:00</pubDate></item>
<item><title><![CDATA[Money Market Operations as on December 13, 2026]]></title><description><![CDATA[<p>Money market</p>]]></description>
<link>https://www.rbi.org.in/scripts/BS_PressReleaseDisplay.aspx?prid=1</link><pubDate>Mon, 14 Dec 2026 19:00:00</pubDate></item>
<item><title><![CDATA[Opening of Vostro accounts]]></title><description><![CDATA[<p>Authorised dealer banks</p>]]></description>
<link>https://www.rbi.org.in/scripts/NotificationUser.aspx?Id=99902&amp;Mode=0</link><pubDate>Fri, 11 Dec 2026 10:00:00</pubDate></item>
</rss>"""


def add_docs(client):
    t = csrf(client, "/library")
    for name, body, kind in (("g2022.html", HTML_2022.encode(), "text/html"), ("d2025.pdf", pdf_2025(), "application/pdf")):
        r = client.post("/library/add", data={"csrf": t}, files={"file": (name, body, kind)}, follow_redirects=False)
        assert r.status_code == 303 and "err=" not in r.headers["location"], r.headers["location"]


def db_con(settings):
    from app import db
    return db.connect(settings.db_path)


# ---------- obligations ----------
def test_duties_are_read_verbatim_and_definitions_skipped():
    from app import obligations as O
    assert O.duty_text("These Directions shall be called the Sample Directions, 2026.") is None
    assert O.duty_text("LSP shall mean an agent of the RE. It shall come into force at once.") is None
    t = "The RE shall give a KFS to the borrower. The KFS is a summary. The RE shall not charge fees not in the KFS."
    assert O.duty_text(t) == "The RE shall give a KFS to the borrower. The RE shall not charge fees not in the KFS."
    assert O.kind_of("The RE shall not charge fees not in the KFS.") == "prohibition"
    assert O.kind_of("Each RE shall have a board-approved policy on pricing.") == "policy"
    assert O.kind_of("REs shall report the data to the CICs.") == "reporting"


def test_register_built_on_add_and_updated_with_evidence(client, settings):
    login(client)
    add_docs(client)
    c = db_con(settings)
    obs = c.execute("SELECT * FROM obligations ORDER BY id").fetchall()
    assert obs, "adding instructions builds their obligations"
    assert all(o["label"] and ("shall" in o["text"].lower() or "must" in o["text"].lower()) for o in obs)
    o = obs[0]
    page = client.get("/compliance/register")
    assert page.status_code == 200 and f'id="o{o["id"]}"' in page.text
    t = csrf(client, "/compliance/register")
    # compliant without evidence is refused
    r = client.post(f"/compliance/o/{o['id']}", data={"csrf": t, "applies": "yes", "status": "compliant", "evidence": ""}, follow_redirects=False)
    assert "err=" in r.headers["location"]
    assert c.execute("SELECT status FROM obligations WHERE id=?", (o["id"],)).fetchone()[0] == "open"
    r = client.post(f"/compliance/o/{o['id']}", data={"csrf": t, "applies": "yes", "status": "compliant", "evidence": "FPC v3 clause 4.2",
                                                      "due_on": "2027-01-31", "owner_id": "1"}, follow_redirects=False)
    assert r.status_code == 303
    row = c.execute("SELECT * FROM obligations WHERE id=?", (o["id"],)).fetchone()
    assert row["status"] == "compliant" and row["evidence"] == "FPC v3 clause 4.2" and row["due_on"] == "2027-01-31"
    # "doesn't apply" forces not applicable
    o2 = obs[1]
    client.post(f"/compliance/o/{o2['id']}", data={"csrf": t, "applies": "no", "status": "open"}, follow_redirects=False)
    assert c.execute("SELECT status FROM obligations WHERE id=?", (o2["id"],)).fetchone()[0] == "not_applicable"
    assert c.execute("SELECT COUNT(*) FROM audit WHERE action='obligation_updated'").fetchone()[0] == 2
    dash = client.get("/compliance")
    assert dash.status_code == 200 and "By instruction" in dash.text
    csv = client.get("/compliance/register.csv")
    assert csv.status_code == 200 and "FPC v3 clause 4.2" in csv.text


def test_approved_repeal_flags_obligations_for_recheck(client, settings):
    login(client)
    add_docs(client)
    c = db_con(settings)
    docs = c.execute("SELECT id, issued_on FROM documents ORDER BY issued_on").fetchall()
    old, new = docs[0]["id"], docs[1]["id"]
    assert c.execute("SELECT COUNT(*) FROM obligations WHERE document_id=?", (old,)).fetchone()[0] > 0
    link = c.execute("SELECT id FROM links WHERE kind='repeals' AND from_doc=? AND status='proposed'", (new,)).fetchone()
    t = csrf(client, "/review")
    client.post(f"/review/{link['id']}", data={"csrf": t, "action": "approve", "to_doc": str(old), "on_date": "2025-05-08"}, follow_redirects=False)
    flagged = c.execute("SELECT recheck FROM obligations WHERE document_id=?", (old,)).fetchall()
    assert flagged and all(f["recheck"] and f["recheck"].startswith("Repealed by") for f in flagged)
    assert "Changed by RBI" in client.get("/compliance").text


# ---------- briefing ----------
def test_feed_parsing_and_rating():
    from app import briefing
    items = briefing.parse_feed(RSS)
    assert [i["title"][:20] for i in items] == ["Reserve Bank of Indi", "Money Market Operati", "Opening of Vostro ac"]
    assert items[0]["link"].endswith("Id=99901&Mode=0") and items[0]["published"] == "2026-12-14T18:30"
    prof = {"entity": "NBFC", "products": ["Digital lending"], "watch": ["KYC"]}
    sev, why, rel = briefing.score(items[0]["title"], items[0]["summary"], "notifications", prof)
    assert sev == "critical" and rel and any("Digital lending" in w for w in why)
    assert briefing.score(items[1]["title"], items[1]["summary"], "press", prof)[0] == "low"
    sev, _, rel = briefing.score(items[2]["title"], items[2]["summary"], "notifications", prof)
    assert sev in ("low", "medium") and not rel


def test_briefing_fetch_actions_and_profile(client, settings, monkeypatch):
    from app import briefing

    class R:
        def __init__(self, text):
            self.text = text

        def raise_for_status(self):
            pass

    monkeypatch.setattr(briefing.httpx, "get", lambda url, **k: R(RSS if "notifications" in url else RSS.replace("99901", "77").replace("99902", "78")))
    login(client)
    c = db_con(settings)
    res = briefing.fetch_all(c)
    assert res["notifications"][0] == "ok" and res["notifications"][2] == 3
    assert briefing.fetch_all(c)["notifications"][2] == 0  # nothing new the second time
    page = client.get("/briefing")
    assert "Digital Lending" in page.text and "Critical" in page.text
    item = c.execute("SELECT id FROM feed_items WHERE feed='notifications' AND title LIKE 'Reserve Bank%'").fetchone()["id"]
    t = csrf(client, "/briefing")
    r = client.post(f"/briefing/{item}", data={"csrf": t, "action": "task"}, follow_redirects=False)
    assert "msg=" in r.headers["location"]
    assert c.execute("SELECT COUNT(*) FROM tasks WHERE source='briefing'").fetchone()[0] == 1
    # fetching is off in tests, so adding to the library says so instead of failing
    r = client.post(f"/briefing/{item}", data={"csrf": t, "action": "add"}, follow_redirects=False)
    assert "err=" in r.headers["location"]
    client.post(f"/briefing/{item}", data={"csrf": t, "action": "dismiss"}, follow_redirects=False)
    assert c.execute("SELECT status FROM feed_items WHERE id=?", (item,)).fetchone()[0] == "dismissed"
    # a profile without digital lending makes the same item less relevant
    t = csrf(client, "/briefing/profile")
    client.post("/briefing/profile", data={"csrf": t, "entity": "Bank", "products": ["Gold loans"], "watch": "vostro"}, follow_redirects=False)
    rows = {r["title"][:10]: r for r in c.execute("SELECT title, severity, relevant FROM feed_items WHERE feed='notifications'")}
    assert rows["Opening of"]["relevant"] == 1
    assert "Today" in client.get("/today").text


# ---------- gap check ----------
POLICY = """Fair Practices Code of Sample Finance Limited

Disbursal. Every loan is disbursed directly into the bank account of the borrower. We never route money through any pass-through account of a lending service provider.

Grievances. Customers can write to our grievance redressal officer, whose name is on our website.

Collections. Our recovery staff are trained every quarter on courteous behaviour."""


def test_gap_check_text_report_tasks_and_csv(client, settings):
    login(client)
    add_docs(client)
    c = db_con(settings)
    ids = [r["id"] for r in c.execute("SELECT id FROM documents")]
    t = csrf(client, "/gaps")
    r = client.post("/gaps", data={"csrf": t, "text": POLICY * 2, "name": "FPC 2026", "doc": [str(i) for i in ids]}, follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"].startswith("/gaps/")
    rid = int(r.headers["location"].split("/")[-1])
    items = c.execute("SELECT * FROM gap_items WHERE run_id=?", (rid,)).fetchall()
    assert items
    disb = [i for i in items if "disbursed directly into the bank account" in i["obligation"]]
    assert disb and disb[0]["match"] == "strong"
    assert any(i["match"] == "none" for i in items)
    page = client.get(f"/gaps/{rid}?show=all")
    assert "Strong match" in page.text and "No match" in page.text
    t = csrf(client, f"/gaps/{rid}")
    client.post(f"/gaps/{rid}/tasks", data={"csrf": t}, follow_redirects=False)
    n = c.execute("SELECT COUNT(*) FROM tasks WHERE source='gap'").fetchone()[0]
    assert n == sum(1 for i in items if i["match"] == "none")
    client.post(f"/gaps/{rid}/tasks", data={"csrf": t}, follow_redirects=False)
    assert c.execute("SELECT COUNT(*) FROM tasks WHERE source='gap'").fetchone()[0] == n  # not duplicated
    assert "Closest policy text" in client.get(f"/gaps/{rid}.csv").text


def test_docx_policy_is_read():
    import io
    import zipfile
    from app import gaps
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("word/document.xml", '<w:document><w:body><w:p><w:r><w:t>First clause &amp; more.</w:t></w:r></w:p>'
                                        '<w:p><w:r><w:t>Second</w:t></w:r><w:r><w:t xml:space="preserve"> clause.</w:t></w:r></w:p></w:body></w:document>')
    assert gaps.policy_text("p.docx", buf.getvalue()) == "First clause & more.\n\nSecond clause."


def test_second_opinion_keeps_only_quotes_found_in_policy(client, settings):
    from fastapi.testclient import TestClient
    from app.main import create_app

    class Judge:
        def complete(self, system, prompt, max_tokens=0):
            if "internal policy covers" in system:
                if "disbursed" in prompt.split("\n")[0].lower():
                    return '{"verdict": "covered", "quote": "Every loan is disbursed directly into the bank account of the borrower", "missing": ""}'
                return '{"verdict": "covered", "quote": "A clause that is not in the policy", "missing": ""}'
            return "[]"

    cl = TestClient(create_app(settings, llm=Judge()))
    login(cl)
    add_docs(cl)
    c = db_con(settings)
    ids = [r["id"] for r in c.execute("SELECT id FROM documents")]
    t = csrf(cl, "/gaps")
    rid = int(cl.post("/gaps", data={"csrf": t, "text": POLICY * 2, "doc": [str(i) for i in ids]}, follow_redirects=False).headers["location"].split("/")[-1])
    t = csrf(cl, f"/gaps/{rid}")
    cl.post(f"/gaps/{rid}/check", data={"csrf": t}, follow_redirects=False)
    verdicts = {r["verdict"] for r in c.execute("SELECT verdict FROM gap_items WHERE run_id=? AND verdict IS NOT NULL", (rid,))}
    assert verdicts and verdicts <= {"covered", "unverified"} and "unverified" in verdicts


# ---------- copilot ----------
def test_copilot_without_and_with_model(settings):
    from fastapi.testclient import TestClient
    from app.main import create_app
    from tests.conftest import FakeLLM
    client = TestClient(create_app(settings))  # no model key
    login(client)
    add_docs(client)
    t = csrf(client, "/copilot")
    client.post("/copilot", data={"csrf": t, "q": "Can the loan go through the partner's account? PAN ABCDE1234F", "mode": "auditor"}, follow_redirects=False)
    page = client.get("/copilot")
    assert "Matching paragraphs in force" in page.text and "ABCDE1234F" not in page.text

    cl = TestClient(create_app(settings, llm=FakeLLM()))
    login(cl)
    t = csrf(cl, "/copilot")
    cl.post("/copilot", data={"csrf": t, "q": "Is the loan disbursed into the borrower's bank account?", "mode": "product", "on": "2026-12-01"}, follow_redirects=False)
    page = cl.get("/copilot")
    assert "straight to the borrower" in page.text and "An invented rule" not in page.text
    cl.post("/copilot", data={"csrf": csrf(cl, "/copilot"), "q": "zzzz qqqq", "mode": "product"}, follow_redirects=False)
    assert "No verified regulatory rule found" in cl.get("/copilot").text


# ---------- drafts ----------
def test_checklist_and_board_note(client, settings):
    login(client)
    add_docs(client)
    c = db_con(settings)
    ids = [r["id"] for r in c.execute("SELECT id FROM documents")]
    t = csrf(client, "/drafts")
    r = client.post("/drafts", data={"csrf": t, "kind": "checklist", "doc": [str(i) for i in ids]}, follow_redirects=False)
    did = int(r.headers["location"].split("/")[-1])
    assert "Compliance checklist" in client.get(f"/drafts/{did}").text
    word = client.get(f"/drafts/{did}.doc")
    assert word.status_code == 200 and word.headers["content-type"].startswith("application/msword") and "<table" in word.text
    r = client.post("/drafts", data={"csrf": t, "kind": "board_note", "doc": [str(ids[0])]}, follow_redirects=False)
    assert "err=" in r.headers["location"]  # needs a model key

    from fastapi.testclient import TestClient
    from app.main import create_app

    class Writer:
        def complete(self, system, prompt, max_tokens=0):
            if "board" in system:
                return json.dumps({"sections": [{"heading": "What the instruction requires", "sentences": [
                    {"text": "Loans go straight to the borrower's account.", "cites": ["P2"]},
                    {"text": "Made-up point.", "cites": ["P99"]}]}]})
            return "[]"

    cl = TestClient(create_app(settings, llm=Writer()))
    login(cl)
    t = csrf(cl, "/drafts")
    r = cl.post("/drafts", data={"csrf": t, "kind": "board_note", "doc": [str(ids[0])]}, follow_redirects=False)
    page = cl.get(r.headers["location"])
    assert "straight to the borrower" in page.text and "Made-up point" not in page.text and "1 sentence without a valid citation" in page.text


# ---------- audit trail ----------
def test_audit_chain_seals_verifies_and_detects_tampering(client, settings):
    from app import auditlog
    login(client)
    add_docs(client)
    c = db_con(settings)
    auditlog.seal(c)
    v = auditlog.verify(c)
    assert v["ok"] and v["checked"] >= 3
    page = client.get("/audit?verify=1")
    assert "The chain is intact" in page.text
    victim = c.execute("SELECT id FROM audit ORDER BY id LIMIT 1 OFFSET 1").fetchone()["id"]
    c.execute("UPDATE audit SET detail='edited' WHERE id=?", (victim,))
    v = auditlog.verify(c)
    assert not v["ok"] and v["broken_at"] == victim
    assert "broken at entry" in client.get("/audit?verify=1").text
    assert client.get("/audit.csv").text.count("\n") >= 4


def test_viewer_can_read_but_not_change(client, settings):
    from app import db
    from app.security import hash_password
    c = db_con(settings)
    c.execute("INSERT INTO users(email, name, role, pw_hash, status, created_at) VALUES (?,?,?,?,?,?)",
              ("viewer@example.in", "Viewer", "viewer", hash_password("Viewer-Password-1"), "active", db.now()))
    login(client)
    add_docs(client)
    client.post("/logout", data={"csrf": csrf(client, "/today")})
    client.cookies.clear()
    login(client, "viewer@example.in", "Viewer-Password-1")
    for path in ("/today", "/briefing", "/compliance", "/compliance/register", "/gaps", "/copilot", "/drafts"):
        assert client.get(path).status_code == 200, path
    assert client.get("/audit").status_code == 403
    o = c.execute("SELECT id FROM obligations LIMIT 1").fetchone()["id"]
    r = client.post(f"/compliance/o/{o}", data={"csrf": csrf(client, "/compliance/register"), "status": "compliant", "evidence": "x"})
    assert r.status_code == 403


def test_bulk_assign_owner(client, settings):
    login(client)
    add_docs(client)
    c = db_con(settings)
    doc = c.execute("SELECT document_id FROM obligations LIMIT 1").fetchone()[0]
    t = csrf(client, f"/compliance/register?doc={doc}")
    r = client.post("/compliance/assign", data={"csrf": t, "doc": str(doc), "owner_id": "1", "due_on": "2027-03-31"}, follow_redirects=False)
    assert "msg=" in r.headers["location"]
    left = c.execute("SELECT COUNT(*) FROM obligations WHERE document_id=? AND owner_id IS NULL", (doc,)).fetchone()[0]
    assert left == 0
    assert c.execute("SELECT COUNT(*) FROM obligations WHERE document_id=? AND due_on='2027-03-31'", (doc,)).fetchone()[0] > 0
