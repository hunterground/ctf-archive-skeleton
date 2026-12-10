#!/usr/bin/env python3
"""Instantiate a new country CTF archive from this skeleton.

The skeleton is a template: it contains ``{{PLACEHOLDER}}`` tokens that must be
replaced before the archive is usable. This script asks for the values (or
accepts them as flags), copies the template to a new directory, substitutes
every known token, and verifies that no token is left behind.

    python3 tools/instantiate.py
    python3 tools/instantiate.py --country Malaysia --adjective Malaysian \\
        --code MY --output ../ctf-archive-my

``instantiate.md`` and this script are template-only files and are not copied
into the generated archive. After copying, the script tries to generate
``index/index.json`` and ``index/feed.json`` with ``tools/index.py``; if PyYAML
is not installed it prints a warning instead of failing.
"""

from __future__ import annotations

import argparse
import os
import re
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

ROOT = Path(__file__).resolve().parent.parent

KNOWN_TOKENS = (
    "COUNTRY",
    "COUNTRY_ADJECTIVE",
    "COUNTRY_CODE",
    "SHORT_NAME",
    "BRANCH",
    "TRACKER_OWNER",
    "TRACKER_REPOSITORY",
    "TRACKER_REPO",
    "TRACKER_BRANCH",
)
TOKEN_RE = re.compile(r"\{\{([A-Z][A-Z0-9_]*)\}\}")
CODE_RE = re.compile(r"^[A-Za-z]{2}$")
SHORT_NAME_RE = re.compile(r"^[a-z0-9](?:[a-z0-9._-]*[a-z0-9])?$")
TRACKER_REPO_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
BRANCH_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/-]*$")

# Template-only artifacts. They describe how to instantiate the skeleton and
# are never part of a generated archive.
TEMPLATE_ONLY = {Path("instantiate.md"), Path("tools/instantiate.py")}

SKIP_DIRS = {
    ".git",
    ".hg",
    ".svn",
    "__pycache__",
    ".venv",
    "venv",
    "env",
    "node_modules",
    ".idea",
    ".vscode",
    ".cache",
    ".build",
}
SKIP_NAMES = {".DS_Store"}
SKIP_SUFFIXES = {".pyc", ".pyo", ".swp", ".tmp", ".bak", ".log"}

# ISO 3166-1 alpha-2 codes, used for a warning when the supplied code does not
# look like a country code. It is advisory only; the list can lag behind ISO.
ISO_3166_ALPHA2 = frozenset(
    """
    ad ae af ag ai al am ao aq ar as at au aw ax az ba bb bd be bf bg bh bi bj bl bm bn bo
    bq br bs bt bv bw by bz ca cc cd cf cg ch ci ck cl cm cn co cr cu cv cw cx cy cz de dj
    dk dm do dz ec ee eg eh er es et fi fj fk fm fo fr ga gb gd ge gf gg gh gi gl gm gn gp
    gq gr gs gt gu gw gy hk hm hn hr ht hu id ie il im in io iq ir is it je jm jo jp ke kg
    kh ki km kn kp kr kw ky kz la lb lc li lk lr ls lt lu lv ly ma mc md me mf mg mh mk ml
    mm mn mo mp mq mr ms mt mu mv mw mx my mz na nc ne nf ng ni nl no np nr nu nz om pa pe
    pf pg ph pk pl pm pn pr ps pt pw py qa re ro rs ru rw sa sb sc sd se sg sh si sj sk sl
    sm sn so sr ss st sv sx sy sz tc td tf tg th tj tk tl tm tn to tr tt tv tw tz ua ug um
    us uy uz va vc ve vg vi vn vu wf ws ye yt za zm zw
    """.split()
)

Check = Callable[[str], "tuple[str | None, str | None]"]


class InstantiateError(Exception):
    """The template cannot be instantiated with the supplied values."""


@dataclass(frozen=True)
class Config:
    country: str
    adjective: str
    code: str
    short_name: str
    branch: str
    tracker_repo: str
    tracker_branch: str
    output: Path

    @property
    def project(self) -> str:
        return f"{self.adjective} CTF Archive"

    @property
    def tracker_owner(self) -> str:
        return self.tracker_repo.split("/", 1)[0]

    @property
    def tracker_repository(self) -> str:
        return self.tracker_repo.split("/", 1)[1]

    def substitutions(self) -> dict[str, str]:
        return {
            "COUNTRY": self.country,
            "COUNTRY_ADJECTIVE": self.adjective,
            "COUNTRY_CODE": self.code,
            "SHORT_NAME": self.short_name,
            "BRANCH": self.branch,
            "TRACKER_OWNER": self.tracker_owner,
            "TRACKER_REPOSITORY": self.tracker_repository,
            "TRACKER_REPO": self.tracker_repo,
            "TRACKER_BRANCH": self.tracker_branch,
        }


