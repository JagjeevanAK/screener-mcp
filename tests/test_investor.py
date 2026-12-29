"""Offline tests for Screener.in investor/People pages (holdings & deals)."""

import json
from pathlib import Path

import httpx

from screener_mcp import server
from screener_mcp.parsers.screener import parse_investor_page
from screener_mcp.tools import investor_tools as it

FIXTURES = Path(__file__).parent / "fixtures"
PAGE = (FIXTURES / "investor_page.html").read_text(encoding="utf-8")
URL = "https://www.screener.in/people/149987/massachusetts-institute-of-technology/"


class FakeClient:
    logged_in = True

    def __init__(self, handler=None):
        self.handler = handler
        self.gets = []

    async def get_html(self, path, params=None):
        self.gets.append((path, params))
        if self.handler is None:
            raise AssertionError(f"unexpected GET {path}")
        result = self.handler(path, params)
        if isinstance(result, Exception):
            raise result
        return result


# ─── parser ───────────────────────────────────────────────────────────────────

def test_parse_investor_page_extracts_deals_and_holdings():
    d = parse_investor_page(PAGE)
    assert d["people_id"] == 149987
    assert d["name"] == "Massachusetts Institute Of Technology"
    assert d["slug"] == "massachusetts-institute-of-technology"
    assert d["url"] == URL
    assert d["is_following"] is True
    assert "csrf-people-secret" not in json.dumps(d)

    assert len(d["bulk_deals"]) == 2
    first = d["bulk_deals"][0]
    assert first == {
        "company": "Satin Creditcare",
        "symbol": "SATIN",
        "company_url": "https://www.screener.in/company/SATIN/consolidated/",
        "date": "06 Oct, 2026",
        "action": "sell",
        "quantity": 1454911,
        "price": 208,
    }
    assert d["bulk_deals"][1]["company"] == "Blackbuck"
    assert d["bulk_deals"][1]["action"] == "buy"

    assert len(d["block_deals"]) == 2
    assert d["block_deals"][0]["company"] == "Granules India"
    assert d["block_deals"][0]["quantity"] == 2593000
    assert d["block_deals"][0]["price"] == 405
    assert d["block_deals"][1]["action"] == "buy"  # raw "B" is normalised

    assert d["mid_quarter_filings"] == [{
        "company": "Medi Assist Ser.",
        "symbol": "MEDIASSIST",
        "company_url": "https://www.screener.in/company/MEDIASSIST/consolidated/",
        "percent": 5.72,
        "date": "11 Dec 2026",
    }]

    q = d["quarterly_shareholding"]
    assert q["periods"] == ["Dec 2023", "Mar 2024", "Jun 2024"]
    assert [c["company"] for c in q["companies"]] == ["Action Const.Eq.", "Cemindia Project"]
    ace = q["companies"][0]
    assert ace["symbol"] == "ACE"
    assert ace["percent_by_period"] == {"Dec 2023": 2.66, "Mar 2024": 2.63, "Jun 2024": 2.55}
    assert ace["latest_period"] == "Jun 2024" and ace["latest_percent"] == 2.55
    assert ace["previous_percent"] == 2.63
    cem = q["companies"][1]
    # A blank latest cell is omitted, not turned into zero.
    assert cem["percent_by_period"] == {"Dec 2023": 5.32, "Mar 2024": 5.32}
    assert cem["latest_percent"] is None

    y = d["yearly_shareholding"]
    assert y["periods"] == ["Mar 2025", "Mar 2026"]
    assert y["companies"][0]["percent_by_period"] == {"Mar 2025": 1.84, "Mar 2026": 1.84}


def test_parse_investor_page_marks_missing_sections_as_none():
    d = parse_investor_page("<html><body><main><h1>Someone</h1></main></body></html>")
    assert d["name"] == "Someone"
    assert d["bulk_deals"] is None and d["block_deals"] is None
    assert d["mid_quarter_filings"] is None
    assert d["quarterly_shareholding"] is None and d["yearly_shareholding"] is None


# ─── reference parsing / tool ────────────────────────────────────────────────

