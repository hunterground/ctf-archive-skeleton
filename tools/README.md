# Tools

## Index

`index.py` generates both machine-readable summaries in `index/`: `index/index.json` (the
navigation-only summary of the archive tree) and `index/feed.json` (the archive's public
competition feed). Run it after changing competition, edition, round, or challenge metadata:

```bash
python3 tools/index.py           # write index/index.json and index/feed.json
python3 tools/index.py --check   # exit non-zero if either file is stale
```

The index and feed are regenerated automatically by the git hooks in `.githooks/` (`pre-commit` regenerates and stages them on metadata changes; `pre-push` verifies they are current before any push). Enable the hooks once per clone with `git config core.hooksPath .githooks`. There is no CI job that regenerates or validates them; the only GitHub Action (`.github/workflows/sync-tracker.yml`) pushes `index/feed.json` to the tracker.

The feed's source id is the lowercase country code, the name is the country name, and the
country field is the uppercase ISO code. A global archive uses `global` and `GLOBAL`. Each edition includes `slug`, the archive path
`competitions/<directory>/<year>`, and `archived`, which is true when that directory contains a
`challenge.yaml`. Edition references of type `writeup` are stored on that edition as `writeups`
and are left out of `refs`. The feed does not include winners. Each edition also carries a
tree-derived challenge count: `challenge_count` (the number of `challenge.yaml` files actually
archived in the tree) and `category_counts` (`{ "web": 5, "pwn": 3 }`), the per-category spread
whose sum equals `challenge_count`. Each edition may also carry `rounds`; a round includes
`delivery` when `round.yaml` records `online`, `onsite`, or `hybrid`.

## Fetch challenges

`fetch.py` searches and downloads challenges from a ctf-vault archive. It reads `index/index.json` instead of walking the archive tree. `ID` and `id-indonesia` both mean `ctf-vault/id-indonesia`.

```bash
python3 tools/fetch.py search --archive ID cars
python3 tools/fetch.py download challenge --archive id-indonesia CHALLENGE_ID
python3 tools/fetch.py download competition --archive ID tcp1p-ctf --year 2024
```

## Read upstream source material

`source.py` reads files from an upstream repository without cloning it, for importing original challenge material into an `original/` directory.

```bash
python3 tools/source.py list --source <id>
python3 tools/source.py fetch --source <id> <path> <dest> --checksums --omissions
```

## Metadata validation

Metadata is checked with [check-jsonschema](https://github.com/python-jsonschema/check-jsonschema).

Schema files keep their absolute `$id` values. Pass `--base-uri` so each `$ref` resolves to a file in `schemas/` instead of being fetched from the `$id` host.

From the repository root:

```bash
BASE="file://$PWD/schemas/"

check-jsonschema --base-uri "$BASE" --schemafile schemas/challenge.schema.json \
  templates/challenge.yaml schemas/examples/challenge.yaml
check-jsonschema --base-uri "$BASE" --schemafile schemas/competition.schema.json \
  templates/competition.yaml schemas/examples/competition.yaml
check-jsonschema --base-uri "$BASE" --schemafile schemas/edition.schema.json \
  templates/edition.yaml schemas/examples/edition.yaml
check-jsonschema --base-uri "$BASE" --schemafile schemas/round.schema.json \
  templates/round.yaml schemas/examples/round.yaml
check-jsonschema --base-uri "$BASE" --schemafile schemas/division.schema.json \
  templates/division.yaml schemas/examples/division.yaml
check-jsonschema --base-uri "$BASE" --schemafile schemas/archive.schema.json \
  templates/archive.yaml schemas/examples/archive.yaml
check-jsonschema --base-uri "$BASE" --schemafile schemas/registry.schema.json \
  archives/repositories.yaml schemas/examples/registry.yaml
check-jsonschema --base-uri "$BASE" --schemafile schemas/candidate.schema.json \
  research/candidates.yaml schemas/examples/candidates.yaml
```
