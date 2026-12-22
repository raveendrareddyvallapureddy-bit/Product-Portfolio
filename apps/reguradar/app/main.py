"""ReguRadar India web app."""
from __future__ import annotations

import json
import re
import secrets
import sqlite3
import threading
from datetime import date, datetime, timedelta
from pathlib import Path
from urllib.parse import quote
from zoneinfo import ZoneInfo

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse
from starlette.background import BackgroundTask
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from starlette.exceptions import HTTPException as StarletteHTTPException

from . import answer as answer_mod
from . import db, extract, ingest, search, temporal
from . import modules, obligations
from .textutil import HEADING_RE
from .config import Settings, load
from .llm import AnthropicLLM, LLMError
from .security import (CSRF_COOKIE, ROLES, SESSION_COOKIE, SESSION_DAYS, Limiter, Sessions, csrf_ok, hash_password,
                       new_token, password_problem, token_hash, verify_password)

HERE = Path(__file__).parent
IST = ZoneInfo("Asia/Kolkata")
EMAIL_RE = re.compile(r"^[^@\s]{1,64}@[^@\s]{1,190}\.[A-Za-z]{2,24}$")
KIND_LABEL = {"effective_from": "Starts to apply", "provision_from": "Provision starts", "repeals": "Repeals", "amends": "Amends"}


class Redirect(Exception):
    def __init__(self, url: str):
        self.url = url


def today() -> str:
    return datetime.now(IST).date().isoformat()


def valid_date(s: str | None, default: str | None = None) -> str | None:
    if s and re.fullmatch(r"\d{4}-\d{2}-\d{2}", s):
        try:
            date.fromisoformat(s)
            return s
        except ValueError:
            pass
    return default


def short_date(s: str | None) -> str:
    if not s:
        return "—"
    try:
        d = date.fromisoformat(s[:10])
    except ValueError:
        return s
    return f"{d.day} {d.strftime('%b %Y')}"


def nice_date(s: str | None) -> str:
    if not s:
        return "—"
    try:
        d = date.fromisoformat(s[:10])
    except ValueError:
        return s
    return f"{d.day} {d.strftime('%B %Y')}"


