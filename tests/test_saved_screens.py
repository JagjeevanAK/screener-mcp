"""Offline tests for Screener.in saved screens (list/read/create/update).

Uses trimmed fixtures in tests/fixtures and an in-memory fake client, so no
network is touched and no Screener.in account is needed.
"""

import json
from pathlib import Path
from urllib.parse import parse_qs

import httpx

from screener_mcp import server
from screener_mcp.client import ScreenerClient
from screener_mcp.parsers.screener import (
    parse_save_screen_form,
    parse_saved_screen,
    parse_saved_screens,
)
from screener_mcp.tools import saved_screen_tools as sst

FIXTURES = Path(__file__).parent / "fixtures"
EXPLORE = (FIXTURES / "saved_screens_explore.html").read_text(encoding="utf-8")
DETAIL = (FIXTURES / "saved_screen_detail.html").read_text(encoding="utf-8")
FORM_NEW = (FIXTURES / "save_screen_form_new.html").read_text(encoding="utf-8")
FORM_EDIT = (FIXTURES / "save_screen_form_edit.html").read_text(encoding="utf-8")

QUERY = "Market Capitalization > 500 AND Return on equity > 15"


def _response(status=302, location=None, text=""):
    headers = {"Location": location} if location else {}
    request = httpx.Request("POST", "https://www.screener.in/screen/save/")
    return httpx.Response(status, headers=headers, text=text, request=request)


class FakeClient:
    logged_in = True

    def __init__(self, handler=None, post_response=None):
        self.handler = handler
        self.post_response = post_response
        self.gets = []
        self.posts = []

    async def get_html(self, path, params=None):
        self.gets.append((path, params))
        if self.handler is None:
            raise AssertionError(f"unexpected GET {path} {params}")
        result = self.handler(path, params)
        if isinstance(result, Exception):
            raise result
        return result

    async def post_form(self, path, data, params=None, referer=""):
        self.posts.append({"path": path, "data": dict(data), "params": dict(params or {}),
                           "referer": referer})
        return self.post_response


# ─── parsers ──────────────────────────────────────────────────────────────────

def test_parse_saved_screens_reads_only_your_screens_card():
    screens = parse_saved_screens(EXPLORE)
    assert [s["id"] for s in screens] == [1407035, 1130980]
    assert screens[0] == {
        "id": 1407035,
        "name": "fast mover canslim c",
        "description": "companies with sales growth of 20% and PAT growth of 30%+",
        "slug": "fast-mover-canslim-c",
        "url": "https://www.screener.in/screens/1407035/fast-mover-canslim-c/",
    }
    assert screens[1]["name"] == "Next big" and screens[1]["description"] == "Big potential big"
    assert all(s["id"] != 6994 for s in screens)  # popular theme, not the user's


def test_parse_saved_screens_distinguishes_missing_card_from_empty():
    assert parse_saved_screens("<html><main><h2>Popular themes</h2></main></html>") is None
    assert parse_saved_screens('<div class="card"><h2>Your screens</h2>'
                               '<div class="screen-items"></div></div>') == []


def test_parse_saved_screen_reads_metadata_and_query():
    d = parse_saved_screen(DETAIL)
    assert d["id"] == 1407035
    assert d["name"] == "fast mover canslim c"
    assert d["description"] == "companies with sales growth of 20% and PAT growth of 30%+"
    assert d["author"] == "Jagjeevan"
    assert d["query"].startswith("YOY Quarterly sales growth >20% AND")
    assert "Price to Earning <40" in d["query"]
    assert d["results_count"] == 660 and d["results_pages"] == 14
    assert d["slug"] == "fast-mover-canslim-c"
    assert d["url"] == "https://www.screener.in/screens/1407035/fast-mover-canslim-c/"
    assert "csrf-detail-secret" not in json.dumps(d)


def test_parse_saved_screen_never_invents_missing_fields():
    d = parse_saved_screen("<html><main></main></html>")
    assert d["id"] is None and d["name"] is None and d["query"] is None
    assert d["results_count"] is None and d["results_pages"] is None


def test_parse_save_screen_form_new_defaults_public_checked():
    form = parse_save_screen_form(FORM_NEW)
    assert form["csrf_token"] == "csrf-new-secret"
    assert form["hidden_fields"] == {
        "latest": "False",
        "query": "Market Capitalization > 100",
        "sort": "",
        "order": "",
    }
    assert form["name"] == "" and form["description"] == ""
    assert form["public"] is True
    assert form["errors"] == []


