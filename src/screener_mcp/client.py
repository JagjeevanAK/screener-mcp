"""
HTTP client for Screener.in.

Authentication flow:
  1. Saved session cookie (~/.screener-mcp/session.json) from a previous
     sign-in, verified against a login-gated page.
  2. Otherwise SCREENER_USERNAME + SCREENER_PASSWORD env vars, or credentials
     collected by the screener_login tool (never stored).
  3. Session cookie is retained for subsequent requests and saved locally
     (0600) so later runs stay signed in.
  4. CSRF token extracted from pages and sent with POST/state-changing calls.
  5. If no credentials provided, operates in public mode (limited data).
"""

import json
import os
import asyncio
import logging
import random
import time
from pathlib import Path
from typing import Optional
from urllib.parse import urljoin

import httpx
from bs4 import BeautifulSoup

logger = logging.getLogger(__name__)

BASE_URL = "https://www.screener.in"

# Session cookies only (never the password) live here so sign-in survives
# server restarts. Tests monkeypatch this path.
_SESSION_PATH = Path.home() / ".screener-mcp" / "session.json"


def _load_session_cookies() -> list[dict]:
    try:
        data = json.loads(_SESSION_PATH.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    cookies = data.get("cookies") if isinstance(data, dict) else None
    if not isinstance(cookies, list):
        return []
    return [
        c for c in cookies
        if isinstance(c, dict) and isinstance(c.get("name"), str)
        and isinstance(c.get("value"), str) and c["name"]
    ]


def _save_session_cookies(cookies: list[dict]) -> None:
    _SESSION_PATH.parent.mkdir(parents=True, exist_ok=True)
    payload = {"cookies": cookies, "saved_at": int(time.time())}
    _SESSION_PATH.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    try:
        os.chmod(_SESSION_PATH, 0o600)
    except OSError:
        pass


def _clear_saved_session() -> None:
    try:
        _SESSION_PATH.unlink()
    except OSError:
        pass
DEFAULT_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/webp,*/*;q=0.8",
    "Accept-Language": "en-IN,en;q=0.9",
    "Referer": "https://www.screener.in/",
}


# Screener.in answers bursts with 429 Too Many Requests. Cap concurrent
# requests and retry 429/503 with backoff so fan-out tools (technical screens,
# comparisons) degrade into "slower" instead of "half the rows failed".
_MAX_CONCURRENCY = int(os.getenv("SCREENER_MAX_CONCURRENCY", "3"))
# Minimum spacing between request starts (seconds). Screener throttles bursts
# hard — a cold 50-stock screen fired 4-wide got 429s and then stalled
# requests — so pace requests instead of racing into the limit.
_MIN_INTERVAL = float(os.getenv("SCREENER_MIN_INTERVAL", "0.25"))
_MAX_RETRIES = 5
_LOGIN_RETRY_SECONDS = 60.0
_RETRYABLE_TRANSPORT = (
    httpx.ConnectError, httpx.ProxyError, httpx.RemoteProtocolError, httpx.ReadError, httpx.TimeoutException,
)


class ScreenerClient:
    def __init__(self):
        self._client: Optional[httpx.AsyncClient] = None
        self._logged_in = False
        self._last_login_attempt: Optional[float] = None  # time.monotonic()
        self._lock = asyncio.Lock()
        self._semaphore = asyncio.Semaphore(_MAX_CONCURRENCY)
        self._pace_lock = asyncio.Lock()
        self._next_slot = 0.0       # monotonic time the next request may start
        self._cooldown_until = 0.0  # set by any 429 — pauses *all* requests

    @property
    def logged_in(self) -> bool:
        return self._logged_in

    async def _wait_turn(self):
        """Global pacing: honour any active 429 cooldown, then space request
        starts at least _MIN_INTERVAL apart across all concurrent callers."""
        async with self._pace_lock:
            loop = asyncio.get_running_loop()
            now = loop.time()
            start = max(now, self._next_slot, self._cooldown_until)
            self._next_slot = start + _MIN_INTERVAL
        if start > now:
            await asyncio.sleep(start - now)

    def _cool_down(self, seconds: float):
        """A 429 means the whole client is over the limit, not just this request."""
        until = asyncio.get_running_loop().time() + seconds
        self._cooldown_until = max(self._cooldown_until, until)

    async def _get(self, url: str, **kwargs) -> httpx.Response:
        """GET with global pacing, bounded concurrency, a shared 429 cooldown,
        and retry on 429/503 and transient transport errors (incl. timeouts)."""
        await self._ensure_client()
        for attempt in range(_MAX_RETRIES + 1):
            async with self._semaphore:
                await self._wait_turn()
                try:
                    resp = await self._client.get(url, **kwargs)
                except _RETRYABLE_TRANSPORT:
                    if attempt == _MAX_RETRIES:
                        raise
                    self._cool_down(2 ** attempt)
                    continue
            if resp.status_code not in (429, 503) or attempt == _MAX_RETRIES:
                return resp
            retry_after = resp.headers.get("Retry-After", "")
            delay = float(retry_after) if retry_after.isdigit() else 2 ** (attempt + 1)
            self._cool_down(min(delay, 60) + random.uniform(0, 1))
        return resp

    async def _ensure_client(self):
        if self._client is None:
            self._client = httpx.AsyncClient(
                headers=DEFAULT_HEADERS,
                follow_redirects=True,
                timeout=30.0,
            )

    async def _get_csrf_token(self) -> str:
        """Extract CSRF token from Screener's login page."""
        await self._ensure_client()
        resp = await self._client.get(f"{BASE_URL}/login/")
        resp.raise_for_status()
        soup = BeautifulSoup(resp.text, "lxml")
        token_input = soup.find("input", {"name": "csrfmiddlewaretoken"})
        if token_input:
            return token_input.get("value", "")
        # Fallback: extract from cookie
        return self._client.cookies.get("csrftoken", "")

    def _screener_cookies(self) -> list[dict]:
        """Cookies from the current session that are safe to persist."""
        out = []
        for cookie in self._client.cookies.jar:
            if "screener.in" in (cookie.domain or ""):
                out.append({
                    "name": cookie.name,
                    "value": cookie.value,
                    "domain": cookie.domain or ".screener.in",
                    "path": cookie.path or "/",
                })
        return out

    async def _save_session(self) -> None:
        cookies = self._screener_cookies()
        if not cookies:
            return
        try:
            _save_session_cookies(cookies)
        except OSError as exc:
            logger.warning("Could not save Screener session: %s", exc)

    async def _try_saved_session(self) -> bool:
        """Restore a previously saved session cookie and confirm Screener still
        accepts it. A stale cookie is deleted; network errors leave it alone."""
        saved = _load_session_cookies()
        if not saved:
            return False
        await self._ensure_client()
        for c in saved:
            self._client.cookies.set(
                c["name"], c["value"],
                domain=c.get("domain") or ".screener.in",
                path=c.get("path") or "/",
            )
        try:
            resp = await self._get(f"{BASE_URL}/screen/new/")
        except Exception as exc:
            logger.info("Could not verify saved Screener session: %s", type(exc).__name__)
            self._client.cookies.clear()
            return False
        final_url = str(resp.url)
        if resp.status_code == 200 and "/login/" not in final_url and "/register/" not in final_url:
            self._logged_in = True
            logger.info("Restored Screener.in session from saved cookie")
            return True
        self._client.cookies.clear()
        if "/login/" in final_url or "/register/" in final_url or 300 <= resp.status_code < 400:
            _clear_saved_session()
            logger.info("Saved Screener.in session expired — removed it")
        return False

    async def _post_login(self, username: str, password: str) -> bool:
        """POST credentials to Screener and persist the resulting session cookie.
        Credentials are used for this request only — never logged or saved."""
        try:
            await self._ensure_client()
            csrf = await self._get_csrf_token()
            resp = await self._client.post(
                f"{BASE_URL}/login/",
                data={
                    "username": username,
                    "password": password,
                    "csrfmiddlewaretoken": csrf,
                    "next": "/",
                },
                headers={"Referer": f"{BASE_URL}/login/"},
            )
            # Successful login redirects to home; still on /login/ means failure
            if "/login/" not in str(resp.url):
                self._logged_in = True
                await self._save_session()
                logger.info("Logged in to Screener.in successfully")
                return True
            logger.warning("Screener login failed — check credentials")
            return False
        except Exception as exc:
            logger.error("Login error: %s", type(exc).__name__)
            return False

    async def login(self) -> bool:
        """Login using a saved session cookie, then env var credentials.
        Returns True if signed in."""
        async with self._lock:
            if self._logged_in:
                return True
            # A failed login is retried on later calls, but at most once per
            # _LOGIN_RETRY_SECONDS so a bad password can't hammer Screener.
            now = time.monotonic()
            if (self._last_login_attempt is not None
                    and now - self._last_login_attempt < _LOGIN_RETRY_SECONDS):
                return False
            self._last_login_attempt = now
            if await self._try_saved_session():
                return True

            username = os.getenv("SCREENER_USERNAME", "")
            password = os.getenv("SCREENER_PASSWORD", "")
            if not username or not password:
                logger.info("No Screener credentials set — running in public mode (limited data)")
                return False
            return await self._post_login(username, password)

    async def login_with_credentials(self, username: str, password: str) -> bool:
        """Sign in with credentials supplied by the user via screener_login.

        Not throttled like the env-var path (the user explicitly asked to sign
        in), and the credentials are never stored — only the session cookie is.
        """
        username = (username or "").strip()
        password = password or ""
        if not username or not password:
            return False
        async with self._lock:
            if self._logged_in:
                return True
            self._last_login_attempt = time.monotonic()
            return await self._post_login(username, password)

    async def get_html(self, path: str, params: Optional[dict] = None) -> str:
        """Fetch an HTML page from Screener.in."""
        url = urljoin(BASE_URL, path)
        resp = await self._get(url, params=params or {})
        resp.raise_for_status()
        # Detect silent redirect to login/register page
        final_url = str(resp.url)
        if "/login/" in final_url or "/register/" in final_url:
            raise PermissionError("Screener.in requires login for this feature.")
        return resp.text

    async def post_html(self, path: str, referer: str = "") -> str:
        """POST to a Screener.in AJAX endpoint and return the HTML fragment.

        Screener's peers endpoint accepts POST only (GET answers 405) and
        requires the Django CSRF token from the session cookie."""
        await self._ensure_client()
        url = urljoin(BASE_URL, path)
        headers = {
            **DEFAULT_HEADERS,
            "X-Requested-With": "XMLHttpRequest",
            "X-CSRFToken": self._client.cookies.get("csrftoken", ""),
        }
        if referer:
            headers["Referer"] = referer
        async with self._semaphore:
            await self._wait_turn()
            resp = await self._client.post(url, headers=headers)
        resp.raise_for_status()
        return resp.text

    async def post_form(self, path: str, data: dict, params: Optional[dict] = None,
                        referer: str = "") -> httpx.Response:
        """POST a regular HTML form (not an AJAX endpoint), e.g. saving a screen.

        Returns the raw response without following redirects so callers can see
        where Screener sent the browser (usually /screens/<id>/<slug>/). CSRF
        token comes from the form's hidden input, falling back to the cookie."""
        await self._ensure_client()
        url = urljoin(BASE_URL, path)
        headers = {**DEFAULT_HEADERS, "Origin": BASE_URL}
        if referer:
            headers["Referer"] = referer
        token = data.get("csrfmiddlewaretoken") or self._client.cookies.get("csrftoken", "")
        if token:
            headers["X-CSRFToken"] = token
        for attempt in range(_MAX_RETRIES + 1):
            async with self._semaphore:
                await self._wait_turn()
                try:
                    resp = await self._client.post(
                        url, params=params or {}, data=data, headers=headers,
                        follow_redirects=False,
                    )
                except _RETRYABLE_TRANSPORT:
                    if attempt == _MAX_RETRIES:
                        raise
                    self._cool_down(2 ** attempt)
                    continue
            if resp.status_code not in (429, 503) or attempt == _MAX_RETRIES:
                return resp
            retry_after = resp.headers.get("Retry-After", "")
            delay = float(retry_after) if retry_after.isdigit() else 2 ** (attempt + 1)
            self._cool_down(min(delay, 60) + random.uniform(0, 1))
        return resp

    async def get_json(self, path: str, params: Optional[dict] = None) -> dict | list:
        """Fetch a JSON endpoint from Screener.in."""
        url = urljoin(BASE_URL, path)
        resp = await self._get(
            url,
            params=params or {},
            headers={**DEFAULT_HEADERS, "Accept": "application/json, text/javascript, */*; q=0.01",
                     "X-Requested-With": "XMLHttpRequest"},
        )
        resp.raise_for_status()
        return resp.json()

    async def close(self):
        if self._client:
            await self._client.aclose()
            self._client = None


# Module-level singleton
_client: Optional[ScreenerClient] = None
_client_init_lock = asyncio.Lock()


async def get_client() -> ScreenerClient:
    global _client
    if _client is None:
        # Publish the singleton only after login finishes, so a concurrent
        # first caller can't grab a half-initialised, logged-out client.
        async with _client_init_lock:
            if _client is None:
                client = ScreenerClient()
                await client.login()
                _client = client
    elif not _client.logged_in:
        # Start-up login failed (network blip, Screener hiccup) — try again.
        await _client.login()
    return _client