def test_parse_investor_reference_accepts_url_path_and_id():
    assert it.parse_investor_reference(URL) == (
        149987, "/people/149987/massachusetts-institute-of-technology/")
    assert it.parse_investor_reference("/people/149987/massachusetts-institute-of-technology/") == (
        149987, "/people/149987/massachusetts-institute-of-technology/")
    assert it.parse_investor_reference("149987") == (149987, "/people/149987/x/")


async def test_get_investor_holdings_by_url(monkeypatch):
    fake = FakeClient(lambda path, params: PAGE if path == URL and False else (
        PAGE if path == "/people/149987/massachusetts-institute-of-technology/" else None))
    monkeypatch.setattr(it, "get_client", lambda: _async(fake))
    env = await server.get_investor_holdings(URL)
    assert env["status"] == "ok", env
    d = env["data"]
    assert d["investor"]["id"] == 149987
    assert d["investor"]["name"] == "Massachusetts Institute Of Technology"
    assert d["investor"]["url"] == URL
    assert d["investor"]["is_following"] is True
    assert len(d["bulk_deals"]) == 2 and len(d["block_deals"]) == 2
    assert len(d["mid_quarter_filings"]) == 1
    assert d["shareholdings"]["quarterly"]["periods"][-1] == "Jun 2024"
    assert d["summary"] == {
        "bulk_deals_count": 2,
        "block_deals_count": 2,
        "mid_quarter_filings_count": 1,
        "companies_in_quarterly_shareholding": 2,
        "companies_in_yearly_shareholding": 1,
        "latest_quarter": "Jun 2024",
    }
    assert env["warnings"] == []
    assert "csrf-people-secret" not in json.dumps(env)
    assert fake.gets == [("/people/149987/massachusetts-institute-of-technology/", None)]


async def test_get_investor_holdings_by_numeric_id_uses_canonical_redirect_path(monkeypatch):
    fake = FakeClient(lambda path, params: PAGE if path == "/people/149987/x/" else None)
    monkeypatch.setattr(it, "get_client", lambda: _async(fake))
    env = await server.get_investor_holdings("149987")
    assert env["status"] == "ok"
    assert fake.gets == [("/people/149987/x/", None)]


async def test_get_investor_holdings_explains_name_search_is_premium(monkeypatch):
    fake = FakeClient()
    monkeypatch.setattr(it, "get_client", lambda: _async(fake))
    env = await server.get_investor_holdings("Massachusetts Institute of Technology")
    assert env["status"] == "error" and env["error"]["type"] == "invalid_input"
    assert "Premium" in env["reason"] or "premium" in env["reason"]
    assert fake.gets == []


async def test_get_investor_holdings_requires_login(monkeypatch):
    fake = FakeClient()
    fake.logged_in = False
    monkeypatch.setattr(it, "get_client", lambda: _async(fake))
    env = await server.get_investor_holdings("149987")
    assert env["status"] == "error" and env["error"]["type"] == "login_required"
    assert env["error"]["next_tool"] == "screener_login"
    assert fake.gets == []


async def test_get_investor_holdings_404_is_not_found(monkeypatch):
    def handler(path, params):
        request = httpx.Request("GET", "https://www.screener.in" + path)
        return httpx.HTTPStatusError(
            "404", request=request, response=httpx.Response(404, request=request))

    fake = FakeClient(handler)
    monkeypatch.setattr(it, "get_client", lambda: _async(fake))
    env = await server.get_investor_holdings("999999")
    assert env["status"] == "error" and env["error"]["type"] == "not_found"
    assert "999999" in env["reason"]


async def test_get_investor_holdings_missing_sections_warn_not_fake_zeros(monkeypatch):
    minimal = "<html><body><main><h1>Someone</h1></main></body></html>"
    fake = FakeClient(lambda path, params: minimal)
    monkeypatch.setattr(it, "get_client", lambda: _async(fake))
    env = await server.get_investor_holdings("123")
    assert env["status"] == "ok"
    d = env["data"]
    assert d["bulk_deals"] is None and d["block_deals"] is None
    assert d["shareholdings"]["quarterly"] is None
    assert all(v is None for v in d["summary"].values())
    assert len(env["warnings"]) >= 5


def _async(value):
    async def _get():
        return value
    return _get()
