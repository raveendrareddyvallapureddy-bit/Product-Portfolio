# ReguRadar India

A regulatory memory for banks and NBFCs: which RBI instructions applied on a given date, with every answer tied to the paragraph it comes from.

Live site page: https://raveendrareddyvallapureddy-bit.github.io/Product-Portfolio/reguradar/

## What it does

- **Library.** An analyst adds an instruction by link or by uploading the PDF or saved page. ReguRadar reads the text, finds the title, the RBI reference, the circular number and the issue date, and splits it into numbered paragraphs with exact character positions.
- **Proposed links.** It proposes when the instruction starts to apply, which provisions start on their own dates, and which earlier circulars it repeals or amends. Each proposal shows the sentence it came from. If an Anthropic key is set, the model proposes more, but only with a quote that exists word for word in the text.
- **Review.** Nothing changes a date query until an analyst approves it.
- **Search, as on a date.** Full-text search over the instructions that applied on that date. Provisions that hadn't started yet are marked.
- **Ask.** Claude answers from the paragraphs in force on that date. A sentence without a valid citation is dropped, and PAN, Aadhaar, IFSC, phone numbers, emails and keys are removed from the question before it is sent.
- **Changes.** What started, stopped, or was amended between two dates.
- **Access.** Visitors request access; an admin approves and sends a one-time sign-in link. Roles: viewer, analyst, admin. Each user has a daily question limit.

## Run it locally

```bash
cd apps/reguradar
python -m venv .venv && . .venv/bin/activate
pip install -r requirements-dev.txt
pytest -q
ADMIN_EMAIL=you@example.com ADMIN_PASSWORD='Choose-a-strong-one-1' SECURE_COOKIES=false \
  uvicorn app.main:app --reload --port 8000
```

Open http://localhost:8000 and sign in with the admin email and password.

## Settings

| Variable | What it does |
| --- | --- |
| `ADMIN_EMAIL`, `ADMIN_PASSWORD` | Creates the first admin on first start. Change the password from the Account page afterwards. |
| `ANTHROPIC_API_KEY` | Turns on Ask and model-proposed links. Without it, search, review and the rest still work. |
| `ANTHROPIC_MODEL` | Default `claude-sonnet-5-5`. |
| `DAILY_ASK_LIMIT` | Questions per user per day (India time). Default 25; can be set per user in Admin. |
| `DATA_DIR` | Where the SQLite database and the original files are kept. On Render, the attached disk. |
| `SECRET_KEY` | Signs sign-in cookies. Render generates it. |
| `ALLOW_FETCH` | `false` to accept uploads only. |
| `SECURE_COOKIES` | `false` only for local http. |

## Deploy

- **Oracle Cloud, free:** see `deploy/oracle/README.md`. One Ubuntu server, one setup command, HTTPS included.
- **Render, paid:** `render.yaml` at the repository root describes one web service with a 1 GB disk. In Render: **New**, then **Blueprint**, choose this repository, and fill in `ADMIN_EMAIL`, `ADMIN_PASSWORD` and `ANTHROPIC_API_KEY` when asked.

## Limits of this pilot

- One small server with SQLite full-text search. The full design puts the date-bound links in a graph database and adds vector search; that comes with more data and more users.
- RBI's website sometimes needs a browser to load a page. When a link fails, download the PDF from RBI and upload it.
- Tables inside HTML pages are read as text; PDFs keep their table text in order.
- Answers are only as complete as the library. They are not legal advice.
