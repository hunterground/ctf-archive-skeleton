#!/usr/bin/env python3
"""
Search and download challenges from a ctf-vault archive.

The archive argument is an archive code or repository name.
Files are read from https://github.com/ctf-vault/<repo>.
Upstream URLs recorded in challenge provenance are not used.
"""

from __future__     import annotations
from dataclasses    import dataclass
from pathlib        import Path
import urllib.error
import urllib.parse
import urllib.request
import argparse
import base64
import hashlib
import json
import yaml
import os
import re
import ssl
import sys


USER_AGENT = "hg-ctf-archive-fetch"
ARCHIVE_OWNER = "ctf-vault"
SOURCES_PATH = Path(__file__).resolve().parent / "archive-sources.json"
YEAR_RE = re.compile(r"^[0-9]{4}$")
LFS_POINTER_RE = re.compile(
    rb"\Aversion https://git-lfs\.github\.com/spec/v1\n"
    rb"oid sha256:([0-9a-f]{64})\n"
    rb"size ([0-9]+)\n\Z"
)
USAGE = (
    "--archive must be an archive code (for example ID or global) "
    "or a repository name (for example id-indonesia)"
)


class UsageError(Exception):
    """The command line does not match the supported archive or selection rules."""


class FetchError(Exception):
    """GitHub or a saved file could not be used."""


class RateLimitError(FetchError):
    """GitHub refused further requests until the limit resets."""


@dataclass(frozen=True)
class Blob:
    path: str
    sha: str


@dataclass(frozen=True)
class Archive:
    code: str
    name: str
    owner: str
    repo: str

    @property
    def full_name(self) -> str:
        return f"{self.owner}/{self.repo}"


@dataclass(frozen=True)
class Competition:
    id: str
    name: str
    path: str


@dataclass(frozen=True)
class Challenge:
    id: str
    name: str
    slug: str
    category: str
    path_category: str
    competition_id: str
    year: str
    round_id: str
    directory: str


def repository_name(entry: dict) -> str:
    """Return ctf-vault repository name for one archive-sources entry."""
    slug = re.sub(r"[^a-z0-9]+", "-", str(entry["name"]).lower()).strip("-")
    source_id = str(entry["id"])
    if slug == source_id:
        return source_id
    return f"{source_id}-{slug}"


