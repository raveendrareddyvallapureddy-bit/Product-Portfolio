import os
import re
import sys
from pathlib import Path

import pytest

os.environ["REGURADAR_NO_AUTOAPP"] = "1"
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.config import Settings  # noqa: E402


class FakeLLM:
    """Answers with one supported sentence and one with a made-up citation."""

    def __init__(self):
        self.prompts = []

    def complete(self, system, prompt, max_tokens=0):
        self.prompts.append(prompt)
        if "record how one instruction relates" in system:
            return "[]"
        return ('{"sentences": [{"text": "The loan goes straight to the borrower\'s bank account.", "cites": ["P1"]},'
                ' {"text": "An invented rule.", "cites": ["P42"]}], "gaps": ""}')


@pytest.fixture
def settings(tmp_path):
    (tmp_path / "raw").mkdir()
    return Settings(data_dir=tmp_path, secret_key="t" * 48, admin_email="admin@example.in", admin_password="Admin-Password-1",
                    anthropic_api_key="", model="test", daily_ask_limit=2, secure_cookies=False, allow_fetch=False)


@pytest.fixture
def client(settings):
    from fastapi.testclient import TestClient
    from app.main import create_app

    llm = FakeLLM()
    app = create_app(settings, llm=llm)
    c = TestClient(app)
    c.llm = llm
    return c


def csrf(client, path="/"):
    page = client.get(path)
    m = re.search(r'name="csrf" value="([^"]+)"', page.text)
    return m.group(1) if m else client.cookies.get("rr_csrf")


def login(client, email="admin@example.in", password="Admin-Password-1"):
    t = csrf(client, "/login")
    r = client.post("/login", data={"csrf": t, "email": email, "password": password, "next": "/search"}, follow_redirects=False)
    assert r.status_code == 303, r.text[:300]
    return r
