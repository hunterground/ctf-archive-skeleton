# Instantiating a New Archive

This skeleton is the reusable template for a country-level CTF archive. To create a new
archive (for example `ctf-vault/my-malaysia` for Malaysia), copy this skeleton, replace the
`{{PLACEHOLDER}}` tokens, and push the result to GitHub.

## 1. Choose your placeholder values

Decide these up front and keep them consistent everywhere.

| Placeholder | Meaning | Example (Malaysia) |
|---|---|---|
| `{{COUNTRY}}` | Country display name | `Malaysia` |
| `{{COUNTRY_ADJECTIVE}}` | Adjective form of the country | `Malaysian` |
| `{{COUNTRY_CODE}}` | ISO 3166-1 alpha-2 code (uppercase), or `GLOBAL` | `MY` |
| `{{SHORT_NAME}}` | Short repository name | `my-malaysia` |
| `{{BRANCH}}` | Default / deploy branch of this repo | `main` |
| `{{TRACKER_OWNER}}` | Owner of the Public CTF Tracker repository | `hunterground` |
| `{{TRACKER_REPOSITORY}}` | Repository name of the Public CTF Tracker | `ctf-archive-tracker` |
| `{{TRACKER_REPO}}` | Public CTF Tracker repository (`owner/repo`) | `hunterground/ctf-archive-tracker` |
| `{{TRACKER_BRANCH}}` | Tracker deploy branch | `main` |

> `{{COUNTRY_CODE}}` is the uppercase ISO alpha-2 code, or `GLOBAL` for events that are not
> organized in one country. `schemas/competition.schema.json` pins `country` to it, and
> `index/feed.json` stores the same uppercase value in `country`. The tracker draws a flag only
> for a two-letter uppercase code. The feed `id` and the tracker file `sources/<id>.json` are
> that code in lowercase (`my` for `MY`, `global` for `GLOBAL`). `tools/index.py` and
> `sync-tracker.yml` lowercase it; do not substitute a lowercase code into `{{COUNTRY_CODE}}`.
> The GitHub repository is `ctf-vault/{code}-{kebab-case name}` (`ctf-vault/my-malaysia`), or
> `ctf-vault/global` when the name slug equals the code.

## 2. Copy the skeleton to the new repository

```bash
# create the target directory (replace my-malaysia with your SHORT_NAME)
mkdir my-malaysia
cd my-malaysia
git init

# copy the skeleton contents (from a checkout of this repo)
cp -R ../<path-to-skeleton>/. .
```

## 3. Replace the placeholders

Run a single sed pass over every file. Use `|` as the sed delimiter so slashes in values
(like `ctf-vault/my-malaysia`) need no escaping, and escape the literal braces.

```bash
find . -type f \
  -not -path './.git/*' \
  -not -name '*.pyc' \
  -exec sed -i '' \
    -e 's|{{COUNTRY}}|Malaysia|g' \
    -e 's|{{COUNTRY_ADJECTIVE}}|Malaysian|g' \
    -e 's|{{COUNTRY_CODE}}|MY|g' \
    -e 's|{{SHORT_NAME}}|my-malaysia|g' \
    -e 's|{{BRANCH}}|main|g' \
    -e 's|{{TRACKER_OWNER}}|hunterground|g' \
    -e 's|{{TRACKER_REPOSITORY}}|ctf-archive-tracker|g' \
    -e 's|{{TRACKER_REPO}}|hunterground/ctf-archive-tracker|g' \
    -e 's|{{TRACKER_BRANCH}}|main|g' \
    {} +
```

> macOS/BSD `sed` needs the empty `''` after `-i`. On Linux (GNU sed) drop the `''` argument:
> `sed -i -e ...`.

Verify no placeholders remain:

```bash
grep -rn "{{" --include='*.md' --include='*.py' --include='*.json' \
  --include='*.yaml' --include='*.yml' . | grep -v '.git/' || echo "all placeholders replaced"
```

## 4. Clean up skeleton-only artifacts

Remove build artifacts and editor caches that should not be committed, and update the file
manifest if you changed the shipped file set:

```bash
rm -rf tools/__pycache__
rm -f .DS_Store

# if you added/removed shipped files, update MANIFEST.json -> contents
```

## 5. Generate the index and feed locally

The generated index and feed must exist before the first push. Install dependencies and
generate them:

```bash
pip install pyyaml jsonschema
python3 tools/index.py
```

## 6. Commit and push to GitHub

The git hooks in `.githooks/` keep `index/index.json` and `index/feed.json` in sync with the
metadata: `pre-commit` regenerates and stages them on metadata changes, and `pre-push` verifies
they are current. Enable them once, then commit and push:

```bash
git config core.hooksPath .githooks

git add -A
git commit -m "chore: instantiate {{SHORT_NAME}} archive"
git branch -M main
git remote add origin https://github.com/<you>/{{SHORT_NAME}}.git
git push -u origin main
```

## 7. Configure the GitHub Action secrets (optional, for tracker sync)

If you want the CI workflow to push `index/feed.json` into the tracker, add these repository
secrets (`Settings -> Secrets and variables -> Actions`):

- `TRACKER_APP_ID` — the GitHub App's Client ID
- `TRACKER_APP_PEM` — the GitHub App's private key

These come from a GitHub App installed on the tracker repo with `Contents` read/write. The workflow passes the Client ID as `client-id` and asks that app for a token scoped to `{{TRACKER_OWNER}}/{{TRACKER_REPOSITORY}}`. The
`.github/workflows/sync-tracker.yml` workflow lowercases `{{COUNTRY_CODE}}` and pushes the feed to `sources/<id>.json`
in the tracker whenever `index/feed.json` changes on the default branch, and never touches
other tracker files. If you do not set these secrets, the push step is skipped/errors; the
archive itself still works without them.

## 8. What's next

The archive is ready. Add competitions by following the phases in `AGENTS.md`:

- Inventory the source repository (Phase A).
- Map to competition / edition / round / division / category (Phase B).
- Create metadata from the `templates/` (Phase C).
- Copy originals into `original/` (Phase D).
- Validate against `schemas/` with `check-jsonschema` (Phase E).
- Report (Phase F).

See `tools/README.md` for the indexer, fetch, and source tooling.