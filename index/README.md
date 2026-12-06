# Index

This directory holds the generated, machine-readable navigation index: `index/index.json`.

The index maps `competition -> edition -> division (optional) -> round -> challenge`, and every entity carries its filesystem `path`, so a consumer can locate any challenge without walking the archive tree or parsing `challenge.yaml` files.

## Generation

The index is generated from the canonical metadata under `competitions/` by:

```bash
python3 tools/index.py           # write index/index.json and index/feed.json
python3 tools/index.py --check   # exit non-zero if either file is stale
```

Output is deterministic (entities sorted by stable identifiers, no timestamp), so a rerun over unchanged metadata produces no diff. Do not hand-edit `index/index.json` or `index/feed.json`; both are reproducible from `competitions/`.

Both files are regenerated locally by the git hooks in `.githooks/`:

- A `pre-commit` hook runs `tools/index.py` and stages both files whenever `competitions/`, `tools/index.py`, or the index/feed schemas change. There is no post-push bot commit.
- A `pre-push` hook runs `tools/index.py --check` and blocks the push if either file is stale.

Enable the hooks once per clone with `git config core.hooksPath .githooks` (see `CONTRIBUTING.md`). There is no CI job that regenerates or validates the index; the only GitHub Action (`.github/workflows/sync-tracker.yml`) pushes `index/feed.json` to the tracker.

## Public feed

`index/feed.json` is also written by `tools/index.py`: one public feed for this archive (`id`, `name`, `country`, `events`). `country` is the uppercase ISO 3166-1 alpha-2 code. `id` is that code in lowercase, and the tracker stores the file as `sources/<id>.json`. It is not part of the navigation index. `schemas/feed.schema.json` describes the file.

The Public CTF Tracker does not read this file directly. The archive's GitHub Action pushes it into the tracker's `sources/<id>.json`, and the tracker's deploy workflow redeploys when that path changes. Each edition has a `slug` of `competitions/<directory>/<year>` and `archived`, true when a `challenge.yaml` is present. Writeups are edition references of type `writeup`. The feed omits winners, because this archive does not record them.

Each edition also carries a tree-derived challenge count: `challenge_count` (the number of `challenge.yaml` files actually archived in the tree) and `category_counts` (`{ "web": 5, "pwn": 3 }`), the per-category spread whose sum equals `challenge_count`.

Each edition may also carry `rounds`, a tree-derived list of the stages the event ran (for example qualification and final). Every entry has `id` and `name`; `type` is present when the round records one, `delivery` is present when the round records `online`, `onsite`, or `hybrid`, and `challenge_count` is the number of archived `challenge.yaml` files under that round. Entries are ordered by each round's `sequence`. For editions with divisions, each entry also carries `division_id`, and the same round may appear once per division.

## Schema

`index/index.json` conforms to `schemas/index.schema.json`. Each node:

- `competition`: `id`, `name`, `path`, `editions`
- `edition`: `year` (integer), `name`, `path`, `divisions`, `rounds`
- `division`: `id`, `name`
- `round`: `id`, `name`, `division_id` (null for undivided editions), `path`, `challenges`
- `challenge`: `id`, `name`, `slug`, `category`, `path`

`path` always reflects the actual on-disk directory (which can differ from the `slug` field). The index is navigation-only; authoritative facts live in the per-entity YAML files.

## Consumers

`tools/fetch.py` reads `index/index.json` to discover competitions and challenges, instead of walking the tree.