# --------------------------------------------------------------------------
# Validation
# --------------------------------------------------------------------------


def plain_text(value: str, label: str, limit: int = 100) -> str | None:
    """Reject values that would corrupt a file when substituted."""
    if not value:
        return f"{label} must not be empty"
    if any(char in value for char in "\r\n\0"):
        return f"{label} must not contain line breaks or NUL bytes"
    if "{{" in value or "}}" in value:
        return f"{label} must not contain the characters {{{{ or }}}}"
    if len(value) > limit:
        return f"{label} must be at most {limit} characters"
    return None


def check_country(value: str) -> tuple[str | None, str | None]:
    value = value.strip()
    problem = plain_text(value, "country name")
    return (None, problem) if problem else (value, None)


def check_adjective(value: str) -> tuple[str | None, str | None]:
    value = value.strip()
    problem = plain_text(value, "country adjective")
    return (None, problem) if problem else (value, None)


def check_code(value: str) -> tuple[str | None, str | None]:
    value = value.strip().upper()
    if value == "GLOBAL":
        return value, None
    if not CODE_RE.match(value):
        return None, "must be a two-letter ISO 3166-1 alpha-2 code, for example MY, or GLOBAL"
    if value.lower() not in ISO_3166_ALPHA2:
        print(
            f"warning: {value!r} is not in the bundled ISO 3166-1 alpha-2 list; "
            "make sure it is a country code",
            file=sys.stderr,
        )
    return value, None


def check_short_name(value: str) -> tuple[str | None, str | None]:
    value = value.strip().lower()
    if not SHORT_NAME_RE.match(value):
        return None, (
            "must be a lowercase repository name made of letters, digits, '.', '_' "
            "or '-', starting and ending with a letter or digit"
        )
    if len(value) > 100:
        return None, "must be at most 100 characters"
    return value, None


def check_branch(value: str) -> tuple[str | None, str | None]:
    value = value.strip()
    problem = plain_text(value, "branch", limit=255)
    if problem:
        return None, problem
    if not BRANCH_RE.match(value) or ".." in value or "//" in value or "@{" in value:
        return None, "is not a valid Git branch name"
    if value.endswith(("/", ".")):
        return None, "is not a valid Git branch name"
    return value, None


def check_tracker_repo(value: str) -> tuple[str | None, str | None]:
    value = value.strip()
    if not TRACKER_REPO_RE.match(value):
        return None, "must be in owner/repo form, for example hunterground/ctf-archive-tracker"
    if len(value) > 200:
        return None, "must be at most 200 characters"
    return value, None


def check_output(value: str) -> tuple[str | None, str | None]:
    value = value.strip()
    if not value:
        return None, "must not be empty"
    if "\0" in value:
        return None, "must not contain NUL bytes"
    try:
        path = Path(value).expanduser()
    except (OSError, ValueError) as exc:
        return None, f"is not a usable path: {exc}"
    return str(path), None


# --------------------------------------------------------------------------
# Prompting
# --------------------------------------------------------------------------


def resolve(
    raw: str | None,
    flag: str,
    label: str,
    default: str | None,
    check: Check,
    *,
    non_interactive: bool,
) -> str:
    """Return a validated value from a flag, a default, or an interactive prompt."""
    if raw is not None:
        normalized, problem = check(raw)
        if problem:
            raise InstantiateError(f"{flag}: {problem}")
        assert normalized is not None
        return normalized

    if non_interactive:
        if default is None:
            raise InstantiateError(f"missing required {flag} (running non-interactively)")
        normalized, problem = check(default)
        if problem:  # pragma: no cover - defaults are fixed valid values
            raise InstantiateError(f"{flag}: {problem}")
        assert normalized is not None
        return normalized

    while True:
        suffix = f" [{default}]" if default is not None else ""
        try:
            answer = input(f"{label}{suffix}: ").strip()
        except EOFError:
            raise InstantiateError(
                f"no input for {label}; pass {flag} or run interactively"
            ) from None
        if not answer:
            if default is None:
                print("  a value is required", file=sys.stderr)
                continue
            answer = default
        normalized, problem = check(answer)
        if problem:
            print(f"  {problem}", file=sys.stderr)
            continue
        assert normalized is not None
        return normalized


