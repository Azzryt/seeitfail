"""Writing the spec that keeps a bug fix guarded, from the commit that made the fix.

A commit that fixes a bug and adds or changes a test already says what a spec
needs: the fix is the text to break, and the commit's test is the one that
must notice.  Each hunk of the commit's code is undone in the working copy,
one at a time, the commit's tests run once against it, and the file is put
back byte for byte, exactly as ``seeitfail run`` does it.  The failing tests'
lines become the ``expect`` texts.

Nothing here is applied: the spec is printed, or written to a new file, for a
person to read.  A hunk is written only when ``run.judge``, the same judge
``seeitfail run`` uses, calls its run CAUGHT by a failing test of the commit.
"""

from __future__ import annotations

import dataclasses
import json
import pathlib
import re
import subprocess
import tempfile
import time
from collections.abc import Callable, Sequence

from seeitfail import edit, process, run, runners, spec
from seeitfail.spec import Mutation

# Changes no more than this many unchanged lines apart are one hunk, as git
# shows them with its usual three lines of context on each side.
_JOIN = 6
# How many unchanged lines may be added on each side of a hunk to make its
# fixed text appear exactly once in the file.
_MOST_CONTEXT = 10

# The runners from-commit can point at single tests, and the files each runs.
_SELECTABLE = (runners.PYTEST, runners.GO, runners.JEST, runners.VITEST, runners.NODE)
_JS = (".js", ".mjs", ".cjs", ".jsx", ".ts", ".mts", ".cts", ".tsx")
_LANGUAGE = {
    runners.PYTEST: (".py",),
    runners.GO: (".go",),
    runners.JEST: _JS,
    runners.VITEST: _JS,
    runners.NODE: _JS,
}

_TEST_FOLDERS = frozenset({"test", "tests", "__tests__", "spec", "specs", "testdata"})
_TEST_NAME = re.compile(
    r"^(?:test_.+\.py|.+_test\.py|conftest\.py|.+_test\.go|.+\.(?:test|spec)\.[cm]?[jt]sx?"
    r"|.+_spec\.rb|.+_test\.dart|.+Tests?\.(?:java|kt|cs|swift|php))$"
)
_DOCS = (".md", ".rst", ".adoc")

_PY_DEF = re.compile(r"^([ \t]*)(?:async[ \t]+)?def[ \t]+(\w+)")
_PY_CLASS = re.compile(r"^([ \t]*)class[ \t]+(\w+)")
_GO_FUNC = re.compile(r"^func[ \t]+(?:\([^)]*\)[ \t]*)?(\w+)")
_JS_TEST = re.compile(r"""\b(?:test|it)(?:\.\w+)*\s*\(\s*(['"`])((?:\\.|(?!\1).)+)\1""")


class CommitError(Exception):
    """The commit cannot be turned into a spec at all."""


@dataclasses.dataclass(frozen=True)
class Change:
    """One file the commit changed: its path below the root, and its text before and after."""

    path: str
    before: str | None
    after: str | None
    text: bool = True
    # Each changed range as git shows it: lines i1 to i2 before the commit
    # became lines j1 to j2 after it, counted from 0.
    ranges: tuple[tuple[int, int, int, int], ...] = ()


@dataclasses.dataclass(frozen=True)
class Hunk:
    """One piece of the fix: [old] is the fixed text, [new] the text before the fix."""

    file: str
    line: int  # of the first changed line, in the file as it is now
    old: str
    new: str


@dataclasses.dataclass(frozen=True)
class Outcome:
    """What became of one hunk: a mutation to write, or the reason it was not written."""

    file: str
    line: int
    mutation: Mutation | None = None
    reason: str = ""

    def __str__(self) -> str:
        if self.mutation is not None:
            return f"WRITTEN {self.file}, line {self.line}: " + " | ".join(self.mutation.expect)
        return f"NOT WRITTEN {self.file}, line {self.line}: {self.reason}"


