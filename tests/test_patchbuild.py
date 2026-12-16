import importlib.util
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
import patchbuild as pb  # noqa: E402

spec = importlib.util.spec_from_file_location("ffpub", ROOT / "publishers/firefox-unlisted.py")
ffpub = importlib.util.module_from_spec(spec)
spec.loader.exec_module(ffpub)

PATTERN = r"browser-v(?P<version>\d+\.\d+\.\d+)"


class NewestTag(unittest.TestCase):
    def test_picks_highest_numeric_version(self):
        tags = ["browser-v2026.9.0", "browser-v2026.11.1", "browser-v2026.10.2", "web-v2027.1.0",
                "browser-v2026.11.1-rc1"]
        self.assertEqual(pb.newest_tag(tags, PATTERN), ("browser-v2026.11.1", "2026.11.1"))

    def test_none_when_nothing_matches(self):
        self.assertIsNone(pb.newest_tag(["desktop-v1.0.0"], PATTERN))


class PlanBuild(unittest.TestCase):
    def test_first_build(self):
        self.assertEqual(pb.plan_build({}, "2026.11.1", "h1", False), "2026.11.1.1")

    def test_up_to_date(self):
        s = {"upstream_version": "2026.11.1", "build_version": "2026.11.1.1", "revision": 1, "patches_hash": "h1"}
        self.assertIsNone(pb.plan_build(s, "2026.11.1", "h1", False))

    def test_new_upstream_resets_revision(self):
        s = {"upstream_version": "2026.11.1", "build_version": "2026.11.1.3", "revision": 3, "patches_hash": "h1"}
        self.assertEqual(pb.plan_build(s, "2026.12.0", "h1", False), "2026.12.0.1")

    def test_changed_patches_bump_revision(self):
        s = {"upstream_version": "2026.11.1", "build_version": "2026.11.1.1", "revision": 1, "patches_hash": "h1"}
        self.assertEqual(pb.plan_build(s, "2026.11.1", "h2", False), "2026.11.1.2")

    def test_force_bumps_revision(self):
        s = {"upstream_version": "2026.11.1", "build_version": "2026.11.1.1", "revision": 1, "patches_hash": "h1"}
        self.assertEqual(pb.plan_build(s, "2026.11.1", "h1", True), "2026.11.1.2")

    def test_failed_release_not_retried_until_patches_change(self):
        s = {"upstream_version": "2026.11.1", "build_version": "2026.11.1.1", "revision": 1, "patches_hash": "h1",
             "failed_upstream": "2026.12.0", "failed_patches": "h1"}
        self.assertIsNone(pb.plan_build(s, "2026.12.0", "h1", False))
        self.assertEqual(pb.plan_build(s, "2026.12.0", "h2", False), "2026.12.0.1")

    def test_upstream_going_backwards_does_nothing(self):
        s = {"upstream_version": "2026.11.1", "build_version": "2026.11.1.1", "revision": 1, "patches_hash": "h1"}
        self.assertIsNone(pb.plan_build(s, "2026.10.2", "h1", False))

    def test_versions_always_increase(self):
        seq = ["2026.11.1.1", "2026.11.1.2", "2026.12.0.1"]
        self.assertEqual(sorted(seq, key=pb.version_key), seq)
        self.assertGreater(pb.version_key("2026.11.1.1"), pb.version_key("2026.11.1"))


class Secrets(unittest.TestCase):
    def test_parses_env_file(self):
        with tempfile.NamedTemporaryFile("w", delete=False) as f:
            f.write("# c\nAMO_JWT_ISSUER=user:1:2\nNTFY_URL='https://ntfy.sh/x'\n\n")
        with mock.patch.object(pb, "SECRETS_FILE", Path(f.name)):
            self.assertEqual(pb.load_secrets(), {"AMO_JWT_ISSUER": "user:1:2", "NTFY_URL": "https://ntfy.sh/x"})
        os.unlink(f.name)