def collect_config(args: argparse.Namespace) -> Config:
    non_interactive = args.non_interactive

    country = resolve(
        args.country, "--country", "Country display name", None, check_country,
        non_interactive=non_interactive,
    )
    adjective = resolve(
        args.adjective, "--adjective", "Country adjective (for example Malaysian)",
        None, check_adjective, non_interactive=non_interactive,
    )
    code = resolve(
        args.code, "--code", "ISO 3166-1 alpha-2 code (for example MY)", None,
        check_code, non_interactive=non_interactive,
    )
    short_name = resolve(
        args.short_name, "--short-name", "Short repository name",
        f"ctf-archive-{code.lower()}", check_short_name, non_interactive=non_interactive,
    )
    branch = resolve(
        args.branch, "--branch", "Default branch of the new repository", "main",
        check_branch, non_interactive=non_interactive,
    )
    tracker_repo = resolve(
        args.tracker_repo, "--tracker-repo", "Public CTF Tracker repository",
        "hunterground/ctf-archive-tracker", check_tracker_repo,
        non_interactive=non_interactive,
    )
    tracker_branch = resolve(
        args.tracker_branch, "--tracker-branch", "Tracker deploy branch", "main",
        check_branch, non_interactive=non_interactive,
    )
    output = resolve(
        args.output, "--output", "Target directory", f"../{short_name}",
        check_output, non_interactive=non_interactive,
    )

    target = Path(output).expanduser().resolve()
    if target == ROOT:
        raise InstantiateError(
            f"refusing to instantiate into the template repository itself ({ROOT})"
        )
    if target.exists():
        if not target.is_dir():
            raise InstantiateError(f"target exists and is not a directory: {target}")
        entries = [entry for entry in target.iterdir() if entry.name != ".git"]
        if entries:
            raise InstantiateError(
                f"target directory is not empty: {target}; choose a new directory"
            )

    return Config(
        country=country,
        adjective=adjective,
        code=code,
        short_name=short_name,
        branch=branch,
        tracker_repo=tracker_repo,
        tracker_branch=tracker_branch,
        output=target,
    )


# --------------------------------------------------------------------------
# Template copy
# --------------------------------------------------------------------------


def source_files(target: Path | None = None):
    """Yield (relative path, absolute path) for every template file to copy.

    ``target`` is skipped when it lives inside the template tree, so generating
    into a subdirectory of the skeleton cannot copy the output into itself.
    """
    for dirpath, dirnames, filenames in os.walk(ROOT):
        here = Path(dirpath)
        dirnames[:] = sorted(
            name
            for name in dirnames
            if name not in SKIP_DIRS
            and (target is None or (here / name).resolve() != target)
        )
        for name in sorted(filenames):
            path = here / name
            relative = path.relative_to(ROOT)
            if relative in TEMPLATE_ONLY:
                continue
            if name in SKIP_NAMES or path.suffix in SKIP_SUFFIXES:
                continue
            yield relative, path


def preflight() -> int:
    """Check that the template only contains known placeholders."""
    problems = []
    count = 0
    for relative, path in source_files():
        count += 1
        try:
            text = path.read_text(encoding="utf-8")
        except (UnicodeDecodeError, OSError):
            continue
        for token in TOKEN_RE.findall(text):
            if token not in KNOWN_TOKENS:
                problems.append(f"{relative}: {{{{{token}}}}}")
    if problems:
        joined = "\n  ".join(problems)
        raise InstantiateError(
            "template contains unknown placeholders; add them to KNOWN_TOKENS "
            f"or remove them:\n  {joined}"
        )
    return count


def write_target(config: Config) -> int:
    substitutions = {
        token: value.encode("utf-8")
        for token, value in config.substitutions().items()
    }
    written = 0

    for relative, source in source_files(config.output):
        destination = config.output / relative
        destination.parent.mkdir(parents=True, exist_ok=True)

        if source.is_symlink():
            destination.symlink_to(os.readlink(source))
            continue

        data = source.read_bytes()
        for token, value in substitutions.items():
            data = data.replace(b"{{" + token.encode("ascii") + b"}}", value)
        destination.write_bytes(data)
        try:
            os.chmod(destination, source.stat().st_mode)
        except OSError:
            pass
        written += 1

    return written


def leftover_tokens(target: Path) -> list[str]:
    problems = []
    for dirpath, dirnames, filenames in os.walk(target):
        dirnames[:] = sorted(name for name in dirnames if name not in SKIP_DIRS)
        for name in sorted(filenames):
            path = Path(dirpath) / name
            if path.is_symlink():
                continue
            try:
                text = path.read_text(encoding="utf-8")
            except (UnicodeDecodeError, OSError):
                continue
            for token in TOKEN_RE.findall(text):
                problems.append(f"{path.relative_to(target)}: {{{{{token}}}}}")
    return problems


# --------------------------------------------------------------------------
# Post-generation steps
# --------------------------------------------------------------------------


