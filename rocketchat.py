"""
RocketChat MCP Server for LibreChat users.

Runs as a streamable-http MCP server (Docker). Credentials are split:
  - Server URL: set once server-side via ROCKETCHAT_SERVER_URL env var (admin-configured).
  - Per-user auth: passed via LibreChat MCP customUserVars in HTTP request headers:
      X-RocketChat-User-Id      — your Rocket.Chat user ID
      X-RocketChat-Auth-Token   — your Rocket.Chat personal access token

Capabilities:
  - Search, retrieve, and summarize messages from channels and DMs
  - Read unread messages grouped by room
  - Mark rooms as read
  - Natural-language date input: all date parameters accept expressions like
    "last monday", "yesterday", "2 days ago" in addition to ISO 8601 strings

Env vars (server-side, set in docker-compose.yaml by admin):
  ROCKETCHAT_SERVER_URL  — Rocket.Chat URL (e.g. https://chat.company.com)
  MCP_TRANSPORT          — streamable-http (default) or stdio
  MCP_PORT               — 3011 (default)
  MCP_HOST               — 0.0.0.0 (default)

Auth fallback for stdio / local dev:
  Set ROCKETCHAT_USER_ID + ROCKETCHAT_AUTH_TOKEN (or ROCKETCHAT_USERNAME + ROCKETCHAT_PASSWORD)
  alongside ROCKETCHAT_SERVER_URL in env or via CLI args.
"""
import argparse
import functools
import inspect
import logging
import os
import re
import sys

from datetime import datetime, timezone
from typing import Any

import dateparser
import httpx
from mcp.server.fastmcp import FastMCP


class RocketChatAPIError(Exception):
    """Raised when the Rocket.Chat API returns an error (HTTP 4xx/5xx or success: false)."""
    def __init__(self, message: str, status_code: int | None = None, endpoint: str = ""):
        self.status_code = status_code
        self.endpoint = endpoint
        super().__init__(message)


def setup_logging():
    log_dir = os.path.dirname(os.path.abspath(__file__))
    log_file = os.path.join(log_dir, "rocketchat_mcp.log")
    stream_handler = logging.StreamHandler(sys.stderr)
    stream_handler.setFormatter(
        logging.Formatter("%(asctime)s - %(name)s - %(levelname)s - %(message)s")
    )
    file_handler = logging.FileHandler(log_file, encoding="utf-8")
    file_handler.setFormatter(
        logging.Formatter("%(asctime)s - %(name)s - %(levelname)s - %(message)s")
    )
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
        handlers=[file_handler, stream_handler],
        force=True,
    )
    logger = logging.getLogger("RocketChatMCP")
    logger.info("Logging initialized. Log file: %s", log_file)
    return logger


main_logger = setup_logging()


def _env(key: str, default: str | None = None) -> str | None:
    v = os.environ.get(key)
    return v if v else default


def _get_http_host() -> str:
    return _env("MCP_HOST") or "0.0.0.0"


def _get_http_port() -> int:
    try:
        return int(_env("MCP_PORT") or "3011")
    except ValueError:
        return 3011


MCP_INSTRUCTIONS = """You are a Rocket.Chat assistant. You can search, retrieve, and summarize messages from channels and DMs.

**Common workflows:**

Summarize a channel over a time period:
1. find_channel("channel-name") → get the room_id
2. get_room_messages_since(room_id, since_ts="2026-03-06T00:00:00Z") → read all messages since that date

Find mentions of a topic across all channels:
→ search_messages(query="Donald Trump")

Find messages in a specific channel:
→ search_messages(query="budget", room_name="account-management")

Read a DM with a colleague:
1. find_channel("Alex Schuessler") → get the DM room_id
2. get_channel_messages(room_id, count=50) → read the conversation

Read and summarize unread messages:
1. get_unread_messages() → returns all unread messages grouped by room with full text
2. Summarize each room's content directly from the returned messages (no extra tool call needed)
3. After presenting the summary, ALWAYS ask:
   "Would you like me to mark any of these rooms as read?"
4. If the user confirms → mark_room_as_read(room_id=...) for a single room, or
   mark_multiple_rooms_as_read(room_ids=[...]) to mark all confirmed rooms at once

**Disambiguation rule:**
If a tool returns a response starting with "AMBIGUOUS:", present the listed options to the user
and ask which one they meant. Once the user clarifies, retry the tool with the exact room_id
shown in the list — never guess.

**Never invent room IDs, usernames, or message content.** Always use tool results only."""

mcp = FastMCP(
    "rocketchat",
    instructions=MCP_INSTRUCTIONS,
    host=_get_http_host(),
    port=_get_http_port(),
)
main_logger.info("FastMCP server initialized with name 'rocketchat'")


