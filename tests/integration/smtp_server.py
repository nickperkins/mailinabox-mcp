"""Test SMTP submission server: implicit TLS + AUTH on 127.0.0.1:10465, like Mail-in-a-Box's port 465.

Mail addressed to the test account is delivered into its Dovecot INBOX (via IMAP APPEND), standing in
for Postfix -> Dovecot delivery. Reads its settings from the env file that setup.sh writes:

    uv run python tests/integration/smtp_server.py /srv/miab-test/test.env
"""

from __future__ import annotations

import imaplib
import ssl
import sys
import time
from pathlib import Path
from typing import Any

from aiosmtpd.controller import Controller
from aiosmtpd.smtp import SMTP, AuthResult, Envelope, LoginPassword, Session


def load_env(path: str) -> dict[str, str]:
    pairs = (line.split("=", 1) for line in Path(path).read_text().splitlines() if "=" in line)
    return {k.strip(): v.strip() for k, v in pairs}


def main() -> None:
    env = load_env(sys.argv[1] if len(sys.argv) > 1 else "/srv/miab-test/test.env")
    user, password, root = env["MIAB_USER"], env["MIAB_PASSWORD"], env["MIAB_TEST_ROOT"]

    class Handler:
        async def handle_DATA(self, server: SMTP, session: Session, envelope: Envelope) -> str:
            if user in envelope.rcpt_tos:
                ctx = ssl.create_default_context()
                ctx.check_hostname = False
                ctx.verify_mode = ssl.CERT_NONE
                conn = imaplib.IMAP4_SSL("127.0.0.1", int(env["MIAB_IMAP_PORT"]), ssl_context=ctx)
                conn.login(user, password)
                content = envelope.original_content or b""
                conn.append("INBOX", None, None, content)
                conn.logout()
            return "250 OK"

    def authenticator(server: SMTP, session: Session, envelope: Envelope, mechanism: str, data: Any) -> AuthResult:
        ok = isinstance(data, LoginPassword) and data.login.decode() == user and data.password.decode() == password
        return AuthResult(success=ok)

    ctx = ssl.create_default_context(ssl.Purpose.CLIENT_AUTH)
    ctx.load_cert_chain(f"{root}/cert.pem", f"{root}/key.pem")
    controller = Controller(
        Handler(),
        hostname="127.0.0.1",
        port=int(env["MIAB_SMTP_PORT"]),
        ssl_context=ctx,  # implicit TLS, so AUTH only ever happens over TLS
        authenticator=authenticator,
        auth_required=True,
        auth_require_tls=False,  # aiosmtpd's check is for STARTTLS; the whole session is already TLS
    )
    controller.start()
    print(f"SMTP test server listening on 127.0.0.1:{env['MIAB_SMTP_PORT']}", flush=True)
    try:
        while True:
            time.sleep(3600)
    finally:
        controller.stop()


if __name__ == "__main__":
    main()