@dataclasses.dataclass(frozen=True)
class Result:
    """Everything from-commit found in one commit."""

    about: str
    outcomes: list[Outcome]
    skipped: list[str]

    @property
    def mutations(self) -> list[Mutation]:
        return [item.mutation for item in self.outcomes if item.mutation is not None]


@dataclasses.dataclass(frozen=True)
class _Tests:
    runner: str
    cmd: tuple[str, ...]
    cwd: str
    # The tests the commit added or changed, to tell their failures from
    # others in the same file; empty when a whole file runs.
    names: tuple[str, ...]


def build(
    root: pathlib.Path,
    commit: str,
    *,
    prefix: Sequence[str] | None = None,
    report: Callable[[str], None] | None = None,
) -> Result:
    """The spec that guards the fix in [commit], from undoing each of its code hunks in [root].

    [prefix] is the command that starts the test runner, to which the
    commit's tests are added; without it the runner is chosen from the test
    files.  [report] receives each line of progress.
    """
    say = report or (lambda line: None)
    sha, short, subject = _commit(root, commit)
    changes = _changes(root, sha)
    if not any(_kind(change.path) == "code" for change in changes):
        raise CommitError(f"commit {short} changes no code, so there is no fix to undo")
    tests = [change for change in changes if _kind(change.path) == "test" and change.text]
    if not tests:
        raise CommitError(
            f"commit {short} changes no test file, so there is no test to read a failure from"
        )
    chosen = _tests(root, tests, prefix)

    clean = process.run(chosen.cmd, root / chosen.cwd)
    if clean.code != 0:
        raise CommitError(
            f"`{' '.join(chosen.cmd)}` fails even with the fix in place, so its failures "
            f"cannot be told apart from the fix's: {clean.summary}"
        )
    say(f"`{' '.join(chosen.cmd)}` passes with the fix in place")

    skipped: list[str] = []
    outcomes: list[Outcome] = []
    for change in changes:
        kind = _kind(change.path)
        if not change.text:
            skipped.append(f"{change.path}: not UTF-8 text")
            continue
        if kind != "code":
            skipped.append(f"{change.path}: {'a test file' if kind == 'test' else 'not code'}")
            continue
        if change.before is None or change.after is None:
            made = "added" if change.before is None else "deleted"
            outcome = Outcome(
                change.path, 1, reason=f"the commit {made} the whole file, which no spec can undo"
            )
            outcomes.append(outcome)
            say(str(outcome))
            continue
        current = _current(root, change.path)
        for item in _hunks(change, current):
            outcome = (
                item
                if isinstance(item, Outcome)
                else _try(root, item, chosen, short, run.hang_limit(clean.seconds))
            )
            outcomes.append(outcome)
            say(str(outcome))

    if any(item.mutation for item in outcomes) and runners.restore_run_needed(chosen.cmd):
        again = process.run(chosen.cmd, root / chosen.cwd)
        if again.code != 0:
            raise CommitError(
                f"`{' '.join(chosen.cmd)}` fails on the restored code: {again.summary}"
            )
    return Result(f"Guards the fix in commit {short}: {subject}", outcomes, skipped)


def render(result: Result, *, as_json: bool = False) -> str:
    """The spec for [result] as text, or as JSON when asked or when text cannot hold it.

    A text spec is read back before it is used: code holding a line such as
    ``--- end`` would end its block early and come back changed, so that spec
    is written as JSON instead.
    """
    mutations = result.mutations
    if not as_json:
        text = _text(result.about, mutations)
        if _reads_back(text, ".txt", mutations):
            return text
    data = {"about": result.about, "mutations": [_entry(m) for m in mutations]}
    return json.dumps(data, indent=2, ensure_ascii=False) + "\n"


def needs_json(text: str) -> bool:
    """Whether [text], from ``render``, is a JSON spec."""
    return text.startswith("{")


def expect_text(runner: str, line: str) -> str:
    """A failing test's line, without what can change from run to run.

    pytest's message after `` - `` and every runner's test durations are left
    out, so the text matches the next run of the same failure.
    """
    if runner == runners.PYTEST:
        line = line.split(" - ", 1)[0]
    return re.sub(r"\s+", " ", runners.without_durations(line)).strip()


