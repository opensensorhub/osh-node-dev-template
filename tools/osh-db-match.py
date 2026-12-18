#!/usr/bin/env python3
"""osh-db-match.py - find the osh-core / osh-addons versions that match an OSH H2 database file.

  ./osh-db-match.py <database-file>           show what matches
  ./osh-db-match.py <database-file> --apply   switch osh-core and osh-addons to the match

Run it from inside your osh-node-dev-template. The database file is only read, never changed.
"""

from __future__ import annotations

import io
import os
import re
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

# Code paths whose changes could affect the on-disk database format
STORAGE_PATHS = ["sensorhub-datastore-h2"]
# Commit-message keywords that hint at a storage/format change
STORAGE_WORDS = "h2|mvstore|kryo|serializ|datastore|database|storage|on-disk|persist|format|compat|migrat"
# Gradle dependency string that pins the H2 version, e.g. com.h2database:h2-mvstore:2.2.224
H2_DEP = re.compile(r"com\.h2database:h2(-mvstore)?:[0-9][0-9.]*")


# Print an error and exit with status 1
def exit_with_error(msg: str) -> None:
    print(f"error: {msg}", file=sys.stderr)
    sys.exit(1)


# Print a section heading
def print_section_heading(title: str) -> None:
    print(f"\n== {title} ==")


def parse_key_value_line(line: str) -> dict[str, str]:
    """Parse an MVStore 'key:value,key:value' line; the first occurrence of a key wins."""
    out: dict[str, str] = {}

    for part in line.split(","):
        key, sep, value = part.partition(":")

        if sep and key not in out:
            out[key] = value
    return out


def find_line_starting_with(data: bytes, prefix: str) -> str:
    """First NUL- or newline-separated line in data that starts with prefix, or ''."""

    for raw in re.split(rb"[\0\n]", data):
        line = raw.decode("latin-1")  # latin-1 never fails on arbitrary bytes

        if line.startswith(prefix):
            return line
    return ""


# Read a hex-encoded header field as an int, or exit if it's missing/invalid
def read_hex_field(f: dict[str, str], key: str, where: str) -> int:
    try:
        return int(f[key], 16)
    except (KeyError, ValueError):
        exit_with_error(f"{where} has no valid '{key}' field")
        raise  # unreachable; keeps type checkers happy


# Format epoch seconds as a UTC date string
def format_utc_time(seconds: int, pattern: str) -> str:
    # timezone.utc rather than datetime.UTC so the script still runs on Python < 3.11
    return datetime.fromtimestamp(seconds, timezone.utc).strftime(pattern)  # noqa: UP017


# Human-readable UTC timestamp for the report
def display_utc_time(seconds: int) -> str:
    return format_utc_time(seconds, "%Y-%m-%d %H:%M:%S UTC")


# Run a git command in repo; never raises, the caller checks returncode
def run_git(repo: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", "-C", str(repo), *args],
        check=False,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )


def git_output(repo: Path, *args: str) -> str:
    """Stdout of a git command, stripped; '' if it failed."""
    r = run_git(repo, *args)
    return r.stdout.strip() if r.returncode == 0 else ""


# True if the git command exited 0
def git_succeeds(repo: Path, *args: str) -> bool:
    return run_git(repo, *args).returncode == 0


def h2_versions_at_commit(repo: Path, rev: str) -> list[str]:
    """H2 versions declared in the Gradle build files at rev."""
    globs = ("*.gradle", "*.gradle.kts", "*.toml")
    r = run_git(repo, "grep", "-h", "-o", "-E", H2_DEP.pattern, rev, "--", *globs)
    # Each match ends in ':<version>'; keep just the unique versions
    return sorted({m.rsplit(":", 1)[-1] for m in r.stdout.split()})


# One-line commit summary: short hash, date, subject
def describe_commit(repo: Path, rev: str) -> str:
    return git_output(repo, "show", "-s", "--format=%h  %cd  %s", "--date=short", rev)


def find_template_root() -> Path:
    """First folder at or above here whose .gitmodules mentions osh-core."""
    here = Path.cwd().resolve()

    for d in (here, *here.parents):
        gm = d / ".gitmodules"

        if gm.is_file() and "osh-core" in gm.read_text(
            encoding="utf-8", errors="replace"
        ):
            return d
    exit_with_error("run this from inside your osh-node-dev-template")
    raise AssertionError  # unreachable


# Submodule path from .gitmodules whose last segment is name (e.g. include/osh-core)
def find_submodule_path(template: Path, name: str) -> str:
    out = git_output(
        template, "config", "-f", ".gitmodules", "--get-regexp", r"\.path$"
    )

    for line in out.splitlines():
        parts = line.split()  # "submodule.<x>.path <path>"

        if len(parts) >= 2 and re.search(rf"(^|/){re.escape(name)}$", parts[1]):
            return parts[1]
    return ""


