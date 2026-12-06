#!/usr/bin/env python3
"""Generate the archive's machine-readable summaries.

This single script writes two generated files:

- index/index.json  — the navigation-only summary of the archive tree. It maps
  competition -> edition -> division (optional) -> round -> challenge, and every
  entity carries its filesystem path so consumers (for example fetch.py) never
  walk the tree or parse challenge.yaml themselves.
- index/feed.json   — the archive's public competition feed. One source object
  (id, name, country, events) that the archive's GitHub Action pushes into the
  tracker's sources directory. Each edition additionally carries a tree-derived
  category spread (category_counts) and an archived challenge count.

    python3 tools/index.py           # write index/index.json and index/feed.json
    python3 tools/index.py --check   # exit non-zero if either file is stale

The output is deterministic: entities are sorted by their stable identifiers, and
no timestamp is embedded, so a rerun over unchanged metadata produces no diff.
"""

from __future__ import annotations
from pathlib    import Path
import argparse
import json
import sys

import yaml

ROOT           = Path(__file__).resolve().parent.parent
INDEX_PATH     = ROOT / "index" / "index.json"
FEED_PATH      = ROOT / "index" / "feed.json"
SCHEMA_VERSION = "1.0"

YEAR_MIN, YEAR_MAX = 1900, 2100

# Feed id and sources/<id>.json use the lowercase ISO code. competition.yaml
# country and feed country stay the uppercase code, which the tracker uses for flags.
SOURCE_ID      = "{{COUNTRY_CODE}}".lower()
SOURCE_NAME    = "{{COUNTRY}}"
SOURCE_COUNTRY = "{{COUNTRY_CODE}}"


def load_yaml(path: Path) -> dict | None:
    """
    Load a metadata file, or return None when it is absent or unreadable.

    A missing optional record (for example round.yaml) is not an error, so it is
    returned quietly; only malformed YAML is reported.
    """
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return None

    try:
        data = yaml.safe_load(text)
    except yaml.YAMLError as exc:
        print(f"skipping {path}: {exc}", file=sys.stderr)
        return None

    if not isinstance(data, dict):
        print(f"skipping {path}: not a YAML object", file=sys.stderr)
        return None
    return data


def year_dir(path: Path) -> int | None:
    name = path.name
    if not name.isdigit():
        return None

    year = int(name)
    if not (YEAR_MIN <= year <= YEAR_MAX):
        return None
    return year


def string(value) -> str:
    return str(value or "")


def text(value) -> str | None:
    if not isinstance(value, str):
        return None
    stripped = value.strip()
    return stripped or None


def iso_date(value) -> str | None:
    if value is None or value == "":
        return None
    if hasattr(value, "isoformat"):
        return value.isoformat()
    return text(value)


def whole_number(value) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    if value < 0:
        return None
    return value


# --------------------------------------------------------------------------
# Navigation index (index/index.json)
# --------------------------------------------------------------------------


def build_competition(comp_dir: Path) -> dict | None:
    comp_yaml = load_yaml(comp_dir / "competition.yaml")
    if comp_yaml is None:
        return None

    comp_id = string(comp_yaml.get("id") or comp_dir.name)
    editions = []
    for year_dir_path in sorted(comp_dir.iterdir(), key=lambda p: p.name):
        if not year_dir_path.is_dir():
            continue

        year = year_dir(year_dir_path)
        if year is None:
            continue

        edition = build_edition(comp_id, year_dir_path, year)
        if edition is not None:
            editions.append(edition)
    editions.sort(key=lambda e: e["year"])
    return {
        "id": comp_id,
        "name": string(comp_yaml.get("name") or comp_id),
        "path": f"competitions/{comp_id}",
        "editions": editions,
    }


def build_edition(comp_id: str, edition_dir: Path, year: int) -> dict | None:
    edition_yaml = load_yaml(edition_dir / "edition.yaml")
    if edition_yaml is None:
        return None

    edition = {
        "year":      year,
        "name":      string(edition_yaml.get("name") or edition_dir.name),
        "path":      f"competitions/{comp_id}/{year}",
        "divisions": [],
        "rounds":    [],
    }

    divisions_dir = edition_dir / "divisions"
    rounds_dir    = edition_dir / "rounds"

    if divisions_dir.is_dir():
        for div_dir in sorted(divisions_dir.iterdir(), key=lambda p: p.name):
            if not div_dir.is_dir():
                continue

            div_yaml = load_yaml(div_dir / "division.yaml")
            div_id   = string((div_yaml or {}).get("id") or div_dir.name)
            div_name = string((div_yaml or {}).get("name") or div_id)
            edition["divisions"].append({"id": div_id, "name": div_name})
            div_rounds = div_dir / "rounds"
            if div_rounds.is_dir():
                for round_dir in sorted(div_rounds.iterdir(), key=lambda p: p.name):
                    round_entry = build_round(
                        comp_id, year, div_id, round_dir
                    )
                    if round_entry is not None:
                        edition["rounds"].append(round_entry)
    elif rounds_dir.is_dir():
        for round_dir in sorted(rounds_dir.iterdir(), key=lambda p: p.name):
            round_entry = build_round(comp_id, year, None, round_dir)
            if round_entry is not None:
                edition["rounds"].append(round_entry)

    edition["divisions"].sort(key=lambda d: d["id"])
    edition["rounds"].sort(key=lambda r: r["path"])
    return edition