class RocketChatAPI:
    def __init__(self, server_url, username=None, password=None, user_id=None, auth_token=None):
        self.server_url = server_url.rstrip("/")
        self.logger = logging.getLogger("RocketChatAPI")
        self.auth_token = None
        self.user_id = None
        self.username = username
        self.password = password

        self.logger.info("Initializing RocketChat API client for server: %s", self.server_url)

        if auth_token and user_id:
            self.auth_token = auth_token
            self.user_id = user_id
            self.logger.info("Initialized with auth token and user ID")
        elif username and password:
            self.logger.info("Will login with username: %s", username)
        else:
            self.logger.error("No valid authentication method provided")
            raise ValueError("Provide either username/password or user_id/auth_token")

    async def login(self, username, password):
        url = f"{self.server_url}/api/v1/login"
        self.logger.info("Attempting login for user: %s", username)
        async with httpx.AsyncClient() as client:
            try:
                response = await client.post(url, json={"user": username, "password": password})
                response.raise_for_status()
                data = response.json()
                if data.get("status") != "success":
                    self.logger.error("Login failed: %s (url=%s)", data, url)
                    raise Exception("Login failed")
                self.auth_token = data["data"]["authToken"]
                self.user_id = data["data"]["userId"]
                self.logger.info("Login successful for user: %s", username)
            except Exception as e:
                self.logger.error("Login error: %s (url=%s)", e, url)
                raise

    def _headers(self):
        return {
            "X-Auth-Token": self.auth_token,
            "X-User-Id": self.user_id,
            "Content-type": "application/json",
        }

    @staticmethod
    def _error_from_body(body: dict | None) -> str:
        if not body or not isinstance(body, dict):
            return "Unknown error"
        return (
            body.get("error")
            or body.get("message")
            or body.get("reason")
            or "Unknown error"
        )

    async def async_request(self, method: str, endpoint: str, json_data=None, params=None):
        """Make async HTTP request to RocketChat API. Raises RocketChatAPIError on API errors."""
        url = f"{self.server_url}/api/v1/{endpoint}"
        self.logger.info("Making %s request to %s", method, endpoint)
        async with httpx.AsyncClient() as client:
            try:
                response = await client.request(
                    method, url,
                    headers=self._headers(),
                    json=json_data,
                    params=params,
                    timeout=30.0,
                )
                try:
                    result = response.json()
                except Exception:
                    result = None

                if not response.is_success:
                    msg = self._error_from_body(result) if result else response.text or response.reason_phrase
                    self.logger.error("%s %s HTTP %s: %s", method, endpoint, response.status_code, msg)
                    raise RocketChatAPIError(msg, status_code=response.status_code, endpoint=endpoint)

                if isinstance(result, dict) and result.get("success") is False:
                    msg = self._error_from_body(result)
                    self.logger.error("%s %s API error: %s", method, endpoint, msg)
                    raise RocketChatAPIError(msg, endpoint=endpoint)

                self.logger.info("Request %s %s successful", method, endpoint)
                return result
            except RocketChatAPIError:
                raise
            except httpx.HTTPStatusError as e:
                try:
                    body = e.response.json()
                except Exception:
                    body = None
                msg = self._error_from_body(body) if body else (e.response.text or str(e))
                self.logger.error("%s %s error: %s", method, endpoint, msg)
                raise RocketChatAPIError(msg, status_code=e.response.status_code, endpoint=endpoint)
            except Exception as e:
                self.logger.error("%s %s error: %s", method, endpoint, e)
                raise


# Credential 5-tuple: (server_url, username, password, user_id, auth_token).
CredentialsT = tuple[str | None, str | None, str | None, str | None, str | None]


def _get_credentials(request: Any = None) -> CredentialsT:
    """Return (server_url, username, password, user_id, auth_token).

    server_url: always from env (ROCKETCHAT_SERVER_URL) — fixed by admin, never from headers.
    auth: from request headers first (LibreChat per-user customUserVars), then env fallback
          for stdio / local dev.
    """
    url = _env("ROCKETCHAT_SERVER_URL") or _env("ROCKETCHAT_URL")
    if url:
        url = url.strip().rstrip("/")

    # Auth from request headers (per-user, set via LibreChat MCP customUserVars)
    if request is not None:
        headers = getattr(request, "headers", None)
        if headers and callable(getattr(headers, "get", None)):
            user_id = headers.get("X-RocketChat-User-Id") or headers.get("X-RocketChat-User-ID")
            auth_token = headers.get("X-RocketChat-Auth-Token")
            if user_id and auth_token:
                return (url, None, None, str(user_id), str(auth_token))
            user = headers.get("X-RocketChat-Username") or headers.get("X-RocketChat-User")
            password = headers.get("X-RocketChat-Password") or headers.get("X-RocketChat-Pass")
            if user and password:
                return (url, str(user), str(password), None, None)

    # Fallback: auth from env (stdio / local dev)
    user_id = _env("ROCKETCHAT_USER_ID")
    auth_token = _env("ROCKETCHAT_AUTH_TOKEN")
    if user_id and auth_token:
        return (url, None, None, user_id, auth_token)
    user = _env("ROCKETCHAT_USERNAME") or _env("ROCKETCHAT_USER")
    password = _env("ROCKETCHAT_PASSWORD") or _env("ROCKETCHAT_PASS")
    if user and password:
        return (url, user, password, None, None)

    return (url, None, None, None, None)


def _get_current_request() -> Any:
    """Get the current HTTP request from MCP context (when using Streamable HTTP)."""
    try:
        ctx = mcp.get_context()
        if ctx and getattr(ctx, "request_context", None) and getattr(ctx.request_context, "request", None):
            return ctx.request_context.request
    except LookupError:
        pass
    return None


