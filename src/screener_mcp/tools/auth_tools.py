"""
Chat-based Screener.in sign-in.

Credentials are collected through MCP elicitation (a form rendered by the MCP
client, filled in by the user) — never as tool arguments — and are used once
to call Screener's login endpoint. They are never stored, logged or returned
in the tool result. Only the resulting session cookie is saved locally so
later tool calls stay signed in.
"""

from typing import Literal

from mcp.server.elicitation import (
    CancelledElicitation,
    DeclinedElicitation,
    ElicitationResult,
)
from mcp.server.mcpserver import Context
from mcp.server.mcpserver.resolve import Elicit
from pydantic import BaseModel, Field

from ..client import get_client
from ..core.envelope import ToolError, ToolResult


class ScreenerCredentials(BaseModel):
    """Sign-in form fields shown to the user inside the MCP client."""

    email: str = Field(
        title="Screener.in email",
        description="Email of your free Screener.in account",
        json_schema_extra={"format": "email"},
    )
    password: str = Field(
        title="Screener.in password",
        description="Used once to sign in and never stored. Shown only in this form, never in the chat.",
        min_length=1,
    )


class LoginState(BaseModel):
    """Outcome that skips the form."""

    state: Literal["already_signed_in", "elicitation_unsupported"]


async def resolve_login_credentials(ctx: Context) -> Elicit[ScreenerCredentials] | LoginState:
    """Resolver for screener_login: ask for credentials only when needed and
    only if the client supports forms (otherwise return instructions)."""
    client = await get_client()
    if client.logged_in:
        return LoginState(state="already_signed_in")
    caps = ctx.client_capabilities
    if caps is None or caps.elicitation is None:
        return LoginState(state="elicitation_unsupported")
    return Elicit(
        "Sign in to Screener.in to enable stock screening. Enter your free Screener.in email and "
        "password below. The values go straight to the MCP server and are not shown to the assistant; "
        "only the session cookie is saved locally.",
        ScreenerCredentials,
    )


async def sign_in(outcome: ElicitationResult[ScreenerCredentials | LoginState]) -> ToolResult:
    """Complete screener_login from the resolved form outcome."""
    if isinstance(outcome, (DeclinedElicitation, CancelledElicitation)):
        raise ToolError(
            "Screener.in sign-in was cancelled — no credentials were sent. Call screener_login "
            "again when you're ready, or keep using the no-login tools.",
            "login_cancelled",
        )
    data = outcome.data
    if isinstance(data, LoginState):
        if data.state == "already_signed_in":
            return ToolResult(data={"logged_in": True, "already_signed_in": True})
        raise ToolError(
            "This MCP client cannot show the sign-in form. Use a client that supports MCP "
            "elicitation, or set SCREENER_USERNAME and SCREENER_PASSWORD environment variables "
            "and restart the server (register free at https://www.screener.in/register/).",
            "login_unsupported",
            hint="Environment variables remain fully supported for clients without form support.",
        )

    client = await get_client()
    ok = await client.login_with_credentials(data.email, data.password)
    if not ok:
        raise ToolError(
            "Screener.in rejected that email/password (or was unreachable). Check your credentials "
            "and call screener_login again. If you sign in to Screener.in with Google or Apple, set "
            "a password through Screener's 'Forgot password' flow first, or use SCREENER_USERNAME / "
            "SCREENER_PASSWORD.",
            "login_failed",
        )
    return ToolResult(data={"logged_in": True, "already_signed_in": False})
