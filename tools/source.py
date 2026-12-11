#!/usr/bin/env python3
"""
Read challenge material from an upstream repository without cloning it.

Some challenge sources are repositories of tens of gigabytes; only one directory
or a few files are needed. This script opens a blobless, single-commit partial
clone, reads just the requested paths, and leaves the rest of the repository on
the server.

    source.py list  --source ctf-archives-ara-2026-sajjadium
    source.py fetch --source ctf-archives-ara-2026-sajjadium \\
        ctfs/ARA/2026/forensic/BYOD path/to/original --checksums

`--source` takes an id from archives/repositories.yaml and reuses its URL, commit,
and path, so a fetch is reproducible. `--repo` takes a URL instead.

Files above the size limit (default 100 MiB, GitHub's hard limit) are skipped and
reported as preservation omissions instead of being downloaded. Every written
file is verified against the recorded tree size, so the printed checksums can go
straight into challenge.yaml.
"""

from __future__ import annotations

import argparse
import dataclasses
import fnmatch
import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from pathlib import Path

import yaml

import ssl

USER_AGENT = "hg-ctf-archive-fetch"
LFS_POINTER_RE = re.compile(
    rb"\Aversion https://git-lfs\.github\.com/spec/v1\n"
    rb"oid sha256:([0-9a-f]{64})\n"
    rb"size ([0-9]+)\n\Z"
)


class UsageError(Exception):
    """The command line does not match the supported archive or selection rules."""


class FetchError(Exception):
    """An upstream repository or a saved file could not be used."""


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

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_MAX_MIB = 100.0
URL_RE = re.compile(r"https?://[^\s<>\"'()\[\]{}]+")
COMMIT_RE = re.compile(r"^[0-9a-f]{40}(?:[0-9a-f]{24})?$")
BINARY_SUFFIXES = frozenset(
    """7z rar zip gz bz2 xz tar zst png jpg jpeg gif webp bmp ico pdf exe dll so dylib
    bin apk jar pyc iso img e01 vmdk mca dat db sqlite""".split()
)

class Entry:
    """One object recorded in a git tree."""

    __slots__ = ("path", "sha", "mode", "size")

    def __init__(self, path: str, sha: str, mode: str, size: int | None) -> None:
        self.path = path
        self.sha  = sha
        self.mode = mode
        self.size = size

    def __repr__(self) -> str:
        return f"Entry({self.path!r}, {self.mode}, {self.size})"

    @property
    def is_symlink(self) -> bool:
        return self.mode == "120000"

    @property
    def is_submodule(self) -> bool:
        return self.mode == "160000"

    @property
    def is_executable(self) -> bool:
        return self.mode == "100755"

@dataclass(frozen=True)
class Source:
    url: str
    ref: str | None
    path: str | None
    identity: str | None

@dataclass(frozen=True)
class Written:
    path: str
    source_path: str
    bytes: int
    sha256: str
    blob: str
    kind: str
    lfs: bool

@dataclass(frozen=True)
class Omitted:
    path: str
    reason: str

# --------------------------------------------------------------------------- git plumbing