async def get_client() -> "RocketChatAPI | str":
    """Create a per-request RocketChatAPI client from the current request headers or env.

    Returns a RocketChatAPI instance on success, or an error string on failure.
    server_url is always read from env (admin-configured); auth tokens come from
    request headers (LibreChat customUserVars) or env fallback for stdio/local dev.
    """
    request = _get_current_request()
    server_url, username, password, user_id, auth_token = _get_credentials(request)

    if not server_url:
        return (
            "Rocket.Chat server URL not configured. "
            "Set ROCKETCHAT_SERVER_URL in the server environment (docker-compose.yaml)."
        )
    if not (user_id and auth_token) and not (username and password):
        return (
            "Rocket.Chat credentials missing. "
            "Provide X-RocketChat-User-Id and X-RocketChat-Auth-Token in your LibreChat MCP config "
            "(customUserVars), or set ROCKETCHAT_USER_ID / ROCKETCHAT_AUTH_TOKEN env vars for local use."
        )
    try:
        if user_id and auth_token:
            return RocketChatAPI(server_url, user_id=user_id, auth_token=auth_token)
        else:
            client = RocketChatAPI(server_url, username=username, password=password)
            await client.login(username, password)
            return client
    except Exception as e:
        main_logger.error("Failed to initialize RocketChat client: %s", e)
        return f"Failed to connect to Rocket.Chat: {e}"


def _tool_error(e: Exception) -> str:
    if isinstance(e, RocketChatAPIError):
        return f"Rocket.Chat API error: {e}"
    return f"Error: {e}"


ROOM_TYPE_LABELS: dict[str, str] = {
    "d": "DM",
    "c": "Channel",
    "p": "Private",
    "l": "Livechat",
    "v": "VoIP",
}


def _room_display_name(room: dict) -> str:
    return (
        room.get("fname")
        or room.get("name")
        or ", ".join(room.get("usernames") or [])
        or "N/A"
    )


def _room_type_label(room: dict) -> str:
    return ROOM_TYPE_LABELS.get(room.get("t") or "", room.get("t") or "Room")


async def _get_room_type_by_id(client: "RocketChatAPI", room_id: str) -> str | None:
    """Resolve room type (c/p/d) from room_id via rooms.get. Returns None if not found."""
    result = await client.async_request("GET", "rooms.get")
    for room in result.get("update") or []:
        if room.get("_id") == room_id:
            return room.get("t") or None
    return None


def _history_endpoint_for_room_type(room_type: str) -> str | None:
    if room_type == "c":
        return "channels.history"
    if room_type == "p":
        return "groups.history"
    if room_type == "d":
        return "im.history"
    return None


async def _fetch_room_history(
    client: "RocketChatAPI",
    room_id: str,
    room_type: str,
    oldest: str | None,
    max_per_page: int = 50,
) -> list[dict]:
    """Fetch all messages with text from a room since `oldest`, handling pagination."""
    endpoint = _history_endpoint_for_room_type(room_type)
    if not endpoint:
        return []
    messages: list[dict] = []
    offset = 0
    while True:
        params: dict = {"roomId": room_id, "count": max_per_page, "offset": offset}
        if oldest:
            params["oldest"] = oldest
        resp = await client.async_request("GET", endpoint, params=params)
        batch = [m for m in (resp.get("messages") or []) if m.get("msg")]
        messages.extend(batch)
        if len(batch) < max_per_page:
            break
        offset += max_per_page
    return messages


def _normalize_ts(ts: Any) -> str:
    """Normalize Rocket.Chat timestamp field to ISO string."""
    if isinstance(ts, dict):
        date_val = ts.get("$date")
        if isinstance(date_val, str):
            return date_val
        if isinstance(date_val, (int, float)):
            return datetime.fromtimestamp(date_val / 1000, tz=timezone.utc).isoformat()
    if isinstance(ts, str):
        return ts
    return "N/A"


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _parse_date_input(value: str, end_of_day: bool = False) -> str:
    """Normalize any date expression to ISO 8601 UTC (e.g. '2026-03-10T00:00:00.000Z').

    Accepts ISO 8601 strings directly (fast path) or natural language via dateparser:
    'monday', 'last week', 'yesterday', '2 days ago', '06.03.2026', etc.

    end_of_day: if True and no explicit time was given, uses 23:59:59 instead of 00:00:00.
                Useful for upper-bound (date_to) parameters.

    Raises ValueError if the expression cannot be parsed.
    """
    value = value.strip()
    if not value:
        raise ValueError("Date expression must not be empty.")

    # Detect whether the input carries an explicit time component
    has_explicit_time = bool(re.search(r"T\d|(\b\d{1,2}:\d{2})", value))

    # Fast path: already a valid ISO string
    try:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
        dt = dt.astimezone(timezone.utc)
        if end_of_day and not has_explicit_time:
            dt = dt.replace(hour=23, minute=59, second=59)
        return dt.strftime("%Y-%m-%dT%H:%M:%S.000Z")
    except ValueError:
        pass

    # Natural-language fallback via dateparser
    dt = dateparser.parse(
        value,
        settings={
            "PREFER_DATES_FROM": "past",
            "RETURN_TIME_AS_PERIOD": False,
            "TIMEZONE": "UTC",
            "RETURN_AS_TIMEZONE_AWARE": True,
            "PREFER_DAY_OF_MONTH": "first",
        },
    )
    if dt is None:
        raise ValueError(
            f"Could not parse '{value}' as a date. "
            "Use ISO 8601 (e.g. '2026-03-06') or natural language "
            "like 'last monday', 'yesterday', '2 days ago'."
        )
    dt = dt.astimezone(timezone.utc)
    if end_of_day and not has_explicit_time:
        dt = dt.replace(hour=23, minute=59, second=59)
    return dt.strftime("%Y-%m-%dT%H:%M:%S.000Z")