class Manifest(unittest.TestCase):
    def test_patch_manifest(self):
        m = {"name": "__MSG_extName__", "version": "2026.11.1", "version_name": "x",
             "browser_specific_settings": {"gecko": {"id": "{446900e4}", "strict_min_version": "141.0"}}}
        out = ffpub.patch_manifest(m, addon_id="a@b", name="BW (PIN)", version="2026.11.1.1", url="https://u")
        g = out["browser_specific_settings"]["gecko"]
        self.assertEqual((out["name"], out["version"], g["id"], g["update_url"], g["strict_min_version"]),
                         ("BW (PIN)", "2026.11.1.1", "a@b", "https://u", "141.0"))
        self.assertEqual(g["data_collection_permissions"], {"required": ["none"]})
        self.assertNotIn("version_name", out)
        self.assertEqual(m["version"], "2026.11.1")  # input not changed

    def test_keeps_existing_data_collection_permissions(self):
        m = {"browser_specific_settings": {"gecko": {"data_collection_permissions": {"required": ["x"]}}}}
        out = ffpub.patch_manifest(m, addon_id="a", name="n", version="1", url="u")
        self.assertEqual(out["browser_specific_settings"]["gecko"]["data_collection_permissions"], {"required": ["x"]})

    def test_add_update(self):
        doc = None
        for i in range(12):
            doc = ffpub.add_update(doc, addon_id="a@b", version=f"1.0.{i}", link=f"https://l/{i}", sha256="ab")
        ups = doc["addons"]["a@b"]["updates"]
        self.assertEqual(len(ups), ffpub.KEEP_UPDATES)
        self.assertEqual(ups[-1], {"version": "1.0.11", "update_link": "https://l/11", "update_hash": "sha256:ab"})
        doc = ffpub.add_update(doc, addon_id="a@b", version="1.0.11", link="https://l/new", sha256="cd")
        self.assertEqual([u["update_link"] for u in doc["addons"]["a@b"]["updates"]].count("https://l/new"), 1)

    def test_update_url(self):
        self.assertEqual(ffpub.update_url("Snake98bm/patched-builds", "bitwarden-firefox"),
                         "https://raw.githubusercontent.com/Snake98bm/patched-builds/main/updates/bitwarden-firefox.json")


class EndToEnd(unittest.TestCase):
    """Full run against a local fake upstream: patch applies, build+publish scripts run, state saved;
    then a release where the patch no longer applies fails once and isn't retried."""

    def git(self, *a, cwd):
        subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", *a], cwd=cwd, check=True,
                       capture_output=True)

    def test_run(self):
        with tempfile.TemporaryDirectory() as t:
            t = Path(t)
            up = t / "upstream"
            up.mkdir()
            self.git("init", "-q", "-b", "main", cwd=up)
            (up / "f.txt").write_text("hello\n")
            self.git("add", ".", cwd=up)
            self.git("commit", "-qm", "base", cwd=up)
            self.git("tag", "app-v1.0.0", cwd=up)
            # our patch
            (up / "f.txt").write_text("hello patched\n")
            self.git("commit", "-qam", "our change", cwd=up)
            patch = subprocess.run(["git", "format-patch", "-1", "--stdout"], cwd=up, check=True,
                                   capture_output=True, text=True).stdout
            self.git("reset", "-q", "--hard", "app-v1.0.0", cwd=up)

            root = t / "root"
            prog = root / "programs" / "demo"
            (prog / "patches").mkdir(parents=True)
            (prog / "patches" / "0001.patch").write_text(patch)
            (prog / "program.toml").write_text(
                f'upstream = "{up}"\ntag_pattern = \'app-v(?P<version>\\d+\\.\\d+\\.\\d+)\'\n'
                'build = "build.sh"\npublish = "publish.sh"\n')
            (prog / "build.sh").write_text('#!/bin/sh\nset -e\ngrep -q patched f.txt\ncp f.txt "$OUT/"\n')
            (prog / "publish.sh").write_text('#!/bin/sh\necho "$BUILD_VERSION" > "$OUT/published"\n')
            os.chmod(prog / "build.sh", 0o755)
            os.chmod(prog / "publish.sh", 0o755)

            with mock.patch.multiple(pb, ROOT=root, PROGRAMS_DIR=root / "programs", STATE_DIR=t / "state",
                                     WORK_DIR=t / "work", SECRETS_FILE=t / "none"), \
                    mock.patch.object(pb, "notify") as notify:
                self.assertEqual(pb.main(["run", "--dry-run"]), 0)
                self.assertEqual(pb.main(["run"]), 0)
                self.assertEqual((t / "work/demo/out/published").read_text().strip(), "1.0.0.1")
                self.assertEqual(pb.read_state("demo")["build_version"], "1.0.0.1")
                self.assertEqual(pb.main(["run"]), 0)  # up to date, no rebuild
                self.assertEqual(notify.call_count, 1)

                # new upstream release that conflicts with our patch
                (up / "f.txt").write_text("goodbye\n")
                self.git("commit", "-qam", "conflict", cwd=up)
                self.git("tag", "app-v1.1.0", cwd=up)
                self.assertEqual(pb.main(["run"]), 1)
                s = pb.read_state("demo")
                self.assertEqual((s["build_version"], s["failed_stage"], s["failed_upstream"]),
                                 ("1.0.0.1", "patch", "1.1.0"))
                self.assertIn("FAILED", notify.call_args[0][1])
                self.assertEqual(pb.main(["run"]), 0)  # not retried, no second alert
                self.assertEqual(notify.call_count, 2)


if __name__ == "__main__":
    unittest.main()
