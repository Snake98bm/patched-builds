#!/usr/bin/env bash
# Builds the patched Bitwarden Firefox extension. Runs in $SRC (upstream tag + our patches).
set -euo pipefail
export PATH="$HOME/.local/node/bin:$PATH"

need=$(sed 's/^v//; s/\..*//' .nvmrc)
have=$(node -v | sed 's/^v//; s/\..*//')
if [ "$need" != "$have" ]; then
  echo "Node $need is needed (.nvmrc) but Node $have is installed in ~/.local/node" >&2
  exit 1
fi

# The production webpack build needs about 8 GB. On a smaller machine add swap for the build only.
mem_gb=$(awk '/MemTotal/ {print int($2/1048576)}' /proc/meminfo)
if [ "$mem_gb" -lt 10 ] && ! swapon --show | grep -q /swapfile-patchbuild; then
  sudo -n fallocate -l 8G /swapfile-patchbuild
  sudo -n chmod 600 /swapfile-patchbuild
  sudo -n mkswap -q /swapfile-patchbuild
  sudo -n swapon /swapfile-patchbuild
  trap 'sudo -n swapoff /swapfile-patchbuild; sudo -n rm -f /swapfile-patchbuild' EXIT
fi

npm ci --no-audit --no-fund
cd apps/browser
# The tests for the code our patches change.
npx jest src/autofill/services/autofill.service.spec.ts src/autofill/background/notification.background.spec.ts src/autofill/utils/password-with-totp.spec.ts src/vault/popup
npm run dist:firefox
cp dist/oss-dist-firefox.zip "$OUT/firefox.zip"