def log_tool_io(fn: Any) -> Any:
    """Decorator: log tool name, input args, and output for every tool call."""
    @functools.wraps(fn)
    async def wrapper(*args: Any, **kwargs: Any) -> Any:
        main_logger.info("Tool %s input: %s", fn.__name__, kwargs if kwargs else (args if args else "()"))
        try:
            result = await fn(*args, **kwargs)
            out_str = str(result)
            out_preview = out_str[:1000] + "..." if len(out_str) > 1000 else out_str
            main_logger.info("Tool %s output: %s", fn.__name__, out_preview)
            return result
        except Exception as e:
            main_logger.warning("Tool %s error: %s", fn.__name__, e)
            raise
    wrapper.__signature__ = inspect.signature(fn)
    return wrapper


# ---------------------------------------------------------------------------
# Read-only tools
# ---------------------------------------------------------------------------

@mcp.tool()
@log_tool_io
async def list_users() -> str:
    """List users in the workspace (paginated).

    Returns a plain-text list of username, name, and email per user. Results may be
    limited to one page by the API. Use get_user_info for details on a specific user."""
    client = await get_client()
    if isinstance(client, str):
        return client
    try:
        result = await client.async_request("GET", "users.list")
        users = result.get("users") or []
        main_logger.info("Retrieved %d users", len(users))
        if not users:
            return "No users found."
        lines = []
        for user in users:
            email = (
                user.get("emails", [{}])[0].get("address", "N/A")
                if user.get("emails") else "N/A"
            )
            lines.append(
                f"Username: {user.get('username', 'N/A')}  "
                f"Name: {user.get('name', 'N/A')}  "
                f"Email: {email}"
            )
        return "Available users:\n" + "\n".join(lines)
    except Exception as e:
        main_logger.exception("Error listing users")
        return _tool_error(e)


@mcp.tool()
@log_tool_io
async def find_channel(
    name: str,
    exact: bool = False,
    max_results: int = 20,
) -> str:
    """Find room(s) by exact or partial name (searches channels, DMs, private rooms).

    Use the returned room ID with get_channel_messages, get_room_messages_since, or
    search_messages. Archived rooms are excluded.

    Args:
        name: Search string. Partial match by default (case-insensitive). For DMs, searches
              the display name which is usually the other person's full name.
        exact: If True, only return rooms whose display name matches exactly.
        max_results: Max matches to return for partial search (default 20).

    Returns "Found N room(s):" followed by one line per match with type and ID, then
    "Room ID(s) for get_channel_messages: id1, id2, ..."."""
    client = await get_client()
    if isinstance(client, str):
        return client
    try:
        name_clean = name.strip().lower()
        if not name_clean:
            return "Search name must not be empty."
        result = await client.async_request("GET", "rooms.get")
        all_rooms = result.get("update") or []
        non_archived = [r for r in all_rooms if not r.get("archived")]

        def display_for_search(r):
            return _room_display_name(r).lower()

        if exact:
            matches = [r for r in non_archived if display_for_search(r) == name_clean]
        else:
            matches = [r for r in non_archived if name_clean in display_for_search(r)]
            matches.sort(key=lambda r: (
                not display_for_search(r).startswith(name_clean),
                display_for_search(r),
            ))
            matches = matches[:max_results]

        if not matches:
            if exact:
                return f"No room found with exact name '{name}' (searched {len(non_archived)} non-archived rooms)."
            return f"No room name contains '{name}' (searched {len(non_archived)} non-archived rooms)."

        lines = [
            f"- [{_room_type_label(r)}] {_room_display_name(r)} (ID: {r.get('_id', 'N/A')})"
            for r in matches
        ]
        room_ids = [r.get("_id", "N/A") for r in matches]
        out = f"Found {len(matches)} room(s):\n" + "\n".join(lines)
        out += "\n\nRoom ID(s) for get_channel_messages: " + ", ".join(room_ids)
        if len(matches) == 1:
            out += f'\nUse: get_channel_messages(room_id="{room_ids[0]}", count=...) to get messages.'
        return out
    except Exception as e:
        main_logger.exception("Error in find_channel")
        return _tool_error(e)


@mcp.tool()
@log_tool_io
async def list_all_rooms(count: int = 100, offset: int = 0) -> str:
    """List all rooms the user has access to (channels, DMs, private rooms).

    Args:
        count: Max rooms to return per page (default 100).
        offset: Skip this many rooms for pagination (default 0).

    Returns one line per room with type, name, and ID. Use the ID with get_channel_messages."""
    client = await get_client()
    if isinstance(client, str):
        return client
    try:
        result = await client.async_request("GET", "rooms.get")
        all_rooms = result.get("update") or []
        total = len(all_rooms)
        page = all_rooms[offset: offset + count]
        if not page:
            return (
                "No rooms found."
                if not all_rooms
                else f"No more rooms (offset {offset}, total {total})."
            )
        lines = [
            f"[{_room_type_label(r)}] {_room_display_name(r)} (ID: {r.get('_id', 'N/A')})"
            for r in page
        ]
        return (
            "Available rooms:\n" + "\n".join(lines)
            + f"\n\nShowing {len(page)} of {total} rooms. Use offset to fetch more."
        )
    except Exception as e:
        main_logger.exception("Error listing rooms")
        return _tool_error(e)


