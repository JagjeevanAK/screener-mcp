"""Offline tests for Screener.in session persistence (client.py).

Uses httpx.MockTransport so no network is touched. Covers:
  - credentials login saves only session cookies (0600), never the password
  - a saved session is restored without env credentials
  - an expired saved session is deleted
  - env-var login still works and persists the cookie
"""

from urllib.parse import parse_qs

import httpx
import pytest

from screener_mcp import client as client_module
from screener_mcp.client import ScreenerClient

LOGIN_PAGE = '<form><input name="csrfmiddlewaretoken" value="csrf-123"></form>'


def _mock_handler(valid_session="abc", good_password="s3cret!"):
    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/login/" and request.method == "GET":
            return httpx.Response(200, text=LOGIN_PAGE)
        if path == "/login/" and request.method == "POST":
            form = parse_qs(request.content.decode())
            if form.get("password") == [good_password]:
                return httpx.Response(302, headers={
                    "Location": "https://www.screener.in/",
                    "Set-Cookie": f"sessionid={valid_session}; Path=/; Domain=.screener.in",
                })
            return httpx.Response(200, text=LOGIN_PAGE)
        if path == "/screen/new/":
            cookie = request.headers.get("cookie", "")
            if f"sessionid={valid_session}" in cookie:
                return httpx.Response(200, text="<html>screen</html>")
            return httpx.Response(302, headers={"Location": "https://www.screener.in/register/?next=/screen/new/"})
        return httpx.Response(404)
    return handler


async def _client_with_mock(monkeypatch, tmp_path, handler=None):
    monkeypatch.setattr(client_module, "_SESSION_PATH", tmp_path / "session.json")
    monkeypatch.delenv("SCREENER_USERNAME", raising=False)
    monkeypatch.delenv("SCREENER_PASSWORD", raising=False)
    c = ScreenerClient()
    c._client = httpx.AsyncClient(
        transport=httpx.MockTransport(handler or _mock_handler()),
        follow_redirects=True,
    )
    return c


async def test_login_with_credentials_saves_cookie_not_password(monkeypatch, tmp_path):
    c = await _client_with_mock(monkeypatch, tmp_path)
    try:
        ok = await c.login_with_credentials("user@example.com", "s3cret!")
        assert ok and c.logged_in
        session = client_module._SESSION_PATH
        assert session.exists()
        assert (session.stat().st_mode & 0o777) == 0o600
        text = session.read_text(encoding="utf-8")
        assert "sessionid" in text and "abc" in text
        assert "s3cret!" not in text
        assert "user@example.com" not in text
    finally:
        await c.close()


async def test_wrong_credentials_do_not_save_session(monkeypatch, tmp_path):
    c = await _client_with_mock(monkeypatch, tmp_path)
    try:
        ok = await c.login_with_credentials("user@example.com", "wrong")
        assert ok is False and not c.logged_in
        assert not client_module._SESSION_PATH.exists()
    finally:
        await c.close()


async def test_saved_session_is_restored_without_credentials(monkeypatch, tmp_path):
    monkeypatch.setattr(client_module, "_SESSION_PATH", tmp_path / "session.json")
    client_module._save_session_cookies([
        {"name": "sessionid", "value": "abc", "domain": ".screener.in", "path": "/"},
    ])
    monkeypatch.delenv("SCREENER_USERNAME", raising=False)
    monkeypatch.delenv("SCREENER_PASSWORD", raising=False)
    c = ScreenerClient()
    c._client = httpx.AsyncClient(transport=httpx.MockTransport(_mock_handler()), follow_redirects=True)
    try:
        assert await c.login() is True
        assert c.logged_in
    finally:
        await c.close()


async def test_expired_saved_session_is_removed(monkeypatch, tmp_path):
    monkeypatch.setattr(client_module, "_SESSION_PATH", tmp_path / "session.json")
    client_module._save_session_cookies([
        {"name": "sessionid", "value": "stale", "domain": ".screener.in", "path": "/"},
    ])
    monkeypatch.delenv("SCREENER_USERNAME", raising=False)
    monkeypatch.delenv("SCREENER_PASSWORD", raising=False)
    c = ScreenerClient()
    c._client = httpx.AsyncClient(transport=httpx.MockTransport(_mock_handler()), follow_redirects=True)
    try:
        assert await c.login() is False
        assert not c.logged_in
        assert not client_module._SESSION_PATH.exists()
    finally:
        await c.close()


async def test_corrupt_session_file_is_ignored(monkeypatch, tmp_path):
    monkeypatch.setattr(client_module, "_SESSION_PATH", tmp_path / "session.json")
    client_module._SESSION_PATH.write_text("{not json", encoding="utf-8")
    monkeypatch.delenv("SCREENER_USERNAME", raising=False)
    monkeypatch.delenv("SCREENER_PASSWORD", raising=False)
    c = ScreenerClient()
    c._client = httpx.AsyncClient(transport=httpx.MockTransport(_mock_handler()), follow_redirects=True)
    try:
        assert await c.login() is False
        assert not c.logged_in
    finally:
        await c.close()


async def test_env_login_still_works_and_saves_session(monkeypatch, tmp_path):
    c = await _client_with_mock(monkeypatch, tmp_path)
    monkeypatch.setenv("SCREENER_USERNAME", "user@example.com")
    monkeypatch.setenv("SCREENER_PASSWORD", "s3cret!")
    try:
        assert await c.login() is True
        assert c.logged_in
        assert client_module._SESSION_PATH.exists()
        assert "s3cret!" not in client_module._SESSION_PATH.read_text(encoding="utf-8")
    finally:
        await c.close()


