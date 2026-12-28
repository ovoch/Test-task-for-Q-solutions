import hashlib
import importlib
import os
import sys

import pytest


class FakeCursor:
    def __init__(self, state):
        self.state = state
        self.rows = []

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        return False

    def execute(self, sql, params = None):
        self.state["queries"].append((sql.strip(), params))
        low = " ".join(sql.lower().split())

        if "from companies c join videos v" in low and "where c.link_token = %s" in low:
            token = params[0]
            row = self.state["by_token"].get(token)
            self.rows = [row] if row else []
        elif low.startswith("select 1 from companies where link_token = %s"):
            token = params[0]
            self.rows = [(1,)] if token in self.state["by_token"] else []
        elif low.startswith("update companies set video_opened = greatest"):
            seconds, token = params
            row = self.state["by_token"].get(token)
            if row is None:
                self.rows = []
            else:
                new_val = max(self.state["opened"].get(token, 0), seconds)
                self.state["opened"][token] = new_val
                self.rows = [(new_val,)]
        elif "from companies c join videos v" in low:
            rows = list(self.state["link_rows"])
            if "c.link_token is null" in low:
                rows = [r for r in rows if not r["link_token"]]
            if "c.company_name = %s" in low and params:
                rows = [r for r in rows if r["company_name"] == params[0]]
            self.rows = rows
        elif low.startswith("update companies set link_token = %s"):
            token, cid = params
            for r in self.state["link_rows"]:
                if r["id"] == cid:
                    r["link_token"] = token
            self.rows = []
        else:
            self.rows = []

    def fetchone(self):
        return self.rows[0] if self.rows else None

    def fetchall(self):
        return list(self.rows)


class FakeConn:
    def __init__(self, state):
        self.state = state
        self.committed = False
        self.closed = False

    def cursor(self, cursor_factory = None):
        return FakeCursor(self.state)

    def commit(self):
        self.committed = True

    def close(self):
        self.closed = True


@pytest.fixture()
def web_mod(monkeypatch):
    monkeypatch.setenv("SKIP_INIT_DB", "1")
    monkeypatch.setenv("VIDEO_LINK_SECRET", "test-secret-key")
    if "web_service" in sys.modules:
        del sys.modules["web_service"]
    mod = importlib.import_module("web_service")
    return mod


def test_generate_link_token_uses_hmac_and_differs_for_adjacent_ids(web_mod, monkeypatch):
    t122 = web_mod.generate_link_token(122, secret = "test-secret-key")
    t123 = web_mod.generate_link_token(123, secret = "test-secret-key")
    t124 = web_mod.generate_link_token(124, secret = "test-secret-key")

    assert len(t123) == 64
    assert t122 != t123 != t124
    assert "123" not in t123
    assert t123 != hashlib.sha256(b"123").hexdigest()

    monkeypatch.delenv("VIDEO_LINK_SECRET", raising = False)
    with pytest.raises(RuntimeError):
        web_mod.generate_link_token(123)


def test_watch_route_validation_and_player_html(web_mod, monkeypatch):
    state = {
        "queries": [],
        "by_token": {
            "tok_abc": (123, "Rupp Test GmbH", "http://localhost:8000/media/Rupp_Test_GmbH.webm"),
        },
        "opened": {"tok_abc": 0},
        "link_rows": [],
    }
    monkeypatch.setattr(web_mod, "get_pg_conn", lambda: FakeConn(state))
    client = web_mod.app.test_client()

    r_missing = client.get("/watch")
    assert r_missing.status_code == 400

    r_blank = client.get("/watch?id=   ")
    assert r_blank.status_code == 400

    r_bad = client.get("/watch?id=nonexistent_token")
    assert r_bad.status_code == 404
    assert b"link invalid or unknown" in r_bad.data

    r_ok = client.get("/watch?id=tok_abc")
    assert r_ok.status_code == 200
    html = r_ok.data.decode("utf-8")
    assert '<video id="player"' in html
    assert "controls" in html
    assert '<source src="http://localhost:8000/media/Rupp_Test_GmbH.webm" type="video/webm">' in html
    assert 'id="endscreen" hidden' in html
    assert "https://demo.magento.qaddress.com" in html
    assert "Try our Demo Shop" in html
    assert "navigator.sendBeacon('/watch_progress'" in html
    assert "123" not in html


def test_watch_progress_threshold_and_longest_view(web_mod, monkeypatch):
    state = {
        "queries": [],
        "by_token": {
            "tok_abc": (123, "Rupp Test GmbH", "http://localhost:8000/media/Rupp_Test_GmbH.webm"),
        },
        "opened": {"tok_abc": 0},
        "link_rows": [],
    }
    monkeypatch.setattr(web_mod, "get_pg_conn", lambda: FakeConn(state))
    client = web_mod.app.test_client()

    assert client.post("/watch_progress", json = {"token": "", "seconds": 10}).status_code == 400
    assert client.post("/watch_progress", json = {"token": "tok_abc", "seconds": -1}).status_code == 400
    assert client.post("/watch_progress", json = {"token": "tok_abc", "seconds": True}).status_code == 400
    assert client.post("/watch_progress", json = {"token": "unknown", "seconds": 10}).status_code == 404

    r_short = client.post("/watch_progress", json = {"token": "tok_abc", "seconds": 5.0})
    assert r_short.status_code == 200
    assert state["opened"]["tok_abc"] == 0

    r_mid = client.post("/watch_progress", json = {"token": "tok_abc", "seconds": 12.4})
    assert r_mid.status_code == 200
    assert state["opened"]["tok_abc"] == 12

    r_shorter = client.post("/watch_progress", json = {"token": "tok_abc", "seconds": 7.0})
    assert r_shorter.status_code == 200
    assert state["opened"]["tok_abc"] == 12

    r_longer = client.post("/watch_progress", json = {"token": "tok_abc", "seconds": 25.6})
    assert r_longer.status_code == 200
    assert state["opened"]["tok_abc"] == 26

    r_clamped = client.post("/watch_progress", json = {"token": "tok_abc", "seconds": 999999.0})
    assert r_clamped.status_code == 200
    assert state["opened"]["tok_abc"] == 86400


def test_make_video_links_idempotent_and_force():
    import make_video_links

    state = {
        "queries": [],
        "by_token": {},
        "opened": {},
        "link_rows": [
            {"id": 1, "company_name": "Alpha", "link_token": None},
            {"id": 2, "company_name": "Beta", "link_token": "existing_tok"},
        ],
    }
    conn = FakeConn(state)

    first = make_video_links.build_links(conn, "my-secret", "http://localhost:8000/", force = False)
    assert len(first) == 1
    assert first[0][0] == "Alpha"
    assert first[0][1].startswith("http://localhost:8000/watch?id=")
    assert state["link_rows"][1]["link_token"] == "existing_tok"

    second = make_video_links.build_links(conn, "my-secret", "http://localhost:8000", force = False)
    assert second == []

    forced = make_video_links.build_links(conn, "my-secret", "http://localhost:8000", force = True)
    assert len(forced) == 2
    assert state["link_rows"][1]["link_token"] == make_video_links.generate_token(2, "my-secret")