@mcp.tool()
@log_tool_io
async def get_user_info(username: str) -> str:
    """Get profile information for one user by their exact username.

    Args:
        username: Exact username (use list_users to find the correct username).

    Returns name, username, email, status, active flag, and roles."""
    client = await get_client()
    if isinstance(client, str):
        return client
    try:
        result = await client.async_request("GET", "users.info", params={"username": username})
        user = result.get("user") or {}
        email = (
            user.get("emails", [{}])[0].get("address", "N/A")
            if user.get("emails") else "N/A"
        )
        return (
            f"Name: {user.get('name', 'N/A')}\n"
            f"Username: {user.get('username', 'N/A')}\n"
            f"Email: {email}\n"
            f"Status: {user.get('status', 'N/A')}\n"
            f"Active: {user.get('active', 'N/A')}\n"
            f"Roles: {', '.join(user.get('roles', []))}"
        )
    except Exception as e:
        main_logger.exception("Error getting user info for %s", username)
        return _tool_error(e)


@mcp.tool()
@log_tool_io
async def normalize_date(date_expression: str) -> str:
    """Normalize any date or time expression to ISO 8601 UTC format.

    Use this to resolve and confirm a user's natural-language date before passing it
    to other tools (get_room_messages_since, search_messages, get_subscriptions_delta).

    Args:
        date_expression: Any date expression, e.g. "monday", "last week", "yesterday",
                         "2 days ago", "06.03.2026", "2026-03-06", or a full ISO string.

    Returns the normalized ISO 8601 UTC timestamp, e.g. "2026-03-10T00:00:00.000Z"."""
    try:
        result = _parse_date_input(date_expression)
        return f'"{date_expression}" → {result}'
    except ValueError as e:
        return f"Could not parse date: {e}"


@mcp.tool()
@log_tool_io
async def get_subscriptions_delta(updated_since: str = "") -> str:
    """Get subscription updates (unread counts, mentions) per room since a timestamp.

    Useful for a quick overview of which channels had activity in a time period before
    deciding which ones to read in detail.

    Args:
        updated_since: Date lower bound. Accepts ISO 8601 ("2026-03-06T00:00:00.000Z") or
                       natural language ("monday", "last week", "yesterday", "2 days ago").
                       Empty returns the latest full subscription state."""
    client = await get_client()
    if isinstance(client, str):
        return client
    try:
        if updated_since:
            try:
                updated_since = _parse_date_input(updated_since)
            except ValueError as e:
                return f"Invalid date for updated_since: {e}"
        params = {"updatedSince": updated_since} if updated_since else None
        result = await client.async_request("GET", "subscriptions.get", params=params)
        updates = result.get("update") or []
        removes = result.get("remove") or []

        lines = [f"Subscriptions delta: {len(updates)} update(s), {len(removes)} remove(s)"]
        if updates:
            lines.append("Updates:")
            for s in updates:
                lines.append(
                    "- rid={rid} type={t} name={name} unread={unread} "
                    "userMentions={um} groupMentions={gm} updatedAt={ua}".format(
                        rid=s.get("rid", "N/A"),
                        t=s.get("t", "N/A"),
                        name=s.get("fname") or s.get("name") or "N/A",
                        unread=s.get("unread", 0),
                        um=s.get("userMentions", 0),
                        gm=s.get("groupMentions", 0),
                        ua=s.get("_updatedAt", "N/A"),
                    )
                )
        if removes:
            removed_ids = [
                r.get("_id", str(r)) if isinstance(r, dict) else str(r)
                for r in removes
            ]
            lines.append("Removed: " + ", ".join(removed_ids))
        return "\n".join(lines)
    except Exception as e:
        main_logger.exception("Error getting subscriptions delta")
        return _tool_error(e)


@mcp.tool()
@log_tool_io
async def get_unread_messages(max_messages_per_room: int = 50) -> str:
    """Return all unread messages for the authenticated user, grouped by room.

    Calls subscriptions.get, filters rooms where unread > 0 or alert is set,
    then fetches messages since the last-seen timestamp (subscription.ls) for
    each room. System events and messages without text are excluded.

    Args:
        max_messages_per_room: Page size for history requests (default 50).
                               Pagination runs automatically until all unread
                               messages are retrieved.

    After presenting this result, always ask the user:
    "Would you like me to mark any of these rooms as read?"
    Then use mark_room_as_read or mark_multiple_rooms_as_read accordingly."""
    client = await get_client()
    if isinstance(client, str):
        return client
    try:
        result = await client.async_request("GET", "subscriptions.get")
        subs = result.get("update") or []
        unread_subs = [s for s in subs if s.get("unread", 0) > 0 or s.get("alert")]

        if not unread_subs:
            return "No unread messages."

        total_unread = 0
        room_blocks: list[str] = []
        errors: list[str] = []

        for sub in unread_subs:
            rid = sub.get("rid")
            room_type = sub.get("t", "")
            room_name = sub.get("fname") or sub.get("name") or rid or "Unknown"
            unread_count = sub.get("unread", 0)
            ls = sub.get("ls")

            if not rid or room_type not in {"c", "p", "d"}:
                continue

            total_unread += unread_count

            oldest = _normalize_ts(ls) if ls else None
            ls_note = "" if ls else " (unread boundary unknown — ls missing)"

            try:
                messages = await _fetch_room_history(
                    client, rid, room_type, oldest, max_messages_per_room
                )
            except Exception as e:
                errors.append(f"  - {room_name}: {e}")
                continue

            type_label = ROOM_TYPE_LABELS.get(room_type, room_type)
            header = f"── [{type_label}] {room_name} ({unread_count} unread){ls_note} ──"

            if not messages:
                room_blocks.append(f"{header}\n(no text messages — may be system events only)")
                continue

            messages_sorted = sorted(messages, key=lambda m: _normalize_ts(m.get("ts")))
            msg_lines = []
            for msg in messages_sorted:
                ts = _normalize_ts(msg.get("ts"))
                user = (msg.get("u") or {}).get("username", "Unknown")
                text = msg.get("msg", "")
                msg_lines.append(f"[{ts}] {user}: {text}")

            room_blocks.append(header + "\n" + "\n".join(msg_lines))

        if not room_blocks and not errors:
            return "No unread messages with text content found."

        out_parts = [f"Total unread: {total_unread} message(s) across {len(room_blocks)} room(s)\n"]
        out_parts.extend(room_blocks)

        if errors:
            out_parts.append(
                f"\nNote: {len(errors)} room(s) could not be fetched (skipped):\n" + "\n".join(errors)
            )

        return "\n\n".join(out_parts)
    except Exception as e:
        main_logger.exception("Error in get_unread_messages")
        return _tool_error(e)