def generate_index(config: Config) -> None:
    script = config.output / "tools" / "index.py"
    if not script.is_file():
        print("warning: tools/index.py is missing; skip index generation", file=sys.stderr)
        return

    sys.stdout.flush()
    result = subprocess.run(
        [sys.executable, str(script)],
        cwd=config.output,
        capture_output=True,
        text=True,
    )
    if result.returncode == 0:
        print("generated index/index.json and index/feed.json")
        return

    detail = (result.stderr or result.stdout).strip().splitlines()
    hint = detail[-1] if detail else f"exit code {result.returncode}"
    print(
        "warning: could not generate the index yet "
        f"({hint}); install PyYAML and run: pip install pyyaml jsonschema && "
        "python3 tools/index.py",
        file=sys.stderr,
    )


def init_git(config: Config) -> None:
    sys.stdout.flush()
    try:
        subprocess.run(["git", "init", "-q", str(config.output)], check=True)
        subprocess.run(
            ["git", "-C", str(config.output), "symbolic-ref", "HEAD",
             f"refs/heads/{config.branch}"],
            check=True,
        )
    except FileNotFoundError:
        print("warning: git is not installed; skipped git init", file=sys.stderr)
        return
    except subprocess.CalledProcessError as exc:
        print(f"warning: git init failed (exit code {exc.returncode})", file=sys.stderr)
        return
    print(f"initialized a Git repository on branch {config.branch}")


# --------------------------------------------------------------------------
# Commands
# --------------------------------------------------------------------------


def describe(config: Config) -> str:
    return "\n".join(
        [
            f"Template:   {ROOT}",
            f"Target:     {config.output}",
            f"Project:    {config.project}",
            f"Country:    {config.country} ({config.code})",
            f"Short name: {config.short_name}",
            f"Branch:     {config.branch}",
            f"Tracker:    {config.tracker_repo} @ {config.tracker_branch}",
        ]
    )


def confirm() -> bool:
    try:
        answer = input("Create the archive with these values? [Y/n]: ").strip().lower()
    except EOFError:
        return True
    return answer in ("", "y", "yes")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("--country", help="country display name, for example Malaysia")
    parser.add_argument("--adjective", help="country adjective, for example Malaysian")
    parser.add_argument("--code", help="ISO 3166-1 alpha-2 code, uppercase, for example MY")
    parser.add_argument("--short-name", help="short repository name, for example ctf-archive-my")
    parser.add_argument("--branch", help="default branch of the new repository (default: main)")
    parser.add_argument(
        "--tracker-repo",
        help="public CTF Tracker repository in owner/repo form "
        "(default: hunterground/ctf-archive-tracker)",
    )
    parser.add_argument(
        "--tracker-branch", help="tracker deploy branch (default: main)"
    )
    parser.add_argument("--output", help="target directory (default: ../<short-name>)")
    parser.add_argument(
        "--git-init",
        action="store_true",
        help="initialize a Git repository in the target directory",
    )
    parser.add_argument(
        "--no-index",
        action="store_true",
        help="do not run tools/index.py after copying",
    )
    parser.add_argument(
        "--non-interactive",
        action="store_true",
        help="never prompt; missing values without a default are an error",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="print the planned values without writing anything",
    )
    parser.add_argument(
        "-y", "--yes", action="store_true", help="do not ask for confirmation"
    )
    args = parser.parse_args(argv)

    try:
        config = collect_config(args)
        files = preflight()

        print(describe(config))
        print(f"Files:      {files} template files (template-only files excluded)")

        if args.dry_run:
            print("dry run: nothing was written")
            return 0

        if not args.yes and sys.stdin.isatty() and not confirm():
            print("aborted; nothing was written")
            return 1

        config.output.mkdir(parents=True, exist_ok=True)
        written = write_target(config)

        problems = leftover_tokens(config.output)
        if problems:
            joined = "\n  ".join(problems)
            raise InstantiateError(
                "placeholders remain in the generated archive:\n  "
                f"{joined}\nThe partial archive was left at {config.output}"
            )

        print(f"wrote {written} files to {config.output}")

        if not args.no_index:
            generate_index(config)
        if args.git_init:
            init_git(config)
    except InstantiateError as exc:
        sys.stdout.flush()
        print(f"error: {exc}", file=sys.stderr)
        return 1
    except OSError as exc:
        sys.stdout.flush()
        print(f"error: {exc}", file=sys.stderr)
        return 1

    print()
    print("Next steps:")
    print(f"  cd {config.output}")
    if not args.git_init:
        print("  git init")
    print("  pip install pyyaml jsonschema")
    if args.no_index:
        print("  python3 tools/index.py")
    print("  git add -A")
    print(f'  git commit -m "chore: instantiate {config.short_name} archive"')
    print(f"  git remote add origin https://github.com/<owner>/{config.short_name}.git")
    print(f"  git push -u origin {config.branch}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
