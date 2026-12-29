"""
Screener.in investor pages (`/people/<id>/<slug>/`): shareholdings and deals.

The page is visible to any signed-in Screener.in user; the People search index
(`/people/`) is redirected to /premium/ for non-premium accounts, so this tool
resolves an investor only from a page URL or numeric ID — it does not bypass
that paywall.
"""

import re

import httpx

from ..client import get_client
from ..core.envelope import ToolError, ToolResult
from ..parsers.screener import parse_investor_page

_PEOPLE_PATH_RE = re.compile(r"/people/(\d+)(?:/([^/?#]+))?/?")


def parse_investor_reference(investor: str) -> tuple[int, str]:
    """Return (people_id, path) from a /people/... URL, path, or numeric ID."""
    ref = str(investor or "").strip()
    if not ref:
        raise ToolError("Pass the investor's Screener.in /people/ URL or numeric ID.", "invalid_input")
    match = _PEOPLE_PATH_RE.search(ref)
    if match:
        people_id = int(match.group(1))
        slug = match.group(2) or "x"
        return people_id, f"/people/{people_id}/{slug}/"
    if ref.isdigit():
        people_id = int(ref)
        # Screener redirects any slug to the canonical one; the bare ID 404s.
        return people_id, f"/people/{people_id}/x/"
    raise ToolError(
        "Provide the investor's Screener.in People-page URL or numeric investor ID "
        "(e.g. 'https://www.screener.in/people/149987/massachusetts-institute-of-technology/' "
        "or '149987'). Screener.in's investor name search (/people/) is a Premium-only "
        "feature on free accounts, so lookup by name alone is not available.",
        "invalid_input",
    )


async def get_investor_holdings(investor: str) -> ToolResult:
    """Fetch a Screener.in investor page and return holdings/deals data."""
    people_id, path = parse_investor_reference(investor)
    client = await get_client()
    if not client.logged_in:
        raise PermissionError("Investor holdings pages on Screener.in require a signed-in account.")
    try:
        html = await client.get_html(path)
    except httpx.HTTPStatusError as exc:
        if exc.response.status_code == 404:
            raise ToolError(
                f"No Screener.in investor page found for ID {people_id}.",
                "not_found",
            ) from None
        raise

    parsed = parse_investor_page(html)
    if parsed.get("name") is None and all(
        parsed.get(key) is None
        for key in ("bulk_deals", "block_deals", "mid_quarter_filings",
                    "quarterly_shareholding", "yearly_shareholding")
    ):
        raise ToolError(
            "Couldn't read the investor page — Screener.in's layout may have changed.",
            "upstream_error",
        )

    warnings = []
    for key, label in (
        ("bulk_deals", "Bulk Deals"),
        ("block_deals", "Block Deals"),
        ("mid_quarter_filings", "Mid-quarter filings"),
    ):
        if parsed.get(key) is None:
            warnings.append(f"{label} section not found on the investor page — layout may have changed.")
    if parsed.get("quarterly_shareholding") is None:
        warnings.append("Quarterly shareholding table not found on the investor page.")
    if parsed.get("yearly_shareholding") is None:
        warnings.append("Yearly shareholding table not found on the investor page.")

    def count(key: str):
        value = parsed.get(key)
        return len(value) if value is not None else None

    quarterly = parsed.get("quarterly_shareholding")
    yearly = parsed.get("yearly_shareholding")
    latest_quarter = quarterly["periods"][-1] if quarterly and quarterly.get("periods") else None

    data = {
        "investor": {
            "id": parsed.get("people_id") or people_id,
            "name": parsed.get("name"),
            "url": parsed.get("url"),
            "is_following": parsed.get("is_following"),
        },
        "bulk_deals": parsed.get("bulk_deals"),
        "block_deals": parsed.get("block_deals"),
        "mid_quarter_filings": parsed.get("mid_quarter_filings"),
        "shareholdings": {
            "quarterly": quarterly,
            "yearly": yearly,
        },
        "summary": {
            "bulk_deals_count": count("bulk_deals"),
            "block_deals_count": count("block_deals"),
            "mid_quarter_filings_count": count("mid_quarter_filings"),
            "companies_in_quarterly_shareholding": (
                len(quarterly["companies"]) if quarterly else None
            ),
            "companies_in_yearly_shareholding": len(yearly["companies"]) if yearly else None,
            "latest_quarter": latest_quarter,
        },
    }
    return ToolResult(data=data, warnings=warnings)