def expected(runner: str, output: str, names: Sequence[str]) -> tuple[str, ...]:
    """The ``expect`` texts in [output]: a line for each failing test among [names].

    A whole test file runs for Jest, Vitest and node --test, so a test the
    commit did not touch can fail too; with [names], only the commit's own
    tests count.  Without them every failing test does.
    """
    lines = runners.failing_tests(runner, output)
    if names:
        lines = [line for line in lines if _named(runner, line, names)]
    return tuple(sorted({expect_text(runner, line) for line in lines} - {""}))


# What comes before a test's own name on the line node --test prints for its failure.
_NODE_MARK = re.compile(r"^(?:not ok \d+ - |✖ )")


def _named(runner: str, line: str, names: Sequence[str]) -> bool:
    """Whether the failing test on [line] is one of [names].

    Jest, Vitest and node --test print the test's own name last, after its
    suites, and the whole name is compared: a test called ``caps`` is not the
    test ``caps the payment``.  pytest and go test run only the named tests,
    so any of their failures is one of them.
    """
    text = runners.without_durations(line).strip()
    if runner == runners.JEST:
        title = text.removeprefix("● ").rpartition(" \u203a ")[2]
    elif runner == runners.VITEST:
        title = text.rpartition(" > ")[2]
    elif runner == runners.NODE:
        title = _NODE_MARK.sub("", text)
    else:
        return any(name in text for name in names)
    return title.strip() in names


def _try(
    root: pathlib.Path, hunk: Hunk, tests: _Tests, short: str, timeout: float | None
) -> Outcome:
    """Undo [hunk], run the commit's tests once, put the file back, and judge the run."""
    path = root / hunk.file
    original = path.read_bytes()
    changed, why = edit.mutated(original, hunk.old, hunk.new, hunk.file)
    if changed is None:
        return Outcome(hunk.file, hunk.line, reason=why)
    started = time.time()
    with edit.applied(path, original, changed):
        ran = process.run(tests.cmd, root / tests.cwd, timeout=timeout)

    expect = expected(tests.runner, ran.output, tests.names)
    mutation = Mutation(
        name=f"undo {short} in {hunk.file}, line {hunk.line}",
        file=hunk.file,
        old=hunk.old,
        new=hunk.new,
        cmd=tests.cmd,
        expect=expect,
        cwd=tests.cwd,
    )
    verdict = run.judge(mutation, root, ran, started)
    if verdict.kind != run.CAUGHT:
        reason = (
            "undoing it fails none of the commit's tests"
            if verdict.kind == run.MISSED
            else str(verdict)
        )
        return Outcome(hunk.file, hunk.line, reason=reason)
    # A run that never reached the tests proves nothing about them.
    if runners.compile_error(tests.runner, ran.output):
        return Outcome(
            hunk.file, hunk.line, reason="without the fix the code does not compile, so no test ran"
        )
    if not expect:
        return Outcome(
            hunk.file,
            hunk.line,
            reason=f"the run failed, but no test the commit changed failed: {ran.summary}",
        )
    return Outcome(hunk.file, hunk.line, mutation=mutation)


