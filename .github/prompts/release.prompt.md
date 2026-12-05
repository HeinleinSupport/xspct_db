---
description: "Cut a new xspct_db release: update the changelog and version, commit, sign-tag, and push to configured remotes."
agent: agent
tools: [execute, read, search, edit]
---

Cut a new release for xspct_db.

## Steps (run in order — stop and report on failure)

### 1. Check preconditions and determine the new version

Verify a clean worktree, the intended release branch and the last version tag
(`git describe --tags --abbrev=0 --match '[0-9]*'`; the moving `latest` tag is
not a version and must be ignored). Fetch the configured remotes and check for
divergence; stop and report if a precondition or fetch fails. Preserve
unrelated work and do not release from a dirty worktree. If there are no
commits since the last version tag, stop.

Read the current version from `pyproject.toml` (`[project].version`). Look at
`docs/changelog.md`'s `## Unreleased` section and `git log --oneline <last-tag>..HEAD`
to see what changed, then propose a new version following semver (`MAJOR.MINOR.PATCH`):

- `MAJOR` — breaking changes (commits with `!` or a `BREAKING CHANGE:` footer)
- `MINOR` — new `feat` commits, no breaking changes
- `PATCH` — only `fix`/`docs`/`refactor`/`test`/`perf`/`build`/`ci`/`chore`

For a version below `1.0.0`, a breaking change may instead raise `MINOR`;
identify it explicitly as breaking. Older commits predating the Conventional
Commits cutover must be assessed from their diffs and changelog, not classified
by their old tags.

Ask the user to confirm the proposed version (or supply their own) before proceeding.

### 2. Update the changelog

`CHANGELOG.md` is a symlink to `docs/changelog.md` — edit `docs/changelog.md` only.

- Rename the `## Unreleased` heading to `## X.Y.Z — YYYY-MM-DD` (today's date).
  Older entries in the `## X.Y.Z (YYYY-MM-DD)` form stay as they are.
- Add a fresh empty `## Unreleased` heading above it, so future work has
  somewhere to land.
- Keep the existing subsections and bullets as-is — do not rewrite prior
  entries. New entries use the Keep a Changelog categories in this order,
  empty ones omitted: `### Added`, `### Changed`, `### Deprecated`,
  `### Removed`, `### Fixed`, `### Security` (older `### Features` /
  `### Fixes` sections are not converted).
- If the `## Unreleased` section is empty, stop and ask the user what should
  go in the release notes before continuing.

### 3. Bump the version

Update `version = "..."` in `pyproject.toml` to `X.Y.Z`. This is the single
source of truth — `__version__` in `src/xspct_db/__init__.py` derives it via
`importlib.metadata` at runtime, nothing else needs editing. Re-install the
package (`pip install -e .`) so the installed metadata reports `X.Y.Z`, then
confirm:

```bash
grep -n '^version' pyproject.toml
.venv/bin/python -c "import xspct_db; print(xspct_db.__version__)"
```

### 4. Regenerate the SBOM

The version bump changes `bom.json`'s own component entry, so it must be
regenerated every release:

```bash
.venv/bin/cyclonedx-py environment --of JSON -o bom.json
```
Report the number of components listed and confirm `bom.json` now reflects
version `X.Y.Z`.

### 5. Run the pre-flight checks

```bash
.venv/bin/ruff check src/ tests/
.venv/bin/ruff format --check src/ tests/
.venv/bin/pyrefly check
.venv/bin/reuse lint
.venv/bin/python -m pytest --tb=short
```
Stop and report if any of these fail. Do not proceed to committing on failure.

### 6. Stage and commit

```bash
git add pyproject.toml docs/changelog.md bom.json
git commit -S -m "chore(release): X.Y.Z" -m "Tests: <command>: <result>"
```
Use the confirmed version number in place of `X.Y.Z`. List the pre-flight
commands that were actually run with their result as `Tests:` footer lines.
Remind the user to
verify their GPG key is available (`gpg --list-secret-keys`) if signing fails.

### 7. Tag

Write the tag message to a temporary file: `X.Y.Z`, a blank line, then the
bullets of this version's changelog section (without the heading).

```bash
git tag -s X.Y.Z -F <notes-file>
git verify-tag X.Y.Z
```

### 8. Move the `latest` tag

`latest` is a signed, annotated tag that always points at the commit of the
newest release. It is the only tag that is moved after it has been pushed.
Skip this step when the release is not the highest version (for example a
patch release for an older line).

```bash
git tag -s -f latest -m "latest" -m "Current release: X.Y.Z" X.Y.Z^{commit}
git verify-tag latest
git rev-parse latest^{commit} X.Y.Z^{commit}
```

`-f` replaces an existing local `latest`. Confirm that both `rev-parse` lines
show the same commit before continuing.

### 9. Push to configured remotes

Discover the configured remotes with `git remote -v`. Show the user the
remotes and refs (branch, `X.Y.Z` and `latest`) and ask for confirmation before
pushing. Then push the branch and tags to each confirmed remote:

```bash
git push <remote> HEAD
git push <remote> X.Y.Z
git push --force <remote> refs/tags/latest
```

The forced push applies only to `refs/tags/latest`, which has to be moved
because it already exists on the remote. Never force the branch or a version
tag.

Report the result of each push. If one remote rejects the push (e.g. branch
protection, diverged history, protected tags), **stop** and surface the error
instead of retrying with `--force` on any other ref.

## Hard rules

- **Never** invent changelog entries — only reorganize/date what's already
  under `## Unreleased`.
- **Never** include "generated by", "co-authored by", or any AI attribution
  in the commit or tag message.
- Commit and tag **must** be GPG-signed (`-S` / `-s`).
- Do not use `--force` on any push in this workflow, except to move the
  `latest` tag (`refs/tags/latest` only), and never move, delete or re-create a
  pushed version tag (`X.Y.Z`); fix forward with the next patch version.
- Never push before the user confirmed remotes and refs (step 9).
- Confirm the version number with the user before committing/tagging — it
  cannot be easily changed once pushed.