def git(args: list[str], cwd: Path | None = None) -> bytes:
    """Run git with prompting disabled so a private URL fails instead of hanging."""
    env = dict(os.environ)
    env["GIT_TERMINAL_PROMPT"] = "0"
    env.setdefault("GIT_ASKPASS", "true")
    proc = subprocess.run(
        ["git", *args],
        cwd=str(cwd) if cwd else None,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    if proc.returncode != 0:
        detail = proc.stderr.decode("utf-8", "replace").strip().splitlines()
        raise FetchError(
            f"git {args[-1] if args else ''} failed: {detail[-1] if detail else 'no output'}"
        )
    return proc.stdout

def text(raw: bytes) -> str:
    return raw.decode("utf-8", "surrogateescape")

def default_ref(url: str) -> str:
    """Ask the remote for its default branch without cloning anything."""
    for line in text(git(["ls-remote", "--symref", url, "HEAD"])).splitlines():
        if line.startswith("ref:"):
            target = line.split()[1]
            if target.startswith("refs/heads/"):
                return target[len("refs/heads/"):]
    raise FetchError(f"{url} did not report a default branch")

def prepare(url: str, ref: str | None, work: Path, partial: bool = True) -> tuple[str, str]:
    """Build a single-commit blobless checkout. Return (commit, ref)."""
    resolved = ref or default_ref(url)
    if (work / ".git").exists():
        git(["remote", "set-url", "origin", url], cwd=work)
    else:
        work.mkdir(parents=True, exist_ok=True)
        # An empty template directory stops git from copying sample hooks, which
        # can fail on read-only or restricted filesystems.
        git(["-c", "init.templateDir=", "init", "--quiet", str(work)], cwd=work.parent)
        git(["remote", "add", "origin", url], cwd=work)
    fetch = ["-c", "core.hooksPath=/dev/null", "fetch", "--depth", "1", "--no-tags"]
    if partial:
        fetch.append("--filter=blob:none")
    fetch.extend(["origin", resolved])
    try:
        git(fetch, cwd=work)
    except FetchError as exc:
        if partial:
            raise FetchError(
                f"{exc}\nThe remote may refuse partial clones; retry with --no-partial, "
                "which transfers every blob in the commit."
            ) from None
        raise
    commit = text(git(["rev-parse", "FETCH_HEAD"], cwd=work)).strip()
    if not COMMIT_RE.match(commit):
        raise FetchError(f"git did not return a commit for {resolved}")
    return commit, resolved

def tree_entries(work: Path, commit: str, path: str) -> list[Entry]:
    """List blobs under a tree path, or the single blob at a file path."""
    raw = git(["ls-tree", "-r", "-l", "-z", commit, "--", path], cwd=work)
    entries = []
    for record in text(raw).split("\0"):
        if not record:
            continue
        meta, _, rel = record.partition("\t")
        fields = meta.split()
        if len(fields) != 4:
            continue
        mode, kind, sha, size = fields
        if kind not in ("blob", "commit"):
            continue
        entries.append(Entry(rel, sha, mode, None if size == "-" else int(size)))
    return sorted(entries, key=lambda item: item.path)

def blob_stream(work: Path, shas: list[str]):
    """Yield (sha, bytes) from one long-lived cat-file process."""
    if not shas:
        return
    proc = subprocess.Popen(
        ["git", "cat-file", "--batch"],
        cwd=str(work),
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
    )
    assert proc.stdin and proc.stdout
    try:
        for sha in shas:
            proc.stdin.write(sha.encode("ascii") + b"\n")
            proc.stdin.flush()
            header = proc.stdout.readline()
            if not header:
                raise FetchError("git cat-file stopped before returning every object")
            fields = header.decode("utf-8", "replace").split()
            if len(fields) >= 2 and fields[1] == "missing":
                raise FetchError(f"object {sha} is not present in the fetched commit")
            if len(fields) != 3:
                raise FetchError(f"git cat-file returned an unreadable header for {sha}")
            size = int(fields[2])
            data = proc.stdout.read(size)
            proc.stdout.read(1)
            if len(data) != size:
                raise FetchError(f"git cat-file returned {len(data)} of {size} bytes for {sha}")
            yield sha, data
    finally:
        for stream in (proc.stdin, proc.stdout):
            try:
                stream.close()
            except OSError:
                pass
        proc.wait()

# --------------------------------------------------------------------------- LFS

def lfs_download(url: str, oid: str, size: int) -> bytes:
    """Resolve one Git LFS object through the batch API."""
    base = url.rstrip("/")
    if base.endswith(".git"):
        base = base[:-4]
    headers = {
        "Accept": "application/vnd.git-lfs+json",
        "Content-Type": "application/vnd.git-lfs+json",
        "User-Agent": USER_AGENT,
    }
    token = os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN")
    if token:
        headers["Authorization"] = f"Bearer {token}"
    body = json.dumps(
        {"operation": "download", "transfers": ["basic"], "objects": [{"oid": oid, "size": size}]}
    ).encode("utf-8")
    opener = urllib.request.build_opener(urllib.request.HTTPSHandler(context=ssl_context()))
    endpoint = f"{base}.git/info/lfs/objects/batch"
    try:
        with opener.open(
            urllib.request.Request(endpoint, data=body, headers=headers, method="POST"), timeout=60
        ) as response:
            payload = json.loads(response.read().decode("utf-8"))
        href = payload["objects"][0]["actions"]["download"]["href"]
    except (urllib.error.HTTPError, urllib.error.URLError) as exc:
        raise FetchError(f"Git LFS rejected the batch request for {oid}: {exc}") from None
    except (KeyError, IndexError, TypeError, ValueError) as exc:
        raise FetchError(f"Git LFS returned no download for {oid}") from None
    if urllib.parse.urlsplit(href).scheme not in ("https", "http"):
        raise FetchError(f"Git LFS returned an unsupported download URL for {oid}")
    request = urllib.request.Request(href, headers={"User-Agent": USER_AGENT})
    try:
        with opener.open(request, timeout=600) as response:
            data = response.read()
    except (urllib.error.HTTPError, urllib.error.URLError) as exc:
        raise FetchError(f"Git LFS download failed for {oid}: {exc}") from None
    if len(data) != size:
        raise FetchError(f"Git LFS returned {len(data)} of {size} bytes for {oid}")
    return data

# --------------------------------------------------------------------------- selection

def registry_path(explicit: str | None) -> Path:
    if explicit:
        return Path(explicit)
    local = Path("archives/repositories.yaml")
    return local if local.exists() else ROOT / "archives" / "repositories.yaml"

def load_registry(path: Path) -> dict[str, dict]:
    if not path.exists():
        raise UsageError(f"no repository registry at {path}")
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
    except yaml.YAMLError as exc:
        raise UsageError(f"{path} is not valid YAML: {exc}") from None
    repos = (data or {}).get("repositories")
    if not isinstance(repos, list):
        raise UsageError(f"{path} has no repositories list")
    return {
        str(item["id"]): item
        for item in repos
        if isinstance(item, dict) and item.get("id")
    }

def resolve_source(args) -> Source:
    if args.source:
        record = load_registry(registry_path(args.registry)).get(args.source)
        if record is None:
            raise UsageError(f"no source {args.source!r} in the registry")
        source = record.get("source") or {}
        url = source.get("url")
        if not url:
            raise UsageError(f"source {args.source} has no url")
        return Source(
            url=url,
            ref=args.ref or source.get("commit") or source.get("branch"),
            path=source.get("path"),
            identity=args.source,
        )
    return Source(url=args.repo, ref=args.ref, path=None, identity=None)

def requested(args, source: Source) -> str:
    path = args.path or source.path
    if not path:
        raise UsageError("pass a path inside the repository")
    return path.strip("/")

def relative_target(entry_path: str, requested_path: str, single: bool) -> str:
    """Path relative to the requested directory, or the basename of a single file."""
    if single:
        return os.path.basename(requested_path)
    base = requested_path.rstrip("/")
    if entry_path.startswith(base + "/"):
        return entry_path[len(base) + 1:]
    return entry_path

def selected(entries: list[Entry], requested_path: str, include, exclude) -> list[Entry]:
    single = len(entries) == 1 and entries[0].path == requested_path
    keep = []
    for entry in entries:
        if entry.is_submodule:
            continue
        rel = relative_target(entry.path, requested_path, single)
        if include and not any(fnmatch.fnmatch(rel, pattern) for pattern in include):
            continue
        if exclude and any(fnmatch.fnmatch(rel, pattern) for pattern in exclude):
            continue
        keep.append(entry)
    return keep

def human(count: int) -> str:
    if count < 1024:
        return f"{count} B"
    value = float(count)
    for unit in ("KiB", "MiB", "GiB"):
        value /= 1024
        if value < 1024 or unit == "GiB":
            return f"{value:.2f} {unit}"
    return f"{count} B"

def destination(dest: Path, rel: str) -> Path:
    """Join a tree path to the destination and refuse to escape it."""
    root = dest.resolve()
    target = (dest / rel).resolve()
    if target != root and root not in target.parents:
        raise FetchError(f"refusing to write outside {dest}: {rel}")
    return target

def write(target: Path, data: bytes, entry: Entry) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    if target.is_symlink() or target.exists():
        if target.is_symlink() or target.is_file():
            target.unlink()
        else:
            raise FetchError(f"{target} is a directory; refusing to replace it")
    if entry.is_symlink:
        os.symlink(data.decode("utf-8", "surrogateescape"), target)
        return
    target.write_bytes(data)
    os.chmod(target, 0o755 if entry.is_executable else 0o644)

# --------------------------------------------------------------------------- commands

class Scratch:
    """Provide a scratch checkout, removed on exit unless --work was given."""

    def __init__(self, work: str | None) -> None:
        self.work = work
        self.temp = None

    def __enter__(self) -> Path:
        if self.work:
            return Path(self.work)
        self.temp = tempfile.TemporaryDirectory(prefix="source-fetch-")
        return Path(self.temp.name)

    def __exit__(self, *exc_info) -> None:
        if self.temp is not None:
            self.temp.cleanup()

def command_list(args) -> int:
    source = resolve_source(args)
    path = requested(args, source)
    with Scratch(args.work) as work:
        commit, ref = prepare(source.url, source.ref, work, partial=not args.no_partial)
        entries = tree_entries(work, commit, path)
        if not entries:
            raise UsageError(f"{path} is not in {source.url} at {ref}")
        single = len(entries) == 1 and entries[0].path == path
        files = selected(entries, path, args.include, args.exclude)
        if not files:
            raise UsageError(f"no files under {path} match the include/exclude filters")
        rows = [
            {
                "path": relative_target(entry.path, path, single),
                "bytes": entry.size,
                "mode": entry.mode,
            }
            for entry in files
        ]
    if args.json:
        print(json.dumps({"url": source.url, "ref": ref, "commit": commit, "path": path,
                          "files": rows}, indent=2))
        return 0
    for row in rows:
        size = "?" if row["bytes"] is None else human(row["bytes"])
        print(f"{size:>11}  {row['path']}")
    total = sum(row["bytes"] or 0 for row in rows)
    print(f"\ncommit {commit}\n{len(rows)} file(s), {human(total)}")
    if any(row["bytes"] is None for row in rows):
        print("sizes marked ? are gitlinks or unexpanded LFS pointers", file=sys.stderr)
    return 0

def command_fetch(args) -> int:
    source = resolve_source(args)
    path = requested(args, source)
    dest = Path(args.dest)
    if dest.exists() and not args.force and any(dest.iterdir()):
        raise UsageError(f"{dest} is not empty; pass --force to add files to it")
    limit = None if args.max_mib <= 0 else int(args.max_mib * 1024 * 1024)

    with Scratch(args.work) as work:
        commit, ref = prepare(source.url, source.ref, work, partial=not args.no_partial)
        entries = tree_entries(work, commit, path)
        if not entries:
            raise UsageError(f"{path} is not in {source.url} at {ref}")
        single = len(entries) == 1 and entries[0].path == path
        omitted = [
            Omitted(
                relative_target(entry.path, path, single),
                "Git submodule; not stored in this commit. Clone the submodule separately.",
            )
            for entry in entries
            if entry.is_submodule
        ]
        files = selected(entries, path, args.include, args.exclude)
        if not files:
            raise UsageError(f"no files under {path} match the include/exclude filters")
        # Skip oversized regular blobs before reading them; a symlink's tree size
        # is its link text, and an LFS pointer's real size is inside the pointer.
        wanted = []
        for entry in files:
            if (
                limit is not None
                and not entry.is_symlink
                and entry.size is not None
                and entry.size > limit
            ):
                rel = relative_target(entry.path, path, single)
                omitted.append(
                    Omitted(
                        rel,
                        f"{entry.size} bytes; exceeds the {args.max_mib:g} MiB limit and was "
                        "not downloaded.",
                    )
                )
                print(f"skipped {rel}: {human(entry.size)} over limit", file=sys.stderr)
                continue
            wanted.append(entry)

        if args.dry_run:
            for entry in wanted:
                print(f"{human(entry.size or 0):>11}  {relative_target(entry.path, path, single)}")
            print(f"\ncommit {commit}\n{len(wanted)} file(s) would be fetched; nothing written")
            return 0

        written: list[Written] = []
        # A blob SHA maps to a list of paths: two identical files can live at
        # different paths, and keying by SHA alone would drop one of them.
        by_sha: dict[str, list[Entry]] = {}
        for entry in wanted:
            by_sha.setdefault(entry.sha, []).append(entry)
        for sha, data in blob_stream(work, list(by_sha)):
            for entry in by_sha[sha]:
                rel = relative_target(entry.path, path, single)
                pointer = lfs_pointer(data)
                via_lfs = False
                if pointer is not None:
                    oid, real_size = pointer
                    if limit is not None and real_size > limit:
                        omitted.append(
                            Omitted(rel, f"{real_size} bytes; exceeds the {args.max_mib:g} MiB "
                                         "limit and was not downloaded.")
                        )
                        print(f"skipped {rel}: {human(real_size)} over limit", file=sys.stderr)
                        continue
                    data = lfs_download(source.url, oid, real_size)
                    via_lfs = True
                elif entry.size is not None and len(data) != entry.size:
                    raise FetchError(
                        f"{rel} is {len(data)} bytes but the tree records {entry.size}"
                    )
                write(destination(dest, rel), data, entry)
                written.append(
                    Written(
                        path=rel,
                        source_path=entry.path,
                        bytes=len(data),
                        sha256=hashlib.sha256(data).hexdigest(),
                        blob=entry.sha,
                        kind="symlink" if entry.is_symlink else "file",
                        lfs=via_lfs,
                    )
                )

    total = sum(item.bytes for item in written)
    print(
        f"commit {commit}\n{len(written)} file(s), {human(total)} written to {dest}"
        + (f", {len(omitted)} omitted" if omitted else ""),
        file=sys.stderr,
    )
    if args.manifest:
        Path(args.manifest).write_text(
            json.dumps(
                {
                    "source": source.identity,
                    "url": source.url,
                    "ref": ref,
                    "commit": commit,
                    "path": path,
                    "files": [dataclasses.asdict(item) for item in written],
                    "omissions": [dataclasses.asdict(item) for item in omitted],
                },
                indent=2,
            )
            + "\n",
            encoding="utf-8",
        )
    if args.checksums:
        for item in written:
            if item.kind == "symlink":
                continue
            print(f"  - path: {item.path}\n    algorithm: sha256\n    value: {item.sha256}")
    if args.omissions:
        if not omitted:
            print("  omissions: []")
        else:
            print("  omissions:")
            for item in omitted:
                print(f"  - path: {item.path}\n    reason: >-\n      {item.reason}")
    return 0

def probe(url: str, timeout: int) -> str:
    """Return an HTTP status or a short failure label for one external link."""
    opener = urllib.request.build_opener(urllib.request.HTTPSHandler(context=ssl_context()))
    headers = {"User-Agent": USER_AGENT, "Accept": "*/*"}
    last = "err:unreachable"
    for method in ("HEAD", "GET"):
        request = urllib.request.Request(url, headers=headers, method=method)
        try:
            with opener.open(request, timeout=timeout) as response:
                return str(response.status)
        except urllib.error.HTTPError as exc:
            last = str(exc.code)
            if method == "GET" or exc.code not in (403, 405, 501):
                return last
        except urllib.error.URLError as exc:
            return f"err:{type(exc.reason).__name__}"
        except ValueError:
            return "err:invalid-url"
    return last

def command_links(args) -> int:
    found = []
    for item in args.paths:
        root = Path(item)
        paths = [root] if root.is_file() else sorted(root.rglob("*"))
        for path in paths:
            if path.is_symlink() or not path.is_file():
                continue
            if path.suffix.lower().lstrip(".") in BINARY_SUFFIXES:
                continue
            try:
                body = path.read_text(encoding="utf-8")
            except (UnicodeDecodeError, OSError):
                continue
            for number, line in enumerate(body.splitlines(), 1):
                for url in URL_RE.findall(line):
                    found.append([str(path), number, url.rstrip(".,;:")])
    if args.unique:
        seen, unique = set(), []
        for row in found:
            if row[2] not in seen:
                seen.add(row[2])
                unique.append(row)
        found = unique
    rows = []
    for file, number, url in found:
        row = {"file": file, "line": number, "url": url}
        if args.check:
            row["status"] = probe(url, args.timeout)
        rows.append(row)
    if args.json:
        print(json.dumps({"links": rows}, indent=2))
        return 0
    for row in rows:
        status = f"{row['status']:>4}  " if "status" in row else ""
        print(f"{status}{row['file']}:{row['line']}  {row['url']}")
    print(f"\n{len(rows)} link(s)", file=sys.stderr)
    return 0

# --------------------------------------------------------------------------- argument parsing

def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="source.py",
        description="Read challenge material from an upstream repository without cloning it.",
    )
    commands = parser.add_subparsers(dest="command", required=True)

    def repository(sub):
        pick = sub.add_mutually_exclusive_group(required=True)
        pick.add_argument("--source", help="repository id in archives/repositories.yaml")
        pick.add_argument("--repo", help="repository URL")
        sub.add_argument("--registry", help="registry file; default archives/repositories.yaml")
        sub.add_argument("--ref", help="branch, tag, or commit; default is the recorded commit")
        sub.add_argument("--no-partial", action="store_true", help="transfer every blob in the commit")
        sub.add_argument("--work", help="keep the scratch checkout at this path")

    def filters(sub):
        sub.add_argument("--include", action="append", default=[], metavar="GLOB")
        sub.add_argument("--exclude", action="append", default=[], metavar="GLOB")

    listing = commands.add_parser("list", help="list the files under a path")
    repository(listing)
    filters(listing)
    listing.add_argument("path", nargs="?", help="path inside the repository")
    listing.add_argument("--json", action="store_true")

    fetching = commands.add_parser("fetch", help="copy files into a destination directory")
    repository(fetching)
    filters(fetching)
    fetching.add_argument("path", nargs="?", help="path inside the repository")
    fetching.add_argument("dest", help="destination directory, such as a challenge original/")
    fetching.add_argument("--max-mib", type=float, default=DEFAULT_MAX_MIB,
                          help="skip files larger than this; 0 disables the limit")
    fetching.add_argument("--force", action="store_true", help="write into a non-empty directory")
    fetching.add_argument("--dry-run", action="store_true")
    fetching.add_argument("--manifest", help="write a JSON manifest here")
    fetching.add_argument("--checksums", action="store_true",
                          help="print a preservation.checksums YAML list")
    fetching.add_argument("--omissions", action="store_true",
                          help="print a preservation.omissions YAML list")

    links = commands.add_parser("links", help="report external links in archived files")
    links.add_argument("paths", nargs="+", help="files or directories to scan")
    links.add_argument("--check", action="store_true", help="request each link for its status")
    links.add_argument("--timeout", type=int, default=20)
    links.add_argument("--unique", action="store_true", help="report each URL once")
    links.add_argument("--json", action="store_true")
    return parser

def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        if args.command == "list":
            return command_list(args)
        if args.command == "fetch":
            return command_fetch(args)
        return command_links(args)
    except UsageError as exc:
        print(exc, file=sys.stderr)
        return 2
    except FetchError as exc:
        print(exc, file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("interrupted", file=sys.stderr)
        return 130

if __name__ == "__main__":
    sys.exit(main())
