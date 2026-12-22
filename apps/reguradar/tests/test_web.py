import re

from tests.conftest import csrf, login
from tests.fixtures import HTML_2022, pdf_2025


def add_docs(client):
    t = csrf(client, "/library")
    for name, data in (("g.html", HTML_2022.encode()), ("d.pdf", pdf_2025())):
        r = client.post("/library/add", data={"csrf": t}, files={"file": (name, data)}, follow_redirects=True)
        assert "Added" in r.text, r.text[:500]


def test_public_pages_and_headers(client):
    r = client.get("/")
    assert r.status_code == 200 and "Request access" in r.text
    assert "default-src 'self'" in r.headers["content-security-policy"] and r.headers["x-content-type-options"] == "nosniff"
    assert client.get("/healthz").json() == {"ok": True}
    assert client.get("/search", follow_redirects=False).headers["location"].startswith("/login?next=")
    assert client.get("/nope").status_code == 404


def test_csrf_required(client):
    r = client.post("/request-access", data={"name": "A", "email": "a@b.in", "org": "X"})
    assert r.status_code == 400 and "expired" in r.text


def test_request_approve_invite_and_sign_in(client):
    t = csrf(client)
    r = client.post("/request-access", data={"csrf": t, "name": "Priya", "email": "Priya@Bank.in", "org": "A Bank", "reason": "Audit prep"})
    assert r.status_code == 200 and "Thanks, Priya" in r.text
    bad = client.post("/request-access", data={"csrf": t, "name": "P", "email": "nope", "org": ""})
    assert bad.status_code == 400 and "work email" in bad.text
    login(client)
    page = client.get("/admin")
    assert "priya@bank.in" in page.text
    rid = re.search(r'action="/admin/requests/(\d+)"', page.text).group(1)
    r = client.post(f"/admin/requests/{rid}", data={"csrf": csrf(client, "/admin"), "action": "approve", "role": "viewer"}, follow_redirects=False)
    assert r.headers["location"] == "/admin"  # the link never travels in a URL
    shown = client.get("/admin").text
    token = re.search(r'/invite/([A-Za-z0-9_-]{30,})', shown).group(1)
    assert token not in client.get("/admin").text  # shown once
    client.cookies.clear()
    page = client.get(f"/invite/{token}")
    assert "Welcome, Priya" in page.text
    t = csrf(client, f"/invite/{token}")
    weak = client.post(f"/invite/{token}", data={"csrf": t, "password": "short", "password2": "short"})
    assert weak.status_code == 400
    ok = client.post(f"/invite/{token}", data={"csrf": t, "password": "Viewer-Password-1", "password2": "Viewer-Password-1"}, follow_redirects=False)
    assert ok.status_code == 303 and ok.headers["location"] == "/search"
    assert client.get(f"/invite/{token}").status_code == 410  # used once
    assert client.get("/search").status_code == 200
    assert client.get("/admin").status_code == 403 and client.get("/review").status_code == 403
    client.cookies.clear()
    login(client, "priya@bank.in", "Viewer-Password-1")


def test_wrong_password_and_lockout(client):
    t = csrf(client, "/login")
    for _ in range(8):
        r = client.post("/login", data={"csrf": t, "email": "admin@example.in", "password": "nope"})
        assert r.status_code == 401
    r = client.post("/login", data={"csrf": t, "email": "admin@example.in", "password": "Admin-Password-1"})
    assert r.status_code == 429


def test_library_review_search_ask_and_limits(client):
    login(client)
    add_docs(client)
    lib = client.get("/library").text
    assert "Guidelines on Sample Lending" in lib and "Reserve Bank of India (Sample Lending) Directions, 2025" in lib
    review = client.get("/review").text
    ids = re.findall(r'action="/review/(\d+)"', review)
    assert len(ids) >= 4 and "come into force immediately" in review
    t = csrf(client, "/review")
    for i in ids:
        r = client.post(f"/review/{i}", data={"csrf": t, "action": "approve"}, follow_redirects=False)
        assert r.status_code == 303
    assert "Nothing waiting for review" in client.get("/review").text
    s = client.get("/search", params={"q": "multiple lenders", "on": "2025-07-01"}).text
    assert "Not yet in force: starts 1 November 2025" in s
    s = client.get("/search", params={"q": "pass-through", "on": "2023-03-15"}).text
    assert "Guidelines on Sample Lending" in s and "Sample Lending) Directions" not in s
    t = csrf(client, "/search")
    a = client.post("/ask", data={"csrf": t, "q": "Can the loan go through the partner's account?", "on": "2025-07-01"}).text
    assert "straight to the borrower" in a and "invented rule" not in a.lower() and "1 sentence without a valid citation was left out" in a
    client.post("/ask", data={"csrf": t, "q": "Disbursal rules?", "on": "2025-07-01"})
    limited = client.post("/ask", data={"csrf": t, "q": "One more?", "on": "2025-07-01"}).text
    assert "used today&#39;s questions" in limited
    doc_id = re.search(r'href="/doc/(\d+)">Guidelines on Sample Lending', lib).group(1)
    d = client.get(f"/doc/{doc_id}", params={"on": "2025-12-01"}).text
    assert "No longer in force" in d and "Replaced on 8 May 2025" in d
    ch = client.get("/changes", params={"frm": "2025-01-01", "to": "2025-12-31"}).text
    assert "Stopped applying" in ch and "Para 6 of" in ch


def test_ask_without_model_key(settings):
    from fastapi.testclient import TestClient
    from app.main import create_app

    c = TestClient(create_app(settings, llm=None))
    login(c)
    r = c.post("/ask", data={"csrf": csrf(c, "/search"), "q": "Anything", "on": "2025-01-01"})
    assert "Answers aren&#39;t switched on yet" in r.text


def test_admin_backup_download(client):
    login(client)
    r = client.get("/admin/backup")
    assert r.status_code == 200 and r.content[:15] == b"SQLite format 3"
    assert "reguradar-backup-" in r.headers["content-disposition"]
    client.cookies.clear()
    assert client.get("/admin/backup", follow_redirects=False).status_code == 303


def test_first_run_guide_and_examples(client, settings):
    login(client, settings.admin_email, settings.admin_password)
    r = client.get("/search")
    assert "Get started" in r.text and "Load them now" in r.text
    # with fetching switched off (as in these tests) the starter route still answers without error
    r = client.post("/library/starter", data={"csrf": csrf(client), "back": "search"}, follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"].startswith("/search?msg=")


def test_reset_flag_clears_library_but_keeps_accounts(settings):
    from fastapi.testclient import TestClient
    from app.main import create_app
    from app import db
    from tests.fixtures import HTML_2022
    c = TestClient(create_app(settings))
    login(c, settings.admin_email, settings.admin_password)
    r = c.post("/library/add", data={"csrf": csrf(c)}, files={"file": ("g.html", HTML_2022.encode(), "text/html")}, follow_redirects=False)
    assert r.status_code == 303
    con = db.connect(settings.db_path)
    assert con.execute("SELECT COUNT(*) FROM documents").fetchone()[0] == 1
    (settings.data_dir / "reset-library").write_text("")
    create_app(settings)
    assert con.execute("SELECT COUNT(*) FROM documents").fetchone()[0] == 0
    assert con.execute("SELECT COUNT(*) FROM para_fts").fetchone()[0] == 0
    assert con.execute("SELECT COUNT(*) FROM users").fetchone()[0] >= 1
    assert not (settings.data_dir / "reset-library").exists()