async def test_blank_credentials_are_rejected(monkeypatch, tmp_path):
    c = await _client_with_mock(monkeypatch, tmp_path)
    try:
        assert await c.login_with_credentials("", "pw") is False
        assert await c.login_with_credentials("user@example.com", "") is False
        assert not c.logged_in
    finally:
        await c.close()


@pytest.mark.parametrize("mode", ["auto", "legacy"])
async def test_screener_login_form_flow(monkeypatch, mode):
    """Accepting the form signs in; the password is consumed by the server and
    never appears in the tool result, in either protocol transport."""
    import json

    from mcp import Client
    from mcp_types import ElicitResult

    from screener_mcp import server
    from screener_mcp.tools import auth_tools

    class FakeClient:
        logged_in = False

        def __init__(self):
            self.calls = []

        async def login_with_credentials(self, username, password):
            self.calls.append((username, password))
            self.logged_in = True
            return True

    fake = FakeClient()

    async def fake_get_client():
        return fake

    monkeypatch.setattr(auth_tools, "get_client", fake_get_client)

    async def elicit_cb(context, params):
        assert params.mode == "form"
        return ElicitResult(action="accept", content={"email": "user@example.com", "password": "s3cret!"})

    async with Client(server.mcp, mode=mode, elicitation_callback=elicit_cb) as client:
        res = await client.call_tool("screener_login", {})
        assert res.is_error is False
        sc = res.structured_content
        assert sc["status"] == "ok"
        assert sc["data"]["logged_in"] is True
        assert fake.calls == [("user@example.com", "s3cret!")]
        rendered = json.dumps(sc) + str(res.content)
        assert "s3cret!" not in rendered
        assert "user@example.com" not in rendered


async def test_screener_login_already_signed_in_skips_form(monkeypatch):
    from mcp import Client

    from screener_mcp import server
    from screener_mcp.tools import auth_tools

    class FakeClient:
        logged_in = True

        async def login_with_credentials(self, username, password):
            raise AssertionError("must not be called when already signed in")

    async def fake_get_client():
        return FakeClient()

    monkeypatch.setattr(auth_tools, "get_client", fake_get_client)

    async def no_elicit(context, params):
        raise AssertionError("form must not be shown when already signed in")

    async with Client(server.mcp, elicitation_callback=no_elicit) as client:
        res = await client.call_tool("screener_login", {})
        assert res.is_error is False
        sc = res.structured_content
        assert sc["data"] == {"logged_in": True, "already_signed_in": True}


async def test_screener_login_declined_returns_error(monkeypatch):
    from mcp import Client
    from mcp_types import ElicitResult

    from screener_mcp import server
    from screener_mcp.tools import auth_tools

    class FakeClient:
        logged_in = False

        async def login_with_credentials(self, username, password):
            raise AssertionError("must not be called when form is declined")

    async def fake_get_client():
        return FakeClient()

    monkeypatch.setattr(auth_tools, "get_client", fake_get_client)

    async def decline(context, params):
        return ElicitResult(action="decline")

    async with Client(server.mcp, elicitation_callback=decline) as client:
        res = await client.call_tool("screener_login", {})
        assert res.is_error is True
        assert res.structured_content["error"]["type"] == "login_cancelled"


async def test_screener_login_failed_credentials_returns_error_without_echoing(monkeypatch):
    from mcp import Client
    from mcp_types import ElicitResult

    from screener_mcp import server
    from screener_mcp.tools import auth_tools

    class FakeClient:
        logged_in = False

        async def login_with_credentials(self, username, password):
            return False

    async def fake_get_client():
        return FakeClient()

    monkeypatch.setattr(auth_tools, "get_client", fake_get_client)

    async def accept(context, params):
        return ElicitResult(action="accept", content={"email": "user@example.com", "password": "wrong-pw"})

    async with Client(server.mcp, elicitation_callback=accept) as client:
        res = await client.call_tool("screener_login", {})
        assert res.is_error is True
        assert res.structured_content["error"]["type"] == "login_failed"
        assert "wrong-pw" not in str(res.content)
        assert "wrong-pw" not in str(res.structured_content)


async def test_screener_login_without_form_support_gives_fallback(monkeypatch):
    from mcp import Client

    from screener_mcp import server
    from screener_mcp.tools import auth_tools

    class FakeClient:
        logged_in = False

        async def login_with_credentials(self, username, password):
            raise AssertionError("must not be called without a form")

    async def fake_get_client():
        return FakeClient()

    monkeypatch.setattr(auth_tools, "get_client", fake_get_client)

    async with Client(server.mcp) as client:  # no elicitation handler
        res = await client.call_tool("screener_login", {})
        assert res.is_error is True
        assert res.structured_content["error"]["type"] == "login_unsupported"
        assert "SCREENER_USERNAME" in res.structured_content["reason"]


async def test_screener_login_has_no_credential_parameters():
    from mcp import Client

    from screener_mcp import server

    async with Client(server.mcp) as client:
        tool = next(t for t in (await client.list_tools()).tools if t.name == "screener_login")
        props = tool.input_schema.get("properties", {})
        assert props == {}
