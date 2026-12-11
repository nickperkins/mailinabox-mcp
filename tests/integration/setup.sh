#!/usr/bin/env bash
# Start throwaway servers that mimic a Mail-in-a-Box box, for tests/test_integration.py:
#   - Dovecot IMAPS on 127.0.0.1:10993, laid out like Mail-in-a-Box (Maildir, "." separator,
#     Sent/Drafts/Trash/Spam/Archive with special-use flags). Works with Dovecot 2.3
#     (Mail-in-a-Box, Ubuntu <= 24.04) and 2.4 (Ubuntu 26.04+, Debian 13+).
#   - Nextcloud (Mail-in-a-Box's CalDAV/CardDAV server) in Docker on 127.0.0.1:8080
# and write an env file for the tests. The SMTP side is tests/integration/smtp_server.py,
# which you start separately (it needs the project's Python environment).
#
# Needs root (for Dovecot), Docker and an apt-based system (Ubuntu/Debian). Idempotent.
# NEXTCLOUD_IMAGE=none skips Nextcloud (to use one already running on NEXTCLOUD_PORT).
#   sudo tests/integration/setup.sh
#
# Settings (environment): MIAB_TEST_ROOT (/srv/miab-test), NEXTCLOUD_IMAGE (nextcloud:27-apache,
# the major version Mail-in-a-Box ships), NEXTCLOUD_PORT (8080), MIAB_TEST_PASSWORD.
set -euo pipefail

ROOT=${MIAB_TEST_ROOT:-/srv/miab-test}
NC_IMAGE=${NEXTCLOUD_IMAGE:-nextcloud:27-apache}
NC_PORT=${NEXTCLOUD_PORT:-8080}
NC_NAME=miab-test-nextcloud
ACCOUNT=me@example.com
PASSWORD=${MIAB_TEST_PASSWORD:-Miab-Test-Pass-2026}

[ "$(id -u)" -eq 0 ] || { echo "run as root (sudo)" >&2; exit 1; }

# ---------------------------------------------------------------- Dovecot
if ! command -v dovecot >/dev/null; then
  apt-get update -qq
  DEBIAN_FRONTEND=noninteractive apt-get install -y -qq dovecot-imapd >/dev/null
fi
systemctl stop dovecot 2>/dev/null || true          # the distro instance is not needed
doveadm -c "$ROOT/dovecot/dovecot.conf" stop 2>/dev/null || true
id vmail >/dev/null 2>&1 || useradd --system --no-create-home --shell /usr/sbin/nologin vmail

mkdir -p "$ROOT/dovecot" "$ROOT/mail"
chown vmail:vmail "$ROOT/mail"
if [ ! -f "$ROOT/cert.pem" ]; then
  openssl req -x509 -newkey rsa:2048 -nodes -days 30 -subj /CN=localhost \
    -keyout "$ROOT/key.pem" -out "$ROOT/cert.pem" 2>/dev/null
fi
chmod 644 "$ROOT/key.pem"   # throwaway test key; the unprivileged SMTP test server reads it
echo "$ACCOUNT:$(doveadm pw -s SHA512-CRYPT -p "$PASSWORD")::::::" > "$ROOT/dovecot/users"

# The mailbox layout Mail-in-a-Box uses: Maildir, "." separator, special-use folders.
NAMESPACE=$(cat <<'EOF'
namespace inbox {
  inbox = yes
  separator = .
  mailbox Drafts {
    special_use = \Drafts
    auto = subscribe
  }
  mailbox Sent {
    special_use = \Sent
    auto = subscribe
  }
  mailbox Trash {
    special_use = \Trash
    auto = subscribe
  }
  mailbox Spam {
    special_use = \Junk
    auto = subscribe
  }
  mailbox Archive {
    special_use = \Archive
    auto = subscribe
  }
}
EOF
)

DOVECOT_VERSION=$(dovecot --version | cut -d' ' -f1)
case "$DOVECOT_VERSION" in
  2.3.*)  # Mail-in-a-Box's version (Ubuntu 22.04 ships 2.3.16)
    cat > "$ROOT/dovecot/dovecot.conf" <<EOF
