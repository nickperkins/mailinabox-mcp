#!/usr/bin/env bash
# Install, configure and start Dovecot the way Mail-in-a-Box lays it out (Maildir, "." separator,
# Sent/Drafts/Trash/Spam/Archive with special-use flags), with IMAPS on 127.0.0.1:10993.
# Writes a Dovecot 2.3 config (Mail-in-a-Box's version) or a 2.4 one, whichever is installed.
#
# Called by setup.sh, either directly on the machine (daemonises) or as the entry point of an
# Ubuntu container with --foreground. Expects $MIAB_TEST_ROOT to hold cert.pem and key.pem,
# and MIAB_TEST_ACCOUNT / MIAB_TEST_PASSWORD in the environment. Needs root.
set -euo pipefail

ROOT=${MIAB_TEST_ROOT:?}
ACCOUNT=${MIAB_TEST_ACCOUNT:?}
PASSWORD=${MIAB_TEST_PASSWORD:?}
FOREGROUND=false
[ "${1:-}" = --foreground ] && FOREGROUND=true

apt_update() {
  apt-get update -qq -o Acquire::Retries=3 && return 0
  # Releases past end of life move from archive/security.ubuntu.com to old-releases.ubuntu.com.
  echo "apt update failed; switching to old-releases.ubuntu.com" >&2
  sed -i -E 's#https?://(archive|security)\.ubuntu\.com#http://old-releases.ubuntu.com#g' \
    /etc/apt/sources.list /etc/apt/sources.list.d/*.sources 2>/dev/null || true
  apt-get update -qq -o Acquire::Retries=3
}

if ! command -v dovecot >/dev/null; then
  apt_update
  DEBIAN_FRONTEND=noninteractive apt-get install -y -qq --no-install-recommends dovecot-imapd >/dev/null
fi
systemctl stop dovecot 2>/dev/null || true   # a distro-started instance is not needed
id vmail >/dev/null 2>&1 || useradd --system --no-create-home --shell /usr/sbin/nologin vmail

mkdir -p "$ROOT/dovecot" "$ROOT/mail"
rm -rf "$ROOT/dovecot/run"
chown -R vmail:vmail "$ROOT/mail"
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

echo "Starting Dovecot $DOVECOT_VERSION" >&2
if $FOREGROUND; then
  exec dovecot -F -c "$ROOT/dovecot/dovecot.conf"
fi
# Detach stdio: the daemon would otherwise hold the caller's pipe open (and hang CI steps).
if ! dovecot -c "$ROOT/dovecot/dovecot.conf" </dev/null >"$ROOT/dovecot/start.log" 2>&1; then
  cat "$ROOT/dovecot/start.log" >&2
  echo "Dovecot $DOVECOT_VERSION failed to start" >&2
  exit 1
fi