def test_parse_save_screen_form_edit_and_errors():
    form = parse_save_screen_form(FORM_EDIT)
    assert form["csrf_token"] == "csrf-edit-secret"
    assert form["name"] == "fast mover canslim c"
    assert form["description"] == "companies with sales growth of 20% and PAT growth of 30%+"
    assert form["public"] is False
    assert form["hidden_fields"]["sort"] == "yoy quarterly sales growth"
    assert form["hidden_fields"]["order"] == "desc"

    failed = FORM_NEW.replace(
        "</form>",
        '<ul class="errorlist"><li>A screen with this name already exists.</li></ul></form>',
    )
    assert parse_save_screen_form(failed)["errors"] == ["A screen with this name already exists."]


# ─── tools: list / read ───────────────────────────────────────────────────────

async def test_list_saved_screens(monkeypatch):
    fake = FakeClient(lambda path, params: EXPLORE if path == "/explore/" else None)
    monkeypatch.setattr(sst, "get_client", lambda: _async(fake))
    env = await server.list_saved_screens()
    assert env["status"] == "ok"
    assert env["data"]["count"] == 2
    assert [s["id"] for s in env["data"]["screens"]] == [1407035, 1130980]
    assert "csrf" not in json.dumps(env).lower()


async def test_list_saved_screens_warns_when_empty(monkeypatch):
    empty = '<div class="card"><h2>Your screens</h2><div class="screen-items"></div></div>'
    fake = FakeClient(lambda path, params: empty)
    monkeypatch.setattr(sst, "get_client", lambda: _async(fake))
    env = await server.list_saved_screens()
    assert env["status"] == "ok" and env["data"] == {"count": 0, "screens": []}
    assert env["warnings"] and "save_screen" in env["warnings"][0]


async def test_list_saved_screens_requires_login(monkeypatch):
    fake = FakeClient()
    fake.logged_in = False
    monkeypatch.setattr(sst, "get_client", lambda: _async(fake))
    env = await server.list_saved_screens()
    assert env["status"] == "error" and env["error"]["type"] == "login_required"
    assert env["error"]["next_tool"] == "screener_login"
    assert fake.gets == []


async def test_get_saved_screen_by_id_url_and_name(monkeypatch):
    def handler(path, params):
        if path == "/explore/":
            return EXPLORE
        if path == "/screens/1407035/fast-mover-canslim-c/":
            return DETAIL
        raise AssertionError(path)

    fake = FakeClient(handler)
    monkeypatch.setattr(sst, "get_client", lambda: _async(fake))
    for ref in ("1407035", "https://www.screener.in/screens/1407035/fast-mover-canslim-c/",
                "fast mover canslim c"):
        env = await server.get_saved_screen(ref)
        assert env["status"] == "ok", env
        assert env["data"]["id"] == 1407035
        assert env["data"]["query"].startswith("YOY Quarterly")
        assert env["data"]["results_count"] == 660
        assert "csrf-detail-secret" not in json.dumps(env)


async def test_get_saved_screen_unknown_and_ambiguous(monkeypatch):
    ambiguous = EXPLORE.replace("Next big", "fast mover Next big")
    fake = FakeClient(lambda path, params: ambiguous if path == "/explore/" else None)
    monkeypatch.setattr(sst, "get_client", lambda: _async(fake))
    env = await server.get_saved_screen("fast mover")
    assert env["status"] == "error" and env["error"]["type"] == "ambiguous"
    assert len(env["error"]["candidates"]) == 2

    env = await server.get_saved_screen("no such screen")
    assert env["status"] == "error" and env["error"]["type"] == "not_found"


# ─── tools: create ────────────────────────────────────────────────────────────