def create_app(settings: Settings | None = None, llm=None) -> FastAPI:
    S = settings or load()
    db.init(S.db_path)
    sessions = Sessions(S.secret_key)
    model = llm if llm is not None else (AnthropicLLM(S.anthropic_api_key, S.model) if S.model_ready else None)
    login_ip, login_email = Limiter(20, 900), Limiter(8, 900)
    request_ip = Limiter(5, 3600)
    ask_burst = Limiter(6, 60)
    shown_once: dict[int, tuple[str, str]] = {}  # admin id -> (sign-in link, email); kept out of URLs and logs

    app = FastAPI(title="ReguRadar India", docs_url=None, redoc_url=None, openapi_url=None)
    app.mount("/static", StaticFiles(directory=HERE / "static"), name="static")
    tpl = Jinja2Templates(directory=str(HERE / "templates"))
    tpl.env.filters["nice"] = nice_date
    tpl.env.filters["short"] = short_date
    tpl.env.globals["KIND_LABEL"] = KIND_LABEL

    def con():
        return db.connect(S.db_path)

    # ---------- bootstrap ----------
    c = con()
    if S.admin_email and S.admin_password:
        if not c.execute("SELECT 1 FROM users WHERE email=?", (S.admin_email,)).fetchone():
            c.execute("INSERT INTO users(email, name, role, pw_hash, status, created_at) VALUES (?,?,?,?,?,?)",
                      (S.admin_email, "Administrator", "admin", hash_password(S.admin_password), "active", db.now()))
            db.audit(c, None, "bootstrap_admin", S.admin_email)
    c.close()

    # ---------- library reset (data/reset-library) ----------
    # Dropping a file named reset-library into the data folder clears the library on the next start: documents,
    # paragraphs, links and fetch history. Accounts, sessions and usage are kept. The starter set then loads again.
    flag = S.data_dir / "reset-library"
    if flag.exists():
        c = con()
        try:
            c.execute("BEGIN")
            c.execute("DELETE FROM para_fts")
            c.execute("DELETE FROM links")
            c.execute("DELETE FROM paragraphs")
            c.execute("DELETE FROM documents")
            c.execute("DELETE FROM ingest_runs")
            db.audit(c, None, "library_reset", "data/reset-library")
            c.execute("COMMIT")
        finally:
            c.close()
        flag.unlink(missing_ok=True)
        print("library: cleared on request (data/reset-library)", flush=True)

    # ---------- starter set ----------
    starter_state = {"running": False}
    STARTER = json.loads((HERE.parent / "seeds" / "starter.json").read_text())

    def start_starter(user_id: int | None) -> bool:
        """Fetch the starter instructions in the background. False if a fetch is already running."""
        if starter_state["running"]:
            return False
        starter_state["running"] = True

        def run():
            cc = db.connect(S.db_path)
            try:
                for item in STARTER:
                    try:
                        r = ingest.ingest(cc, url=item["url"], user_id=user_id, raw_dir=S.raw_dir, llm=model, allow_fetch=S.allow_fetch)
                        obligations.build(cc, r.document_id)
                        print(f"starter: {item['title']}: {'already there' if r.duplicate else 'added'} ({r.paragraphs} paragraphs)", flush=True)
                    except Exception as e:  # each failure is also recorded in ingest_runs
                        print(f"starter: {item['title']}: failed: {e}", flush=True)
            finally:
                cc.close()
                starter_state["running"] = False

        threading.Thread(target=run, daemon=True).start()
        return True

    tpl.env.globals["starter_running"] = lambda: starter_state["running"]
    tpl.env.globals["STARTER"] = STARTER

    c = con()
    try:
        empty = not c.execute("SELECT 1 FROM documents LIMIT 1").fetchone() and not c.execute("SELECT 1 FROM ingest_runs LIMIT 1").fetchone()
        admin = c.execute("SELECT id FROM users WHERE role='admin' ORDER BY id LIMIT 1").fetchone()
    finally:
        c.close()
    if S.auto_starter and S.allow_fetch and empty:
        start_starter(admin["id"] if admin else None)

    # ---------- helpers ----------
    def current_user(request: Request, c):
        tok = sessions.read(request.cookies.get(SESSION_COOKIE))
        if not tok:
            return None
        u = c.execute("SELECT * FROM users WHERE id=?", (tok[0],)).fetchone()
        if not u or u["status"] != "active" or u["session_version"] != tok[1]:
            return None
        return u

    def need(request: Request, c, role: str = "viewer"):
        u = current_user(request, c)
        if not u:
            raise Redirect("/login?next=" + quote(request.url.path + (("?" + request.url.query) if request.url.query else "")))
        if ROLES.index(u["role"]) < ROLES.index(role):
            raise HTTPException(403, "Your account doesn't have access to this page.")
        return u

    async def form(request: Request) -> dict:
        f = await request.form()
        if not csrf_ok(request.cookies.get(CSRF_COOKIE), f.get("csrf")):
            raise HTTPException(400, "This form expired. Go back, reload the page and try again.")
        return f

    def render(request: Request, name: str, ctx: dict, status: int = 200, user=None):
        base = {"request": request, "user": user, "csrf": getattr(request.state, "csrf", ""), "today": today(),
                "model_ready": model is not None, "limit": S.daily_ask_limit}
        return tpl.TemplateResponse(request, name, {**base, **ctx}, status_code=status)

    def asks_left(c, u) -> int:
        limit = u["daily_limit"] if u["daily_limit"] is not None else S.daily_ask_limit
        row = c.execute("SELECT asks FROM usage WHERE user_id=? AND day=?", (u["id"], today())).fetchone()
        return max(0, limit - (row["asks"] if row else 0))

    def make_invite(c, user_id: int, base_url: str) -> str:
        token, h = new_token()
        c.execute("UPDATE invites SET used_at=? WHERE user_id=? AND used_at IS NULL", (db.now(), user_id))
        exp = (datetime.now(ZoneInfo("UTC")) + timedelta(days=7)).strftime("%Y-%m-%dT%H:%M:%SZ")
        c.execute("INSERT INTO invites(token_hash, user_id, expires_at) VALUES (?,?,?)", (h, user_id, exp))
        return base_url.rstrip("/") + "/invite/" + token

    def login_response(u, target: str):
        r = RedirectResponse(target, status_code=303)
        r.set_cookie(SESSION_COOKIE, sessions.issue(u["id"], u["session_version"]), max_age=SESSION_DAYS * 86400,
                     httponly=True, secure=S.secure_cookies, samesite="lax")
        return r

    def safe_next(n: str | None) -> str:
        return n if (n and n.startswith("/") and not n.startswith("//") and "\\" not in n) else "/today"

    # ---------- middleware and errors ----------
    @app.middleware("http")
    async def headers(request: Request, call_next):
        token = request.cookies.get(CSRF_COOKIE) or secrets.token_urlsafe(24)
        request.state.csrf = token
        response = await call_next(request)
        if not request.cookies.get(CSRF_COOKIE):
            response.set_cookie(CSRF_COOKIE, token, httponly=True, secure=S.secure_cookies, samesite="lax", max_age=86400 * 30)
        response.headers["Content-Security-Policy"] = (
            "default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline' https://fonts.googleapis.com; "
            "font-src https://fonts.gstatic.com; img-src 'self' data:; form-action 'self'; frame-ancestors 'none'; base-uri 'none'")
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Referrer-Policy"] = "same-origin"
        response.headers["Permissions-Policy"] = "camera=(), microphone=(), geolocation=()"
        if request.url.path.startswith(("/search", "/ask", "/doc", "/admin", "/review", "/library", "/changes", "/account", "/invite",
                                        "/today", "/briefing", "/compliance", "/tasks", "/gaps", "/copilot", "/drafts", "/audit")):
            response.headers["Cache-Control"] = "no-store"
        return response

    @app.exception_handler(Redirect)
    async def on_redirect(request: Request, exc: Redirect):
        return RedirectResponse(exc.url, status_code=303)

    @app.exception_handler(StarletteHTTPException)
    async def on_http(request: Request, exc: StarletteHTTPException):
        c = con()
        try:
            u = current_user(request, c)
        finally:
            c.close()
        msg = exc.detail if isinstance(exc.detail, str) and exc.status_code != 404 else "That page doesn't exist."
        return render(request, "error.html", {"code": exc.status_code, "message": msg}, status=exc.status_code, user=u)

    # ---------- public ----------
    @app.get("/healthz")
    def healthz():
        return JSONResponse({"ok": True})

    @app.get("/", response_class=HTMLResponse)
    def landing(request: Request):
        c = con()
        try:
            u = current_user(request, c)
            if u:
                return RedirectResponse("/today", status_code=303)
            n_docs = c.execute("SELECT COUNT(*) FROM documents WHERE status='active'").fetchone()[0]
            return render(request, "landing.html", {"n_docs": n_docs})
        finally:
            c.close()

    @app.post("/request-access", response_class=HTMLResponse)
    async def request_access(request: Request):
        f = await form(request)
        name, email = str(f.get("name", "")).strip()[:120], str(f.get("email", "")).strip().lower()[:200]
        org, role_title, reason = (str(f.get(k, "")).strip()[:300] for k in ("org", "role_title", "reason"))
        errors = []
        if len(name) < 2:
            errors.append("Add your name.")
        if not EMAIL_RE.match(email):
            errors.append("Add a work email address.")
        if not org:
            errors.append("Add your organisation.")
        if str(f.get("website", "")):  # hidden field humans leave empty
            errors.append("Something went wrong. Try again.")
        if not errors and not request_ip.hit(request.client.host if request.client else "?"):
            errors.append("Too many requests from this network. Try again in an hour.")
        c = con()
        try:
            if errors:
                n_docs = c.execute("SELECT COUNT(*) FROM documents WHERE status='active'").fetchone()[0]
                return render(request, "landing.html", {"n_docs": n_docs, "errors": errors, "form": dict(f)}, status=400)
            if not c.execute("SELECT 1 FROM access_requests WHERE email=? AND status='pending'", (email,)).fetchone():
                c.execute("INSERT INTO access_requests(name, email, org, role_title, reason, created_at) VALUES (?,?,?,?,?,?)",
                          (name, email, org, role_title, reason, db.now()))
                db.audit(c, None, "access_requested", email)
            return render(request, "requested.html", {"name": name})
        finally:
            c.close()

    @app.get("/login", response_class=HTMLResponse)
    def login_page(request: Request, next: str | None = None):
        return render(request, "login.html", {"next": safe_next(next)})

    @app.post("/login", response_class=HTMLResponse)
    async def login(request: Request):
        f = await form(request)
        email, pw = str(f.get("email", "")).strip().lower(), str(f.get("password", ""))
        target = safe_next(str(f.get("next", "")))
        ip = request.client.host if request.client else "?"
        if not login_ip.hit(ip) or not login_email.hit(email):
            return render(request, "login.html", {"next": target, "error": "Too many attempts. Wait 15 minutes and try again."}, status=429)
        c = con()
        try:
            u = c.execute("SELECT * FROM users WHERE email=?", (email,)).fetchone()
            if not verify_password(pw, u["pw_hash"] if u else None) or u["status"] != "active":
                db.audit(c, u["id"] if u else None, "login_failed", email)
                return render(request, "login.html", {"next": target, "error": "That email and password don't match an active account."}, status=401)
            c.execute("UPDATE users SET last_login=? WHERE id=?", (db.now(), u["id"]))
            login_email.clear(email)
            db.audit(c, u["id"], "login")
            return login_response(u, target)
        finally:
            c.close()

    @app.post("/logout")
    async def logout(request: Request):
        await form(request)
        r = RedirectResponse("/", status_code=303)
        r.delete_cookie(SESSION_COOKIE)
        return r

    @app.get("/invite/{token}", response_class=HTMLResponse)
    def invite_page(request: Request, token: str):
        c = con()
        try:
            row = c.execute("SELECT i.*, u.email, u.name FROM invites i JOIN users u ON u.id=i.user_id WHERE token_hash=?", (token_hash(token),)).fetchone()
            ok = row and not row["used_at"] and row["expires_at"] > db.now()
            return render(request, "invite.html", {"ok": ok, "row": row, "token": token}, status=200 if ok else 410)
        finally:
            c.close()

    @app.post("/invite/{token}", response_class=HTMLResponse)
    async def invite_set(request: Request, token: str):
        f = await form(request)
        pw, pw2 = str(f.get("password", "")), str(f.get("password2", ""))
        c = con()
        try:
            row = c.execute("SELECT i.*, u.email, u.name FROM invites i JOIN users u ON u.id=i.user_id WHERE token_hash=?", (token_hash(token),)).fetchone()
            if not row or row["used_at"] or row["expires_at"] <= db.now():
                return render(request, "invite.html", {"ok": False, "row": None, "token": token}, status=410)
            problem = password_problem(pw) or (None if pw == pw2 else "The two passwords don't match.")
            if problem:
                return render(request, "invite.html", {"ok": True, "row": row, "token": token, "error": problem}, status=400)
            c.execute("UPDATE users SET pw_hash=?, status='active', session_version=session_version+1 WHERE id=?", (hash_password(pw), row["user_id"]))
            c.execute("UPDATE invites SET used_at=? WHERE token_hash=?", (db.now(), token_hash(token)))
            db.audit(c, row["user_id"], "invite_accepted")
            u = c.execute("SELECT * FROM users WHERE id=?", (row["user_id"],)).fetchone()
            return login_response(u, "/search")
        finally:
            c.close()

    # ---------- signed in ----------
    @app.get("/account", response_class=HTMLResponse)
    def account(request: Request):
        c = con()
        try:
            u = need(request, c)
            return render(request, "account.html", {"left": asks_left(c, u)}, user=u)
        finally:
            c.close()

    @app.post("/account/password", response_class=HTMLResponse)
    async def change_password(request: Request):
        f = await form(request)
        c = con()
        try:
            u = need(request, c)
            cur, pw, pw2 = str(f.get("current", "")), str(f.get("password", "")), str(f.get("password2", ""))
            problem = (None if verify_password(cur, u["pw_hash"]) else "Your current password is wrong.") or password_problem(pw) \
                or (None if pw == pw2 else "The two passwords don't match.")
            if problem:
                return render(request, "account.html", {"left": asks_left(c, u), "error": problem}, status=400, user=u)
            c.execute("UPDATE users SET pw_hash=?, session_version=session_version+1 WHERE id=?", (hash_password(pw), u["id"]))
            db.audit(c, u["id"], "password_changed")
            u = c.execute("SELECT * FROM users WHERE id=?", (u["id"],)).fetchone()
            r = login_response(u, "/account?changed=1")
            return r
        finally:
            c.close()

    def search_ctx(c, u, q: str, on: str) -> dict:
        n_in_force = len(temporal.in_force(c, on))
        hits = search.search(c, q, on, limit=30) if q else []
        groups: dict[int, dict] = {}
        for h in hits:
            g = groups.setdefault(h["did"], {"did": h["did"], "title": h["title"], "kind": h["kind"], "hits": []})
            g["hits"].append(h)
        return {"q": q, "on": on, "groups": list(groups.values()), "n_hits": len(hits), "n_in_force": n_in_force,
                "left": asks_left(c, u), "searched": bool(q)}

    @app.get("/search", response_class=HTMLResponse)
    def search_page(request: Request, q: str = "", on: str | None = None, msg: str | None = None):
        c = con()
        try:
            u = need(request, c)
            ctx = search_ctx(c, u, q.strip()[:300], valid_date(on, today()))
            ctx["n_docs"] = c.execute("SELECT COUNT(*) FROM documents WHERE status='active'").fetchone()[0]
            ctx["failed"] = c.execute("SELECT message FROM ingest_runs WHERE outcome='failed' ORDER BY id DESC LIMIT 1").fetchone()
            ctx["n_review"] = c.execute("SELECT COUNT(*) FROM links WHERE status='proposed'").fetchone()[0]
            ctx["msg"] = msg
            return render(request, "search.html", ctx, user=u)
        finally:
            c.close()

    @app.post("/ask", response_class=HTMLResponse)
    async def ask(request: Request):
        f = await form(request)
        q = str(f.get("q", "")).strip()[:600]
        on = valid_date(str(f.get("on", "")), today())
        c = con()
        try:
            u = need(request, c)
            ctx = search_ctx(c, u, q, on)
            ctx["n_docs"] = c.execute("SELECT COUNT(*) FROM documents WHERE status='active'").fetchone()[0]
            if not q:
                ctx["ask_error"] = "Type a question first."
            elif model is None:
                ctx["ask_error"] = "Answers aren't switched on yet: the server has no model key. Search still works."
            elif ctx["left"] <= 0:
                ctx["ask_error"] = "You've used today's questions. The count resets at midnight India time; search still works."
            elif not ask_burst.hit(str(u["id"])):
                ctx["ask_error"] = "That's a lot of questions in a minute. Wait a moment and ask again."
            else:
                try:
                    a = answer_mod.answer(c, model, q, on)
                except LLMError as e:
                    ctx["ask_error"] = str(e)
                else:
                    if a["outcome"] != "gap":
                        c.execute("INSERT INTO usage(user_id, day, asks) VALUES (?,?,1) ON CONFLICT(user_id, day) DO UPDATE SET asks=asks+1", (u["id"], today()))
                    c.execute("INSERT INTO asks(user_id, at, on_date, question, outcome, sentences, dropped) VALUES (?,?,?,?,?,?,?)",
                              (u["id"], db.now(), on, answer_mod.redact(q)[0], a["outcome"], len(a["sentences"]), a["dropped"]))
                    ctx["answer"] = a
                    ctx["left"] = asks_left(c, u)
            return render(request, "search.html", ctx, user=u)
        finally:
            c.close()

    @app.get("/doc/{doc_id}", response_class=HTMLResponse)
    def doc_page(request: Request, doc_id: int, on: str | None = None, hl: str | None = None, p: int | None = None):
        c = con()
        try:
            u = need(request, c)
            d = c.execute("SELECT * FROM documents WHERE id=?", (doc_id,)).fetchone()
            if not d or (d["status"] != "active" and u["role"] == "viewer"):
                raise HTTPException(404)
            on = valid_date(on, today())
            st = temporal.status(c, doc_id, on)
            waiting = temporal.pending_provisions(c, on).get(doc_id, [])
            span = None
            if hl and re.fullmatch(r"\d+-\d+", hl):
                a, b = map(int, hl.split("-"))
                span = (a, b) if 0 <= a < b <= len(d["text"]) else None
            paras = []
            for row in c.execute("SELECT * FROM paragraphs WHERE document_id=? ORDER BY seq", (doc_id,)):
                text = d["text"][row["start"]:row["end"]]
                parts = [("", text)]
                if span and span[0] < row["end"] and span[1] > row["start"]:
                    a, b = max(span[0], row["start"]) - row["start"], min(span[1], row["end"]) - row["start"]
                    parts = [("", text[:a]), ("mark", text[a:b]), ("", text[b:])]
                paras.append({"id": row["id"], "label": row["label"], "parts": parts, "start": row["start"], "end": row["end"],
                              "is_heading": row["label"] is None and (bool(HEADING_RE.match(text)) or (
                                  len(text.split()) <= 12 and not text.rstrip().endswith((".", ";", ",", ":")))),
                              "waits": temporal.label_waiting(row["label"], waiting)})
            links = c.execute(
                """SELECT l.*, f.title AS from_title, t.title AS to_title FROM links l JOIN documents f ON f.id=l.from_doc
                   LEFT JOIN documents t ON t.id=l.to_doc WHERE (l.from_doc=? OR l.to_doc=?) AND l.status!='rejected'
                   ORDER BY l.status, l.on_date""", (doc_id, doc_id)).fetchall()
            return render(request, "doc.html", {"d": d, "on": on, "st": st, "timeline": temporal.timeline(c, doc_id),
                                                "paras": paras, "links": links, "target": p}, user=u)
        finally:
            c.close()

    @app.post("/doc/{doc_id}/edit")
    async def doc_edit(request: Request, doc_id: int):
        f = await form(request)
        c = con()
        try:
            u = need(request, c, "analyst")
            d = c.execute("SELECT * FROM documents WHERE id=?", (doc_id,)).fetchone()
            if not d:
                raise HTTPException(404)
            title = str(f.get("title", "")).strip()[:240] or d["title"]
            kind = str(f.get("kind", "")).strip()[:40] or d["kind"]
            issued = valid_date(str(f.get("issued_on", "")), d["issued_on"])
            status = "hidden" if f.get("status") == "hidden" else "active"
            eff = d["effective_from"]
            if not c.execute("SELECT 1 FROM links WHERE from_doc=? AND kind='effective_from' AND status='approved'", (doc_id,)).fetchone():
                eff = issued
            c.execute("UPDATE documents SET title=?, kind=?, issued_on=?, effective_from=?, status=? WHERE id=?", (title, kind, issued, eff, status, doc_id))
            c.execute("UPDATE para_fts SET title=? WHERE rowid IN (SELECT id FROM paragraphs WHERE document_id=?)", (title, doc_id))
            db.audit(c, u["id"], "document_edited", f"{doc_id}: {title} {issued} {status}")
            return RedirectResponse(f"/doc/{doc_id}?saved=1", status_code=303)
        finally:
            c.close()

    @app.post("/doc/{doc_id}/rerun")
    async def doc_rerun(request: Request, doc_id: int):
        await form(request)
        c = con()
        try:
            u = need(request, c, "analyst")
            if not c.execute("SELECT 1 FROM documents WHERE id=?", (doc_id,)).fetchone():
                raise HTTPException(404)
            n = extract.propose_rules(c, doc_id)
            note = ""
            if model is not None:
                try:
                    n += extract.propose_model(c, doc_id, model)
                except LLMError as e:
                    note = str(e)
            extract.resolve_targets(c)
            db.audit(c, u["id"], "rerun_extraction", f"{doc_id}: {n} new")
            return RedirectResponse(f"/review?doc={doc_id}&new={n}" + (f"&note={quote(note)}" if note else ""), status_code=303)
        finally:
            c.close()

    @app.get("/changes", response_class=HTMLResponse)
    def changes(request: Request, frm: str | None = None, to: str | None = None):
        c = con()
        try:
            u = need(request, c)
            to = valid_date(to, today())
            frm = valid_date(frm, (date.fromisoformat(to) - timedelta(days=180)).isoformat())
            if frm > to:
                frm, to = to, frm
            return render(request, "changes.html", {"frm": frm, "to": to, "ch": temporal.changes(c, frm, to)}, user=u)
        finally:
            c.close()

    @app.get("/library", response_class=HTMLResponse)
    def library(request: Request, msg: str | None = None, err: str | None = None, doc: int | None = None):
        c = con()
        try:
            u = need(request, c)
            t = today()
            docs = []
            for d in c.execute("SELECT d.*, (SELECT COUNT(*) FROM paragraphs p WHERE p.document_id=d.id) AS n_paras,"
                               " (SELECT COUNT(*) FROM links l WHERE l.from_doc=d.id AND l.status='proposed') AS n_prop"
                               " FROM documents d ORDER BY COALESCE(d.issued_on, '9999') DESC"):
                if d["status"] != "active" and u["role"] == "viewer":
                    continue
                docs.append({"d": d, "st": temporal.status(c, d["id"], t)})
            runs = c.execute("SELECT * FROM ingest_runs ORDER BY id DESC LIMIT 12").fetchall() if u["role"] != "viewer" else []
            starter = STARTER
            return render(request, "library.html", {"docs": docs, "runs": runs, "msg": msg, "err": err, "new_doc": doc,
                                                    "starter": starter, "allow_fetch": S.allow_fetch}, user=u)
        finally:
            c.close()

    @app.post("/library/add")
    async def library_add(request: Request):
        f = await form(request)
        c = con()
        try:
            u = need(request, c, "analyst")
            url = str(f.get("url", "")).strip()
            up = f.get("file")
            upload = None
            if up is not None and getattr(up, "filename", ""):
                data = await up.read(ingest.MAX_BYTES + 1)
                upload = (up.filename, data)
            try:
                r = ingest.ingest(c, url=url or None if not upload else None, upload=upload, user_id=u["id"], raw_dir=S.raw_dir,
                                  llm=model, allow_fetch=S.allow_fetch)
            except ingest.IngestError as e:
                return RedirectResponse("/library?err=" + quote(str(e)), status_code=303)
            obligations.build(c, r.document_id)
            msg = (f"Already in the library: {r.title}" if r.duplicate else
                   f"Added {r.title}: {r.paragraphs} paragraphs, {r.proposals} links waiting for review." + (" " + " ".join(r.notes) if r.notes else ""))
            return RedirectResponse(f"/library?doc={r.document_id}&msg=" + quote(msg), status_code=303)
        finally:
            c.close()

    @app.post("/library/starter")
    async def library_starter(request: Request):
        f = await form(request)
        c = con()
        try:
            u = need(request, c, "admin")
        finally:
            c.close()
        started = start_starter(u["id"])
        back = "/search" if str(f.get("back", "")) == "search" else "/library"
        msg = ("Fetching the starter set from rbi.org.in. It takes about a minute; this page refreshes by itself."
               if started else "The starter set is already being fetched.")
        return RedirectResponse(f"{back}?msg=" + quote(msg), status_code=303)

    @app.get("/review", response_class=HTMLResponse)
    def review(request: Request, doc: int | None = None, new: int | None = None, note: str | None = None, err: str | None = None):
        c = con()
        try:
            u = need(request, c, "analyst")
            where, args = "l.status='proposed'", []
            if doc:
                where += " AND l.from_doc=?"
                args.append(doc)
            rows = c.execute(f"""SELECT l.*, f.title AS from_title, f.text AS from_text, t.title AS to_title FROM links l
                                 JOIN documents f ON f.id=l.from_doc LEFT JOIN documents t ON t.id=l.to_doc
                                 WHERE {where} ORDER BY l.from_doc, l.kind, l.id""", args).fetchall()
            items = []
            for r in rows:
                ev = r["from_text"][r["evidence_start"]:r["evidence_end"]] if r["evidence_start"] is not None else ""
                items.append({"l": r, "evidence": ev[:900]})
            recent = c.execute("""SELECT l.*, f.title AS from_title, t.title AS to_title, u.name AS reviewer FROM links l
                                  JOIN documents f ON f.id=l.from_doc LEFT JOIN documents t ON t.id=l.to_doc
                                  LEFT JOIN users u ON u.id=l.reviewed_by WHERE l.status!='proposed'
                                  ORDER BY l.reviewed_at DESC LIMIT 15""").fetchall()
            docs = c.execute("SELECT id, title, issued_on FROM documents ORDER BY title").fetchall()
            return render(request, "review.html", {"items": items, "recent": recent, "docs": docs, "doc": doc, "new": new,
                                                   "note": note, "err": err}, user=u)
        finally:
            c.close()

    @app.post("/review/{link_id}")
    async def review_decide(request: Request, link_id: int):
        f = await form(request)
        c = con()
        try:
            u = need(request, c, "analyst")
            back = "/review" + (f"?doc={int(f['doc'])}" if str(f.get("doc", "")).isdigit() else "")
            try:
                if f.get("action") == "approve":
                    to_doc = int(f["to_doc"]) if str(f.get("to_doc", "")).isdigit() else None
                    extract.approve(c, link_id, u["id"], on_date=valid_date(str(f.get("on_date", ""))), to_doc=to_doc)
                    obligations.on_link_approved(c, link_id)
                    db.audit(c, u["id"], "link_approved", str(link_id))
                else:
                    extract.reject(c, link_id, u["id"], str(f.get("note", "")))
                    db.audit(c, u["id"], "link_rejected", str(link_id))
            except ValueError as e:
                return RedirectResponse(back + ("&" if "?" in back else "?") + "err=" + quote(str(e)), status_code=303)
            return RedirectResponse(back, status_code=303)
        finally:
            c.close()

    @app.post("/review-new")
    async def review_new(request: Request):
        f = await form(request)
        c = con()
        try:
            u = need(request, c, "analyst")
            kind = str(f.get("kind", ""))
            frm = int(f["from_doc"]) if str(f.get("from_doc", "")).isdigit() else None
            to = int(f["to_doc"]) if str(f.get("to_doc", "")).isdigit() else None
            on = valid_date(str(f.get("on_date", "")))
            label = str(f.get("para_label", "")).strip()[:20] or None
            err = None
            if kind not in KIND_LABEL or not frm:
                err = "Choose the kind of link and the instruction it starts from."
            elif kind in ("repeals", "amends") and not to:
                err = "Choose the instruction that is repealed or amended."
            elif kind == "provision_from" and not label:
                err = "Give the paragraph number of the provision."
            elif not on:
                err = "Give the date the link takes effect."
            if err:
                return RedirectResponse("/review?err=" + quote(err), status_code=303)
            cur = c.execute("INSERT INTO links(kind, from_doc, to_doc, para_label, on_date, source, status, note, created_at)"
                            " VALUES (?,?,?,?,?,'analyst','proposed',?,?)", (kind, frm, to, label, on, str(f.get("note", ""))[:500] or None, db.now()))
            extract.approve(c, cur.lastrowid, u["id"])
            obligations.on_link_approved(c, cur.lastrowid)
            db.audit(c, u["id"], "link_added", f"{kind} {frm}->{to} {on}")
            return RedirectResponse("/review", status_code=303)
        finally:
            c.close()

    # ---------- admin ----------
    @app.get("/admin", response_class=HTMLResponse)
    def admin(request: Request):
        c = con()
        try:
            u = need(request, c, "admin")
            invite, for_email = shown_once.pop(u["id"], (None, None))
            reqs = c.execute("SELECT * FROM access_requests WHERE status='pending' ORDER BY id").fetchall()
            users = c.execute("SELECT * FROM users ORDER BY status, role DESC, name").fetchall()
            week = (datetime.now(IST).date() - timedelta(days=6)).isoformat()
            usage = c.execute("SELECT u.name, u.email, SUM(g.asks) AS n FROM usage g JOIN users u ON u.id=g.user_id WHERE g.day>=? GROUP BY u.id ORDER BY n DESC", (week,)).fetchall()
            audit = c.execute("SELECT a.*, u.name FROM audit a LEFT JOIN users u ON u.id=a.user_id ORDER BY a.id DESC LIMIT 30").fetchall()
            mailto = None
            if invite and for_email:
                body = ("Hello,\n\nYour access to ReguRadar India is approved. Set your password here; the link works once, "
                        f"for seven days:\n{invite}\n\nRaveendra")
                mailto = f"mailto:{quote(for_email)}?subject={quote('Your access to ReguRadar India')}&body={quote(body)}"
            return render(request, "admin.html", {"reqs": reqs, "users": users, "usage": usage, "audit": audit,
                                                  "invite": invite, "for_email": for_email, "mailto": mailto}, user=u)
        finally:
            c.close()

    @app.get("/admin/backup")
    def admin_backup(request: Request):
        c = con()
        try:
            u = need(request, c, "admin")
            tmp = S.data_dir / f"download-{secrets.token_hex(6)}.db"
            dst = sqlite3.connect(tmp)
            try:
                c.backup(dst)  # a consistent copy, even while people are using the app
            finally:
                dst.close()
            db.audit(c, u["id"], "backup_downloaded")
        finally:
            c.close()
        return FileResponse(tmp, filename=f"reguradar-backup-{today()}.db", media_type="application/octet-stream",
                            background=BackgroundTask(lambda: tmp.unlink(missing_ok=True)))

    def base_url(request: Request) -> str:
        return str(request.base_url)

    @app.post("/admin/requests/{rid}")
    async def admin_request(request: Request, rid: int):
        f = await form(request)
        c = con()
        try:
            u = need(request, c, "admin")
            r = c.execute("SELECT * FROM access_requests WHERE id=? AND status='pending'", (rid,)).fetchone()
            if not r:
                raise HTTPException(404)
            if f.get("action") == "decline":
                c.execute("UPDATE access_requests SET status='declined', decided_by=?, decided_at=? WHERE id=?", (u["id"], db.now(), rid))
                db.audit(c, u["id"], "request_declined", r["email"])
                return RedirectResponse("/admin", status_code=303)
            role = f.get("role") if f.get("role") in ROLES else "viewer"
            existing = c.execute("SELECT * FROM users WHERE email=?", (r["email"],)).fetchone()
            if existing:
                uid = existing["id"]
                c.execute("UPDATE users SET role=?, status=CASE WHEN status='disabled' THEN 'invited' ELSE status END WHERE id=?", (role, uid))
            else:
                uid = c.execute("INSERT INTO users(email, name, org, role, status, created_at) VALUES (?,?,?,?, 'invited', ?)",
                                (r["email"], r["name"], r["org"], role, db.now())).lastrowid
            c.execute("UPDATE access_requests SET status='approved', decided_by=?, decided_at=? WHERE id=?", (u["id"], db.now(), rid))
            link = make_invite(c, uid, base_url(request))
            db.audit(c, u["id"], "request_approved", f"{r['email']} as {role}")
            shown_once[u["id"]] = (link, r["email"])
            return RedirectResponse("/admin", status_code=303)
        finally:
            c.close()

    @app.post("/admin/users")
    async def admin_add_user(request: Request):
        f = await form(request)
        c = con()
        try:
            u = need(request, c, "admin")
            email, name = str(f.get("email", "")).strip().lower(), str(f.get("name", "")).strip()[:120]
            role = f.get("role") if f.get("role") in ROLES else "viewer"
            if not EMAIL_RE.match(email) or len(name) < 2:
                return RedirectResponse("/admin", status_code=303)
            row = c.execute("SELECT id FROM users WHERE email=?", (email,)).fetchone()
            uid = row["id"] if row else c.execute("INSERT INTO users(email, name, org, role, status, created_at) VALUES (?,?,?,?,'invited',?)",
                                                  (email, name, str(f.get("org", "")).strip()[:200], role, db.now())).lastrowid
            link = make_invite(c, uid, base_url(request))
            db.audit(c, u["id"], "user_invited", f"{email} as {role}")
            shown_once[u["id"]] = (link, email)
            return RedirectResponse("/admin", status_code=303)
        finally:
            c.close()

    @app.post("/admin/users/{uid}")
    async def admin_user(request: Request, uid: int):
        f = await form(request)
        c = con()
        try:
            u = need(request, c, "admin")
            t = c.execute("SELECT * FROM users WHERE id=?", (uid,)).fetchone()
            if not t:
                raise HTTPException(404)
            if f.get("action") == "invite":
                link = make_invite(c, uid, base_url(request))
                db.audit(c, u["id"], "invite_reissued", t["email"])
                shown_once[u["id"]] = (link, t["email"])
                return RedirectResponse("/admin", status_code=303)
            role = f.get("role") if f.get("role") in ROLES else t["role"]
            status = f.get("status") if f.get("status") in ("active", "disabled", "invited") else t["status"]
            if uid == u["id"] and (role != "admin" or status != "active"):
                return RedirectResponse("/admin", status_code=303)  # don't lock yourself out
            if status == "active" and not t["pw_hash"]:
                status = "invited"
            lim = str(f.get("daily_limit", "")).strip()
            limit = int(lim) if lim.isdigit() else None
            c.execute("UPDATE users SET role=?, status=?, daily_limit=?, session_version=session_version+? WHERE id=?",
                      (role, status, limit, 1 if status != t["status"] or role != t["role"] else 0, uid))
            db.audit(c, u["id"], "user_updated", f"{t['email']}: {role} {status} {limit}")
            return RedirectResponse("/admin", status_code=303)
        finally:
            c.close()

    # ---------- compliance modules ----------
    from types import SimpleNamespace
    modules.register(app, SimpleNamespace(S=S, con=con, need=need, form=form, render=render, model=model, tpl=tpl,
                                          asks_left=asks_left, ask_burst=ask_burst))

    return app


app = create_app() if __name__ != "__main__" and not __import__("os").environ.get("REGURADAR_NO_AUTOAPP") else None