def _hunks(change: Change, current: str | None) -> list[Hunk | Outcome]:
    """Each hunk of [change], with enough unchanged lines around it to appear once in [current]."""
    assert change.before is not None and change.after is not None
    before = change.before.split("\n")
    after = change.after.split("\n")
    groups: list[list[int]] = []
    for i1, i2, j1, j2 in change.ranges:
        if groups and i1 - groups[-1][1] <= _JOIN:
            groups[-1][1], groups[-1][3] = i2, j2
        else:
            groups.append([i1, i2, j1, j2])

    found: list[Hunk | Outcome] = []
    for index, (i1, i2, j1, j2) in enumerate(groups):
        line = j1 + 1
        if current is None:
            found.append(Outcome(change.path, line, reason="the file is no longer there"))
            continue
        # The unchanged lines on each side, up to the next change, are the
        # same before and after the fix, so either can widen the hunk.
        room_above = i1 - (groups[index - 1][1] if index else 0)
        room_below = (groups[index + 1][0] if index + 1 < len(groups) else len(before)) - i2
        above = below = 0
        if i1 == i2 or j1 == j2:
            # Removing or adding whole lines needs a line beside them, so
            # the blank line left behind is not part of the change.
            if room_above:
                above = 1
            elif room_below:
                below = 1

        def texts(above: int, below: int, span: tuple[int, int, int, int]) -> tuple[str, str]:
            i1, i2, j1, j2 = span
            return (
                "\n".join(after[j1 - above : j2 + below]),
                "\n".join(before[i1 - above : i2 + below]),
            )

        span = (i1, i2, j1, j2)
        old, new = texts(above, below, span)
        count = current.count(old) if old else 0
        if count == 0:
            found.append(
                Outcome(change.path, line, reason="the fixed text is not in the file any more")
            )
            continue
        most_above = min(room_above, _MOST_CONTEXT)
        most_below = min(room_below, _MOST_CONTEXT)
        while count > 1 and (above < most_above or below < most_below):
            if below >= most_below or (above < most_above and above <= below):
                above += 1
            else:
                below += 1
            old, new = texts(above, below, span)
            count = current.count(old)
        if count != 1:
            reason = (
                "the code around the fix has changed since the commit"
                if count == 0
                else f"the fixed text appears {count} times, even with the lines around it"
            )
            found.append(Outcome(change.path, line, reason=reason))
            continue
        # Named by where the change stands now, which is where a reader looks.
        now = current[: current.index(old)].count("\n") + 1 + above
        found.append(Hunk(change.path, now, old, new))
    return found


def _tests(root: pathlib.Path, changes: list[Change], prefix: Sequence[str] | None) -> _Tests:
    """The command that runs the tests [changes] add or change, and where it runs."""
    present = [change for change in changes if change.after is not None]
    if prefix is not None:
        runner = runners.kind(list(prefix))
        if runner not in _SELECTABLE:
            raise CommitError(
                f"from-commit can choose single tests for pytest, go test, Jest, Vitest and "
                f"node --test, and `{' '.join(prefix)}` runs none of those"
            )
    else:
        found = {_runner_for(root, change.path) for change in present} - {""}
        if not found:
            raise CommitError("from-commit knows no runner for the commit's test files")
        if len(found) > 1:
            raise CommitError(
                "the commit changes tests for more than one runner; "
                "choose one with --cmd, such as --cmd pytest"
            )
        runner = found.pop()
    files = [
        change
        for change in present
        if change.path.endswith(_LANGUAGE[runner]) and _runnable(change.path, runner)
    ]
    if not files:
        raise CommitError(f"the commit changes no test file that {runner} runs")
    cwd = _cwd(root, files, runner)

    selected: list[str] = []
    names: list[str] = []
    whole = False
    for change in files:
        local = (
            pathlib.PurePosixPath(change.path).relative_to(cwd).as_posix() if cwd else change.path
        )
        touched = _touched(change, runner)
        whole = whole or not touched
        names += [name.rpartition("::")[2] for name in touched]
        if runner == runners.PYTEST:
            selected += [f"{local}::{name}" for name in touched] or [local]
        elif runner == runners.GO:
            folder = pathlib.PurePosixPath(local).parent.as_posix()
            package = "." if folder == "." else f"./{folder}"
            if package not in selected:
                selected.append(package)
        else:
            selected.append(local)
    if runner == runners.GO and names and not whole:
        selected += ["-run", f"^({'|'.join(sorted(set(names)))})$"]
    default = {
        runners.PYTEST: ("pytest",),
        runners.GO: ("go", "test"),
        runners.JEST: ("npx", "jest"),
        runners.VITEST: ("npx", "vitest", "run"),
        runners.NODE: ("node", "--test"),
    }[runner]
    cmd = (*(prefix if prefix is not None else default), *selected)
    return _Tests(runner, cmd, cwd, () if whole else tuple(sorted(set(names))))


