#!/usr/bin/env bash
# Install the patchbuild daily timer on Buildbox. Run from the repo clone as brad, with sudo rights.
set -euo pipefail
cd "$(dirname "$0")"
[ -f "$HOME/.config/patched-builds/secrets.env" ] || {
  echo "Missing ~/.config/patched-builds/secrets.env (AMO_JWT_ISSUER, AMO_JWT_SECRET, NTFY_URL)" >&2; exit 1; }
chmod 600 "$HOME/.config/patched-builds/secrets.env"
python3 -m unittest discover -s tests -q
# Versions signed by hand before this pipeline existed; the first automatic build must be newer.
state="$HOME/.local/state/patched-builds/bitwarden-firefox.json"
if [ ! -f "$state" ]; then
  mkdir -p "$(dirname "$state")"
  echo '{"upstream_version": "2026.11.2", "upstream_tag": "browser-v2026.11.2", "build_version": "2026.11.2.1", "revision": 1, "patches_hash": "signed-by-hand"}' > "$state"
fi
sudo install -m 644 systemd/patchbuild.service systemd/patchbuild.timer /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now patchbuild.timer
systemctl list-timers patchbuild.timer --no-pager