def build_round(comp_id: str, year: int, division_id: str | None, round_dir: Path) -> dict | None:
    round_yaml = load_yaml(round_dir / "round.yaml")
    # The round directory itself is navigable even when round.yaml is absent
    # (some editions archive challenges without a round record). Fall back to
    # the directory name for id and name in that case.
    round_id   = string((round_yaml or {}).get("id") or round_dir.name)
    round_name = string((round_yaml or {}).get("name") or round_id)
    round_path = f"competitions/{comp_id}/{year}/rounds/{round_id}"
    if division_id:
        round_path = f"competitions/{comp_id}/{year}/divisions/{division_id}/rounds/{round_id}"

    challenges = []
    for category_dir in sorted(round_dir.iterdir(), key=lambda p: p.name):
        if not category_dir.is_dir():
            continue

        category = category_dir.name
        for slug_dir in sorted(category_dir.iterdir(), key=lambda p: p.name):
            if not slug_dir.is_dir():
                continue
            challenge = build_challenge(
                comp_id, year, division_id, round_id, category, slug_dir
            )
            if challenge is not None:
                challenges.append(challenge)
    challenges.sort(key=lambda c: c["path"])

    return {
        "id":          round_id,
        "name":        round_name,
        "division_id": division_id,
        "path":        round_path,
        "challenges":  challenges,
    }


def build_challenge(
    comp_id:        str,
    year:           int,
    division_id:    str | None,
    round_id:       str,
    category:       str,
    slug_dir:       Path,
) -> dict | None:
    challenge_yaml = load_yaml(slug_dir / "challenge.yaml")
    if challenge_yaml is None:
        return None

    slug = string(challenge_yaml.get("slug") or slug_dir.name)
    # path is the real on-disk directory name, which can differ from the slug
    # field (e.g. hology-ctf/2024 .../pwn/phonebook has slug "004-phonebook").
    base = f"competitions/{comp_id}/{year}"
    if division_id:
        base += f"/divisions/{division_id}"
    base += f"/rounds/{round_id}/{category}/{slug_dir.name}"

    return {
        "id":       string(challenge_yaml.get("id") or slug),
        "name":     string(challenge_yaml.get("name") or slug),
        "slug":     slug,
        "category": string(challenge_yaml.get("category") or category),
        "path":     base,
    }


def generate_index() -> dict:
    competitions = []
    comps_root   = ROOT / "competitions"
    if not comps_root.is_dir():
        return {"schema_version": SCHEMA_VERSION, "competitions": competitions}

    for comp_dir in sorted(comps_root.iterdir(), key=lambda p: p.name):
        if not comp_dir.is_dir():
            continue
        competition = build_competition(comp_dir)
        if competition is not None:
            competitions.append(competition)
    competitions.sort(key=lambda c: c["id"])
    return {"schema_version": SCHEMA_VERSION, "competitions": competitions}


# --------------------------------------------------------------------------
# Public feed (index/feed.json)
# --------------------------------------------------------------------------


def category_counts(edition_dir: Path) -> tuple[dict, int]:
    """Count challenge.yaml files per category in an edition's round tree.

    Returns (counts, total) where counts maps category name to the number of
    archived challenges, and total is the sum (the archived challenge count).
    Only categories with at least one archived challenge are included.
    """
    counts: dict = {}
    rounds_root = edition_dir / "rounds"

    def walk_rounds(root: Path) -> None:
        for round_dir in sorted(root.iterdir(), key=lambda p: p.name):
            if not round_dir.is_dir():
                continue
            for category_dir in sorted(round_dir.iterdir(), key=lambda p: p.name):
                if not category_dir.is_dir():
                    continue
                category = category_dir.name
                n = sum(
                    1
                    for slug_dir in sorted(category_dir.iterdir(), key=lambda p: p.name)
                    if slug_dir.is_dir() and (slug_dir / "challenge.yaml").is_file()
                )
                if n:
                    counts[category] = counts.get(category, 0) + n

    if rounds_root.is_dir():
        walk_rounds(rounds_root)

    divisions_dir = edition_dir / "divisions"
    if divisions_dir.is_dir():
        for div_dir in sorted(divisions_dir.iterdir(), key=lambda p: p.name):
            if not div_dir.is_dir():
                continue
            div_rounds = div_dir / "rounds"
            if div_rounds.is_dir():
                walk_rounds(div_rounds)

    total = sum(counts.values())
    return dict(sorted(counts.items())), total


