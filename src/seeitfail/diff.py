"""What a change did to the files, read from git.

``from-commit`` undoes a commit's changes to the code, and ``suggest`` breaks
the lines a change wrote.  Both ask the same first: which files did it touch,
which of them are code and which are tests, and which lines are its own.
"""

from __future__ import annotations

import dataclasses
import pathlib
import re
import subprocess
from collections.abc import Callable

from seeitfail import spec

# How many unchanged lines may be added on each side of a piece of code to
# make it appear exactly once in its file.
MOST_CONTEXT = 10

_TEST_FOLDERS = frozenset({"test", "tests", "__tests__", "spec", "specs", "testdata"})
_TEST_NAME = re.compile(
    r"^(?:test_.+\.py|.+_test\.py|conftest\.py|.+_test\.go|.+\.(?:test|spec)\.[cm]?[jt]sx?"
    r"|.+_spec\.rb|.+_test\.dart|.+Tests?\.(?:java|kt|cs|swift|php))$"
)
_DOCS = (".md", ".rst", ".adoc")

Range = tuple[int, int, int, int]
"""A changed range as git shows it: lines i1 to i2 before the change became lines j1 to j2
after it, counted from 0."""


class ChangeError(Exception):
    """The change cannot be read, or nothing can be made of it."""


@dataclasses.dataclass(frozen=True)
class Change:
    """One file a change touched: its path below the root, and its text before and after."""

    path: str
    before: str | None
    after: str | None
    text: bool = True
    ranges: tuple[Range, ...] = ()


def kind(path: str) -> str:
    """Whether [path] is a test file, documentation, a seeitfail spec, or code."""
    parts = pathlib.PurePosixPath(path).parts
    name = parts[-1]
    if _TEST_NAME.match(name) or any(part in _TEST_FOLDERS for part in parts[:-1]):
        return "test"
    if name.lower().endswith(_DOCS) or name.split(".")[0].upper() in ("README", "CHANGELOG"):
        return "docs"
    if parts[0] == spec.DEFAULT_FOLDER and name.endswith(spec.SPEC_SUFFIXES):
        return "spec"
    return "code"


def commit(root: pathlib.Path, name: str) -> tuple[str, str, str]:
    """The full and short hash of the commit [name], and its subject; one parent is required."""
    sha = _git(root, "rev-parse", "--verify", "--quiet", f"{name}^{{commit}}").strip()
    if not sha:
        raise ChangeError(f"{name} is not a commit in {root}")
    parents = _git(root, "rev-list", "--parents", "-n", "1", sha).split()[1:]
    if len(parents) != 1:
        what = "has no parent" if not parents else f"is a merge of {len(parents)} commits"
        raise ChangeError(f"commit {sha[:7]} {what}; only a change against one parent can be read")
    short = _git(root, "rev-parse", "--short", sha).strip()
    subject = _git(root, "log", "-1", "--format=%s", sha).strip()
    return sha, short, subject


def of_commit(root: pathlib.Path, sha: str) -> list[Change]:
    """Every file [sha] changed below [root], with its text before and after."""
    listing = _git(
        root, "diff-tree", "-r", "-z", "--no-renames", "--relative", "--name-status", f"{sha}^", sha
    ).split("\0")
    changes = []
    for status, path in zip(listing[0::2], listing[1::2], strict=False):
        if not status:
            continue
        before = None if status == "A" else _blob(root, f"{sha}^", path)
        after = None if status == "D" else _blob(root, sha, path)
        if (status != "A" and before is None) or (status != "D" and after is None):
            changes.append(Change(path, None, None, text=False))
        else:
            changes.append(Change(path, before, after, ranges=_ranges(root, sha, path)))
    return changes


def now(root: pathlib.Path, path: str) -> str | None:
    """The text of [path] as it is now, with LF line breaks; None when it cannot be read as text."""
    try:
        return (root / path).read_bytes().decode("utf-8").replace("\r\n", "\n")
    except (OSError, UnicodeDecodeError):
        return None


def widened(
    current: str,
    texts: Callable[[int, int], tuple[str, str]],
    beside: tuple[int, int],
    room: tuple[int, int],
) -> tuple[int, int, int]:
    """How many lines to add on each side of a piece of code to make it appear once in [current].

    [texts] gives the piece and its replacement with a number of the lines
    above and below added, [beside] says how many to start with, and [room]
    how many there are.  Returns the lines above, the lines below, and how
    many times the piece then appears: more than once when even the most lines
    are not enough, and not at all when the lines around it have changed.
    """
    above, below = beside
    most_above, most_below = (min(lines, MOST_CONTEXT) for lines in room)
    count = current.count(texts(above, below)[0])
    while count > 1 and (above < most_above or below < most_below):
        if below >= most_below or (above < most_above and above <= below):
            above += 1
        else:
            below += 1
        count = current.count(texts(above, below)[0])
    return above, below, count


_HUNK_HEADER = re.compile(rb"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@", re.M)


def _ranges(root: pathlib.Path, sha: str, path: str) -> tuple[Range, ...]:
    """The ranges of lines [sha] changed in [path], read from git's own diff.

    git's diff, not one worked out here, so that a test added after another
    that ends the same way is seen as the new test, as git shows it.
    """
    diff = _git_bytes(
        root,
        "diff",
        "--no-color",
        "--no-ext-diff",
        "--no-renames",
        "-U0",
        f"{sha}^",
        sha,
        "--",
        f"./{path}",
    )
    ranges = []
    for match in _HUNK_HEADER.finditer(diff):
        start, size = int(match[1]), int(match[2] if match[2] is not None else 1)
        after, length = int(match[3]), int(match[4] if match[4] is not None else 1)
        # git numbers lines from 1, and gives an empty side the line before it.
        i1 = start if size == 0 else start - 1
        j1 = after if length == 0 else after - 1
        ranges.append((i1, i1 + size, j1, j1 + length))
    return tuple(ranges)


def _blob(root: pathlib.Path, rev: str, path: str) -> str | None:
    """The text of [path] at [rev], with LF line breaks; None for a file that is not UTF-8."""
    data = _git_bytes(root, "cat-file", "blob", f"{rev}:./{path}")
    try:
        return data.decode("utf-8").replace("\r\n", "\n")
    except UnicodeDecodeError:
        return None


def _git(root: pathlib.Path, *args: str) -> str:
    return _git_bytes(root, *args).decode("utf-8", errors="replace")


def _git_bytes(root: pathlib.Path, *args: str) -> bytes:
    try:
        done = subprocess.run(
            ["git", "-c", "core.quotePath=false", *args], cwd=root, capture_output=True, check=False
        )
    except OSError as exc:
        raise ChangeError(f"git did not start: {exc.strerror or exc}") from exc
    if done.returncode != 0 and args[0] != "rev-parse":
        problem = done.stderr.decode("utf-8", errors="replace").strip().splitlines()
        raise ChangeError(f"git {args[0]} failed: {problem[-1] if problem else done.returncode}")
    return done.stdout