def _touched(change: Change, runner: str) -> list[str]:
    """The tests in [change] whose lines the commit changed; empty when it is a new file."""
    assert change.after is not None
    if change.before is None:
        return []
    after = change.after.split("\n")
    lines: set[int] = set()
    for _, _, j1, j2 in change.ranges:
        lines.update(range(j1, max(j2, j1 + 1)))
    found: list[str] = []
    for index in sorted(lines):
        index = min(index, len(after) - 1)
        # A blank line between two tests belongs to neither.
        if not after[index].strip():
            continue
        name = _enclosing(after, index, runner)
        if name and name not in found:
            found.append(name)
    return found


def _enclosing(lines: list[str], index: int, runner: str) -> str:
    """The test that line [index] belongs to, in pytest's form for pytest; empty for none."""
    if runner == runners.PYTEST:
        line = lines[index]
        depth = len(line) - len(line.lstrip()) if line.strip() else 1 << 30
        for number in range(index, -1, -1):
            match = _PY_DEF.match(lines[number])
            if match and (number == index or len(match[1]) < depth):
                if not match[2].startswith("test"):
                    # A helper inside a test is still part of that test.
                    depth = len(match[1])
                    continue
                for above in range(number - 1, -1, -1):
                    owner = _PY_CLASS.match(lines[above])
                    if owner and len(owner[1]) < len(match[1]):
                        return f"{owner[2]}::{match[2]}" if owner[2].startswith("Test") else ""
                return match[2]
            if match is None and lines[number].strip():
                text = lines[number]
                depth = min(depth, len(text) - len(text.lstrip()))
        return ""
    if runner == runners.GO:
        for number in range(index, -1, -1):
            match = _GO_FUNC.match(lines[number])
            if match:
                return match[1] if match[1].startswith("Test") else ""
        return ""
    for number in range(index, -1, -1):
        match = _JS_TEST.search(lines[number])
        if match:
            return match[2]
    return ""


