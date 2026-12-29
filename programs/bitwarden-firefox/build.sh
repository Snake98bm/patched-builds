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

npm ci --no-audit --no-fund
cd apps/browser
# The tests for the code our patches change.
npx jest src/autofill/services/autofill.service.spec.ts src/vault/popup
npm run dist:firefox
cp dist/oss-dist-firefox.zip "$OUT/firefox.zip"
