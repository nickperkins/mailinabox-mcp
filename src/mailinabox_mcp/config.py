"""Configuration, read from environment variables (optionally via a .env file)."""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal, cast

SmtpSecurity = Literal["ssl", "starttls"]
Transport = Literal["stdio", "http"]


def _load_dotenv(path: Path) -> None:
    """Minimal .env loader: KEY=VALUE lines; existing env vars win."""
    if not path.is_file():
        return
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        key = key.strip().removeprefix("export ").strip()
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "'\"":
            value = value[1:-1]
        os.environ.setdefault(key, value)


def _bool(name: str, default: bool) -> bool:
    v = os.environ.get(name)
    if v is None or v == "":
        return default
    return v.strip().lower() in ("1", "true", "yes", "on")


def _list(name: str) -> list[str]:
    return [x.strip() for x in os.environ.get(name, "").split(",") if x.strip()]


def _int(name: str, default: int) -> int:
    v = os.environ.get(name) or str(default)
    try:
        return int(v)
    except ValueError:
        raise SystemExit(f"mailinabox-mcp: {name} must be an integer, got {v!r}") from None


def _float(name: str, default: float) -> float:
    v = os.environ.get(name) or str(default)
    try:
        return float(v)
    except ValueError:
        raise SystemExit(f"mailinabox-mcp: {name} must be a number, got {v!r}") from None


def _secret_file(name: str) -> str:
    """Contents of the file named by environment variable `name` ("" if it is unset)."""
    path = os.environ.get(name)
    if not path:
        return ""
    try:
        return Path(path).read_text(encoding="utf-8").strip()
    except OSError as e:
        raise SystemExit(f"mailinabox-mcp: cannot read {name}={path}: {e}") from e


@dataclass
class Config:
    # Account
    host: str
    username: str
    password: str = field(repr=False)

    # IMAP
    imap_host: str
    imap_port: int
    # SMTP (Mail-in-a-Box: 465 implicit TLS, or 587 STARTTLS)
    smtp_host: str
    smtp_port: int
    smtp_security: SmtpSecurity
    sent_folder: str
    drafts_folder: str
    trash_folder: str
    from_name: str
    max_attachment_bytes: int

    # DAV (Mail-in-a-Box serves Nextcloud at /cloud)
    dav_url: str
    verify_tls: bool
    timeout: float
    timezone: str  # IANA name used for naive times and for displaying events

    # Behaviour
    read_only: bool
    allow_send: bool

    # HTTP transport
    transport: Transport
    http_host: str
    http_port: int
    http_path: str
    auth_token: str | None = field(repr=False)
    allowed_hosts: list[str]
    json_response: bool
    log_level: str

    @classmethod
    def from_env(cls) -> Config:
        _load_dotenv(Path(os.environ.get("MIAB_ENV_FILE", ".env")))

        def req(name: str) -> str:
            v = os.environ.get(name)
            if not v:
                raise SystemExit(f"mailinabox-mcp: required environment variable {name} is not set")
            return v

        host = req("MIAB_HOST")
        username = req("MIAB_USER")
        password = os.environ.get("MIAB_PASSWORD") or _secret_file("MIAB_PASSWORD_FILE")
        if not password:
            raise SystemExit("mailinabox-mcp: set MIAB_PASSWORD or MIAB_PASSWORD_FILE")

        smtp_port = _int("MIAB_SMTP_PORT", 465)
        security = os.environ.get("MIAB_SMTP_SECURITY") or ("ssl" if smtp_port == 465 else "starttls")
        if security not in ("ssl", "starttls"):
            raise SystemExit("mailinabox-mcp: MIAB_SMTP_SECURITY must be 'ssl' or 'starttls'")

        transport = os.environ.get("MCP_TRANSPORT", "stdio")
        if transport not in ("stdio", "http"):
            raise SystemExit("mailinabox-mcp: MCP_TRANSPORT must be 'stdio' or 'http'")
        token = os.environ.get("MCP_AUTH_TOKEN") or _secret_file("MCP_AUTH_TOKEN_FILE") or None
        allowed_hosts = _list("MCP_ALLOWED_HOSTS")
        if "*" in allowed_hosts:
            raise SystemExit("mailinabox-mcp: MCP_ALLOWED_HOSTS=* would disable DNS-rebinding protection; list hosts")

        read_only = _bool("MIAB_READ_ONLY", False)
        return cls(
            host=host,
            username=username,
            password=password,
            imap_host=os.environ.get("MIAB_IMAP_HOST", host),
            imap_port=_int("MIAB_IMAP_PORT", 993),
            smtp_host=os.environ.get("MIAB_SMTP_HOST", host),
            smtp_port=smtp_port,
            smtp_security=cast(SmtpSecurity, security),
            sent_folder=os.environ.get("MIAB_SENT_FOLDER", "Sent"),
            drafts_folder=os.environ.get("MIAB_DRAFTS_FOLDER", "Drafts"),
            trash_folder=os.environ.get("MIAB_TRASH_FOLDER", "Trash"),
            from_name=os.environ.get("MIAB_FROM_NAME", ""),
            max_attachment_bytes=_int("MIAB_MAX_ATTACHMENT_BYTES", 10 * 1024 * 1024),
            dav_url=os.environ.get("MIAB_DAV_URL", f"https://{host}/cloud/remote.php/dav/").rstrip("/") + "/",
            verify_tls=_bool("MIAB_VERIFY_TLS", True),
            timeout=_float("MIAB_TIMEOUT", 30),
            timezone=os.environ.get("MIAB_TIMEZONE") or os.environ.get("TZ") or "UTC",
            read_only=read_only,
            allow_send=_bool("MIAB_ALLOW_SEND", True) and not read_only,
            transport=cast(Transport, transport),
            http_host=os.environ.get("MCP_HTTP_HOST", "127.0.0.1"),
            http_port=_int("MCP_HTTP_PORT", 8765),
            http_path=os.environ.get("MCP_HTTP_PATH", "/mcp"),
            auth_token=token,
            allowed_hosts=allowed_hosts,
            json_response=_bool("MCP_JSON_RESPONSE", True),
            log_level=os.environ.get("LOG_LEVEL", "INFO"),
        )