def _runner_for(root: pathlib.Path, path: str) -> str:
    """The runner that runs the test file at [path], or an empty string."""
    if path.endswith(".py"):
        return runners.PYTEST
    if path.endswith("_test.go"):
        return runners.GO
    if path.endswith(_JS):
        folder = _package_folder(root, path)
        try:
            data = json.loads((root / folder / "package.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            data = {}
        known = " ".join(
            [*data.get("dependencies", {}), *data.get("devDependencies", {})]
            + [str(value) for value in data.get("scripts", {}).values()]
        )
        if "vitest" in known:
            return runners.VITEST
        if "jest" in known:
            return runners.JEST
        return runners.NODE
    return ""


def _runnable(path: str, runner: str) -> bool:
    """Whether [path] holds tests the runner runs, rather than helpers for them."""
    name = pathlib.PurePosixPath(path).name
    if runner == runners.PYTEST:
        return name.startswith("test_") or name.endswith("_test.py")
    if runner == runners.GO:
        return name.endswith("_test.go")
    return re.search(r"\.(?:test|spec)\.[cm]?[jt]sx?$", name) is not None or "__tests__" in path


def _cwd(root: pathlib.Path, files: list[Change], runner: str) -> str:
    """The folder the command runs in: the Go module's, the JS package's, or the root."""
    if runner == runners.PYTEST:
        return ""
    marker = "go.mod" if runner == runners.GO else "package.json"
    folders = {_package_folder(root, change.path, marker) for change in files}
    if len(folders) > 1:
        raise CommitError(
            f"the commit's tests are in {len(folders)} different projects "
            f"({', '.join(sorted(folder or '.' for folder in folders))}); "
            "from-commit runs one command"
        )
    return folders.pop()


def _package_folder(root: pathlib.Path, path: str, marker: str = "package.json") -> str:
    """The nearest folder above [path], up to [root], that holds [marker]; empty for the root."""
    for folder in pathlib.PurePosixPath(path).parents:
        text = "" if folder.as_posix() == "." else folder.as_posix()
        if (root / text / marker).is_file():
            return text
    return ""


def _kind(path: str) -> str:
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


def _commit(root: pathlib.Path, commit: str) -> tuple[str, str, str]:
    """The full and short hash of [commit], and its subject; one parent is required."""
    sha = _git(root, "rev-parse", "--verify", "--quiet", f"{commit}^{{commit}}").strip()
    if not sha:
        raise CommitError(f"{commit} is not a commit in {root}")
    parents = _git(root, "rev-list", "--parents", "-n", "1", sha).split()[1:]
    if len(parents) != 1:
        what = "has no parent" if not parents else f"is a merge of {len(parents)} commits"
        raise CommitError(f"commit {sha[:7]} {what}; from-commit reads one change at a time")
    short = _git(root, "rev-parse", "--short", sha).strip()
    subject = _git(root, "log", "-1", "--format=%s", sha).strip()
    return sha, short, subject


def _changes(root: pathlib.Path, sha: str) -> list[Change]:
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


_HUNK_HEADER = re.compile(rb"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@", re.M)


def _ranges(root: pathlib.Path, sha: str, path: str) -> tuple[tuple[int, int, int, int], ...]:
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


def _current(root: pathlib.Path, path: str) -> str | None:
    try:
        return (root / path).read_bytes().decode("utf-8").replace("\r\n", "\n")
    except (OSError, UnicodeDecodeError):
        return None


def _git(root: pathlib.Path, *args: str) -> str:
    return _git_bytes(root, *args).decode("utf-8", errors="replace")


def _git_bytes(root: pathlib.Path, *args: str) -> bytes:
    try:
        done = subprocess.run(
            ["git", "-c", "core.quotePath=false", *args], cwd=root, capture_output=True, check=False
        )
    except OSError as exc:
        raise CommitError(f"git did not start: {exc.strerror or exc}") from exc
    if done.returncode != 0 and args[0] != "rev-parse":
        problem = done.stderr.decode("utf-8", errors="replace").strip().splitlines()
        raise CommitError(f"git {args[0]} failed: {problem[-1] if problem else done.returncode}")
    return done.stdout


def _text(about: str, mutations: list[Mutation]) -> str:
    """[mutations] in the plain-text spec format."""
    lines = [f"about: {about}", ""]
    for mutation in mutations:
        words = mutation.cmd if isinstance(mutation.cmd, tuple) else (mutation.cmd,)
        lines += [f"=== {mutation.name}", f"file: {mutation.file}"]
        lines.append(f"cmd: {' '.join(_quoted(word) for word in words)}")
        lines += [f"expect: {text}" for text in mutation.expect]
        if mutation.cwd:
            lines.append(f"cwd: {mutation.cwd}")
        lines += ["--- old", mutation.old, "--- new", mutation.new, "--- end", ""]
    return "\n".join(lines)


def _quoted(word: str) -> str:
    if word and not re.search(r"""[\s'"]""", word):
        return word
    return "'" + word.replace("'", "'\"'\"'") + "'"


def _entry(mutation: Mutation) -> dict:
    entry: dict[str, object] = {
        "name": mutation.name,
        "file": mutation.file,
        "old": mutation.old,
        "new": mutation.new,
        "cmd": list(mutation.cmd) if isinstance(mutation.cmd, tuple) else mutation.cmd,
        "expect": list(mutation.expect),
    }
    if mutation.cwd:
        entry["cwd"] = mutation.cwd
    return entry


def _reads_back(text: str, suffix: str, mutations: list[Mutation]) -> bool:
    """Whether [text], read as a spec, holds exactly [mutations]."""
    with tempfile.TemporaryDirectory(prefix="seeitfail-") as folder:
        path = pathlib.Path(folder) / f"spec{suffix}"
        path.write_text(text, encoding="utf-8", newline="")
        try:
            loaded = spec.load(path, pathlib.Path(folder))
        except spec.SpecError:
            return False
    return list(loaded.mutations) == mutations
