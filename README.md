# RocketChat MCP for LibreChat

An [MCP](https://modelcontextprotocol.io/) server that lets [LibreChat](https://www.librechat.ai/) users search, retrieve, and summarize messages from their Rocket.Chat workspace — and mark rooms as read.

**What users can do:**
- Summarize a channel or DM over a time period ("catch me up on #account-management from last week")
- Search for mentions of a topic across all rooms ("where was Donald Trump mentioned?")
- Read a DM conversation with a colleague
- Check and read unread messages across all rooms
- Mark rooms as read (single room or all at once)
- Look up user information and room lists
- Use natural language for any date ("last monday", "yesterday", "2 days ago") — no ISO 8601 required

**What is intentionally disabled:** sending messages and creating channels.

---

## Architecture

```
LibreChat user
    │  POST /mcp
    │  Headers: X-RocketChat-User-Id, X-RocketChat-Auth-Token
    ▼
rocketchat-mcp  (Docker, port 3011)
    │  ROCKETCHAT_SERVER_URL from env (fixed by admin)
    │  auth token from request header (per user)
    ▼
Rocket.Chat server
```

Credentials are split into two tiers:

| Tier | What | Where |
|------|------|--------|
| **Admin** | Server URL | `ROCKETCHAT_SERVER_URL` env var in `docker-compose.yaml` — set once, applies to all users |
| **User** | User ID + Auth Token | LibreChat `customUserVars` → sent as request headers per call |

Each user authenticates with their own personal access token. The server URL is never user-configurable (preventing redirect to arbitrary servers).

---

## Setup

### 1. Deploy the MCP server

Edit `docker-compose.yaml` and set your Rocket.Chat server URL:

```yaml
environment:
  MCP_TRANSPORT: "streamable-http"
  MCP_PORT: "3011"
  MCP_HOST: "0.0.0.0"
  ROCKETCHAT_SERVER_URL: "https://chat.yourcompany.com"   # <-- set this
```

Then start the container:

```bash
docker compose up -d
```

The server listens at `http://<host>:3011/mcp`.

### 2. Configure LibreChat

Add the following block to your LibreChat config file under `mcpServers:`. Copy from `librechat.example.yaml` or paste directly:

```yaml
mcpServers:
  rocketchat:
    title: "Rocket.Chat"
    description: "Search and summarize your Rocket.Chat channels and DMs"
    type: streamable-http
    # Adjust to match your deployment (host.docker.internal if LibreChat is also in Docker)
    url: "http://host.docker.internal:3011/mcp"
    headers:
      X-RocketChat-User-Id: "{{ROCKETCHAT_USER_ID}}"
      X-RocketChat-Auth-Token: "{{ROCKETCHAT_AUTH_TOKEN}}"
    customUserVars:
      ROCKETCHAT_USER_ID:
        title: "Rocket.Chat User ID"
        description: >
          Your personal Rocket.Chat User ID.
          Find it under My Account → Profile, or ask your admin.
      ROCKETCHAT_AUTH_TOKEN:
        title: "Rocket.Chat Auth Token"
        description: >
          Your personal Rocket.Chat authentication token.
          Create one under My Account → Personal Access Tokens → Add New Token.
```

### 3. Users set their credentials in LibreChat

When a user first uses the Rocket.Chat tool in LibreChat, they are prompted to enter their personal **User ID** and **Auth Token**. These are stored in their LibreChat profile and sent as headers on every MCP request.

**How to find your credentials in Rocket.Chat:**
- **User ID:** `My Account → Profile` (shown in the page URL, or ask your admin under `Admin > Users`)
- **Auth Token:** `My Account → Personal Access Tokens → Add New Token`

---

## Tools

### Read tools

| Tool | Description |
|------|-------------|
| `list_users` | List all users in the workspace (username, name, email) |
| `list_all_rooms` | List all rooms the user has access to (channels, DMs, private) |
| `find_channel` | Find a room by name (partial or exact match). Returns room ID for use in other tools |
| `get_user_info` | Get profile details for a specific user by username |
| `get_channel_messages` | Get the most recent N messages in a room (newest-first) |
| `get_room_messages_since` | Get all messages in a room since a date — ideal for summaries |
| `get_unread_messages` | Fetch all unread messages for the authenticated user, grouped by room |
| `get_subscriptions_delta` | Get unread counts and mention counts per room since a date |
| `search_messages` | Full-text search across all rooms or a specific room, with optional date and user filters |
| `normalize_date` | Resolve any date expression to ISO 8601 UTC (useful for confirming natural-language dates) |

### Write tools

| Tool | Description |
|------|-------------|
| `mark_room_as_read` | Mark all messages in a single room as read |
| `mark_multiple_rooms_as_read` | Mark multiple rooms as read in one call |

### `search_messages` — disambiguation

When `room_name` is provided but matches multiple rooms, the tool returns an `AMBIGUOUS:` response listing all candidates with their IDs. The AI relays these to the user ("Did you mean...?") and retries with the exact `room_id` once the user clarifies.

Example flow for "search in the Alex channel":

```
Tool returns:
  AMBIGUOUS: Found 2 rooms matching 'alex':
    - [DM] Alex Schuessler (room_id="abc123")
    - [Channel] alex-general (room_id="def456")
  Retry with: search_messages(query="...", room_id="<ID>")

AI asks user: "Did you mean Alex Schuessler (DM) or alex-general (channel)?"
User clarifies → AI retries with room_id="abc123"
```

To skip disambiguation entirely, pass `room_id` directly instead of `room_name`.

---

## Common usage examples

**Summarize a channel over the past week:**
```
"Give me a summary of what happened in #account-management this week"
```
The AI calls `find_channel("account-management")`, then `get_room_messages_since(room_id, since_ts="last monday")`.

**Search for a topic across all channels:**
```
"In which channels was Donald Trump mentioned and what was said?"
```
The AI calls `search_messages(query="Donald Trump")`.

**Search with a date range in natural language:**
```
"Show me all messages about the budget from last week"
```
The AI calls `search_messages(query="budget", date_from="last monday", date_to="last friday")`.

**Catch up on a DM:**
```
"What did Alex Schuessler write to me while I was out?"
```
The AI calls `find_channel("Alex Schuessler")` to get the DM room ID, then `get_channel_messages(room_id, count=50)`.

**Check what was active while you were away:**
```
"Which channels had the most activity last week?"
```
The AI calls `get_subscriptions_delta(updated_since="last monday")` to see unread counts per room.

**Read and mark unread messages:**
```
"Show me what I missed and mark everything as read"
```
The AI calls `get_unread_messages()`, presents the summary, then calls `mark_multiple_rooms_as_read(room_ids=[...])` after the user confirms.

---

## Local development (no Docker)

```bash
uv venv
.venv\Scripts\activate      # Windows
# source .venv/bin/activate  # macOS/Linux
uv sync
```

Set credentials in your environment:

```bash
# Windows
set ROCKETCHAT_SERVER_URL=https://chat.yourcompany.com
set ROCKETCHAT_USER_ID=your-user-id
set ROCKETCHAT_AUTH_TOKEN=your-auth-token

# macOS/Linux
export ROCKETCHAT_SERVER_URL=https://chat.yourcompany.com
export ROCKETCHAT_USER_ID=your-user-id
export ROCKETCHAT_AUTH_TOKEN=your-auth-token
```

Run in stdio mode (for Cursor / Claude Desktop):

```bash
python rocketchat.py
```

Run in HTTP mode (to test the LibreChat path locally):

```bash
python rocketchat.py --transport streamable-http --port 3011
```

### Cursor / Claude Desktop (stdio)

```json
{
  "mcpServers": {
    "rocketchat": {
      "command": "python",
      "args": ["C:/path/to/rocketchat.py"]
    }
  }
}
```

With credentials in the config (less preferred — avoid in shared environments):

```json
{
  "mcpServers": {
    "rocketchat": {
      "command": "python",
      "args": [
        "C:/path/to/rocketchat.py",
        "--server-url", "https://chat.yourcompany.com"
      ],
      "env": {
        "ROCKETCHAT_USER_ID": "your-user-id",
        "ROCKETCHAT_AUTH_TOKEN": "your-auth-token"
      }
    }
  }
}
```

---

## Credential reference

| Source | User ID | Auth Token |
|--------|---------|------------|
| **Request header** (LibreChat) | `X-RocketChat-User-Id` | `X-RocketChat-Auth-Token` |
| **Env var** (local/stdio) | `ROCKETCHAT_USER_ID` | `ROCKETCHAT_AUTH_TOKEN` |
| **Env var alt.** (username/password) | `ROCKETCHAT_USERNAME` | `ROCKETCHAT_PASSWORD` |

The server URL is **always** read from the `ROCKETCHAT_SERVER_URL` environment variable. It cannot be overridden via headers.

---

## References

- [Rocket.Chat REST API](https://developer.rocket.chat/apidocs)
- [LibreChat MCP documentation](https://www.librechat.ai/docs/configuration/librechat_yaml/object_structure/mcp_servers)
- [Model Context Protocol](https://modelcontextprotocol.io/)