def main(argv: list[str]) -> int:
    # Parse arguments: one database file plus optional --apply
    db = ""
    apply = False

    for a in argv:
        if a == "--apply":
            apply = True
        elif a.startswith("-"):
            exit_with_error(f"unknown option: {a} (only --apply is supported)")
        else:
            db = a

    if not db:
        print((__doc__ or "").strip())  # no file given: show usage
        return 1

    if not (os.path.isfile(db) and os.access(db, os.R_OK)):
        exit_with_error(f"cannot read {db}")

    template = find_template_root()

    # ------------------------------------------------------------ database file
    print_section_heading("Database file")

    with open(db, "rb") as f:
        # The MVStore file header is a text line starting "H:2," in the first 4 KB
        header = find_line_starting_with(f.read(4096), "H:2,")

        if not header:
            exit_with_error(f"{db} is not an H2 MVStore file, so it can't be dated")
        hf = parse_key_value_line(header)

        # 'created' is the file's creation time in epoch milliseconds (hex)
        created_ms = read_hex_field(hf, "created", "file header")
        fmt_version = hf.get("format", "")
        target_s = created_ms // 1000
        print(f"Created:      {display_utc_time(target_s)}")

        # Jump to the latest chunk, whose location the header gives in blocks
        block_size = read_hex_field(hf, "blockSize", "file header")
        block = read_hex_field(hf, "block", "file header")
        f.seek(block * block_size)
        chunk = find_line_starting_with(f.read(block_size), "chunk:")

    # The chunk's 'time' is milliseconds since creation; use it as the last-write date
    t_hex = parse_key_value_line(chunk).get("time", "")

    if t_hex:
        try:
            target_s = (created_ms + int(t_hex, 16)) // 1000
            print(f"Last written: {display_utc_time(target_s)}")
        except ValueError:
            pass  # bad chunk time: fall back to the creation date

    # MVStore format 1 is H2 1.4.x; anything newer is H2 2.x
    h2_need, h2_label = ("1.4", "1.4.x") if fmt_version == "1" else ("2.", "2.x")
    print(f"H2 format:    {fmt_version} (needs H2 {h2_label})")
    target_iso = format_utc_time(
        target_s, "%Y-%m-%d %H:%M:%S +0000"
    )  # format git --before accepts

    # ------------------------------------------------------------ repos
    for name in ("osh-core", "osh-addons"):
        print_section_heading(name)
        rel = find_submodule_path(template, name)
        repo = template / rel

        if not rel or not (repo / ".git").exists():
            print("Not checked out (run: git submodule update --init --recursive)")
            continue

        # Refresh remote branches so the match can be newer than the local checkout
        if not git_succeeds(repo, "fetch", "--all", "--quiet"):
            print("(fetch failed, using local copy)")
        # Search the remote's default branch, falling back to origin/master
        branch = (
            git_output(
                repo, "symbolic-ref", "-q", "--short", "refs/remotes/origin/HEAD"
            )
            or "origin/master"
        )
        # The match is the last commit on that branch before the database's date
        match = git_output(repo, "rev-list", "-1", f"--before={target_iso}", branch)

        if not match:
            print(f"No commit on {branch} before the file's date")
            continue

        print(f"Current: {describe_commit(repo, 'HEAD')}")
        print(f"Match:   {describe_commit(repo, match)}")
        # Check that the matched commit builds with an H2 that can open this file
        h2 = h2_versions_at_commit(repo, match)

        if h2:
            ok = any(v.startswith(h2_need) for v in h2)
            print(f"H2:      {' '.join(h2)} ({'OK' if ok else 'WRONG for this file'})")

        if git_output(repo, "rev-parse", "HEAD") == git_output(
            repo, "rev-parse", match
        ):
            print("Result:  already on the match")
            continue

        # Commit range between the match and HEAD, whichever way round they are
        if git_succeeds(repo, "merge-base", "--is-ancestor", match, "HEAD"):
            rng = f"{match}..HEAD"  # HEAD is newer
        elif git_succeeds(repo, "merge-base", "--is-ancestor", "HEAD", match):
            rng = f"HEAD..{match}"  # HEAD is older
        else:
            rng = f"{match}...HEAD"  # diverged: commits on either side
        # Commits in that range that touch storage code or mention storage keywords
        by_path = git_output(repo, "log", "--oneline", rng, "--", *STORAGE_PATHS)
        by_word = git_output(
            repo, "log", "--oneline", "-i", "-E", f"--grep={STORAGE_WORDS}", rng
        )
        lines = {ln for ln in (by_path + "\n" + by_word).splitlines() if ln}
        flags = sorted(lines)[:15]  # unique, sorted like `sort -u | head -n 15`

        if apply:
            # Only switch if the submodule has no uncommitted or staged changes
            if not git_succeeds(repo, "diff", "--quiet") or not git_succeeds(
                repo, "diff", "--cached", "--quiet"
            ):
                print(f"Result:  NOT switched - {name} has uncommitted changes")
            elif git_succeeds(
                repo, "-c", "advice.detachedHead=false", "checkout", "--quiet", match
            ):
                # Bring nested submodules in line with the new commit
                run_git(repo, "submodule", "update", "--init", "--recursive", "--quiet")
                print("Result:  switched to the match")
            else:
                print("Result:  checkout failed")
        elif not flags:
            print(
                "Result:  different commit, but no storage changes in between - should work as-is"
            )
        else:
            print(
                "Result:  different commit, with possible storage changes in between:"
            )

            for line in flags:
                print(f"           {line}")
            print("         Run again with --apply to switch to the match.")

    if apply:
        print("\nNow rebuild:  ./gradlew clean build")
    return 0


if __name__ == "__main__":
    # Match the Bash original: '\n' line endings on Windows too, and line buffering so
    # stdout and stderr interleave in order when piped.
    for stream in (sys.stdout, sys.stderr):
        # isinstance (not hasattr) so type checkers know reconfigure() exists
        if isinstance(stream, io.TextIOWrapper):
            stream.reconfigure(errors="replace", newline="\n", line_buffering=True)
    sys.exit(main(sys.argv[1:]))