def edition_rounds(edition_dir: Path) -> list[dict]:
    """Collect the edition's rounds from its round tree.

    Mirrors category_counts(): walks both the undivided rounds/ tree and the
    rounds/ tree under each real division. Each entry carries id, name, type
    (when round.yaml states one), delivery when it is online, onsite, or hybrid,
    the number of archived challenge.yaml files under that round, and a
    division_id only for divided editions. Entries are ordered by each round's
    sequence, falling back to a known stage rank (and finally the round directory
    name) when round.yaml is absent, so stage order stays stable even for rounds
    without a sequence.
    """
    # Rank for common stage ids so qualification sorts before final even when
    # no sequence is recorded for the round.
    STAGE_RANK = {
        "warmup": 1,
        "preliminary": 2,
        "qualification": 3,
        "semifinal": 4,
        "final": 5,
        "practice": 6,
        "other": 7,
        "main": 7,
    }
    rounds: list[dict] = []

    def add_round(round_dir: Path, division_id: str | None) -> None:
        round_yaml = load_yaml(round_dir / "round.yaml")
        round_id   = string((round_yaml or {}).get("id") or round_dir.name)
        round_name = string((round_yaml or {}).get("name") or round_id)
        round_type = text((round_yaml or {}).get("type")) if round_yaml else None
        delivery   = text((round_yaml or {}).get("delivery")) if round_yaml else None
        sequence   = whole_number((round_yaml or {}).get("sequence")) if round_yaml else None
        rank       = STAGE_RANK.get(round_type or round_id, 99)

        count = sum(
            1
            for category_dir in round_dir.iterdir()
            if category_dir.is_dir()
            for slug_dir in category_dir.iterdir()
            if slug_dir.is_dir() and (slug_dir / "challenge.yaml").is_file()
        )

        entry: dict = {"id": round_id, "name": round_name}
        if round_type is not None:
            entry["type"] = round_type
        if delivery in ("online", "onsite", "hybrid"):
            entry["delivery"] = delivery
        if count:
            entry["challenge_count"] = count
        if division_id is not None:
            entry["division_id"] = division_id
        # Keep sortable keys as a tuple: sequence first, then stage rank, then
        # division id, then the round id for determinism.
        rounds.append((sequence, rank, division_id or "", round_id, entry))

    rounds_root = edition_dir / "rounds"
    if rounds_root.is_dir():
        for round_dir in sorted(rounds_root.iterdir(), key=lambda p: p.name):
            if round_dir.is_dir():
                add_round(round_dir, None)

    divisions_dir = edition_dir / "divisions"
    if divisions_dir.is_dir():
        for div_dir in sorted(divisions_dir.iterdir(), key=lambda p: p.name):
            if not div_dir.is_dir():
                continue
            div_yaml = load_yaml(div_dir / "division.yaml")
            div_id   = string((div_yaml or {}).get("id") or div_dir.name)
            div_rounds = div_dir / "rounds"
            if div_rounds.is_dir():
                for round_dir in sorted(div_rounds.iterdir(), key=lambda p: p.name):
                    if round_dir.is_dir():
                        add_round(round_dir, div_id)

    rounds.sort(key=lambda item: (item[0] is None, item[0], item[1], item[2], item[3]))
    return [item[4] for item in rounds]


def reference(item: dict) -> dict | None:
    kind = text(item.get("type"))
    if kind is None:
        return None
    ref = {"type": kind}
    title = text(item.get("title"))
    url = text(item.get("url"))
    if title is not None:
        ref["title"] = title
    if url is not None:
        ref["url"] = url
    return ref


def split_references(raw) -> tuple[list[dict], list[dict]]:
    refs: list[dict] = []
    writeups: list[dict] = []
    if not isinstance(raw, list):
        return refs, writeups

    for item in raw:
        if not isinstance(item, dict):
            continue
        ref = reference(item)
        if ref is None:
            continue
        if ref["type"] == "writeup":
            url = ref.get("url")
            if not isinstance(url, str):
                continue
            writeup = {"url": url}
            title = ref.get("title")
            if isinstance(title, str):
                writeup["title"] = title
            writeups.append(writeup)
            continue
        refs.append(ref)

    refs.sort(key=lambda item: (item.get("url") or "", item.get("title") or "", item["type"]))
    writeups.sort(key=lambda item: (item["url"], item.get("title") or ""))
    return refs, writeups