async def test_save_screen_posts_form_and_returns_screen(monkeypatch):
    fake = FakeClient(
        lambda path, params: FORM_NEW if path == "/screen/save/" else None,
        post_response=_response(302, "/screens/4185921/high-roce-small-caps/"),
    )
    monkeypatch.setattr(sst, "get_client", lambda: _async(fake))
    env = await server.save_screen(
        name="High ROCE small caps", query=QUERY,
        description="Small caps with ROCE above 20% and low debt", public=True,
    )
    assert env["status"] == "ok", env
    d = env["data"]
    assert d["action"] == "created" and d["id"] == 4185921
    assert d["url"] == "https://www.screener.in/screens/4185921/high-roce-small-caps/"
    assert d["public"] is True
    assert "csrf-new-secret" not in json.dumps(env)
    call = fake.posts[0]
    assert call["path"] == "/screen/save/"
    assert call["params"] == {"query": QUERY}
    assert call["data"]["csrfmiddlewaretoken"] == "csrf-new-secret"
    assert call["data"]["latest"] == "False"
    assert call["data"]["name"] == "High ROCE small caps"
    assert call["data"]["query"] == QUERY
    assert call["data"]["description"] == "Small caps with ROCE above 20% and low debt"
    assert call["data"]["public"] == "on"
    assert "save-as-new" not in call["data"]


async def test_save_screen_private_by_default(monkeypatch):
    fake = FakeClient(
        lambda path, params: FORM_NEW,
        post_response=_response(302, "/screens/123/private-screen/"),
    )
    monkeypatch.setattr(sst, "get_client", lambda: _async(fake))
    env = await server.save_screen("Private screen", QUERY, "Private to my account")
    assert env["status"] == "ok" and env["data"]["public"] is False
    assert "public" not in fake.posts[0]["data"]


async def test_save_screen_validates_before_network(monkeypatch):
    fake = FakeClient()
    monkeypatch.setattr(sst, "get_client", lambda: _async(fake))
    cases = [
        dict(name="", query=QUERY, description="d"),
        dict(name="x" * 51, query=QUERY, description="d"),
        dict(name="ok", query="", description="d"),
        dict(name="ok", query="x" * 1501, description="d"),
        dict(name="ok", query=QUERY, description=""),
    ]
    for kwargs in cases:
        env = await server.save_screen(**kwargs)
        assert env["status"] == "error" and env["error"]["type"] == "invalid_input", kwargs
    assert fake.gets == [] and fake.posts == []


async def test_save_screen_surfaces_validation_errors(monkeypatch):
    error_page = FORM_NEW.replace(
        "</form>",
        '<ul class="errorlist"><li>A screen with this name already exists.</li></ul></form>',
    )
    fake = FakeClient(
        lambda path, params: FORM_NEW,
        post_response=_response(200, text=error_page),
    )
    monkeypatch.setattr(sst, "get_client", lambda: _async(fake))
    env = await server.save_screen("Dup", QUERY, "desc")
    assert env["status"] == "error" and env["error"]["type"] == "invalid_input"
    assert "already exists" in env["reason"]


async def test_save_screen_requires_login(monkeypatch):
    fake = FakeClient()
    fake.logged_in = False
    monkeypatch.setattr(sst, "get_client", lambda: _async(fake))
    env = await server.save_screen("Name", QUERY, "Desc")
    assert env["status"] == "error" and env["error"]["type"] == "login_required"
    assert env["error"]["next_tool"] == "screener_login"
    assert fake.gets == [] and fake.posts == []


# ─── tools: update ────────────────────────────────────────────────────────────

async def test_update_saved_screen_preserves_omitted_fields(monkeypatch):
    fake = FakeClient(
        lambda path, params: EXPLORE if path == "/explore/" else (FORM_EDIT if path == "/screen/save/" else None),
        post_response=_response(302, "/screens/1407035/fast-mover-canslim-c/"),
    )
    monkeypatch.setattr(sst, "get_client", lambda: _async(fake))
    new_query = "Return on capital employed > 20 AND Debt to equity < 0.3"
    env = await server.update_saved_screen("1407035", query=new_query)
    assert env["status"] == "ok", env
    d = env["data"]
    assert d["action"] == "updated" and d["id"] == 1407035
    assert d["query"] == new_query
    assert d["name"] == "fast mover canslim c"
    assert d["description"] == "companies with sales growth of 20% and PAT growth of 30%+"
    assert d["public"] is False
    assert "csrf-edit-secret" not in json.dumps(env)

    assert fake.gets[0] == ("/explore/", None)
    assert fake.gets[1] == ("/screen/save/", {"source_id": "1407035", "query": new_query})
    call = fake.posts[0]
    assert call["params"] == {"query": new_query, "source_id": "1407035"}
    assert call["data"]["csrfmiddlewaretoken"] == "csrf-edit-secret"
    assert call["data"]["name"] == "fast mover canslim c"
    assert call["data"]["query"] == new_query
    assert call["data"]["description"].startswith("companies with sales growth")
    assert call["data"]["sort"] == "yoy quarterly sales growth"
    assert "public" not in call["data"]


