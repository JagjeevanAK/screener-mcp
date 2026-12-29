"""
Screener.in saved screens: list, read, create and update the user's own
screens so they appear in Screener.in's GUI.

Endpoints used (all require a signed-in Screener.in session):
  list   GET  /explore/                  “Your screens” card
  read   GET  /screens/<id>/<slug>/      title, description, query, result count
  form   GET  /screen/save/?query=...    create form (or &source_id=<id> to edit)
  save   POST /screen/save/              CSRF-protected form; redirects to the screen
"""

import re
from urllib.parse import urlparse

from ..client import BASE_URL, get_client
from ..core.envelope import ToolError, ToolResult
from ..parsers.screener import (
    parse_save_screen_form,
    parse_saved_screen,
    parse_saved_screens,
)

MAX_NAME_LENGTH = 50
MAX_QUERY_LENGTH = 1500


def _require_login(client) -> None:
    if not client.logged_in:
        raise PermissionError("Sign in to Screener.in to access your saved screens.")


def _screen_summary(screen: dict) -> dict:
    return {"id": screen.get("id"), "name": screen.get("name")}


async def _load_screens(client) -> list[dict]:
    html = await client.get_html("/explore/")
    screens = parse_saved_screens(html)
    if screens is None:
        raise PermissionError(
            "Your saved screens require a signed-in Screener.in session "
            "(the 'Your screens' section was not present on /explore/)."
        )
    return screens


def _resolve_screen(reference: str | int, screens: list[dict]) -> dict:
    ref = str(reference or "").strip()
    if not ref:
        raise ToolError("Pass a saved screen ID, URL, or name.", "invalid_input")

    match = re.search(r"/screens/(\d+)(?:/[^/?#]+)?", ref)
    screen_id = int(match.group(1)) if match else (int(ref) if ref.isdigit() else None)
    if screen_id is not None:
        for screen in screens:
            if screen.get("id") == screen_id:
                return screen
        raise ToolError(
            f"Screen {screen_id} is not in your saved Screener.in screens. "
            "Call list_saved_screens to see your screens.",
            "not_found",
            available=[_screen_summary(s) for s in screens[:50]],
        )

    needle = ref.lower()
    exact = [s for s in screens if (s.get("name") or "").lower() == needle]
    matches = exact or [s for s in screens if needle in (s.get("name") or "").lower()]
    if len(matches) == 1:
        return matches[0]
    if len(matches) > 1:
        raise ToolError(
            f"Multiple saved screens match '{ref}' — pass the screen ID or full name.",
            "ambiguous",
            candidates=[_screen_summary(s) for s in matches[:10]],
        )
    raise ToolError(
        f"No saved screen matches '{ref}'. Call list_saved_screens to see your screens.",
        "not_found",
        available=[_screen_summary(s) for s in screens[:50]],
    )


async def _load_save_form(client, params: dict | None = None) -> dict:
    html = await client.get_html("/screen/save/", params=params or None)
    form = parse_save_screen_form(html)
    if form is None or not form.get("csrf_token"):
        raise ToolError(
            "Couldn't load Screener.in's save-screen form — the page layout may have changed.",
            "upstream_error",
        )
    return form


def _finish_save(response, *, action: str, name: str, query: str,
                 description: str, public: bool) -> ToolResult:
    """Turn Screener's POST response (redirect to the saved screen) into data."""
    location = response.headers.get("location", "")
    if "/login/" in location or "/register/" in location:
        raise PermissionError("Your Screener.in session expired while saving the screen.")
    if response.status_code in (301, 302, 303, 307, 308) or location:
        match = re.search(r"/screens/(\d+)/([^/?#]+)/?", location)
        if not match:
            raise ToolError(
                f"Screener.in answered with an unexpected redirect ({location or response.status_code}) "
                "instead of the saved screen.",
                "upstream_error",
            )
        screen_id, slug = int(match.group(1)), match.group(2)
        return ToolResult(data={
            "action": action,
            "id": screen_id,
            "name": name,
            "query": query,
            "description": description,
            "public": public,
            "slug": slug,
            "url": f"{BASE_URL}/screens/{screen_id}/{slug}/",
        })

    if response.status_code == 200:
        form = parse_save_screen_form(response.text)
        errors = form.get("errors", []) if form else []
        if errors:
            raise ToolError(
                "Screener.in rejected the screen: " + "; ".join(errors),
                "invalid_input",
                errors=errors,
            )
        raise ToolError(
            "Screener.in did not confirm saving the screen (HTTP 200, no redirect) — "
            "the page layout may have changed.",
            "upstream_error",
        )

    response.raise_for_status()
    raise ToolError(
        f"Screener.in returned HTTP {response.status_code} while saving the screen.",
        "upstream_error",
    )


async def list_saved_screens() -> ToolResult:
    """List the signed-in user's custom screens from Screener.in."""
    client = await get_client()
    _require_login(client)
    screens = await _load_screens(client)
    warnings = []
    if not screens:
        warnings.append("No saved screens yet. Use save_screen(name, query, description) to create one.")
    return ToolResult(data={"count": len(screens), "screens": screens}, warnings=warnings)