def build_feed_edition(edition_dir: Path, year: int, competition_dir: str) -> tuple[str, dict] | None:
    edition_yaml = load_yaml(edition_dir / "edition.yaml")
    if edition_yaml is None:
        return None

    dates = edition_yaml.get("dates")
    if not isinstance(dates, dict):
        dates = {}
    statistics = edition_yaml.get("statistics")
    if not isinstance(statistics, dict):
        statistics = {}

    edition: dict = {
        "name": text(edition_yaml.get("name")) or str(year),
        "slug": f"competitions/{competition_dir}/{year}",
        "archived": next(edition_dir.rglob("challenge.yaml"), None) is not None,
    }
    status = text(edition_yaml.get("status"))
    if status is not None:
        edition["status"] = status

    start = iso_date(dates.get("start"))
    end = iso_date(dates.get("end"))
    if start is not None:
        edition["date_start"] = start
    if end is not None:
        edition["date_end"] = end

    participants = whole_number(statistics.get("participant_count"))
    if participants is not None:
        edition["participant_count"] = participants

    counts, archived_total = category_counts(edition_dir)
    if counts:
        edition["category_counts"] = counts
    if archived_total:
        edition["challenge_count"] = archived_total

    rounds = edition_rounds(edition_dir)
    if rounds:
        edition["rounds"] = rounds

    refs, writeups = split_references(edition_yaml.get("references"))
    edition["refs"] = refs
    if writeups:
        edition["writeups"] = writeups
    return str(year), edition


def build_feed_event(comp_dir: Path) -> dict | None:
    comp_yaml = load_yaml(comp_dir / "competition.yaml")
    if comp_yaml is None:
        return None

    event_id = text(comp_yaml.get("id")) or comp_dir.name
    event: dict = {
        "id": event_id,
        "name": text(comp_yaml.get("name")) or event_id,
    }
    organizer = comp_yaml.get("organizer")
    if isinstance(organizer, dict):
        organizer_name = text(organizer.get("name"))
        if organizer_name is not None:
            event["organizer"] = organizer_name
    website = text(comp_yaml.get("website"))
    if website is not None:
        event["url"] = website

    years: dict[str, dict] = {}
    for child in sorted(comp_dir.iterdir(), key=lambda path: path.name):
        if not child.is_dir():
            continue
        year = year_dir(child)
        if year is None:
            continue
        built = build_feed_edition(child, year, comp_dir.name)
        if built is None:
            continue
        key, edition = built
        years[key] = edition

    event["years"] = years
    return event


def generate_feed() -> dict:
    events = []
    comps_root = ROOT / "competitions"
    if comps_root.is_dir():
        for comp_dir in sorted(comps_root.iterdir(), key=lambda path: path.name):
            if not comp_dir.is_dir():
                continue
            event = build_feed_event(comp_dir)
            if event is not None:
                events.append(event)
    events.sort(key=lambda event: event["id"])
    return {
        "id": SOURCE_ID,
        "name": SOURCE_NAME,
        "country": SOURCE_COUNTRY,
        "events": events,
    }


# --------------------------------------------------------------------------
# Write / check
# --------------------------------------------------------------------------


def render(obj: dict) -> str:
    return json.dumps(obj, indent=2, ensure_ascii=False, sort_keys=True) + "\n"


def write_output(path: Path, rendered: str, check: bool) -> int | None:
    """Write rendered to path, or validate it when check is set.

    Returns a non-zero exit code on failure in check mode, otherwise None.
    """
    if check:
        if not path.exists():
            print(f"{path} is missing", file=sys.stderr)
            return 1
        if path.read_text(encoding="utf-8") != rendered:
            print(f"{path} is stale; run tools/index.py", file=sys.stderr)
            return 1
        return None

    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(rendered, encoding="utf-8")
    print(f"wrote {path}")
    return None


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--check",
        action="store_true",
        help="exit non-zero if index/index.json or index/feed.json differs from regeneration",
    )
    parser.add_argument(
        "--output",
        default=str(INDEX_PATH),
        help=f"write the navigation index to this path instead of {INDEX_PATH}",
    )
    args = parser.parse_args(argv)

    check = args.check
    rendered_index = render(generate_index())
    rendered_feed = render(generate_feed())

    exit_code = write_output(Path(args.output), rendered_index, check)
    if exit_code is not None:
        return exit_code
    exit_code = write_output(FEED_PATH, rendered_feed, check)
    if exit_code is not None:
        return exit_code
    return 0


if __name__ == "__main__":
    sys.exit(main())