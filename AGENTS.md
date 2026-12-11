# AGENTS.md

Guidance for AI coding agents (and humans) working on this repository.

## What this is

An MCP server that exposes one [Mail-in-a-Box](https://mailinabox.email) account to an AI assistant. It covers
email over IMAP/SMTP, calendars and tasks over CalDAV, and contacts over CardDAV. It talks to the box only through
those standard protocols and never touches Mail-in-a-Box's own files or API. It runs over stdio, or over Streamable
HTTP behind Mail-in-a-Box's nginx with a bearer token. See `README.md` for the user-facing docs.

## Layout

| Path | What it holds |
|---|---|
| `src/mailinabox_mcp/config.py` | `Config.from_env()`: every setting, read from `MIAB_*` / `MCP_*` env vars or a `.env` file |
| `src/mailinabox_mcp/mail.py` | `MailClient`: IMAP (stdlib `imaplib`) and SMTP (`smtplib`), folder-name UTF-7, HTML→text |
| `src/mailinabox_mcp/dav.py` | `DAVClient`: WebDAV requests, multistatus parsing, principal/home-set discovery, `find_collection` |
| `src/mailinabox_mcp/calendars.py` | `CalendarClient`: events (expanded with `recurring_ical_events`) and tasks (VTODO) |
| `src/mailinabox_mcp/contacts.py` | `ContactsClient`: vCards via `vobject` |
| `src/mailinabox_mcp/server.py` | MCP tool definitions, bearer-auth ASGI middleware, `main()` entry point |
| `tests/test_units.py` | Pure-function tests |
| `tests/test_http.py` | Starts the HTTP server in a subprocess: auth, Host checks, an MCP session |
| `tests/test_integration.py` | Drives every tool through MCP (stdio) against real servers. Skipped unless `MIAB_INTEGRATION=1`. |
| `tests/integration/` | `setup.sh` (Dovecot + Nextcloud, configured like Mail-in-a-Box) and `smtp_server.py` |
| `deploy/`, `Dockerfile` | systemd unit and container image |

## Commands

Use [uv](https://docs.astral.sh/uv/). CI runs exactly these commands, so run them before you push:

```sh
uv sync                              # install, including dev tools
uv run ruff check .                  # lint (add --fix for autofixes)
uv run ruff format .                 # format
uv run mypy                          # strict type check of src/
uv run pytest                        # unit + HTTP tests (integration auto-skips)
uv lock --check                      # if you changed dependencies, commit uv.lock too
```

To run the integration test locally (needs root, Docker and Ubuntu/Debian; works with Dovecot 2.3 or 2.4):

```sh
sudo tests/integration/setup.sh                      # NEXTCLOUD_IMAGE=nextcloud:stable-apache to try newer
uv run python tests/integration/smtp_server.py /srv/miab-test/test.env &
set -a; . /srv/miab-test/test.env; set +a
uv run pytest -v tests/test_integration.py
```

## Conventions

- **Python 3.10+.** Mail-in-a-Box runs on Ubuntu 22.04, so its system Python is 3.10. Don't use 3.11+ features
  such as `tomllib`, `ExceptionGroup`, `typing.Self` or `datetime.UTC`. CI tests 3.10–3.13.
- **MCP SDK 2.x.** The server class is `mcp.server.mcpserver.MCPServer`, not v1's `FastMCP`, and `mcp.types`
  models use snake_case fields (`read_only_hint`, `mime_type`). Check the installed SDK before using an API you
  remember from v1.
- **Tools are synchronous.** The SDK runs sync tools in a worker thread. Every IMAP operation opens and closes its
  own connection inside `MailClient.imap()`. Keep it that way: no shared connection state.
- **Adding a tool.** Register it in `build_server()` with `@tool(ANNOTATION)`, choosing `READ`, `WRITE`,
  `DESTRUCTIVE` or `SEND`. Anything that changes state needs `write=True`, so that `MIAB_READ_ONLY` hides it. The
  docstring and `Args:` become the tool description the model sees, so write them for an LLM reader: say what
  identifies an item and what the defaults are.
- **Errors.** Raise `MailError` or `DAVError` with a message that tells the model what to do next. The `_errors`
  wrapper turns them into `ToolError`. The SDK hides the message of any other exception from the client.
- **Identifiers.** Email is identified by `(folder, uid)`. Events, tasks and contacts are identified by their DAV
  `href` path.
- **XML.** Build requests with `xml.etree.ElementTree` and `xml_bytes()`. Parse server responses only with
  `defusedxml`.
- **Writes to DAV** use ETags: `If-Match` on update, `If-None-Match: *` on create, so concurrent edits fail
  loudly instead of being overwritten.
- **Style.** Ruff with a 120-character line limit, and mypy `--strict` on `src/`. Don't silence a rule without a
  comment that says why.

## Mail-in-a-Box facts the code relies on

- Dovecot uses Maildir, with `.` as the hierarchy separator (`Projects.Acme`). The standard folders are `INBOX`,
  `Sent`, `Drafts`, `Trash`, `Spam` and `Archive`. Folder names on the wire are modified UTF-7.
- SMTP submission is on 465 (implicit TLS) or 587 (STARTTLS) with the full email address as the login. The server
  doesn't save sent mail, so `send_email` appends a copy to Sent.
- Nextcloud is served at `https://<box>/cloud/`, with DAV under `/cloud/remote.php/dav/`. Its usernames are full
  email addresses (the `user_external` IMAP backend). Mail-in-a-Box pins Nextcloud **27**. Newer Nextcloud
  versions make the default "Personal" calendar events-only, which is why `create_task` can create a task list.
- Mail-in-a-Box regenerates its nginx config. Reverse-proxying is done through
  `/home/user-data/www/custom.yaml` → `proxies:`, followed by `tools/web_update`.

## Testing expectations

- Any change that touches IMAP, SMTP or DAV behaviour should add or extend an assertion in
  `tests/test_integration.py`. Unit tests can't catch server quirks.
- The integration test must only touch data it creates: tag it with the per-run `tag` and clean it up.
- CI runs the integration test twice: on Dovecot 2.3 with Nextcloud 27 (what Mail-in-a-Box runs), and on
  Dovecot 2.4 with the latest stable Nextcloud. Both must pass. `tests/integration/setup.sh` writes a config
  for each Dovecot version, so when you change one, change the other to match.

## Safety

- Never commit real credentials, hostnames or `.env` files. `.gitignore` covers them. Tests use `example.com`.
- Never log passwords, tokens or message bodies.
- The HTTP transport must not start without `MCP_AUTH_TOKEN`. Don't weaken that check or the Host-header
  (DNS-rebinding) protection.
