#!/usr/bin/env python3
"""patchbuild: keep Brad's patched copies of upstream programs up to date.

For each program in programs/<name>/program.toml it:
  1. finds the newest upstream release tag (git ls-remote, no API token needed),
  2. decides whether a build is needed (new upstream release, or our patches changed),
  3. checks out that tag, applies programs/<name>/patches/*.patch with `git am`,
  4. runs the program's build script, then its publish script,
  5. records the result and sends an ntfy alert.

A patch that no longer applies, a failed test or a failed build publishes nothing;
the alert is sent once per upstream version, so a broken release doesn't alert daily.

Usage:
  patchbuild.py run [program ...] [--force] [--dry-run]
  patchbuild.py status
"""

from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tomllib
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent
PROGRAMS_DIR = ROOT / "programs"
STATE_DIR = Path(os.environ.get("PATCHBUILD_STATE", Path.home() / ".local/state/patched-builds"))
WORK_DIR = Path(os.environ.get("PATCHBUILD_WORK", Path.home() / "src/patched-builds-work"))
SECRETS_FILE = Path(os.environ.get("PATCHBUILD_SECRETS", Path.home() / ".config/patched-builds/secrets.env"))
GIT_IDENTITY = ["-c", "user.name=patchbuild", "-c", "user.email=patchbuild@localhost"]


def log(msg: str) -> None:
    print(f"{dt.datetime.now():%Y-%m-%d %H:%M:%S} {msg}", flush=True)


# ---------------------------------------------------------------- helpers

def version_key(v: str) -> tuple[int, ...]:
    return tuple(int(p) for p in re.findall(r"\d+", v))


def newest_tag(tags: list[str], pattern: str) -> tuple[str, str] | None:
    """Return (tag, version) of the highest version among tags matching pattern.

    The pattern must have a named group 'version' made of dot-separated numbers.
    """
    rx = re.compile(pattern)
    best: tuple[str, str] | None = None
    for tag in tags:
        m = rx.fullmatch(tag)
        if not m:
            continue
        ver = m.group("version")
        if best is None or version_key(ver) > version_key(best[1]):
            best = (tag, ver)
    return best


def list_remote_tags(url: str) -> list[str]:
    out = subprocess.run(["git", "ls-remote", "--tags", "--refs", url],
                         check=True, capture_output=True, text=True, timeout=300).stdout
    return [line.split("refs/tags/", 1)[1] for line in out.splitlines() if "refs/tags/" in line]


def patches_of(prog_dir: Path) -> list[Path]:
    return sorted((prog_dir / "patches").glob("*.patch"))


def patches_hash(patches: list[Path]) -> str:
    h = hashlib.sha256()
    for p in patches:
        h.update(p.name.encode())
        h.update(p.read_bytes())
    return h.hexdigest()[:16]


def plan_build(state: dict, upstream_version: str, phash: str, force: bool) -> str | None:
    """Return the build version to make, or None if nothing to do.

    Build version = upstream version + '.' + revision. The revision starts at 1 for
    each new upstream version and goes up when the patches change (or on --force),
    so every signed build has a higher version than the one before.
    """
    last_up = state.get("upstream_version")
    rev = int(state.get("revision", 0))
    if last_up != upstream_version or not state.get("build_version"):
        if last_up and version_key(upstream_version) < version_key(last_up):
            return None  # upstream went backwards (tag deleted); keep what we have
        if (state.get("failed_upstream") == upstream_version
                and state.get("failed_patches") == phash and not force):
            return None  # already failed on this release with these patches; alerted once
        return f"{upstream_version}.1" if last_up != upstream_version else f"{upstream_version}.{rev + 1}"
    if state.get("patches_hash") != phash or force:
        if (state.get("failed_upstream") == upstream_version
                and state.get("failed_patches") == phash and not force):
            return None
        return f"{upstream_version}.{rev + 1}"
    return None