async def get_saved_screen(screen: str) -> ToolResult:
    """Read one of the user's saved screens: metadata, query and result count."""
    client = await get_client()
    _require_login(client)
    screens = await _load_screens(client)
    item = _resolve_screen(screen, screens)
    path = urlparse(item["url"]).path if item.get("url") else f"/screens/{item['id']}/"
    try:
        html = await client.get_html(path)
    except Exception as exc:
        import httpx
        if isinstance(exc, httpx.HTTPStatusError) and exc.response.status_code == 404:
            raise ToolError(
                f"Saved screen {item['id']} ({item.get('name')}) returned 404 on Screener.in.",
                "not_found",
            ) from None
        raise
    parsed = parse_saved_screen(html)
    if parsed.get("id") is None or parsed.get("query") is None:
        raise ToolError(
            "Couldn't read the saved screen page — Screener.in's layout may have changed.",
            "upstream_error",
        )
    parsed["id"] = int(parsed["id"])
    for key in ("name", "slug", "url"):
        if not parsed.get(key) and item.get(key):
            parsed[key] = item[key]
    return ToolResult(data=parsed)


async def save_screen(name: str, query: str, description: str, public: bool = False) -> ToolResult:
    """Create a new saved screen on Screener.in."""
    name = (name or "").strip()
    query = (query or "").strip()
    description = (description or "").strip()
    if not name:
        raise ToolError("`name` is required. Screener.in uses it as the screen title.", "invalid_input")
    if len(name) > MAX_NAME_LENGTH:
        raise ToolError(
            f"`name` must be {MAX_NAME_LENGTH} characters or fewer (Screener.in's limit).",
            "invalid_input",
        )
    if not query:
        raise ToolError("`query` is required — a Screener.in query such as "
                        "'Market Capitalization > 500 AND Return on equity > 15'.", "invalid_input")
    if len(query) > MAX_QUERY_LENGTH:
        raise ToolError(f"`query` must be {MAX_QUERY_LENGTH} characters or fewer (Screener.in's limit).",
                        "invalid_input")
    if not description:
        raise ToolError("`description` is required by Screener.in.", "invalid_input")

    client = await get_client()
    _require_login(client)
    form = await _load_save_form(client, params={"query": query})
    data = {
        "csrfmiddlewaretoken": form["csrf_token"],
        **form["hidden_fields"],
        "query": query,
        "name": name,
        "description": description,
    }
    if public:
        data["public"] = "on"
    else:
        data.pop("public", None)
    response = await client.post_form(
        "/screen/save/", data=data, params={"query": query},
        referer=f"{BASE_URL}/screen/save/",
    )
    return _finish_save(response, action="created", name=name, query=query,
                        description=description, public=bool(public))


async def update_saved_screen(screen: str, query: str | None = None, name: str | None = None,
                              description: str | None = None, public: bool | None = None) -> ToolResult:
    """Update an existing saved screen (query, name, description, privacy)."""
    if query is None and name is None and description is None and public is None:
        raise ToolError(
            "Provide at least one of `query`, `name`, `description`, or `public` to update.",
            "invalid_input",
        )
    if query is not None:
        query = query.strip()
        if not query:
            raise ToolError("`query` cannot be empty.", "invalid_input")
        if len(query) > MAX_QUERY_LENGTH:
            raise ToolError(f"`query` must be {MAX_QUERY_LENGTH} characters or fewer (Screener.in's limit).",
                            "invalid_input")
    if name is not None:
        name = name.strip()
        if not name:
            raise ToolError("`name` cannot be empty.", "invalid_input")
        if len(name) > MAX_NAME_LENGTH:
            raise ToolError(f"`name` must be {MAX_NAME_LENGTH} characters or fewer (Screener.in's limit).",
                            "invalid_input")
    if description is not None:
        description = description.strip()
        if not description:
            raise ToolError("`description` cannot be empty — Screener.in requires it.", "invalid_input")

    client = await get_client()
    _require_login(client)
    screens = await _load_screens(client)
    item = _resolve_screen(screen, screens)
    screen_id = int(item["id"])

    get_params = {"source_id": str(screen_id)}
    if query is not None:
        get_params["query"] = query
    form = await _load_save_form(client, params=get_params)

    merged_query = query if query is not None else (form["hidden_fields"].get("query") or "").strip()
    if not merged_query:
        raise ToolError("Screener.in's edit form came back without a query — the page layout may have changed.",
                        "upstream_error")
    if len(merged_query) > MAX_QUERY_LENGTH:
        raise ToolError(f"`query` must be {MAX_QUERY_LENGTH} characters or fewer (Screener.in's limit).",
                        "invalid_input")
    merged_name = name if name is not None else form["name"]
    if not merged_name:
        raise ToolError("The existing screen has no name and none was provided.", "invalid_input")
    if len(merged_name) > MAX_NAME_LENGTH:
        raise ToolError(f"`name` must be {MAX_NAME_LENGTH} characters or fewer (Screener.in's limit).",
                        "invalid_input")
    merged_description = description if description is not None else form["description"]
    if not merged_description:
        raise ToolError("The existing screen has no description and none was provided.", "invalid_input")
    merged_public = bool(public) if public is not None else bool(form["public"])

    data = {
        "csrfmiddlewaretoken": form["csrf_token"],
        **form["hidden_fields"],
        "query": merged_query,
        "name": merged_name,
        "description": merged_description,
    }
    if merged_public:
        data["public"] = "on"
    else:
        data.pop("public", None)
    response = await client.post_form(
        "/screen/save/",
        data=data,
        params={"query": merged_query, "source_id": str(screen_id)},
        referer=f"{BASE_URL}/screen/save/",
    )
    return _finish_save(response, action="updated", name=merged_name, query=merged_query,
                        description=merged_description, public=merged_public)
