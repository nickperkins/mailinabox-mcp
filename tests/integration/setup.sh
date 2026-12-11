#!/usr/bin/env bash
# Start throwaway servers that mimic a Mail-in-a-Box box, for tests/test_integration.py:
#   - Dovecot IMAPS on 127.0.0.1:10993, laid out like Mail-in-a-Box (see dovecot.sh). It runs
#     on this machine, or with DOVECOT_IMAGE=ubuntu:22.04 (say) in a container of that release,
#     so any Ubuntu's Dovecot can be tested on any host. Dovecot 2.3 and 2.4 are supported.
#   - Nextcloud (Mail-in-a-Box's CalDAV/CardDAV server) in Docker on 127.0.0.1:8080
# and write an env file for the tests. The SMTP side is tests/integration/smtp_server.py,
# which you start separately (it needs the project's Python environment).
#
# Needs root and Docker; without DOVECOT_IMAGE, also an apt-based system. Idempotent.
# NEXTCLOUD_IMAGE=none skips Nextcloud (to use one already running on NEXTCLOUD_PORT).
#   sudo tests/integration/setup.sh
#
# Settings (environment): MIAB_TEST_ROOT (/srv/miab-test), DOVECOT_IMAGE (unset: this machine;
# ubuntu:22.04 is what Mail-in-a-Box runs), NEXTCLOUD_IMAGE (nextcloud:27-apache, the major
# version Mail-in-a-Box ships), NEXTCLOUD_PORT (8080), MIAB_TEST_PASSWORD.
set -euo pipefail

ROOT=${MIAB_TEST_ROOT:-/srv/miab-test}
NC_IMAGE=${NEXTCLOUD_IMAGE:-nextcloud:27-apache}
NC_PORT=${NEXTCLOUD_PORT:-8080}
NC_NAME=miab-test-nextcloud
DOVECOT_IMAGE=${DOVECOT_IMAGE:-}
DOVECOT_NAME=miab-test-dovecot
HERE=$(cd "$(dirname "$0")" && pwd)
ACCOUNT=me@example.com
PASSWORD=${MIAB_TEST_PASSWORD:-Miab-Test-Pass-2026}

[ "$(id -u)" -eq 0 ] || { echo "run as root (sudo)" >&2; exit 1; }

# ---------------------------------------------------------------- Dovecot
mkdir -p "$ROOT/dovecot" "$ROOT/mail"
if [ ! -f "$ROOT/cert.pem" ]; then
  openssl req -x509 -newkey rsa:2048 -nodes -days 30 -subj /CN=localhost \
    -keyout "$ROOT/key.pem" -out "$ROOT/cert.pem" 2>/dev/null
fi
chmod 644 "$ROOT/key.pem"   # throwaway test key; the unprivileged SMTP test server reads it

# Stop any instance from an earlier run, in either mode.
docker rm -f "$DOVECOT_NAME" >/dev/null 2>&1 || true
if command -v doveadm >/dev/null; then
  doveadm -c "$ROOT/dovecot/dovecot.conf" stop 2>/dev/null || true
fi

export MIAB_TEST_ROOT=$ROOT MIAB_TEST_ACCOUNT=$ACCOUNT MIAB_TEST_PASSWORD=$PASSWORD
if [ -n "$DOVECOT_IMAGE" ]; then
  # Dovecot from a chosen Ubuntu release, whatever this machine runs. Host networking keeps
  # it on 127.0.0.1:10993, and $ROOT is mounted at the same path inside.
  docker run -d --name "$DOVECOT_NAME" --network host \
    -v "$ROOT:$ROOT" -v "$HERE/dovecot.sh:/usr/local/bin/miab-test-dovecot:ro" \
    -e MIAB_TEST_ROOT -e MIAB_TEST_ACCOUNT -e MIAB_TEST_PASSWORD \
    "$DOVECOT_IMAGE" bash /usr/local/bin/miab-test-dovecot --foreground >/dev/null
  echo "Waiting for Dovecot in $DOVECOT_IMAGE..."
  for _ in $(seq 1 150); do
    (echo > /dev/tcp/127.0.0.1/10993) 2>/dev/null && break
    if [ "$(docker inspect -f '{{.State.Running}}' "$DOVECOT_NAME")" != true ]; then
      docker logs "$DOVECOT_NAME" >&2; echo "Dovecot container exited" >&2; exit 1
    fi
    sleep 2
  done
  (echo > /dev/tcp/127.0.0.1/10993) 2>/dev/null || {
    docker logs "$DOVECOT_NAME" >&2; echo "Dovecot did not start" >&2; exit 1; }
  echo "Dovecot: $(docker exec "$DOVECOT_NAME" dovecot --version) ($DOVECOT_IMAGE)"
else
  bash "$HERE/dovecot.sh"
  echo "Dovecot: $(dovecot --version) (this machine)"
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