protocols = imap
listen = 127.0.0.1
base_dir = $ROOT/dovecot/run
log_path = $ROOT/dovecot/dovecot.log
ssl = required
ssl_cert = <$ROOT/cert.pem
ssl_key = <$ROOT/key.pem
auth_mechanisms = plain login
service imap-login {
  inet_listener imap {
    port = 0
  }
  inet_listener imaps {
    port = 10993
  }
}
passdb {
  driver = passwd-file
  args = scheme=SHA512-CRYPT $ROOT/dovecot/users
}
userdb {
  driver = static
  args = uid=vmail gid=vmail home=$ROOT/mail/%d/%n
}
mail_location = maildir:$ROOT/mail/%d/%n
$NAMESPACE
EOF
    ;;
  2.4.*)  # new config syntax (Ubuntu 26.04+, Debian 13+)
    cat > "$ROOT/dovecot/dovecot.conf" <<EOF
dovecot_config_version = 2.4.0
dovecot_storage_version = 2.4.0
protocols = imap
listen = 127.0.0.1
base_dir = $ROOT/dovecot/run
log_path = $ROOT/dovecot/dovecot.log
ssl = required
ssl_server_cert_file = $ROOT/cert.pem
ssl_server_key_file = $ROOT/key.pem
auth_mechanisms = plain login
service imap-login {
  inet_listener imap {
    port = 0
  }
  inet_listener imaps {
    port = 10993
  }
}
passdb passwd-file {
  passwd_file_path = $ROOT/dovecot/users
  default_password_scheme = SHA512-CRYPT
}
userdb static {
  fields {
    uid = vmail
    gid = vmail
    home = $ROOT/mail/%{user | domain}/%{user | username}
  }
}
mail_driver = maildir
mail_path = $ROOT/mail/%{user | domain}/%{user | username}
$NAMESPACE
EOF
    ;;
  *)
    echo "Unsupported Dovecot version $DOVECOT_VERSION (expected 2.3 or 2.4)" >&2
    exit 1
    ;;
esac
# Detach stdio: the daemon would otherwise hold the caller's pipe open (and hang CI steps).
if ! dovecot -c "$ROOT/dovecot/dovecot.conf" </dev/null >"$ROOT/dovecot/start.log" 2>&1; then
  cat "$ROOT/dovecot/start.log" >&2
  echo "Dovecot $DOVECOT_VERSION failed to start" >&2
  exit 1
fi

# -------------------------------------------------------------- Nextcloud
if [ "$NC_IMAGE" != none ]; then
  docker rm -f "$NC_NAME" >/dev/null 2>&1 || true
  docker run -d --name "$NC_NAME" -p "127.0.0.1:$NC_PORT:80" \
    -e SQLITE_DATABASE=nextcloud \
    -e NEXTCLOUD_ADMIN_USER=admin -e NEXTCLOUD_ADMIN_PASSWORD="admin-$PASSWORD" \
    -e NEXTCLOUD_TRUSTED_DOMAINS="localhost 127.0.0.1" \
    "$NC_IMAGE" >/dev/null
  echo "Waiting for Nextcloud ($NC_IMAGE) to install..."
  for _ in $(seq 1 120); do
    if curl -fsS "http://127.0.0.1:$NC_PORT/status.php" 2>/dev/null | grep -q '"installed":true'; then
      break
    fi
    sleep 2
  done
  curl -fsS "http://127.0.0.1:$NC_PORT/status.php" | grep -q '"installed":true' || {
    docker logs "$NC_NAME" | tail -50; echo "Nextcloud did not come up" >&2; exit 1; }
  # Mail-in-a-Box's Nextcloud users are named by their email address.
  docker exec -u www-data -e OC_PASS="$PASSWORD" "$NC_NAME" \
    php occ user:add --password-from-env --display-name=Me "$ACCOUNT" >/dev/null
fi

cat > "$ROOT/test.env" <<EOF
MIAB_INTEGRATION=1
MIAB_HOST=localhost
MIAB_USER=$ACCOUNT
MIAB_PASSWORD=$PASSWORD
MIAB_IMAP_PORT=10993
MIAB_SMTP_PORT=10465
MIAB_SMTP_SECURITY=ssl
MIAB_DAV_URL=http://127.0.0.1:$NC_PORT/remote.php/dav/
MIAB_VERIFY_TLS=false
MIAB_TIMEZONE=Australia/Sydney
MIAB_TEST_ROOT=$ROOT
EOF
chmod 644 "$ROOT/test.env"
echo "Ready. Test settings written to $ROOT/test.env"
