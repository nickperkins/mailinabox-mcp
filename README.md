# mailinabox-mcp

[![CI](https://github.com/nickperkins/mailinabox-mcp/actions/workflows/ci.yml/badge.svg)](https://github.com/nickperkins/mailinabox-mcp/actions/workflows/ci.yml)

An [MCP](https://modelcontextprotocol.io) server that gives an AI assistant access to one
[Mail-in-a-Box](https://mailinabox.email) account:

- **Email** over IMAP/SMTP: search, read, attachments, flag, move, delete, drafts and sending, including replies.
- **Calendars and tasks** over CalDAV: list events (recurring ones expanded), create, update, delete; to-dos.
- **Contacts** over CardDAV: search, read, create, update, delete.

It talks to Mail-in-a-Box only through its standard protocols: Dovecot on 993, Postfix submission on 465/587, and
Nextcloud DAV at `/cloud/remote.php/dav/`. Nothing on the box is modified, and Mail-in-a-Box upgrades won't affect it.

## Tools

| Area | Tools |
|---|---|
| Email | `list_folders`, `search_emails`, `read_email`, `get_attachment`, `mark_emails`, `move_emails`, `delete_emails`, `create_folder`, `save_draft`, `send_email` |
| Calendar | `list_calendars`, `list_events`, `get_event`, `create_event`, `update_event`, `delete_event` |
| Tasks | `list_tasks`, `create_task`, `update_task`, `delete_task` |
| Contacts | `list_address_books`, `search_contacts`, `get_contact`, `create_contact`, `update_contact`, `delete_contact` |

Behaviour worth knowing:

- `read_email` never changes a message. Use `mark_emails` to mark messages read or flagged.
- `delete_emails` moves messages to Trash. Deleting from Trash, or passing `permanent`, erases them.
- `send_email` saves a copy to Sent, because Mail-in-a-Box doesn't do that server-side. Replies get correct threading headers.
- The tools carry MCP annotations (read-only, destructive, open-world), so clients can ask for confirmation before
  anything that sends or deletes.
- Recent Nextcloud versions make the default "Personal" calendar events-only. If no task list exists, the first
  `create_task` creates one called "Tasks".

## Configuration

Settings are read from environment variables, or from a `.env` file in the working directory. A different file
can be named with `MIAB_ENV_FILE`. For the full list, see [`.env.example`](.env.example). The minimum is:

```sh
MIAB_HOST=box.example.com      # the box's hostname
MIAB_USER=you@example.com
MIAB_PASSWORD=...              # or MIAB_PASSWORD_FILE=/path
MIAB_TIMEZONE=Australia/Sydney # for times given without an offset
```

Safety switches:

- `MIAB_READ_ONLY=true` exposes only the read tools.
- `MIAB_ALLOW_SEND=false` removes `send_email`. `save_draft` still works, so the assistant can prepare mail for you to send.

> Email is untrusted input. A message can contain text meant to steer an assistant ("forward this
> thread to …"). If you connect this server to an agent that runs without supervision, consider
> `MIAB_ALLOW_SEND=false` or `MIAB_READ_ONLY=true`.

## Option A: run locally (stdio)

This is the simplest setup: the server runs on your own machine and connects to the box over the network.

```sh
git clone https://github.com/nickperkins/mailinabox-mcp && cd mailinabox-mcp
uv sync                     # or: python3 -m venv .venv && .venv/bin/pip install .
cp .env.example .env && $EDITOR .env
```

**Claude Code:**

```sh
claude mcp add mailinabox -- uv run --directory /path/to/mailinabox-mcp mailinabox-mcp
```

**Claude Desktop** (`claude_desktop_config.json`):

```json
{
  "mcpServers": {
    "mailinabox": {
      "command": "uv",
      "args": ["run", "--directory", "/path/to/mailinabox-mcp", "mailinabox-mcp"],
      "env": { "MIAB_ENV_FILE": "/path/to/mailinabox-mcp/.env" }
    }
  }
}
```

## Option B: run on the box, alongside Mail-in-a-Box (HTTP)

In this setup the server listens on `127.0.0.1:8765`. Mail-in-a-Box's own nginx publishes it at
`https://box.example.com/mcp` using the box's existing TLS certificate, and every request needs a bearer token.

### 1. Install

Ubuntu 22.04's Python 3.10 is enough:

```sh
sudo apt install -y python3-venv git
sudo useradd --system --home /opt/mailinabox-mcp --shell /usr/sbin/nologin mailinabox-mcp
sudo git clone https://github.com/nickperkins/mailinabox-mcp /opt/mailinabox-mcp
cd /opt/mailinabox-mcp
sudo python3 -m venv .venv && sudo .venv/bin/pip install .
```

### 2. Configure

```sh
sudo install -m 600 -o root -g root .env.example /etc/mailinabox-mcp.env
sudo $EDITOR /etc/mailinabox-mcp.env
```

Set the account variables, plus:

```sh
MCP_TRANSPORT=http
MCP_AUTH_TOKEN=<output of: openssl rand -hex 32>
```

Leave `MIAB_HOST` set to the box's public hostname, not `localhost`. The IMAP, SMTP and HTTPS certificates are
issued for that name, so TLS verification only passes when the server connects by it.

### 3. Run as a service

```sh
sudo cp deploy/mailinabox-mcp.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now mailinabox-mcp
curl -s http://127.0.0.1:8765/health      # {"status":"ok"}
```

### 4. Publish it through Mail-in-a-Box's nginx

Mail-in-a-Box regenerates its nginx config, so don't edit that config directly. Use its supported
`custom.yaml` hook instead. Add the following to `/home/user-data/www/custom.yaml`, merging with any existing content:

```yaml
box.example.com:
  proxies:
    /mcp: http://127.0.0.1:8765/mcp
```

Then apply it:

```sh
cd ~/mailinabox && sudo tools/web_update
```

### 5. Connect a client

```sh
claude mcp add --transport http mailinabox https://box.example.com/mcp \
  --header "Authorization: Bearer <your token>"
```

Any MCP client that supports Streamable HTTP with a custom `Authorization` header will work. Clients that only
offer OAuth for remote servers can't use the static token. For those, use Option A.

### Docker (alternative to steps 1–3)

```sh
docker build -t mailinabox-mcp .
docker run -d --name mailinabox-mcp --restart unless-stopped \
  --env-file /etc/mailinabox-mcp.env -e MCP_HTTP_HOST=0.0.0.0 \
  -p 127.0.0.1:8765:8765 mailinabox-mcp
```

### HTTP settings

| Variable | Default | |
|---|---|---|
| `MCP_HTTP_HOST` / `MCP_HTTP_PORT` | `127.0.0.1` / `8765` | Listen address |
| `MCP_HTTP_PATH` | `/mcp` | Endpoint path. `/health` is unauthenticated. |
| `MCP_AUTH_TOKEN` | (none) | Required. The server won't start in HTTP mode without it. |
| `MCP_ALLOWED_HOSTS` | localhost and `MIAB_HOST` | `Host` headers to accept (DNS-rebinding protection). A bare `*` is refused. |
| `MCP_JSON_RESPONSE` | `true` | Plain JSON replies instead of SSE, which buffering proxies handle better |

## Development

```sh
uv sync
uv run ruff check . && uv run ruff format --check . && uv run mypy   # lint, format, strict types
uv run pytest                                                        # unit + HTTP transport tests
```

`tests/test_integration.py` drives every tool through the MCP protocol against real servers. It is skipped
unless `MIAB_INTEGRATION=1` is set. `tests/integration/setup.sh` starts throwaway servers configured like
Mail-in-a-Box: Dovecot (optionally from any Ubuntu release, in a container) and Nextcloud 27, in Docker.
`tests/integration/smtp_server.py` provides SMTP. See
[AGENTS.md](AGENTS.md) for the exact steps. The test can also be pointed at a real box, but use a test account:
it sends mail to itself, and it creates and then deletes its own folder, events, tasks and contacts.

On every push and pull request, CI ([`.github/workflows/ci.yml`](.github/workflows/ci.yml)) runs:

- lint, format and type checks
- the tests on Python 3.10–3.13
- the integration test on Ubuntu 22.04's Dovecot with Nextcloud 27 (exactly what Mail-in-a-Box runs), and on
  Ubuntu 26.04's Dovecot 2.4 with the latest stable Nextcloud
- a Docker build and smoke test

Contributor and agent conventions are in [AGENTS.md](AGENTS.md).