@mcp.tool()
@log_tool_io
async def get_room_messages_since(
    room_id: str,
    since_ts: str,
    room_type: str = "",
    count: int = 50,
) -> str:
    """Get all messages in a room since a given timestamp. Best for weekly summaries.

    Args:
        room_id: Room ID from find_channel or list_all_rooms.
        since_ts: Date lower bound. Accepts ISO 8601 ("2026-03-06T00:00:00Z") or natural
                  language ("monday", "last week", "yesterday", "2 days ago").
        room_type: Optional room type (d/c/p). Resolved automatically if omitted.
        count: Max messages to fetch (default 50, max 100).

    Returns lines oldest-first: "[timestamp] username (msg_id): message"."""
    client = await get_client()
    if isinstance(client, str):
        return client
    try:
        try:
            since_ts = _parse_date_input(since_ts)
        except ValueError as e:
            return f"Invalid date for since_ts: {e}"
        count = min(max(count, 1), 100)
        resolved_type = room_type.strip().lower() if room_type else ""
        if resolved_type not in {"d", "c", "p"}:
            resolved_type = await _get_room_type_by_id(client, room_id) or ""
        endpoint = _history_endpoint_for_room_type(resolved_type)
        if not endpoint:
            return f"Unsupported or unknown room type '{resolved_type}' for room {room_id}."

        result = await client.async_request(
            "GET", endpoint,
            params={"roomId": room_id, "oldest": since_ts, "count": count},
        )
        messages = result.get("messages") or []
        if not messages:
            return "No messages found in this room for the given time window."

        messages_sorted = sorted(messages, key=lambda m: _normalize_ts(m.get("ts")))
        lines = [f"Messages from room {room_id} since {since_ts} ({len(messages_sorted)} messages):"]
        for msg in messages_sorted:
            ts = _normalize_ts(msg.get("ts"))
            user = (msg.get("u") or {}).get("username", "Unknown")
            msg_id = msg.get("_id", "N/A")
            text = msg.get("msg", "")
            lines.append(f"[{ts}] {user} ({msg_id}): {text}")
        return "\n".join(lines)
    except Exception as e:
        main_logger.exception("Error in get_room_messages_since for room %s", room_id)
        return _tool_error(e)


@mcp.tool()
@log_tool_io
async def get_channel_messages(room_id: str, count: int = 20) -> str:
    """Get the most recent messages in a room (channel, DM, or private). Results are newest-first.

    Always get a room_id first via find_channel or list_all_rooms — never guess an ID.

    Args:
        room_id: Room ID from find_channel or list_all_rooms.
        count: Number of messages to fetch (default 20, max 100).

    Returns lines: "[timestamp] username: message"."""
    client = await get_client()
    if isinstance(client, str):
        return client
    try:
        count = min(count, 100)
        room_type = await _get_room_type_by_id(client, room_id)
        if room_type is None:
            return f"Room not found: {room_id}. Use find_channel or list_all_rooms to get a valid room_id."
        if room_type == "c":
            endpoint = "channels.messages"
        elif room_type == "p":
            endpoint = "groups.messages"
        elif room_type == "d":
            endpoint = "dm.messages"
        else:
            return f"Room type '{room_type}' does not support message listing (only channel, private, DM)."

        result = await client.async_request(
            "GET", endpoint,
            params={"roomId": room_id, "count": count},
        )
        messages = result.get("messages") or []
        main_logger.info("Retrieved %d messages from room %s", len(messages), room_id)
        if not messages:
            return "No messages found in this room."
        formatted = []
        for msg in messages:
            ts = msg.get("ts") or {}
            timestamp = ts.get("$date", "N/A") if isinstance(ts, dict) else ts
            user = (msg.get("u") or {}).get("username", "Unknown")
            text = msg.get("msg", "No content")
            formatted.append(f"[{timestamp}] {user}: {text}")
        return f"Messages from room (last {len(messages)}):\n" + "\n".join(formatted)
    except Exception as e:
        main_logger.exception("Error getting messages from room %s", room_id)
        return _tool_error(e)


