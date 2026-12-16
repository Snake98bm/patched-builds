#!/usr/bin/env python3
"""Publish a Firefox extension build as Brad's own self-updating add-on.

Called by patchbuild.py with SRC, OUT, PROGRAM, PROGRAM_DIR, PATCHBUILD_ROOT,
BUILD_VERSION and the secrets AMO_JWT_ISSUER / AMO_JWT_SECRET in the environment.

  1. unzip $OUT/<zip> and give the manifest our own add-on id, name, version and update_url,
  2. have Mozilla sign it as an unlisted (private) add-on with web-ext,
  3. upload the signed .xpi as a GitHub release in release_repo,
  4. add it to updates/<program>.json in this repository and push, so Firefox finds it.
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import sys
import tomllib
import zipfile
from pathlib import Path

WEB_EXT = "web-ext@10.10.0"
KEEP_UPDATES = 10


def update_url(repo: str, program: str) -> str:
    return f"https://raw.githubusercontent.com/{repo}/main/updates/{program}.json"


def patch_manifest(manifest: dict, *, addon_id: str, name: str, version: str, url: str) -> dict:
    m = dict(manifest)
    m["name"] = name
    m["version"] = version
    m.pop("version_name", None)
    bss = dict(m.get("browser_specific_settings") or {})
    gecko = dict(bss.get("gecko") or {})
    gecko["id"] = addon_id
    gecko["update_url"] = url
    gecko.setdefault("data_collection_permissions", {"required": ["none"]})
    bss["gecko"] = gecko
    m["browser_specific_settings"] = bss
    m.pop("applications", None)  # old name of browser_specific_settings
    return m


def add_update(doc: dict | None, *, addon_id: str, version: str, link: str, sha256: str) -> dict:
    doc = doc or {}
    addons = doc.setdefault("addons", {})
    updates = addons.setdefault(addon_id, {}).setdefault("updates", [])
    updates[:] = [u for u in updates if u.get("version") != version]
    updates.append({"version": version, "update_link": link, "update_hash": f"sha256:{sha256}"})
    updates[:] = updates[-KEEP_UPDATES:]
    return doc


def sh(*cmd: str, cwd: Path | None = None, env: dict | None = None) -> None:
    print("$", " ".join(cmd), flush=True)
    subprocess.run(cmd, cwd=cwd, env=env, check=True)


def main() -> int:
    env = os.environ
    program, version = env["PROGRAM"], env["BUILD_VERSION"]
    out, root = Path(env["OUT"]), Path(env["PATCHBUILD_ROOT"])
    cfg = tomllib.loads((Path(env["PROGRAM_DIR"]) / "program.toml").read_text())["firefox"]
    repo = cfg["release_repo"]
    for key in ("AMO_JWT_ISSUER", "AMO_JWT_SECRET"):
        if not env.get(key):
            print(f"{key} is not set (secrets file)", file=sys.stderr)
            return 1

    ext = out / "ext"
    shutil.rmtree(ext, ignore_errors=True)
    with zipfile.ZipFile(out / cfg["zip"]) as z:
        z.extractall(ext)
    mpath = ext / "manifest.json"
    manifest = patch_manifest(json.loads(mpath.read_text()), addon_id=cfg["addon_id"],
                              name=cfg["addon_name"], version=version,
                              url=update_url(repo, program))
    mpath.write_text(json.dumps(manifest, indent=2))

    signed = out / "signed"
    shutil.rmtree(signed, ignore_errors=True)
    sign_env = {**env, "WEB_EXT_API_KEY": env["AMO_JWT_ISSUER"], "WEB_EXT_API_SECRET": env["AMO_JWT_SECRET"]}
    sh("npx", "-y", WEB_EXT, "sign", "--channel=unlisted", "--source-dir", str(ext),
       "--artifacts-dir", str(signed), "--approval-timeout", "1800000", env=sign_env)
    xpis = list(signed.glob("*.xpi"))
    if len(xpis) != 1:
        print(f"expected one signed .xpi, found {xpis}", file=sys.stderr)
        return 1
    xpi = out / f"{program}-{version}.xpi"
    shutil.move(xpis[0], xpi)
    digest = hashlib.sha256(xpi.read_bytes()).hexdigest()

    tag = f"{program}-v{version}"
    sh("gh", "release", "create", tag, str(xpi), "-R", repo, "--title", f"{cfg['addon_name']} {version}",
       "--notes", f"Built from upstream {env.get('UPSTREAM_TAG', '')} with this repo's patches.\n\nsha256 {digest}")
    link = f"https://github.com/{repo}/releases/download/{tag}/{xpi.name}"

    sh("git", "pull", "-q", "--rebase", cwd=root)
    upath = root / "updates" / f"{program}.json"
    doc = json.loads(upath.read_text()) if upath.exists() else None
    upath.parent.mkdir(exist_ok=True)
    upath.write_text(json.dumps(add_update(doc, addon_id=cfg["addon_id"], version=version,
                                           link=link, sha256=digest), indent=2) + "\n")
    sh("git", "add", str(upath), cwd=root)
    sh("git", "commit", "-q", "-m", f"{program}: publish {version}", cwd=root)
    sh("git", "push", "-q", cwd=root)
    print(f"published {xpi.name} sha256 {digest}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