def load_secrets() -> dict[str, str]:
    env: dict[str, str] = {}
    if SECRETS_FILE.exists():
        for line in SECRETS_FILE.read_text().splitlines():
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                k, v = line.split("=", 1)
                env[k.strip()] = v.strip().strip('"').strip("'")
    return env


def notify(secrets: dict[str, str], title: str, body: str, priority: str = "default") -> None:
    url = secrets.get("NTFY_URL")
    if not url:
        log(f"(no NTFY_URL) {title}: {body}")
        return
    req = urllib.request.Request(url, data=body.encode(), method="POST",
                                 headers={"Title": title, "Priority": priority, "Tags": "package"})
    try:
        urllib.request.urlopen(req, timeout=30).read()
    except Exception as e:  # an alert failure must not hide the build result
        log(f"ntfy failed: {e}")


def read_state(name: str) -> dict:
    f = STATE_DIR / f"{name}.json"
    return json.loads(f.read_text()) if f.exists() else {}


def write_state(name: str, state: dict) -> None:
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    f = STATE_DIR / f"{name}.json"
    tmp = f.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, indent=2, sort_keys=True))
    tmp.replace(f)


_lease_held = False


def _claim_lease() -> None:
    global _lease_held
    if not _lease_held:
        lease("claim")
        _lease_held = True


def lease(action: str, minutes: int = 240) -> None:
    """Hold a Buildbox lease while building, if the lease tools exist."""
    cmd = {"claim": ["bb-claim", "patchbuild", str(minutes), "patchbuild auto rebuild"],
           "release": ["bb-release", "patchbuild"]}[action]
    if shutil.which(cmd[0]):
        subprocess.run(cmd, check=False)


def run_step(cmd: list[str], env: dict[str, str], cwd: Path, logf) -> int:
    logf.write(f"\n$ {' '.join(cmd)}\n")
    logf.flush()
    return subprocess.run(cmd, cwd=cwd, env=env, stdout=logf, stderr=subprocess.STDOUT).returncode


def tail(path: Path, n: int = 15) -> str:
    try:
        return "\n".join(path.read_text(errors="replace").splitlines()[-n:])
    except OSError:
        return ""


# ---------------------------------------------------------------- per program

class BuildFailed(Exception):
    pass


