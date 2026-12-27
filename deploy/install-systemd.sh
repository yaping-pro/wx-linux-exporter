#!/usr/bin/env bash
# install-systemd.sh — render the wx-linux-exporter systemd units for the
# current user and enable them.
#
# The units under deploy/systemd/ ship with install-time placeholders:
#   __WXUSER__  -> the login user that owns the vault
#   __WXHOME__  -> that user's real home directory
# We substitute BOTH here so a raw `cp` of the unit can never reach systemd
# with an unsubstituted placeholder (which would make systemd try
# `User=__WXUSER__` and fail to start). This is the robust, single-source
# install path referenced by README.md and AGENT.md.
#
# Usage:
#   sudo ./deploy/install-systemd.sh [--user <login>] [--home <dir>]
# Defaults: current user ($USER / whoami) and $HOME.

set -euo pipefail

WX_USER=""
WX_HOME=""

while [[ $# -gt 0 ]]; do
  case "$1" in
    --user)
      [[ $# -ge 2 ]] || { echo "ERROR: --user requires a value" >&2; exit 2; }
      WX_USER="$2"
      shift 2
      ;;
    --home)
      [[ $# -ge 2 ]] || { echo "ERROR: --home requires a value" >&2; exit 2; }
      WX_HOME="$2"
      shift 2
      ;;
    -h|--help)
      sed -n '2,16p' "$0" | sed 's/^# \{0,1\}//'
      exit 0
      ;;
    --)
      shift
      break
      ;;
    -*)
      echo "ERROR: unknown flag: $1" >&2
      exit 2
      ;;
    *)
      if [[ -z "${WX_USER}" ]]; then
        WX_USER="$1"
      elif [[ -z "${WX_HOME}" ]]; then
        WX_HOME="$1"
      else
        echo "ERROR: unexpected argument: $1" >&2
        exit 2
      fi
      shift
      ;;
  esac
done

if [[ -z "${WX_USER}" ]]; then
  WX_USER="$(whoami)"
fi
if [[ -z "${WX_HOME}" ]]; then
  # Resolve the real home for the target user (handles sudo -u edge cases).
  WX_HOME="$(getent passwd "${WX_USER}" | cut -d: -f6)"
  if [[ -z "${WX_HOME}" || ! -d "${WX_HOME}" ]]; then
    WX_HOME="${HOME}"
  fi
fi

SRC_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/systemd" && pwd)"
HOST_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/host" && pwd)"
DEST_DIR="/etc/systemd/system"

# Avoid nested sudo when already running as root.
if [[ "${EUID}" -eq 0 ]]; then
  SUDO=()
else
  SUDO=(sudo)
fi

echo "== wx-linux-exporter systemd install =="
echo "   user : ${WX_USER}"
echo "   home : ${WX_HOME}"
echo "   src  : ${SRC_DIR}"
echo "   dest : ${DEST_DIR}"

# Copy service + timer units.
"${SUDO[@]}" cp "${SRC_DIR}"/wechat-*.service "${DEST_DIR}/"
"${SUDO[@]}" cp "${SRC_DIR}"/wechat-*.timer   "${DEST_DIR}/"

# Escape sed replacement metacharacters (&, |, \).
esc_user="$(printf '%s' "${WX_USER}" | sed 's/[&|\\]/\\&/g')"
esc_home="$(printf '%s' "${WX_HOME}" | sed 's/[&|\\]/\\&/g')"

# Render install-time placeholders (BOTH, every occurrence).
"${SUDO[@]}" sed -i "s|__WXUSER__|${esc_user}|g; s|__WXHOME__|${esc_home}|g" "${DEST_DIR}"/wechat-*.service

# Sanity: fail loudly if any placeholder or systemd specifier leaked through.
if grep -rqE '__WXUSER__|__WXHOME__|%h|%I' "${DEST_DIR}"/wechat-*.service; then
  echo "ERROR: placeholders/%h/%I still present after render — aborting." >&2
  grep -nE '__WXUSER__|__WXHOME__|%h|%I' "${DEST_DIR}"/wechat-*.service >&2
  exit 1
fi

"${SUDO[@]}" systemctl daemon-reload

# Enable + start (idempotent).
"${SUDO[@]}" systemctl enable --now wechat-xvfb.service
"${SUDO[@]}" systemctl enable --now wechat-runner.service
"${SUDO[@]}" systemctl enable --now wechat-decrypt.timer
"${SUDO[@]}" systemctl enable --now wechat-export-api.service

# Media enrichment worker (optional layer). Safe to enable unconditionally:
# it is a no-op until config/media_policy.json sets "enabled": true.
"${SUDO[@]}" systemctl enable --now wechat-media.timer

# Host-side operator scripts -> /usr/local/bin (idempotent). These are the
# redmi-wxpad probes/guards/toggles; they are NOT systemd units, so they are
# installed here so a single `install-systemd.sh` run provisions everything.
for f in redmi-tailnet-keepalive wechat-login-guard wxpad-export-toggle; do
  if [[ -f "${HOST_DIR}/${f}" ]]; then
    "${SUDO[@]}" install -m 0755 "${HOST_DIR}/${f}" /usr/local/bin/
  fi
done

echo "== systemd units installed and enabled for user ${WX_USER} =="
echo "   note: wechat-media.timer is a NO-OP until config/media_policy.json sets \\"enabled\\": true"