def load_archive_sources() -> list[dict]:
    """Read the official archive list next to this script."""
    try:
        data = json.loads(SOURCES_PATH.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as error:
        raise UsageError(f"could not read {SOURCES_PATH.name}") from error
    if not isinstance(data, list):
        raise UsageError(f"{SOURCES_PATH.name} must be a list")
    return data


def resolve_archive(value: str) -> Archive:
    """Map an archive code or repository name to ctf-vault/<repo>."""
    text = (value or "").strip()
    by_id: dict[str, dict] = {}
    by_repo: dict[str, dict] = {}
    for entry in load_archive_sources():
        if not isinstance(entry, dict):
            continue
        source_id = entry.get("id")
        name = entry.get("name")
        if not isinstance(source_id, str) or not isinstance(name, str):
            continue
        by_id[source_id] = entry
        by_repo[repository_name(entry)] = entry
    entry = by_id.get(text.lower()) or by_repo.get(text)
    if entry is None:
        raise UsageError(USAGE)
    repo = repository_name(entry)
    return Archive(code=entry["id"], name=repo, owner=ARCHIVE_OWNER, repo=repo)


def parse_challenge_path(path: str) -> dict | None:
    """Return the archive location encoded in a challenge.yaml path."""
    parts = path.split("/")
    if len(parts) < 7 or parts[0] != "competitions" or parts[-1] != "challenge.yaml":
        return None
    if not YEAR_RE.fullmatch(parts[2]):
        return None
    rest = parts[3:-1]
    if rest and rest[0] == "divisions":
        if len(rest) != 6 or rest[2] != "rounds":
            return None
        round_id, category, slug = rest[3], rest[4], rest[5]
    else:
        if len(rest) != 4 or rest[0] != "rounds":
            return None
        round_id, category, slug = rest[1], rest[2], rest[3]
    if not all((parts[1], round_id, category, slug)):
        return None
    return {
        "competition_id": parts[1],
        "year": parts[2],
        "round_id": round_id,
        "category": category,
        "slug": slug,
        "directory": "/".join(parts[:-1]),
    }


def output_path(root: Path, commit: str, archive_path: str) -> Path:
    """Return a destination inside root/commit, rejecting paths that escape it."""
    if not commit or "/" in commit or commit in (".", ".."):
        raise FetchError(f"refusing commit {commit!r}")
    parts = archive_path.split("/")
    if not parts or any(part in ("", ".", "..") for part in parts):
        raise FetchError(f"refusing archive path {archive_path!r}")
    base = (root.resolve() / commit).resolve()
    dest = base.joinpath(*parts).resolve()
    if dest != base and base not in dest.parents:
        raise FetchError(f"refusing to write outside {base}")
    return dest


def select_competitions(competitions: list[Competition], query: str) -> list[Competition]:
    """Prefer an exact id, then an exact name, then a unique substring."""
    exact_id = [item for item in competitions if item.id == query]
    if exact_id:
        return exact_id
    folded = query.casefold()
    exact_name = [item for item in competitions if item.name.casefold() == folded]
    if exact_name:
        return exact_name
    return [
        item
        for item in competitions
        if folded in item.id.casefold() or folded in item.name.casefold()
    ]


def lfs_pointer(data: bytes) -> tuple[str, int] | None:
    match = LFS_POINTER_RE.match(data)
    if match is None:
        return None
    return match.group(1).decode("ascii"), int(match.group(2))


def ssl_context() -> ssl.SSLContext:
    """Return a context that can verify GitHub when the system CA store is empty.

    The python.org macOS installer leaves OpenSSL with no CA file until its
    certificate command is run. certifi supplies the missing bundle.
    """
    context = ssl.create_default_context()
    if context.cert_store_stats().get("x509_ca", 0):
        return context
    try:
        import certifi
    except ImportError as exc:
        raise FetchError(
            "Python has no CA certificates, so GitHub's certificate cannot be verified. "
            "Install them with: pip install certifi"
        ) from exc
    context.load_verify_locations(certifi.where())
    return context


def default_opener(request, timeout=60):
    opener = urllib.request.build_opener(urllib.request.HTTPSHandler(context=ssl_context()))
    return opener.open(request, timeout=timeout)


def _public_url(url: str) -> str:
    parts = urllib.parse.urlsplit(url)
    if parts.username or parts.password:
        host = parts.hostname or ""
        if parts.port:
            host = f"{host}:{parts.port}"
        parts = parts._replace(netloc=host)
    return urllib.parse.urlunsplit(parts)


class GitHubClient:
    """Read commits, trees, and blobs from one GitHub repository."""

    def __init__(
        self,
        api_base: str = "https://api.github.com",
        web_base: str = "https://github.com",
        token: str | None = None,
        opener=None,
    ):
        self.api_base = api_base.rstrip("/")
        self.web_base = web_base.rstrip("/")
        if token is None:
            token = os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN")
        self.token = token or None
        self.opener = opener or default_opener
        self._json_cache: dict[str, dict] = {}

    def resolve_commit(self, archive: Archive, ref: str | None) -> str:
        if not ref:
            info = self.get_json(f"/repos/{archive.owner}/{archive.repo}")
            ref = info.get("default_branch")
            if not ref:
                raise FetchError(f"{archive.full_name} has no default branch")
        commit = self.get_json(
            f"/repos/{archive.owner}/{archive.repo}/commits/{urllib.parse.quote(ref, safe='')}"
        )
        sha = commit.get("sha")
        if not sha:
            raise FetchError(f"GitHub did not return a commit for {ref}")
        return sha

    def list_dir(self, archive: Archive, commit: str, scope: str) -> list[dict]:
        sha = self._tree_sha(archive, commit, scope)
        data = self.get_json(f"/repos/{archive.owner}/{archive.repo}/git/trees/{sha}")
        self._require_complete(data, scope or "/")
        return data.get("tree", [])

    def list_blobs(self, archive: Archive, commit: str, scope: str) -> list[Blob]:
        sha = self._tree_sha(archive, commit, scope)
        data = self.get_json(
            f"/repos/{archive.owner}/{archive.repo}/git/trees/{sha}?recursive=1"
        )
        self._require_complete(data, scope or "/")
        prefix = scope.strip("/")
        blobs = []
        for entry in data.get("tree", []):
            if entry.get("type") != "blob":
                continue
            rel = entry.get("path") or ""
            blob_sha = entry.get("sha") or ""
            if not rel or not blob_sha:
                continue
            path = f"{prefix}/{rel}" if prefix else rel
            blobs.append(Blob(path=path, sha=blob_sha))
        return blobs

    def get_blob(self, archive: Archive, blob: Blob) -> bytes:
        """Read one file through the Git blobs API.

        The contents API is what GitHub rate-limits when many files are read.
        The tree listing already carries each blob SHA, so the body is fetched
        from /git/blobs/{sha}.
        """
        quoted = urllib.parse.quote(blob.sha, safe="")
        data = self.get_json(f"/repos/{archive.owner}/{archive.repo}/git/blobs/{quoted}")
        if data.get("encoding") != "base64" or "content" not in data:
            raise FetchError(f"GitHub did not return blob {blob.sha} for {blob.path}")
        try:
            raw = base64.b64decode(data["content"])
        except (ValueError, TypeError) as exc:
            raise FetchError(f"GitHub returned blob {blob.sha} that is not base64") from exc
        pointer = lfs_pointer(raw)
        if pointer is None:
            return raw
        oid, size = pointer
        return self._lfs_bytes(archive, oid, size)

    def get_json(self, path_or_url: str) -> dict:
        url = path_or_url if path_or_url.startswith("http") else f"{self.api_base}{path_or_url}"
        cached = self._json_cache.get(url)
        if cached is not None:
            return cached
        payload = self._read(url, {"Accept": "application/vnd.github+json"})
        try:
            data = json.loads(payload.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise FetchError(f"GitHub returned data that is not JSON for {_public_url(url)}") from exc
        if not isinstance(data, dict):
            raise FetchError(f"GitHub returned data that is not an object for {_public_url(url)}")
        self._json_cache[url] = data
        return data

    def _tree_sha(self, archive: Archive, commit: str, scope: str) -> str:
        commit_doc = self.get_json(
            f"/repos/{archive.owner}/{archive.repo}/git/commits/{urllib.parse.quote(commit, safe='')}"
        )
        tree = commit_doc.get("tree") or {}
        sha = tree.get("sha")
        if not sha:
            raise FetchError(f"commit {commit} has no tree")
        prefix = ""
        for part in [item for item in scope.split("/") if item]:
            data = self.get_json(f"/repos/{archive.owner}/{archive.repo}/git/trees/{sha}")
            self._require_complete(data, prefix or "/")
            match = next(
                (
                    entry
                    for entry in data.get("tree", [])
                    if entry.get("path") == part and entry.get("type") == "tree"
                ),
                None,
            )
            if match is None:
                target = f"{prefix}/{part}" if prefix else part
                raise FetchError(f"{archive.full_name} has no path {target} at {commit}")
            sha = match["sha"]
            prefix = f"{prefix}/{part}" if prefix else part
        return sha

    def _lfs_bytes(self, archive: Archive, oid: str, size: int) -> bytes:
        url = f"{self.web_base}/{archive.owner}/{archive.repo}.git/info/lfs/objects/batch"
        body = json.dumps(
            {
                "operation": "download",
                "transfers": ["basic"],
                "objects": [{"oid": oid, "size": size}],
            }
        ).encode("utf-8")
        payload = self._read(
            url,
            {
                "Accept": "application/vnd.git-lfs+json",
                "Content-Type": "application/vnd.git-lfs+json",
            },
            method="POST",
            body=body,
        )
        try:
            data = json.loads(payload.decode("utf-8"))
            href = data["objects"][0]["actions"]["download"]["href"]
        except (KeyError, IndexError, TypeError, json.JSONDecodeError, UnicodeDecodeError) as exc:
            raise FetchError(f"Git LFS did not return a download for {oid}") from exc
        if urllib.parse.urlsplit(href).scheme not in ("https", "http"):
            raise FetchError(f"Git LFS returned an unsupported download URL for {oid}")
        return self._read(href, {"Accept": "application/octet-stream"})

    def _read(self, url: str, headers: dict, method: str = "GET", body: bytes | None = None) -> bytes:
        request_headers = {"User-Agent": USER_AGENT}
        if self.token:
            request_headers["Authorization"] = f"Bearer {self.token}"
        request_headers.update(headers)
        request = urllib.request.Request(url, data=body, headers=request_headers, method=method)
        try:
            with self.opener(request, timeout=60) as response:
                return response.read()
        except urllib.error.HTTPError as exc:
            detail = ""
            try:
                payload = json.loads(exc.read().decode("utf-8"))
                message = payload.get("message")
                if isinstance(message, str):
                    detail = f": {message}"
            except (UnicodeDecodeError, json.JSONDecodeError, AttributeError):
                detail = ""
            error = FetchError(f"GitHub returned {exc.code} for {_public_url(url)}{detail}")
            lowered = detail.lower()
            if exc.code in (403, 429) and ("rate limit" in lowered or "abuse" in lowered):
                raise RateLimitError(str(error)) from None
            raise error from None
        except urllib.error.URLError as exc:
            hint = ""
            if "certificate" in str(exc.reason).lower():
                hint = " Install CA certificates with: pip install certifi"
            raise FetchError(f"could not reach {_public_url(url)}: {exc.reason}.{hint}") from None

    @staticmethod
    def _require_complete(data: dict, scope: str) -> None:
        if data.get("truncated"):
            raise FetchError(
                f"GitHub truncated the tree for {scope}; refusing a partial contest"
            )


def load_index(client: GitHubClient, archive: Archive, commit: str) -> dict:
    """Read the committed index/index.json, the navigation summary of the archive."""
    blobs = client.list_blobs(archive, commit, "index")
    target = next((blob for blob in blobs if blob.path == "index/index.json"), None)
    if target is None:
        raise FetchError(f"{archive.full_name} has no index/index.json at {commit}")
    try:
        data = yaml.safe_load(client.get_blob(archive, target))
    except yaml.YAMLError as exc:
        raise FetchError("index/index.json is not valid YAML") from exc
    if not isinstance(data, dict) or not isinstance(data.get("competitions"), list):
        raise FetchError("index/index.json is not an index object")
    return data

def index_competitions(index: dict) -> list[Competition]:
    competitions = []
    for comp in index["competitions"]:
        competitions.append(
            Competition(
                id=str(comp.get("id") or ""),
                name=str(comp.get("name") or ""),
                path=str(comp.get("path") or f"competitions/{comp.get('id')}"),
            )
        )
    return competitions

def index_edition_years(index: dict, competition: Competition) -> list[str]:
    comp = next(
        (item for item in index["competitions"] if item.get("id") == competition.id),
        None,
    )
    if comp is None:
        return []
    return sorted(str(edition.get("year")) for edition in comp.get("editions", []))


def index_challenges(index: dict) -> list[Challenge]:
    """Flatten the index into Challenge records, one per challenge node."""
    challenges = []
    for comp in index["competitions"]:
        competition_id = str(comp.get("id") or "")
        for edition in comp.get("editions", []):
            year = str(edition.get("year") or "")
            for round_entry in edition.get("rounds", []):
                round_id = str(round_entry.get("id") or "")
                for challenge in round_entry.get("challenges", []):
                    directory = str(challenge.get("path") or "")
                    category = str(challenge.get("category") or "")
                    challenges.append(
                        Challenge(
                            id=str(challenge.get("id") or ""),
                            name=str(challenge.get("name") or ""),
                            slug=str(challenge.get("slug") or ""),
                            category=category,
                            path_category=category,
                            competition_id=competition_id,
                            year=year,
                            round_id=round_id,
                            directory=directory,
                        )
                    )
    return challenges


def matches_filters(challenge: Challenge, args) -> bool:
    if getattr(args, "year", None) and challenge.year != args.year:
        return False
    if getattr(args, "round", None) and challenge.round_id != args.round:
        return False
    if getattr(args, "category", None):
        wanted = args.category.casefold()
        if wanted not in (challenge.category.casefold(), challenge.path_category.casefold()):
            return False
    return True


def matches_query(challenge: Challenge, query: str | None) -> bool:
    if not query:
        return True
    folded = query.casefold()
    fields = (
        challenge.id,
        challenge.name,
        challenge.slug,
        challenge.category,
    )
    return any(folded in field.casefold() for field in fields)


def require_one_competition(competitions: list[Competition], query: str) -> Competition:
    matches = select_competitions(competitions, query)
    if len(matches) == 1:
        return matches[0]
    if not matches:
        raise UsageError(f"No competition matches {query!r}.")
    print(f"More than one competition matches {query!r}:", file=sys.stderr)
    for item in matches:
        print(f"{item.id}\t{item.name}", file=sys.stderr)
    raise UsageError("Pass the competition id.")


def challenge_files(blobs: list[Blob], challenge: Challenge) -> list[Blob] | None:
    """Return challenge.yaml and original/ blobs, or None when original/ is absent."""
    prefix = challenge.directory + "/original/"
    originals = sorted((blob for blob in blobs if blob.path.startswith(prefix)), key=lambda blob: blob.path)
    if not originals:
        return None
    yaml_path = challenge.directory + "/challenge.yaml"
    files = [blob for blob in blobs if blob.path == yaml_path]
    files.extend(originals)
    return files


def write_challenge(
    client: GitHubClient,
    archive: Archive,
    commit: str,
    files: list[Blob],
    dest: Path,
    force: bool,
) -> list[dict]:
    saved = []
    for blob in files:
        path = blob.path
        target = output_path(dest, commit, path)
        if target.exists() and not force:
            data = target.read_bytes()
        else:
            try:
                data = client.get_blob(archive, blob)
            except RateLimitError:
                raise
            except FetchError as exc:
                print(f"failed {path}: {exc}", file=sys.stderr)
                continue
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(data)
        saved.append(
            {
                "path": path,
                "bytes": len(data),
                "sha256": hashlib.sha256(data).hexdigest(),
            }
        )
    return saved


def write_manifest(dest: Path, commit: str, archive: Archive, challenges: list[dict]) -> None:
    manifest = {
        "archive": archive.full_name,
        "commit": commit,
        "challenges": challenges,
    }
    path = output_path(dest, commit, "fetch-manifest.json")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")


def destination_for(args, archive: Archive) -> Path:
    if args.dest:
        return Path(args.dest)
    return Path("downloads") / archive.name


def command_search(args, client: GitHubClient, archive: Archive) -> int:
    commit = client.resolve_commit(archive, args.archive_ref)
    index = load_index(client, archive, commit)
    challenges = index_challenges(index)
    if args.competition:
        competition = require_one_competition(index_competitions(index), args.competition)
        challenges = [
            challenge for challenge in challenges
            if challenge.competition_id == competition.id
        ]
    found = [
        challenge
        for challenge in challenges
        if matches_filters(challenge, args) and matches_query(challenge, args.query)
    ]
    if not found:
        print("No challenges match.", file=sys.stderr)
        return 0
    for challenge in sorted(found, key=lambda item: item.directory):
        print(
            f"{challenge.directory}\t{challenge.id}\t{challenge.name}\t{challenge.category}"
        )
    return 0


def command_download_challenge(args, client: GitHubClient, archive: Archive) -> int:
    commit = client.resolve_commit(archive, args.archive_ref)
    index = load_index(client, archive, commit)
    challenges = [
        challenge
        for challenge in index_challenges(index)
        if challenge.id == args.challenge_id
    ]
    if len(challenges) != 1:
        if not challenges:
            raise UsageError(f"No challenge matches {args.challenge_id!r}.")
        print(f"More than one challenge matches {args.challenge_id!r}:", file=sys.stderr)
        for challenge in challenges:
            print(f"{challenge.id}\t{challenge.directory}", file=sys.stderr)
        raise UsageError("Pass one challenge id.")
    challenge = challenges[0]
    paths = client.list_blobs(archive, commit, challenge.directory)
    files = challenge_files(paths, challenge)
    if files is None:
        print(f"skipped {challenge.id}: no original/ directory", file=sys.stderr)
        return 0
    saved = write_challenge(
        client, archive, commit, files, destination_for(args, archive), args.force
    )
    record = {
        "competition_id": challenge.competition_id,
        "id": challenge.id,
        "path": challenge.directory,
        "files": saved,
    }
    write_manifest(destination_for(args, archive), commit, archive, [record])
    print(f"downloaded {challenge.directory}")
    return 0


def command_download_competition(args, client: GitHubClient, archive: Archive) -> int:
    commit = client.resolve_commit(archive, args.archive_ref)
    index = load_index(client, archive, commit)
    competition = require_one_competition(index_competitions(index), args.competition)
    years = index_edition_years(index, competition)
    if args.year:
        if args.year not in years:
            raise UsageError(
                f"{competition.id} has no edition {args.year}. Editions: {', '.join(years) or 'none'}"
            )
        year = args.year
    elif len(years) > 1:
        print(
            f"{competition.id} has more than one edition. Pass --year with one of:",
            file=sys.stderr,
        )
        for year in years:
            print(year, file=sys.stderr)
        raise UsageError("An edition is required.")
    elif len(years) == 1:
        year = years[0]
    else:
        raise UsageError(f"{competition.id} has no editions.")
    all_challenges = [
        challenge
        for challenge in index_challenges(index)
        if challenge.competition_id == competition.id and challenge.year == year
    ]
    selected = [
        challenge
        for challenge in all_challenges
        if matches_filters(challenge, args)
    ]
    dest = destination_for(args, archive)
    records = []
    skipped = 0
    for challenge in sorted(selected, key=lambda item: item.directory):
        paths = client.list_blobs(archive, commit, challenge.directory)
        files = challenge_files(paths, challenge)
        if files is None:
            print(f"skipped {challenge.id}: no original/ directory", file=sys.stderr)
            skipped += 1
            continue
        saved = write_challenge(client, archive, commit, files, dest, args.force)
        records.append(
            {
                "competition_id": challenge.competition_id,
                "id": challenge.id,
                "path": challenge.directory,
                "files": saved,
            }
        )
    write_manifest(dest, commit, archive, records)
    print(f"downloaded {len(records)} challenge(s), skipped {skipped}")
    return 0


def build_parser() -> argparse.ArgumentParser:
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--archive", required=True, help="archive code or repository name; ID and id-indonesia both mean ctf-vault/id-indonesia")
    common.add_argument("--archive-ref", help="branch, tag, or commit; default is the default branch")
    common.add_argument("--dest", help="staging directory; default is ./downloads/<repo>")
    common.add_argument("--force", action="store_true", help="replace files already in the staging directory")

    parser = argparse.ArgumentParser(
        prog="fetch.py",
        description="Search and download challenges stored in a ctf-vault archive.",
    )
    commands = parser.add_subparsers(dest="command", required=True)

    search = commands.add_parser("search", parents=[common], help="list challenges in an archive")
    search.add_argument("query", nargs="?", help="text matched against id, name, slug, and category")
    search.add_argument("--competition", help="competition id or name")
    search.add_argument("--year")
    search.add_argument("--round")
    search.add_argument("--category")

    download = commands.add_parser("download", help="download challenge files from the archive")
    targets = download.add_subparsers(dest="target", required=True)

    challenge = targets.add_parser("challenge", parents=[common], help="download one challenge directory")
    challenge.add_argument("challenge_id")

    competition = targets.add_parser("competition", parents=[common], help="download one competition edition")
    competition.add_argument("competition", help="competition id or name")
    competition.add_argument("--year")
    competition.add_argument("--round")
    competition.add_argument("--category")
    return parser


def main(argv: list[str] | None = None, client: GitHubClient | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        archive = resolve_archive(args.archive)
        github = client or GitHubClient()
        if args.command == "search":
            return command_search(args, github, archive)
        if args.target == "challenge":
            return command_download_challenge(args, github, archive)
        return command_download_competition(args, github, archive)
    except UsageError as exc:
        print(exc, file=sys.stderr)
        return 2
    except FetchError as exc:
        print(exc, file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