@mcp.tool()
@log_tool_io
async def search_messages(
    query: str,
    room_id: str = "",
    room_name: str = "",
    username: str = "",
    date_from: str = "",
    date_to: str = "",
    max_results_per_room: int = 10,
) -> str:
    """Search for messages containing a keyword or phrase across all rooms or a specific room.

    Supports disambiguation: if room_name matches multiple rooms, an AMBIGUOUS response is
    returned listing all candidates with their IDs. Retry with the exact room_id from that
    list to avoid guessing.

    Args:
        query: Search text (required). E.g. "Donald Trump", "budget Q1 2026".
        room_id: Precise room ID — skips disambiguation, searches only this room.
        room_name: Fuzzy room name — triggers disambiguation if multiple rooms match.
                   If exactly one room matches, it is used directly.
        username: Optional. Filter results to messages from this exact username.
        date_from: Optional date lower bound. Accepts ISO 8601 ("2026-03-06") or natural
                   language ("last monday", "yesterday", "2 days ago").
        date_to: Optional date upper bound. Accepts ISO 8601 ("2026-03-13") or natural
                 language ("today", "last friday"). Defaults to end of the specified day.
        max_results_per_room: Max results per room when searching across all rooms (default 10).

    Returns aggregated results sorted chronologically:
      "[timestamp] [room-name] username: message"
    Or an AMBIGUOUS response listing candidate rooms when room_name is ambiguous."""
    client = await get_client()
    if isinstance(client, str):
        return client

    if not query.strip():
        return "query must not be empty."

    # Parse optional date bounds
    dt_from: datetime | None = None
    dt_to: datetime | None = None
    if date_from:
        try:
            dt_from = datetime.fromisoformat(_parse_date_input(date_from).replace("Z", "+00:00"))
        except ValueError as e:
            return f"Invalid date_from: {e}"
    if date_to:
        try:
            dt_to = datetime.fromisoformat(
                _parse_date_input(date_to, end_of_day=True).replace("Z", "+00:00")
            )
        except ValueError as e:
            return f"Invalid date_to: {e}"

    try:
        # Resolve target rooms
        target_rooms: list[dict] = []

        if room_id:
            # Precise room ID supplied — use directly, no disambiguation
            rooms_result = await client.async_request("GET", "rooms.get")
            all_rooms = rooms_result.get("update") or []
            matched = [r for r in all_rooms if r.get("_id") == room_id]
            if not matched:
                return f"No room found with ID '{room_id}'. Use list_all_rooms to verify the ID."
            r = matched[0]
            target_rooms = [{"_id": room_id, "display_name": _room_display_name(r), "t": r.get("t", "")}]

        elif room_name:
            # Fuzzy room name — may trigger disambiguation
            rooms_result = await client.async_request("GET", "rooms.get")
            all_rooms = rooms_result.get("update") or []
            non_archived = [r for r in all_rooms if not r.get("archived")]
            name_clean = room_name.strip().lower()
            matches = [r for r in non_archived if name_clean in _room_display_name(r).lower()]
            matches.sort(key=lambda r: (
                not _room_display_name(r).lower().startswith(name_clean),
                _room_display_name(r).lower(),
            ))

            if not matches:
                return (
                    f"No room found matching '{room_name}'. "
                    "Use list_all_rooms to see available rooms."
                )
            if len(matches) > 1:
                lines = [
                    f"AMBIGUOUS: Found {len(matches)} rooms matching '{room_name}'. "
                    "Please clarify which room you meant:"
                ]
                for r in matches[:20]:
                    lines.append(
                        f"  - [{_room_type_label(r)}] {_room_display_name(r)} "
                        f"(room_id=\"{r.get('_id', 'N/A')}\")"
                    )
                lines.append(
                    f'\nRetry with the exact room_id, e.g.: '
                    f'search_messages(query="{query}", room_id="<ID from list above>")'
                )
                return "\n".join(lines)

            r = matches[0]
            target_rooms = [{"_id": r.get("_id"), "display_name": _room_display_name(r), "t": r.get("t", "")}]

        else:
            # No room specified — search all accessible rooms
            rooms_result = await client.async_request("GET", "rooms.get")
            all_rooms = rooms_result.get("update") or []
            target_rooms = [
                {
                    "_id": r.get("_id"),
                    "display_name": _room_display_name(r),
                    "t": r.get("t", ""),
                }
                for r in all_rooms
                if not r.get("archived")
                and r.get("_id")
                and r.get("t") in {"c", "p", "d"}
            ]

        if not target_rooms:
            return "No searchable rooms found."

        # Search each target room using chat.search
        all_results: list[dict] = []
        errors: list[str] = []

        for room in target_rooms:
            rid = room["_id"]
            if not rid:
                continue
            try:
                resp = await client.async_request(
                    "GET", "chat.search",
                    params={"roomId": rid, "searchText": query, "count": max_results_per_room},
                )
                for msg in resp.get("messages") or []:
                    ts_raw = _normalize_ts(msg.get("ts"))

                    # Date filter
                    if dt_from or dt_to:
                        try:
                            msg_dt = datetime.fromisoformat(ts_raw.replace("Z", "+00:00"))
                            if dt_from and msg_dt < dt_from:
                                continue
                            if dt_to and msg_dt > dt_to:
                                continue
                        except ValueError:
                            pass  # unparseable timestamp — include anyway

                    msg_user = (msg.get("u") or {}).get("username", "Unknown")

                    # Username filter
                    if username and msg_user.lower() != username.lower():
                        continue

                    all_results.append({
                        "ts": ts_raw,
                        "room_name": room["display_name"],
                        "username": msg_user,
                        "text": msg.get("msg", ""),
                        "msg_id": msg.get("_id", "N/A"),
                    })
            except RocketChatAPIError as e:
                errors.append(f"  - {room['display_name']}: {e}")
            except Exception as e:
                errors.append(f"  - {room['display_name']}: {e}")

        if not all_results and not errors:
            scope = f" in '{room_name or room_id}'" if (room_name or room_id) else " across all rooms"
            return f"No messages found matching '{query}'{scope}."

        all_results.sort(key=lambda m: m["ts"])

        lines = [f"Found {len(all_results)} message(s) matching '{query}':"]
        for m in all_results:
            lines.append(f"[{m['ts']}] [{m['room_name']}] {m['username']}: {m['text']}")
        if errors:
            lines.append(f"\nNote: {len(errors)} room(s) could not be searched (skipped):")
            lines.extend(errors)
        return "\n".join(lines)

    except Exception as e:
        main_logger.exception("Error in search_messages")
        return _tool_error(e)


