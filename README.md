# patched-builds

Brad's own builds of upstream programs with small patches on top, rebuilt automatically
when upstream makes a new release.

| Program | Upstream | What the patch does | Install |
|---|---|---|---|
| `bitwarden-firefox` | [bitwarden/clients](https://github.com/bitwarden/clients) browser releases | 1) Autofill the password plus the current TOTP code ("PIN + code" logins): opt in per item with a custom field `autofill-password-with-totp` (checkbox ticked = PIN then code; text `prepend` = code then PIN). 2) Quick type filter chips (All, Login, Card, Identity, Note, ...) always shown under the vault search. | Firefox add-on, signed by Mozilla as an unlisted add-on, updates itself from [`updates/bitwarden-firefox.json`](updates/bitwarden-firefox.json). Get the newest `.xpi` from [Releases](../../releases). |

## How it works

The service runs `git pull` first, so patches pushed from any machine are picked up.

`patchbuild.py run` (daily on Buildbox via `systemd/patchbuild.timer`), for each `programs/<name>/program.toml`:

1. Finds the newest upstream tag matching `tag_pattern`.
2. Builds if that release is new, or if `programs/<name>/patches/` changed. Build version =
   upstream version + `.N`, so every build is newer than the last.
3. Checks out the tag, applies the patches with `git am --3way`, runs the program's `build`
   script (tests included), then its `publish` script.
4. If a patch doesn't apply, or a test/build/publish step fails, nothing is published and one
   ntfy alert is sent for that release (no daily repeats). `patchbuild.py status` shows the state.

## Adding a program

Make `programs/<name>/` with `program.toml` (`upstream`, `tag_pattern` with a `(?P<version>...)`
group, `build`, `publish`), a `build.sh` that leaves its output in `$OUT`, and the patches
(`git format-patch`). Use a shared publisher from `publishers/` or a program-specific script.

Scripts get `SRC`, `OUT`, `PROGRAM`, `PROGRAM_DIR`, `PATCHBUILD_ROOT`, `UPSTREAM_TAG`,
`UPSTREAM_VERSION`, `BUILD_VERSION` and the secrets from `~/.config/patched-builds/secrets.env`.

## Tests

    python3 -m unittest discover -s tests