def build_program(name: str, force: bool, dry_run: bool, secrets: dict[str, str]) -> str:
    """Build and publish one program if needed. Returns a status line; raises BuildFailed."""
    prog_dir = PROGRAMS_DIR / name
    cfg = tomllib.loads((prog_dir / "program.toml").read_text())
    state = read_state(name)
    patches = patches_of(prog_dir)
    phash = patches_hash(patches)

    found = newest_tag(list_remote_tags(cfg["upstream"]), cfg["tag_pattern"])
    if not found:
        return f"{name}: no upstream tag matches {cfg['tag_pattern']}"
    tag, upstream_version = found
    build_version = plan_build(state, upstream_version, phash, force)
    if not build_version:
        if state.get("failed_upstream") == upstream_version:
            return (f"{name}: still on {state.get('build_version')}; {tag} {state['failed_stage']} "
                    f"failed earlier (already alerted). Change the patches or use --force to retry")
        return f"{name}: up to date ({state.get('build_version')} from {tag})"
    if dry_run:
        return f"{name}: would build {build_version} from {tag}"

    log(f"{name}: building {build_version} from {tag}")
    _claim_lease()
    src = WORK_DIR / name / "src"
    out = WORK_DIR / name / "out"
    logs = STATE_DIR / "logs"
    logs.mkdir(parents=True, exist_ok=True)
    log_path = logs / f"{name}-{build_version}.log"

    env = {**os.environ, **secrets,
           "PROGRAM": name, "PROGRAM_DIR": str(prog_dir), "PATCHBUILD_ROOT": str(ROOT),
           "SRC": str(src), "OUT": str(out), "UPSTREAM_TAG": tag,
           "UPSTREAM_VERSION": upstream_version, "BUILD_VERSION": build_version}

    def fail(stage: str) -> None:
        state.update(failed_upstream=upstream_version, failed_patches=phash, failed_stage=stage,
                     failed_at=dt.datetime.now().isoformat(timespec="seconds"),
                     failed_log=str(log_path))
        write_state(name, state)
        notify(secrets, f"patchbuild: {name} {stage} FAILED",
               f"{tag} -> {build_version}: {stage} failed, nothing published. "
               f"Still on {state.get('build_version', 'nothing')}.\nLog: {log_path}\n\n{tail(log_path)}",
               priority="high")
        raise BuildFailed(f"{name}: {stage} failed for {tag} (log {log_path})")

    with open(log_path, "w") as logf:
        src.parent.mkdir(parents=True, exist_ok=True)
        if not (src / ".git").exists():
            if run_step(["git", "init", "-q", str(src)], env, src.parent, logf):
                fail("checkout")
            run_step(["git", "remote", "add", "origin", cfg["upstream"]], env, src, logf)
        steps = [
            ["git", "remote", "set-url", "origin", cfg["upstream"]],
            ["git", "am", "--abort"],  # leftover from an interrupted run; error is fine
        ]
        for s in steps:
            run_step(s, env, src, logf)
        if run_step(["git", "fetch", "-q", "--depth", "1", "origin", "tag", tag, "--no-tags"], env, src, logf) \
                or run_step(["git", "checkout", "-q", "-f", "--detach", f"refs/tags/{tag}"], env, src, logf):
            fail("checkout")
        clean = ["git", "clean", "-q", "-fdx"] + [f"--exclude={e}" for e in cfg.get("keep_between_builds", [])]
        run_step(clean, env, src, logf)
        if patches and run_step(["git", *GIT_IDENTITY, "am", "-q", "--3way", *map(str, patches)], env, src, logf):
            run_step(["git", "am", "--abort"], env, src, logf)
            fail("patch")

        if out.exists():
            shutil.rmtree(out)
        out.mkdir(parents=True)
        for stage in ("build", "publish"):
            script = (ROOT if cfg[stage].startswith("publishers/") else prog_dir) / cfg[stage]
            if run_step([str(script)], env, src, logf):
                fail(stage)

    state = {"upstream_version": upstream_version, "upstream_tag": tag, "build_version": build_version,
             "revision": int(build_version.rsplit(".", 1)[1]), "patches_hash": phash,
             "built_at": dt.datetime.now().isoformat(timespec="seconds"), "log": str(log_path)}
    write_state(name, state)
    notify(secrets, f"patchbuild: {name} {build_version} published",
           f"Built from {tag} with {len(patches)} patch(es) and published.")
    return f"{name}: published {build_version} from {tag}"


def all_programs() -> list[str]:
    return sorted(p.name for p in PROGRAMS_DIR.iterdir() if (p / "program.toml").exists())


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("run")
    r.add_argument("programs", nargs="*")
    r.add_argument("--force", action="store_true", help="rebuild even if up to date")
    r.add_argument("--dry-run", action="store_true", help="only say what would be built")
    sub.add_parser("status")
    args = ap.parse_args(argv)

    if args.cmd == "status":
        for name in all_programs():
            s = read_state(name)
            line = f"{name}: {s.get('build_version', 'never built')} (from {s.get('upstream_tag', '-')}, {s.get('built_at', '-')})"
            if s.get("failed_upstream"):
                line += f"; FAILED {s['failed_stage']} on {s['failed_upstream']} ({s['failed_log']})"
            print(line)
        return 0

    secrets = load_secrets()
    names = args.programs or all_programs()
    rc = 0
    try:
        for name in names:
            try:
                msg = build_program(name, args.force, args.dry_run, secrets)
            except BuildFailed as e:
                msg, rc = str(e), 1
            except Exception as e:  # one broken program must not stop the others
                msg, rc = f"{name}: error {e!r}", 1
                notify(secrets, f"patchbuild: {name} error", msg, priority="high")
            log(msg)
    finally:
        if _lease_held:
            lease("release")
    return rc


if __name__ == "__main__":
    sys.exit(main())