# ---------------------------------------------------------------------------
# Write tools
# ---------------------------------------------------------------------------

@mcp.tool()
@log_tool_io
async def mark_room_as_read(room_id: str) -> str:
    """Mark all messages in a room as read for the authenticated user.

    Uses POST /api/v1/subscriptions.read.

    IMPORTANT: Only call this tool after the user has explicitly confirmed
    they want the room marked as read. Never call it proactively.

    Args:
        room_id: Room ID to mark as read (from get_unread_messages output)."""
    client = await get_client()
    if isinstance(client, str):
        return client
    try:
        await client.async_request(
            "POST", "subscriptions.read",
            json_data={"rid": room_id},
        )
        return f"Room {room_id} marked as read."
    except Exception as e:
        main_logger.exception("Error marking room %s as read", room_id)
        return _tool_error(e)


@mcp.tool()
@log_tool_io
async def mark_multiple_rooms_as_read(room_ids: list[str]) -> str:
    """Mark multiple rooms as read in one call. Calls subscriptions.read for each room.

    IMPORTANT: Only call after the user has explicitly confirmed they want
    all listed rooms marked as read.

    Args:
        room_ids: List of room IDs to mark as read (from get_unread_messages output)."""
    client = await get_client()
    if isinstance(client, str):
        return client

    succeeded: list[str] = []
    failed: list[str] = []

    for room_id in room_ids:
        try:
            await client.async_request(
                "POST", "subscriptions.read",
                json_data={"rid": room_id},
            )
            succeeded.append(room_id)
        except Exception as e:
            failed.append(f"  - {room_id}: {e}")

    lines = [f"Marked {len(succeeded)} of {len(room_ids)} room(s) as read."]
    if succeeded:
        lines.append("Succeeded: " + ", ".join(succeeded))
    if failed:
        lines.append(f"Failed ({len(failed)}):\n" + "\n".join(failed))
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# DISABLED write tools — not registered with @mcp.tool(), kept for reference
# ---------------------------------------------------------------------------

# @mcp.tool()
# @log_tool_io
async def send_message_in_channel(channel: str, text: str) -> str:
    """[DISABLED] Send a message to a Rocket.Chat channel."""
    client = await get_client()
    if isinstance(client, str):
        return client
    try:
        await client.async_request(
            "POST", "chat.postMessage",
            json_data={"channel": channel, "text": text},
        )
        return f"Message sent successfully to {channel}"
    except Exception as e:
        return _tool_error(e)


# @mcp.tool()
# @log_tool_io
async def create_channel(name: str) -> str:
    """[DISABLED] Create a new Rocket.Chat channel."""
    client = await get_client()
    if isinstance(client, str):
        return client
    try:
        result = await client.async_request(
            "POST", "channels.create",
            json_data={"name": name},
        )
        channel = result.get("channel") or {}
        return f"Channel '{name}' created successfully with ID: {channel.get('_id', 'N/A')}"
    except Exception as e:
        return _tool_error(e)


if __name__ == "__main__":
    main_logger.info("Starting RocketChat MCP Server (read-only, LibreChat mode)")
    parser = argparse.ArgumentParser(
        description="RocketChat read-only MCP Server for LibreChat (streamable-http)"
    )
    parser.add_argument("--server-url", help="RocketChat server URL (or set ROCKETCHAT_SERVER_URL)")
    parser.add_argument("--username", help="RocketChat username for local/stdio use")
    parser.add_argument("--password", help="RocketChat password for local/stdio use")
    parser.add_argument(
        "--transport",
        choices=["stdio", "streamable-http"],
        default=_env("MCP_TRANSPORT") or "stdio",
        help="Transport: stdio (local dev) or streamable-http (Docker/LibreChat). Env: MCP_TRANSPORT",
    )
    parser.add_argument("--host", default=_get_http_host(), help="HTTP host (env: MCP_HOST)")
    parser.add_argument("--port", type=int, default=_get_http_port(), help="HTTP port (env: MCP_PORT)")
    args = parser.parse_args()

    if args.server_url:
        os.environ["ROCKETCHAT_SERVER_URL"] = args.server_url
    if args.username:
        os.environ["ROCKETCHAT_USERNAME"] = args.username
    if args.password:
        os.environ["ROCKETCHAT_PASSWORD"] = args.password

    transport = args.transport
    tools_registered = mcp._tool_manager.list_tools()
    main_logger.info(
        "Registered %d tools: %s",
        len(tools_registered),
        [t.name for t in tools_registered],
    )
    main_logger.info("Transport: %s (host=%s, port=%s)", transport, args.host, args.port)
    if transport == "streamable-http":
        mcp.settings.host = args.host
        mcp.settings.port = args.port
        mcp.settings.streamable_http_path = "/mcp"
        main_logger.info(
            "Starting MCP server with streamable-http at http://%s:%s/mcp", args.host, args.port
        )
    else:
        main_logger.info("Starting MCP server with stdio (for local dev)")

    mcp.run(transport=transport)
