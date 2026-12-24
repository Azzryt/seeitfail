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
from collections.abc import Callable, Sequence

from seeitfail import diff, process, run, runners, trial
from seeitfail.diff import Change, ChangeError
from seeitfail.spec import Mutation

# Changes no more than this many unchanged lines apart are one hunk, as git
# shows them with its usual three lines of context on each side.
_JOIN = 6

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

_PY_DEF = re.compile(r"^([ \t]*)(?:async[ \t]+)?def[ \t]+(\w+)")
_PY_CLASS = re.compile(r"^([ \t]*)class[ \t]+(\w+)")
_GO_FUNC = re.compile(r"^func[ \t]+(?:\([^)]*\)[ \t]*)?(\w+)")
_JS_TEST = re.compile(r"""\b(?:test|it)(?:\.\w+)*\s*\(\s*(['"`])((?:\\.|(?!\1).)+)\1""")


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
    sha, short, subject = diff.commit(root, commit)
    changes = diff.of_commit(root, sha)
    if not any(diff.kind(change.path) == "code" for change in changes):
        raise ChangeError(f"commit {short} changes no code, so there is no fix to undo")
    tests = [change for change in changes if diff.kind(change.path) == "test" and change.text]
    if not tests:
        raise ChangeError(
            f"commit {short} changes no test file, so there is no test to read a failure from"
        )
    chosen = _tests(root, tests, prefix)

    clean = process.run(chosen.cmd, root / chosen.cwd)
    if clean.code != 0:
        raise ChangeError(
            f"`{' '.join(chosen.cmd)}` fails even with the fix in place, so its failures "
            f"cannot be told apart from the fix's: {clean.summary}"
        )
    say(f"`{' '.join(chosen.cmd)}` passes with the fix in place")

    skipped: list[str] = []
    outcomes: list[Outcome] = []
    for change in changes:
        kind = diff.kind(change.path)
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
        for item in _hunks(change, diff.now(root, change.path)):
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
            raise ChangeError(
                f"`{' '.join(chosen.cmd)}` fails on the restored code: {again.summary}"
            )
    return Result(f"Guards the fix in commit {short}: {subject}", outcomes, skipped)


def _try(
    root: pathlib.Path, hunk: Hunk, tests: _Tests, short: str, timeout: float | None
) -> Outcome:
    """Undo [hunk], run the commit's tests once, put the file back, and judge the run."""
    undone = Mutation(
        name=f"undo {short} in {hunk.file}, line {hunk.line}",
        file=hunk.file,
        old=hunk.old,
        new=hunk.new,
        cmd=tests.cmd,
        cwd=tests.cwd,
    )
    tried = trial.attempt(undone, root, names=tests.names, timeout=timeout)
    if tried.verdict.kind != run.CAUGHT:
        reason = (
            "undoing it fails none of the commit's tests"
            if tried.verdict.kind == run.MISSED
            else tried.verdict.detail
        )
        return Outcome(hunk.file, hunk.line, reason=reason)
    # A run that never reached the tests proves nothing about them.
    if not tried.compiled:
        return Outcome(
            hunk.file, hunk.line, reason="without the fix the code does not compile, so no test ran"
        )
    if not tried.mutation.expect:
        return Outcome(
            hunk.file,
            hunk.line,
            reason=f"the run failed, but no test the commit changed failed: {tried.summary}",
        )
    return Outcome(hunk.file, hunk.line, mutation=tried.mutation)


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

        def texts(above: int, below: int, span: diff.Range = (i1, i2, j1, j2)) -> tuple[str, str]:
            i1, i2, j1, j2 = span
            return (
                "\n".join(after[j1 - above : j2 + below]),
                "\n".join(before[i1 - above : i2 + below]),
            )

        old, _ = texts(above, below)
        if not old or old not in current:
            found.append(
                Outcome(change.path, line, reason="the fixed text is not in the file any more")
            )
            continue
        above, below, count = diff.widened(current, texts, (above, below), (room_above, room_below))
        if count != 1:
            reason = (
                "the code around the fix has changed since the commit"
                if count == 0
                else f"the fixed text appears {count} times, even with the lines around it"
            )
            found.append(Outcome(change.path, line, reason=reason))
            continue
        old, new = texts(above, below)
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
            raise ChangeError(
                f"from-commit can choose single tests for pytest, go test, Jest, Vitest and "
                f"node --test, and `{' '.join(prefix)}` runs none of those"
            )
    else:
        found = {_runner_for(root, change.path) for change in present} - {""}
        if not found:
            raise ChangeError("from-commit knows no runner for the commit's test files")
        if len(found) > 1:
            raise ChangeError(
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
        raise ChangeError(f"the commit changes no test file that {runner} runs")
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
        raise ChangeError(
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
