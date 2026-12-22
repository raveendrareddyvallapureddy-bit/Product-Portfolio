"""Routes for the compliance modules: Today, Daily Briefing, Compliance register and tasks, Gap check, Copilot,
Drafts and the audit trail. Registered by main.create_app with its helpers (auth, CSRF, rendering)."""
from __future__ import annotations

import csv
import io
import json
import threading
import time
from datetime import date, timedelta
from urllib.parse import quote

from fastapi import HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response

from . import answer as answer_mod
from . import auditlog, briefing, db, docgen, gaps, ingest, obligations as O, search, temporal
from .llm import LLMError

EDIT = "analyst"


def register(app, h) -> None:
    S, con, need, form, render, model = h.S, h.con, h.need, h.form, h.render, h.model

    def today() -> str:
        return date.today().isoformat()

    def users(c):
        return c.execute("SELECT id, name, email FROM users WHERE status='active' ORDER BY name").fetchall()

    def back(url: str, msg: str | None = None, err: str | None = None) -> RedirectResponse:
        q = "&" if "?" in url else "?"
        if msg:
            url += q + "msg=" + quote(msg)
        elif err:
            url += q + "err=" + quote(err)
        return RedirectResponse(url, status_code=303)

    def as_int(v) -> int | None:
        return int(v) if str(v or "").isdigit() else None

    def active_docs(c):
        return c.execute("SELECT id, title, COALESCE(effective_from, issued_on) AS start FROM documents WHERE status='active' ORDER BY title").fetchall()

    # ---------- background: audit sealing every minute, RBI feeds every 4 hours ----------
    def housekeeping():
        last_feed = 0.0
        time.sleep(5)
        while True:
            c = con()
            try:
                auditlog.seal(c)
                if S.allow_fetch and time.time() - last_feed > 4 * 3600:
                    last_feed = time.time()
                    res = briefing.fetch_all(c)
                    print("briefing: " + "; ".join(f"{k} {v[0]} ({v[2]} new)" for k, v in res.items()), flush=True)
                O.ensure(c)
            except Exception as e:  # keep the loop alive; the next round retries
                print(f"housekeeping: {e.__class__.__name__}: {e}", flush=True)
            finally:
                c.close()
            time.sleep(60)

    if S.auto_starter:
        threading.Thread(target=housekeeping, daemon=True).start()

    # ---------- Today ----------
    @app.get("/today", response_class=HTMLResponse)
    def today_page(request: Request):
        c = con()
        try:
            u = need(request, c)
            O.ensure(c)
            t = today()
            soon = (date.today() + timedelta(days=30)).isoformat()
            mine = c.execute("""SELECT o.*, d.title AS doc_title FROM obligations o JOIN documents d ON d.id=o.document_id
                                WHERE o.owner_id=? AND o.status IN ('open','in_progress') AND o.applies!='no'
                                ORDER BY CASE WHEN o.due_on IS NULL THEN 1 ELSE 0 END, o.due_on LIMIT 12""", (u["id"],)).fetchall()
            tasks = c.execute("""SELECT * FROM tasks WHERE status='open' AND (owner_id=? OR owner_id IS NULL)
                                 ORDER BY CASE WHEN due_on IS NULL THEN 1 ELSE 0 END, due_on, id DESC LIMIT 10""", (u["id"],)).fetchall()
            alerts = c.execute("""SELECT * FROM feed_items WHERE status='new' AND severity IN ('critical','high')
                                  ORDER BY CASE severity WHEN 'critical' THEN 0 ELSE 1 END, published DESC LIMIT 6""").fetchall()
            upcoming = c.execute("""SELECT l.on_date, l.para_label, d.id, d.title FROM links l JOIN documents d ON d.id=l.from_doc
                                    WHERE l.kind='provision_from' AND l.status='approved' AND l.on_date >= ?
                                    UNION ALL SELECT COALESCE(effective_from, issued_on), NULL, id, title FROM documents
                                    WHERE status='active' AND COALESCE(effective_from, issued_on) >= ?
                                    ORDER BY 1 LIMIT 8""", (t, t)).fetchall()
            due_soon = c.execute("""SELECT COUNT(*) FROM obligations WHERE due_on BETWEEN ? AND ? AND status IN ('open','in_progress')
                                    AND applies!='no'""", (t, soon)).fetchone()[0]
            recheck = c.execute("SELECT COUNT(*) FROM obligations WHERE recheck IS NOT NULL").fetchone()[0]
            n_review = c.execute("SELECT COUNT(*) FROM links WHERE status='proposed'").fetchone()[0]
            n_docs = c.execute("SELECT COUNT(*) FROM documents WHERE status='active'").fetchone()[0]
            return render(request, "today.html", {"st": O.stats(c), "mine": mine, "tasks": tasks, "alerts": alerts,
                                                  "upcoming": upcoming, "due_soon": due_soon, "recheck": recheck,
                                                  "n_review": n_review, "n_docs": n_docs, "SEV": briefing.SEVERITY_LABEL}, user=u)
        finally:
            c.close()

    # ---------- Daily Briefing ----------
    @app.get("/briefing", response_class=HTMLResponse)
    def briefing_page(request: Request, show: str = "relevant", msg: str | None = None, err: str | None = None):
        c = con()
        try:
            u = need(request, c)
            where = {"relevant": "f.relevant=1 AND f.status!='dismissed'", "important": "f.severity IN ('critical','high') AND f.status!='dismissed'",
                     "all": "f.status!='dismissed'", "dismissed": "f.status='dismissed'"}.get(show, "f.relevant=1 AND f.status!='dismissed'")
            rows = c.execute(f"""SELECT f.*, d.title AS doc_title FROM feed_items f LEFT JOIN documents d ON d.id=f.document_id
                                 WHERE {where} ORDER BY COALESCE(f.published, f.fetched_at) DESC LIMIT 150""").fetchall()
            days: dict[str, list] = {}
            for r in rows:
                it = dict(r)
                it["leader"] = json.loads(r["leader_summary"]) if r["leader_summary"] else None
                days.setdefault((r["published"] or r["fetched_at"])[:10], []).append(it)
            counts = {k: c.execute(f"SELECT COUNT(*) FROM feed_items WHERE {w}").fetchone()[0] for k, w in
                      (("relevant", "relevant=1 AND status!='dismissed'"), ("important", "severity IN ('critical','high') AND status!='dismissed'"),
                       ("all", "status!='dismissed'"), ("dismissed", "status='dismissed'"))}
            return render(request, "briefing.html", {"days": days, "show": show, "counts": counts, "runs": briefing.last_runs(c),
                                                     "prof": briefing.profile(c), "FEED": briefing.FEED_LABEL, "SEV": briefing.SEVERITY_LABEL,
                                                     "msg": msg, "err": err, "allow_fetch": S.allow_fetch}, user=u)
        finally:
            c.close()

    @app.post("/briefing/check")
    async def briefing_check(request: Request):
        await form(request)
        c = con()
        try:
            u = need(request, c, EDIT)
            if not S.allow_fetch:
                return back("/briefing", err="Fetching from RBI is switched off on this server.")
            res = briefing.fetch_all(c, timeout=25)
            db.audit(c, u["id"], "briefing_checked", json.dumps({k: v[0] for k, v in res.items()}))
            failed = [f"{briefing.FEED_LABEL[k]}s: {v[1]}" for k, v in res.items() if v[0] != "ok"]
            new = sum(v[2] for v in res.values())
            if failed and not new:
                return back("/briefing", err="Couldn't read RBI's feed. " + " ".join(failed))
            return back("/briefing", msg=f"Checked RBI just now: {new} new item{'' if new == 1 else 's'}.")
        finally:
            c.close()

    @app.get("/briefing/profile", response_class=HTMLResponse)
    def profile_page(request: Request, msg: str | None = None):
        c = con()
        try:
            u = need(request, c, "admin")
            return render(request, "profile.html", {"prof": briefing.profile(c), "ENTITIES": briefing.ENTITIES,
                                                   "PRODUCTS": briefing.PRODUCTS, "msg": msg}, user=u)
        finally:
            c.close()

    @app.post("/briefing/profile")
    async def profile_save(request: Request):
        f = await form(request)
        c = con()
        try:
            u = need(request, c, "admin")
            watch = [w for w in str(f.get("watch", "")).replace("\r", "").replace(",", "\n").split("\n")]
            briefing.save_profile(c, str(f.get("entity", "")), f.getlist("products"), watch, u["id"])
            db.audit(c, u["id"], "profile_saved", str(f.get("entity", "")))
            return back("/briefing/profile", msg="Saved. Every briefing item has been re-rated against the new profile.")
        finally:
            c.close()

    @app.post("/briefing/{item_id}")
    async def briefing_act(request: Request, item_id: int):
        f = await form(request)
        c = con()
        try:
            u = need(request, c, EDIT)
            it = c.execute("SELECT * FROM feed_items WHERE id=?", (item_id,)).fetchone()
            if not it:
                raise HTTPException(404)
            action = str(f.get("action", ""))
            ret = "/briefing?show=" + quote(str(f.get("show", "relevant")))
            if action == "dismiss":
                c.execute("UPDATE feed_items SET status='dismissed', acted_by=?, acted_at=? WHERE id=?", (u["id"], db.now(), item_id))
                db.audit(c, u["id"], "briefing_dismissed", it["title"][:200])
                return back(ret)
            if action == "restore":
                c.execute("UPDATE feed_items SET status=CASE WHEN document_id IS NULL THEN 'new' ELSE 'added' END WHERE id=?", (item_id,))
                return back(ret)
            if action == "task":
                c.execute("INSERT INTO tasks(title, source, source_id, owner_id, due_on, created_by, created_at) VALUES (?,?,?,?,?,?,?)",
                          (f"Assess: {it['title'][:240]}", "briefing", item_id, as_int(f.get("owner")) or u["id"],
                           (date.today() + timedelta(days=7)).isoformat(), u["id"], db.now()))
                db.audit(c, u["id"], "task_created", f"briefing {item_id}")
                return back(ret, msg="Task created: assess this item within 7 days.")
            if action == "add":
                if it["feed"] != "notifications":
                    return back(ret, err="Only notifications can be added to the library; this is a press release.")
                try:
                    r = ingest.ingest(c, url=it["link"], user_id=u["id"], raw_dir=S.raw_dir, llm=model, allow_fetch=S.allow_fetch)
                except ingest.IngestError as e:
                    return back(ret, err=str(e))
                c.execute("UPDATE feed_items SET status='added', document_id=?, acted_by=?, acted_at=? WHERE id=?",
                          (r.document_id, u["id"], db.now(), item_id))
                O.build(c, r.document_id)
                n = c.execute("SELECT COUNT(*) FROM obligations WHERE document_id=?", (r.document_id,)).fetchone()[0]
                return back(ret, msg=f"Added to the library: {r.paragraphs} paragraphs, {n} obligations in the register, "
                                     f"{r.proposals} dates or links to review.")
            if action == "summary":
                if model is None:
                    return back(ret, err="Leader summaries need an Anthropic API key on the server.")
                if not it["document_id"]:
                    return back(ret, err="Add the item to the library first, so the summary can cite its paragraphs.")
                try:
                    s = briefing.leader_summary(c, model, it["document_id"])
                except LLMError as e:
                    return back(ret, err=str(e))
                if not s["sentences"]:
                    return back(ret, err="No summary could be written with citations; read the instruction instead.")
                c.execute("UPDATE feed_items SET leader_summary=? WHERE id=?", (briefing.dumps(s), item_id))
                db.audit(c, u["id"], "leader_summary", it["title"][:200])
                return back(ret)
            raise HTTPException(400, "Unknown action.")
        finally:
            c.close()

    # ---------- Compliance ----------
    @app.get("/compliance", response_class=HTMLResponse)
    def compliance(request: Request, msg: str | None = None):
        c = con()
        try:
            u = need(request, c)
            O.ensure(c)
            t = today()
            live = temporal.in_force(c, t)
            rows = []
            for d in active_docs(c):
                st = O.stats(c, d["id"])
                if st["total"]:
                    rows.append({"d": d, "st": st, "live": d["id"] in live, "status": temporal.status(c, d["id"], t)})
            overdue = c.execute("""SELECT o.*, d.title AS doc_title, us.name AS owner FROM obligations o JOIN documents d ON d.id=o.document_id
                                   LEFT JOIN users us ON us.id=o.owner_id WHERE o.due_on < ? AND o.status IN ('open','in_progress')
                                   AND o.applies!='no' ORDER BY o.due_on LIMIT 20""", (t,)).fetchall()
            recheck = c.execute("""SELECT o.*, d.title AS doc_title FROM obligations o JOIN documents d ON d.id=o.document_id
                                   WHERE o.recheck IS NOT NULL ORDER BY o.id LIMIT 20""").fetchall()
            tasks = c.execute("""SELECT t.*, us.name AS owner FROM tasks t LEFT JOIN users us ON us.id=t.owner_id
                                 WHERE t.status='open' ORDER BY CASE WHEN t.due_on IS NULL THEN 1 ELSE 0 END, t.due_on LIMIT 15""").fetchall()
            return render(request, "compliance.html", {"st": O.stats(c), "rows": rows, "overdue": overdue, "recheck": recheck,
                                                      "tasks": tasks, "msg": msg}, user=u)
        finally:
            c.close()

    def register_rows(c, doc, status, owner, kind, q, recheck, limit=400):
        where, args = ["1=1"], []
        if doc:
            where.append("o.document_id=?"); args.append(doc)
        if status in O.STATUS_LABEL:
            where.append("o.status=?"); args.append(status)
        if status == "overdue":
            where.append("o.due_on < ? AND o.status IN ('open','in_progress') AND o.applies!='no'"); args.append(today())
        if owner == "none":
            where.append("o.owner_id IS NULL")
        elif isinstance(owner, int) or str(owner).isdigit():
            where.append("o.owner_id=?"); args.append(int(owner))
        if kind in O.KINDS:
            where.append("o.kind=?"); args.append(kind)
        if recheck:
            where.append("o.recheck IS NOT NULL")
        if q:
            where.append("(o.text LIKE ? OR o.label LIKE ? OR o.evidence LIKE ?)"); args += [f"%{q}%"] * 3
        return c.execute(f"""SELECT o.*, d.title AS doc_title, us.name AS owner FROM obligations o JOIN documents d ON d.id=o.document_id
                             LEFT JOIN users us ON us.id=o.owner_id WHERE {' AND '.join(where)}
                             ORDER BY o.document_id, o.id LIMIT {int(limit)}""", args).fetchall()

    @app.get("/compliance/register", response_class=HTMLResponse)
    def register_page(request: Request, doc: int | None = None, status: str = "", owner: str = "", kind: str = "", q: str = "",
                      recheck: int = 0, msg: str | None = None):
        c = con()
        try:
            u = need(request, c)
            O.ensure(c)
            rows = register_rows(c, doc, status, u["id"] if owner == "me" else owner, kind, q.strip()[:100], recheck)
            return render(request, "register.html", {"rows": rows, "docs": active_docs(c), "people": users(c), "doc": doc,
                                                    "status": status, "owner": owner, "kind": kind, "q": q, "recheck": recheck,
                                                    "KINDS": O.KINDS, "STATUS": O.STATUS_LABEL, "APPLIES": O.APPLIES_LABEL,
                                                    "msg": msg, "today": today(), "link": O.paragraph_link,
                                                    "st": O.stats(c, doc) if doc else O.stats(c)}, user=u)
        finally:
            c.close()

    @app.post("/compliance/o/{oid}")
    async def obligation_save(request: Request, oid: int):
        f = await form(request)
        c = con()
        try:
            u = need(request, c, EDIT)
            o = c.execute("SELECT * FROM obligations WHERE id=?", (oid,)).fetchone()
            if not o:
                raise HTTPException(404)
            applies = str(f.get("applies", o["applies"]))
            status = str(f.get("status", o["status"]))
            if applies not in O.APPLIES_LABEL or status not in O.STATUS_LABEL:
                raise HTTPException(400, "Choose a valid status.")
            if applies == "no":
                status = "not_applicable"
            due = str(f.get("due_on", "") or "")[:10] or None
            if due:
                try:
                    date.fromisoformat(due)
                except ValueError:
                    due = o["due_on"]
            evidence = str(f.get("evidence", "") or "").strip()[:1000] or None
            ret = str(f.get("ret", "/compliance/register"))
            ret = ret if ret.startswith(("/compliance", "/today")) and not ret.startswith("//") else "/compliance/register"
            if status == "compliant" and not evidence:
                return back(ret, err=f"Para {o['label']}: add evidence (a document name, link or note) before marking it compliant.")
            recheck = None if f.get("clear_recheck") else o["recheck"]
            c.execute("""UPDATE obligations SET applies=?, status=?, owner_id=?, due_on=?, evidence=?, note=?, recheck=?,
                         reviewed_at=?, reviewed_by=? WHERE id=?""",
                      (applies, status, as_int(f.get("owner_id")), due, evidence, (str(f.get("note", "")).strip()[:600] or None),
                       recheck, db.now(), u["id"], oid))
            changes = [k for k, a, b in (("applies", o["applies"], applies), ("status", o["status"], status),
                                         ("owner", o["owner_id"], as_int(f.get("owner_id"))), ("due", o["due_on"], due),
                                         ("evidence", o["evidence"], evidence)) if a != b]
            db.audit(c, u["id"], "obligation_updated", f"{oid} para {o['label']}: {', '.join(changes) or 'reviewed'} -> {status}")
            return RedirectResponse(ret + f"#o{oid}", status_code=303)
        finally:
            c.close()

    @app.post("/compliance/assign")
    async def obligations_assign(request: Request):
        f = await form(request)
        c = con()
        try:
            u = need(request, c, EDIT)
            doc, owner = as_int(f.get("doc")), as_int(f.get("owner_id"))
            if not doc or not owner or not c.execute("SELECT 1 FROM users WHERE id=? AND status='active'", (owner,)).fetchone():
                return back("/compliance/register", err="Choose an instruction and a person.")
            due = str(f.get("due_on", "") or "")[:10] or None
            if due:
                try:
                    date.fromisoformat(due)
                except ValueError:
                    due = None
            n = c.execute("""UPDATE obligations SET owner_id=?, due_on=COALESCE(due_on, ?), reviewed_at=?, reviewed_by=?
                             WHERE document_id=? AND owner_id IS NULL AND status IN ('open','in_progress') AND applies!='no'""",
                          (owner, due, db.now(), u["id"], doc)).rowcount
            db.audit(c, u["id"], "obligations_assigned", f"doc {doc}: {n} to user {owner}")
            return back(f"/compliance/register?doc={doc}", msg=f"{n} obligation{'' if n == 1 else 's'} assigned.")
        finally:
            c.close()

    @app.get("/compliance/register.csv")
    def register_csv(request: Request, doc: int | None = None):
        c = con()
        try:
            need(request, c)
            rows = register_rows(c, doc, "", "", "", "", 0, limit=5000)
            buf = io.StringIO()
            w = csv.writer(buf)
            w.writerow(["Instruction", "Para", "Obligation", "Type", "Applies", "Status", "Owner", "Due", "Evidence", "Needs re-check", "Last reviewed"])
            for r in rows:
                w.writerow([r["doc_title"], r["label"], r["text"], O.KINDS.get(r["kind"], r["kind"]), O.APPLIES_LABEL[r["applies"]],
                            O.STATUS_LABEL[r["status"]], r["owner"] or "", r["due_on"] or "", r["evidence"] or "", r["recheck"] or "", r["reviewed_at"] or ""])
            return Response("\ufeff" + buf.getvalue(), media_type="text/csv",
                            headers={"Content-Disposition": f'attachment; filename="obligations-register-{today()}.csv"'})
        finally:
            c.close()

    # ---------- Tasks ----------
    @app.post("/tasks")
    async def task_new(request: Request):
        f = await form(request)
        c = con()
        try:
            u = need(request, c, EDIT)
            title = str(f.get("title", "")).strip()[:300]
            if not title:
                return back("/compliance", err="Give the task a title.")
            due = str(f.get("due_on", "") or "")[:10] or None
            c.execute("INSERT INTO tasks(title, source, owner_id, due_on, created_by, created_at) VALUES (?,?,?,?,?,?)",
                      (title, "manual", as_int(f.get("owner_id")) or u["id"], due, u["id"], db.now()))
            db.audit(c, u["id"], "task_created", title[:200])
            return back(str(f.get("ret", "/compliance")) if str(f.get("ret", "")).startswith("/") else "/compliance")
        finally:
            c.close()

    @app.post("/tasks/{tid}")
    async def task_update(request: Request, tid: int):
        f = await form(request)
        c = con()
        try:
            u = need(request, c, EDIT)
            t = c.execute("SELECT * FROM tasks WHERE id=?", (tid,)).fetchone()
            if not t:
                raise HTTPException(404)
            if f.get("action") == "done":
                c.execute("UPDATE tasks SET status='done', done_at=? WHERE id=?", (db.now(), tid))
                db.audit(c, u["id"], "task_done", t["title"][:200])
            elif f.get("action") == "reopen":
                c.execute("UPDATE tasks SET status='open', done_at=NULL WHERE id=?", (tid,))
            ret = str(f.get("ret", "/compliance"))
            return back(ret if ret.startswith("/") and not ret.startswith("//") else "/compliance")
        finally:
            c.close()

    # ---------- Gap check ----------
    @app.get("/gaps", response_class=HTMLResponse)
    def gaps_page(request: Request, err: str | None = None):
        c = con()
        try:
            u = need(request, c)
            runs = c.execute("""SELECT g.id, g.name, g.counts, g.created_at, g.checked_by_model, us.name AS by_name, g.doc_ids
                                FROM gap_runs g LEFT JOIN users us ON us.id=g.created_by ORDER BY g.id DESC LIMIT 30""").fetchall()
            runs = [{**dict(r), "counts": json.loads(r["counts"] or "{}"), "n_docs": len(json.loads(r["doc_ids"]))} for r in runs]
            return render(request, "gaps.html", {"runs": runs, "docs": active_docs(c), "err": err}, user=u)
        finally:
            c.close()

    @app.post("/gaps")
    async def gaps_new(request: Request):
        f = await form(request)
        c = con()
        try:
            u = need(request, c, EDIT)
            doc_ids = [int(x) for x in f.getlist("doc") if str(x).isdigit()]
            if not doc_ids:
                return back("/gaps", err="Choose at least one RBI instruction to check against.")
            up = f.get("file")
            text, name = "", ""
            if up is not None and getattr(up, "filename", ""):
                data = await up.read(ingest.MAX_BYTES + 1)
                if len(data) > ingest.MAX_BYTES:
                    return back("/gaps", err="The file is over 25 MB.")
                try:
                    text, name = gaps.policy_text(up.filename, data), up.filename
                except (ValueError, ingest.IngestError) as e:
                    return back("/gaps", err=str(e))
            elif str(f.get("text", "")).strip():
                text, name = str(f.get("text")), (str(f.get("name", "")).strip() or "Pasted policy text")
            if len(text.strip()) < 200:
                return back("/gaps", err="Upload the policy (PDF, Word .docx, text or HTML) or paste at least a page of it.")
            rid = gaps.run(c, name, text[:2_000_000], doc_ids, u["id"])
            return RedirectResponse(f"/gaps/{rid}", status_code=303)
        finally:
            c.close()

    @app.get("/gaps/{rid}.csv")
    def gap_csv(request: Request, rid: int):
        c = con()
        try:
            need(request, c)
            run = c.execute("SELECT * FROM gap_runs WHERE id=?", (rid,)).fetchone()
            if not run:
                raise HTTPException(404)
            buf = io.StringIO()
            w = csv.writer(buf)
            w.writerow(["Instruction", "Para", "Obligation", "Match", "Score", "Closest policy text", "Second opinion", "Quote or note"])
            for i in c.execute("SELECT * FROM gap_items WHERE run_id=? ORDER BY id", (rid,)):
                ex = run["policy_text"][i["policy_start"]:i["policy_end"]] if i["policy_start"] is not None else ""
                w.writerow([i["doc_title"], i["label"], i["obligation"], i["match"], i["score"], ex[:1500], i["verdict"] or "", i["verdict_quote"] or ""])
            return Response("\ufeff" + buf.getvalue(), media_type="text/csv",
                            headers={"Content-Disposition": f'attachment; filename="gap-check-{rid}.csv"'})
        finally:
            c.close()

    @app.get("/gaps/{rid}", response_class=HTMLResponse)
    def gap_report(request: Request, rid: int, show: str = "gaps", msg: str | None = None, err: str | None = None):
        c = con()
        try:
            u = need(request, c)
            run = c.execute("SELECT * FROM gap_runs WHERE id=?", (rid,)).fetchone()
            if not run:
                raise HTTPException(404)
            where = {"gaps": "match IN ('none','weak')", "all": "1=1", "strong": "match='strong'", "none": "match='none'"}.get(show, "1=1")
            items = c.execute(f"""SELECT gi.*, o.paragraph_id, o.status AS ob_status FROM gap_items gi LEFT JOIN obligations o ON o.id=gi.obligation_id
                                  WHERE gi.run_id=? AND {where} ORDER BY CASE gi.match WHEN 'none' THEN 0 WHEN 'weak' THEN 1 ELSE 2 END, gi.id""",
                              (rid,)).fetchall()
            text = run["policy_text"]
            rows = [{**dict(i), "excerpt": text[i["policy_start"]:i["policy_end"]][:700] if i["policy_start"] is not None else ""} for i in items]
            counts = json.loads(run["counts"] or "{}")
            tasks_made = c.execute("SELECT COUNT(*) FROM tasks WHERE source='gap' AND source_id IN (SELECT id FROM gap_items WHERE run_id=?)", (rid,)).fetchone()[0]
            return render(request, "gap.html", {"run": run, "rows": rows, "counts": counts, "show": show, "msg": msg, "err": err,
                                               "total": sum(counts.values()), "tasks_made": tasks_made}, user=u)
        finally:
            c.close()

    @app.post("/gaps/{rid}/check")
    async def gap_check_model(request: Request, rid: int):
        await form(request)
        c = con()
        try:
            u = need(request, c, EDIT)
            if model is None:
                return back(f"/gaps/{rid}", err="A second opinion needs an Anthropic API key on the server.")
            try:
                n = gaps.second_opinion(c, model, rid)
            except LLMError as e:
                return back(f"/gaps/{rid}", err=str(e))
            db.audit(c, u["id"], "gap_second_opinion", f"run {rid}: {n} items")
            return back(f"/gaps/{rid}", msg=f"Claude checked {n} weak or missing items. Verdicts whose quote isn't in your policy are marked unverified.")
        finally:
            c.close()

    @app.post("/gaps/{rid}/tasks")
    async def gap_tasks(request: Request, rid: int):
        f = await form(request)
        c = con()
        try:
            u = need(request, c, EDIT)
            due = (date.today() + timedelta(days=30)).isoformat()
            made = 0
            for it in c.execute("""SELECT * FROM gap_items WHERE run_id=? AND match='none' AND (verdict IS NULL OR verdict IN ('missing','partly','unverified'))
                                   AND id NOT IN (SELECT source_id FROM tasks WHERE source='gap' AND source_id IS NOT NULL)""", (rid,)).fetchall():
                c.execute("INSERT INTO tasks(title, source, source_id, owner_id, due_on, created_by, created_at) VALUES (?,?,?,?,?,?,?)",
                          (f"Policy gap, para {it['label']} of {it['doc_title'][:90]}: add a clause", "gap", it["id"],
                           as_int(f.get("owner_id")) or u["id"], due, u["id"], db.now()))
                made += 1
            db.audit(c, u["id"], "gap_tasks", f"run {rid}: {made} tasks")
            return back(f"/gaps/{rid}", msg=f"{made} task{'' if made == 1 else 's'} created for obligations with no match, due in 30 days.")
        finally:
            c.close()

    # ---------- Copilot ----------
    @app.get("/copilot", response_class=HTMLResponse)
    def copilot_page(request: Request, mode: str = "product"):
        c = con()
        try:
            u = need(request, c)
            hist = c.execute("SELECT * FROM chat WHERE user_id=? ORDER BY id DESC LIMIT 15", (u["id"],)).fetchall()
            turns = [{**dict(r), "res": json.loads(r["result"])} for r in reversed(hist)]
            return render(request, "copilot.html", {"turns": turns, "mode": mode if mode in answer_mod.STYLE else "product",
                                                   "on": today(), "left": h.asks_left(c, u)}, user=u)
        finally:
            c.close()

    @app.post("/copilot")
    async def copilot_ask(request: Request):
        f = await form(request)
        q = str(f.get("q", "")).strip()[:600]
        mode = str(f.get("mode", "product"))
        mode = mode if mode in answer_mod.STYLE else "product"
        on = str(f.get("on", "") or today())[:10]
        try:
            date.fromisoformat(on)
        except ValueError:
            on = today()
        c = con()
        try:
            u = need(request, c)
            if not q:
                return RedirectResponse(f"/copilot?mode={mode}", status_code=303)
            res: dict
            if model is None:
                hits = [hh for hh in search.search(c, answer_mod.redact(q)[0], on, limit=6) if not hh["waits_until"]]
                res = {"outcome": "no_model", "sentences": [], "passages": [
                    {**hh, "ref": f"P{i}", "text": search.paragraph_text(c, hh["pid"])[0][:1200]} for i, hh in enumerate(hits, 1)]}
            elif h.asks_left(c, u) <= 0:
                res = {"outcome": "limit", "sentences": [], "passages": []}
            elif not h.ask_burst.hit(str(u["id"])):
                res = {"outcome": "burst", "sentences": [], "passages": []}
            else:
                try:
                    res = answer_mod.answer(c, model, q, on, style=mode)
                except LLMError as e:
                    res = {"outcome": "error", "error": str(e), "sentences": [], "passages": []}
                if res["outcome"] in ("ok", "unsupported"):
                    c.execute("INSERT INTO usage(user_id, day, asks) VALUES (?,?,1) ON CONFLICT(user_id, day) DO UPDATE SET asks=asks+1", (u["id"], today()))
            if res["outcome"] in ("gap", "unsupported"):
                res["abstain"] = answer_mod.ABSTAIN.format(on=on)
            for p in res.get("passages", []):
                st = temporal.status(c, p["did"], on)
                p["status"] = {"label": st["label"], "since": st["since"], "until": st["until"]}
            clean_q = answer_mod.redact(q)[0]
            c.execute("INSERT INTO chat(user_id, at, mode, on_date, question, result) VALUES (?,?,?,?,?,?)",
                      (u["id"], db.now(), mode, on, clean_q, json.dumps(res, ensure_ascii=False, default=str)))
            c.execute("INSERT INTO asks(user_id, at, on_date, question, outcome, sentences, dropped) VALUES (?,?,?,?,?,?,?)",
                      (u["id"], db.now(), on, clean_q, "copilot:" + res["outcome"], len(res.get("sentences", [])), res.get("dropped", 0)))
            return RedirectResponse(f"/copilot?mode={mode}#last", status_code=303)
        finally:
            c.close()

    @app.post("/copilot/clear")
    async def copilot_clear(request: Request):
        await form(request)
        c = con()
        try:
            u = need(request, c)
            c.execute("DELETE FROM chat WHERE user_id=?", (u["id"],))
            return RedirectResponse("/copilot", status_code=303)
        finally:
            c.close()

    # ---------- Drafts ----------
    @app.get("/drafts", response_class=HTMLResponse)
    def drafts_page(request: Request, err: str | None = None):
        c = con()
        try:
            u = need(request, c)
            rows = c.execute("""SELECT dr.id, dr.kind, dr.title, dr.created_at, us.name AS by_name FROM drafts dr
                                LEFT JOIN users us ON us.id=dr.created_by ORDER BY dr.id DESC LIMIT 40""").fetchall()
            return render(request, "drafts.html", {"rows": rows, "docs": active_docs(c), "KINDS": docgen.KINDS,
                                                  "NEEDS_MODEL": docgen.NEEDS_MODEL, "err": err}, user=u)
        finally:
            c.close()

    @app.post("/drafts")
    async def drafts_new(request: Request):
        f = await form(request)
        c = con()
        try:
            u = need(request, c, EDIT)
            kind = str(f.get("kind", ""))
            doc_ids = [int(x) for x in f.getlist("doc") if str(x).isdigit()]
            if kind not in docgen.KINDS or not doc_ids:
                return back("/drafts", err="Choose what to draft and at least one instruction.")
            if kind in docgen.NEEDS_MODEL and model is None:
                return back("/drafts", err=f"{docgen.KINDS[kind]}s are written by Claude and need an Anthropic API key on the server. "
                                           "The compliance checklist works without one.")
            O.ensure(c)
            titles = [r["title"] for r in c.execute(f"SELECT title FROM documents WHERE id IN ({','.join('?' * len(doc_ids))})", doc_ids)]
            try:
                if kind == "checklist":
                    body = docgen.checklist(c, doc_ids)
                elif kind == "board_note":
                    body = docgen.board_note(c, model, doc_ids[0])
                else:
                    body = docgen.policy_section(c, model, doc_ids[0])
            except LLMError as e:
                return back("/drafts", err=str(e))
            if kind != "checklist" and not body["sections"]:
                return back("/drafts", err="Claude's draft had no sentences that cite the instruction, so nothing was kept. Try again.")
            title = f"{docgen.KINDS[kind]}: " + ("; ".join(t[:80] for t in titles) if kind == "checklist" else titles[0][:160])
            did = docgen.save(c, kind, title, doc_ids if kind == "checklist" else doc_ids[:1], body, u["id"])
            return RedirectResponse(f"/drafts/{did}", status_code=303)
        finally:
            c.close()

    def load_draft(c, did):
        d = c.execute("SELECT dr.*, us.name AS by_name FROM drafts dr LEFT JOIN users us ON us.id=dr.created_by WHERE dr.id=?", (did,)).fetchone()
        if not d:
            raise HTTPException(404)
        return {**dict(d), "body": json.loads(d["body"])}

    @app.get("/drafts/{did}.doc")
    def draft_word(request: Request, did: int):
        c = con()
        try:
            u = need(request, c)
            d = load_draft(c, did)
            html = h.tpl.get_template("draft_word.html").render({"d": d, "KINDS": docgen.KINDS, "STATUS": O.STATUS_LABEL, "OK": O.KINDS})
            db.audit(c, u["id"], "draft_downloaded", d["title"][:200])
            return Response(html, media_type="application/msword",
                            headers={"Content-Disposition": f'attachment; filename="reguradar-draft-{did}.doc"'})
        finally:
            c.close()

    @app.get("/drafts/{did}", response_class=HTMLResponse)
    def draft_page(request: Request, did: int):
        c = con()
        try:
            u = need(request, c)
            return render(request, "draft.html", {"d": load_draft(c, did), "KINDS": docgen.KINDS, "STATUS": O.STATUS_LABEL, "OK": O.KINDS}, user=u)
        finally:
            c.close()

    # ---------- Audit trail ----------
    @app.get("/audit", response_class=HTMLResponse)
    def audit_page(request: Request, action: str = "", who: str = "", verify: int = 0):
        c = con()
        try:
            u = need(request, c, EDIT)
            auditlog.seal(c)
            where, args = ["1=1"], []
            if action:
                where.append("a.action=?"); args.append(action)
            if who.isdigit():
                where.append("a.user_id=?"); args.append(int(who))
            rows = c.execute(f"""SELECT a.*, us.name AS who FROM audit a LEFT JOIN users us ON us.id=a.user_id WHERE {' AND '.join(where)}
                                 ORDER BY a.id DESC LIMIT 300""", args).fetchall()
            actions = [r["action"] for r in c.execute("SELECT DISTINCT action FROM audit ORDER BY action")]
            v = auditlog.verify(c) if verify else None
            if verify:
                db.audit(c, u["id"], "audit_verified", "intact" if v["ok"] else f"broken at {v['broken_at']}")
            return render(request, "audit.html", {"rows": rows, "actions": actions, "people": users(c), "action": action,
                                                 "who": who, "v": v}, user=u)
        finally:
            c.close()

    @app.get("/audit.csv")
    def audit_csv(request: Request):
        c = con()
        try:
            need(request, c, EDIT)
            auditlog.seal(c)
            buf = io.StringIO()
            w = csv.writer(buf)
            w.writerow(["ID", "Time (UTC)", "User", "Action", "Detail", "Previous hash", "Hash"])
            for r in c.execute("SELECT a.*, us.email FROM audit a LEFT JOIN users us ON us.id=a.user_id ORDER BY a.id"):
                w.writerow([r["id"], r["at"], r["email"] or "", r["action"], r["detail"] or "", r["prev_hash"] or "", r["hash"] or ""])
            return Response("\ufeff" + buf.getvalue(), media_type="text/csv",
                            headers={"Content-Disposition": f'attachment; filename="audit-trail-{today()}.csv"'})
        finally:
            c.close()