async def test_update_saved_screen_can_change_name_and_public(monkeypatch):
    checked_edit = FORM_EDIT.replace(
        '<input type="checkbox" name="public" id="id_public">',
        '<input type="checkbox" name="public" id="id_public" checked="">',
    )
    fake = FakeClient(
        lambda path, params: EXPLORE if path == "/explore/" else checked_edit,
        post_response=_response(302, "/screens/1407035/quality-small-caps/"),
    )
    monkeypatch.setattr(sst, "get_client", lambda: _async(fake))
    env = await server.update_saved_screen("fast mover canslim c", name="Quality small caps", public=False)
    assert env["status"] == "ok", env
    assert env["data"]["name"] == "Quality small caps" and env["data"]["public"] is False
    call = fake.posts[0]
    assert call["data"]["name"] == "Quality small caps"
    assert call["data"]["query"] == "YOY Quarterly sales growth >20% AND Price to Earning <40"
    assert call["data"]["description"] == "companies with sales growth of 20% and PAT growth of 30%+"
    assert "public" not in call["data"]

    # Omitting public keeps the current checked state.
    fake.posts.clear()
    env = await server.update_saved_screen("1407035", description="Updated description")
    assert env["status"] == "ok"
    assert fake.posts[0]["data"]["public"] == "on"
    assert fake.posts[0]["data"]["description"] == "Updated description"


async def test_update_saved_screen_requires_changes_and_known_screen(monkeypatch):
    fake = FakeClient(lambda path, params: EXPLORE)
    monkeypatch.setattr(sst, "get_client", lambda: _async(fake))
    env = await server.update_saved_screen("1407035")
    assert env["status"] == "error" and env["error"]["type"] == "invalid_input"

    env = await server.update_saved_screen("999999", name="New name")
    assert env["status"] == "error" and env["error"]["type"] == "not_found"
    assert fake.gets == [("/explore/", None)]


async def test_update_saved_screen_validates_fields(monkeypatch):
    fake = FakeClient()
    monkeypatch.setattr(sst, "get_client", lambda: _async(fake))
    env = await server.update_saved_screen("1407035", name="x" * 51)
    assert env["status"] == "error" and env["error"]["type"] == "invalid_input"
    env = await server.update_saved_screen("1407035", query="x" * 1501)
    assert env["status"] == "error" and env["error"]["type"] == "invalid_input"
    env = await server.update_saved_screen("1407035", description="")
    assert env["status"] == "error" and env["error"]["type"] == "invalid_input"


# ─── client.post_form ─────────────────────────────────────────────────────────

async def test_client_post_form_posts_urlencoded_with_csrf_and_does_not_follow():
    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["method"] = request.method
        seen["url"] = str(request.url)
        seen["form"] = parse_qs(request.content.decode())
        seen["referer"] = request.headers.get("referer")
        seen["origin"] = request.headers.get("origin")
        seen["csrf_header"] = request.headers.get("x-csrftoken")
        return httpx.Response(302, headers={"Location": "/screens/1/new-screen/"})

    c = ScreenerClient()
    c._client = httpx.AsyncClient(transport=httpx.MockTransport(handler), follow_redirects=True)
    try:
        resp = await c.post_form(
            "/screen/save/",
            data={"csrfmiddlewaretoken": "tok", "query": "Market Cap > 100", "name": "N"},
            params={"query": "Market Cap > 100"},
            referer="https://www.screener.in/screen/save/",
        )
        assert resp.status_code == 302
        assert resp.headers["location"] == "/screens/1/new-screen/"
        assert resp.history == []
        assert seen["method"] == "POST"
        assert seen["url"].startswith("https://www.screener.in/screen/save/?query=")
        assert seen["form"]["csrfmiddlewaretoken"] == ["tok"]
        assert seen["form"]["name"] == ["N"]
        assert seen["referer"] == "https://www.screener.in/screen/save/"
        assert seen["origin"] == "https://www.screener.in"
        assert seen["csrf_header"] == "tok"
    finally:
        await c.close()


def _async(value):
    async def _get():
        return value
    return _get()
