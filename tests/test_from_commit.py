"""from-commit: the spec that keeps a fix guarded, from undoing the fix in a real git commit."""

from __future__ import annotations

import json
import pathlib
import subprocess
import sys

import pytest

from seeitfail import cli, from_commit, runners, spec
from seeitfail.from_commit import Change, CommitError

PYTEST = (sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider")
CMD = " ".join(f'"{word}"' for word in PYTEST)

CODE = "def refund(amount, paid):\n    return amount\n"
FIXED = "def refund(amount, paid):\n    if amount > paid:\n        return paid\n    return amount\n"
TEST = "from refunds import refund\n\n\ndef test_part():\n    assert refund(5, 10) == 5\n"
CAPPED = "\n\ndef test_capped():\n    assert refund(15, 10) == 10\n"


def git(root: pathlib.Path, *args: str) -> str:
    done = subprocess.run(
        [
            "git",
            "-c",
            "user.name=Example",
            "-c",
            "user.email=example@example.com",
            "-c",
            "core.autocrlf=false",
            "-c",
            "commit.gpgsign=false",
            *args,
        ],
        cwd=root,
        check=True,
        capture_output=True,
    )
    return done.stdout.decode()


def commit(root: pathlib.Path, files: dict[str, str | bytes | None], message: str) -> None:
    for name, text in files.items():
        path = root / name
        if text is None:
            path.unlink()
            continue
        path.parent.mkdir(parents=True, exist_ok=True)
        if isinstance(text, bytes):
            path.write_bytes(text)
        else:
            path.write_text(text, encoding="utf-8", newline="")
    git(root, "add", "-A")
    git(root, "commit", "-q", "-m", message)


def repo(
    tmp_path: pathlib.Path,
    fix: dict[str, str | bytes | None],
    before: dict[str, str | bytes | None] | None = None,
) -> pathlib.Path:
    """A repository holding the refunds code and its test, then a commit that applies [fix]."""
    root = tmp_path / "repo"
    root.mkdir()
    git(root, "init", "-q")
    start = {
        "pytest.ini": "[pytest]\npythonpath = .\n",
        "refunds.py": CODE,
        "tests/test_refunds.py": TEST,
    }
    commit(root, {**start, **(before or {})}, "refunds")
    commit(root, fix, "refunds: never give back more than was paid")
    return root


def build(root: pathlib.Path, prefix: tuple[str, ...] = PYTEST) -> from_commit.Result:
    return from_commit.build(root, "HEAD", prefix=prefix)


def test_a_fix_becomes_a_spec_that_run_catches(tmp_path, capsys):
    root = repo(tmp_path, {"refunds.py": FIXED, "tests/test_refunds.py": TEST + CAPPED})
    out = tmp_path / "guard.txt"

    assert (
        cli.main(["from-commit", "HEAD", "--root", str(root), "--cmd", CMD, "--out", str(out)]) == 0
    )

    loaded = spec.load(out, root)
    (mutation,) = loaded.mutations
    assert mutation.file == "refunds.py"
    assert mutation.old == "def refund(amount, paid):\n    if amount > paid:\n        return paid"
    assert mutation.new == "def refund(amount, paid):"
    assert mutation.expect == ("FAILED tests/test_refunds.py::test_capped",)
    # Only the commit's own test runs.
    assert mutation.cmd[-1] == "tests/test_refunds.py::test_capped"
    assert git(root, "status", "--porcelain") == ""
    capsys.readouterr()
    assert cli.main(["run", str(out), "--root", str(root)]) == 0
    assert "1 of 1 caught" in capsys.readouterr().out


def test_test_files_and_docs_are_never_undone(tmp_path):
    root = repo(
        tmp_path,
        {
            "refunds.py": FIXED,
            "tests/test_refunds.py": TEST + CAPPED,
            "docs/refunds.md": "Refunds are capped.\n",
        },
    )

    result = build(root)

    assert {item.file for item in result.outcomes} == {"refunds.py"}
    assert sorted(result.skipped) == [
        "docs/refunds.md: not code",
        "tests/test_refunds.py: a test file",
    ]


def test_a_hunk_no_test_notices_is_reported_not_written(tmp_path, capsys):
    header = "# Refunds.\n" + "".join(f"# line {n}\n" for n in range(8))
    changed = "# Refunds, capped.\n" + header.partition("\n")[2]
    root = repo(
        tmp_path,
        {"refunds.py": changed + FIXED, "tests/test_refunds.py": TEST + CAPPED},
        before={"refunds.py": header + CODE},
    )

    assert cli.main(["from-commit", "HEAD", "--root", str(root), "--cmd", CMD]) == 1

    captured = capsys.readouterr()
    assert "NOT WRITTEN refunds.py, line 1: undoing it fails none of the commit's tests" in (
        captured.err
    )
    assert "1 of 2 code hunks guarded" in captured.err
    assert "# Refunds" not in captured.out
    assert "if amount > paid:" in captured.out


def test_a_run_where_no_test_of_the_commit_fails_is_not_written(tmp_path):
    # Without the fix the module fails to import, so pytest stops before any test.
    broken = "import a_module_that_does_not_exist\n\n" + CODE
    root = repo(
        tmp_path,
        {"refunds.py": FIXED, "tests/test_refunds.py": TEST + CAPPED},
        before={"refunds.py": broken, "tests/conftest.py": "import refunds\n"},
    )

    result = build(root)

    assert not result.mutations
    assert result.outcomes[0].reason.startswith("the run failed, but no test the commit changed")


def test_a_fix_whose_undoing_stops_the_code_compiling_is_not_written(tmp_path):
    # A new test file runs whole, so its collection error would otherwise read as a failure.
    root = repo(
        tmp_path,
        {"refunds.py": FIXED, "tests/test_capped.py": "from refunds import refund\n" + CAPPED},
        before={"refunds.py": "def refund(amount, paid)\n    return amount\n"},
    )

    result = build(root)

    assert not result.mutations
    assert "does not compile" in result.outcomes[0].reason


def test_the_commits_tests_must_pass_with_the_fix(tmp_path):
    failing = "\n\ndef test_capped():\n    assert refund(15, 10) == 15\n"
    root = repo(tmp_path, {"refunds.py": FIXED, "tests/test_refunds.py": TEST + failing})

    with pytest.raises(CommitError, match="fails even with the fix in place"):
        build(root)
    assert git(root, "status", "--porcelain") == ""


def test_a_merge_commit_is_refused(tmp_path):
    root = repo(tmp_path, {"refunds.py": FIXED, "tests/test_refunds.py": TEST + CAPPED})
    fixed = git(root, "rev-parse", "--abbrev-ref", "HEAD").strip()
    git(root, "checkout", "-q", "-b", "side", "HEAD~1")
    commit(root, {"other.py": "x = 1\n"}, "other")
    git(root, "merge", "-q", "--no-edit", "--no-ff", "-m", "merge", fixed)

    with pytest.raises(CommitError, match="is a merge of"):
        build(root)


def test_a_commit_without_a_test_is_refused(tmp_path):
    root = repo(tmp_path, {"refunds.py": FIXED})

    with pytest.raises(CommitError, match="changes no test file, so there is no test"):
        build(root)


def test_a_commit_that_adds_a_whole_file_is_reported(tmp_path):
    root = repo(
        tmp_path,
        {
            "refunds.py": FIXED,
            "caps.py": "CAP = 10\n",
            "tests/test_refunds.py": TEST + CAPPED,
        },
    )

    result = build(root)

    added = [item for item in result.outcomes if item.file == "caps.py"]
    assert added and "added the whole file" in added[0].reason
    assert [m.file for m in result.mutations] == ["refunds.py"]


def test_out_never_replaces_a_file(tmp_path, capsys):
    root = repo(tmp_path, {"refunds.py": FIXED, "tests/test_refunds.py": TEST + CAPPED})
    out = tmp_path / "reviewed.txt"
    out.write_text("a spec someone reviewed\n", encoding="utf-8")

    assert (
        cli.main(["from-commit", "HEAD", "--root", str(root), "--cmd", CMD, "--out", str(out)]) == 2
    )

    assert "already exists" in capsys.readouterr().err
    assert out.read_text(encoding="utf-8") == "a spec someone reviewed\n"


def test_code_a_text_spec_cannot_hold_is_printed_as_json(tmp_path, capsys):
    marked = (
        "def refund(amount, paid):\n"
        "    if amount > paid:\n"
        '        """\n'
        "--- end\n"
        '        """\n'
        "        return paid\n"
        "    return amount\n"
    )
    root = repo(tmp_path, {"refunds.py": marked, "tests/test_refunds.py": TEST + CAPPED})

    assert cli.main(["from-commit", "HEAD", "--root", str(root), "--cmd", CMD]) == 0

    out = capsys.readouterr().out
    assert from_commit.needs_json(out)
    path = tmp_path / "printed.json"
    path.write_text(out, encoding="utf-8")
    (mutation,) = spec.load(path, root).mutations
    assert "\n--- end\n" in mutation.old


def test_the_fixed_text_gets_lines_around_it_until_it_appears_once(tmp_path):
    credit = "\n\ndef credit(amount, paid):\n    return min(amount, paid)\n"
    root = repo(
        tmp_path,
        {
            "refunds.py": "def refund(amount, paid):\n    return min(amount, paid)\n" + credit,
            "tests/test_refunds.py": TEST + CAPPED,
        },
        before={"refunds.py": CODE + credit},
    )

    (mutation,) = build(root).mutations

    assert mutation.old == "def refund(amount, paid):\n    return min(amount, paid)"
    assert mutation.new == "def refund(amount, paid):\n    return amount"


def test_the_file_is_put_back_byte_for_byte(tmp_path):
    crlf = FIXED.replace("\n", "\r\n").encode()
    root = repo(
        tmp_path,
        {"refunds.py": crlf, "tests/test_refunds.py": TEST + CAPPED},
        before={"refunds.py": CODE.replace("\n", "\r\n").encode()},
    )

    result = build(root)

    assert len(result.mutations) == 1
    assert (root / "refunds.py").read_bytes() == crlf


def test_a_command_that_may_keep_a_build_runs_again_on_the_restored_code(tmp_path):
    root = repo(tmp_path, {"refunds.py": FIXED, "tests/test_refunds.py": TEST + CAPPED})
    # A launcher named pytest, so the runner is known but it may build on the way; its third
    # run, the one after the restore, fails as a stale build would.
    tool = tmp_path / "bin" / "pytest"
    tool.parent.mkdir()
    runs = tmp_path / "runs"
    tool.write_text(
        "import pathlib, sys, pytest\n"
        f"runs = pathlib.Path({str(runs)!r})\n"
        "count = int(runs.read_text()) + 1 if runs.exists() else 1\n"
        "runs.write_text(str(count))\n"
        "args = ['-q', '-p', 'no:cacheprovider', *sys.argv[1:]]\n"
        "sys.exit(1 if count == 3 else pytest.main(args))\n",
        encoding="utf-8",
    )

    with pytest.raises(CommitError, match="fails on the restored code"):
        build(root, (sys.executable, str(tool)))


def test_a_runner_it_cannot_point_at_single_tests_is_refused(tmp_path):
    root = repo(tmp_path, {"refunds.py": FIXED, "tests/test_refunds.py": TEST + CAPPED})

    with pytest.raises(CommitError, match="runs none of those"):
        build(root, ("cargo", "test"))


def test_expect_leaves_out_what_changes_from_run_to_run():
    assert from_commit.expect_text(runners.GO, "--- FAIL: TestCapped (0.01s)") == (
        "--- FAIL: TestCapped"
    )
    assert from_commit.expect_text(
        runners.PYTEST, "FAILED tests/test_refunds.py::test_capped - assert 15 == 10"
    ) == ("FAILED tests/test_refunds.py::test_capped")


def test_only_the_commits_own_tests_are_expected():
    output = (
        "  ● refund \u203a gives back part of a payment\n"
        "  ● refund \u203a never gives back more than was paid\n"
        "Tests: 2 failed, 2 total\n"
    )

    names = ["never gives back more than was paid"]
    assert from_commit.expected(runners.JEST, output, names) == (
        "● refund \u203a never gives back more than was paid",
    )
    assert len(from_commit.expected(runners.JEST, output, [])) == 2


def _change(path: str, before: str | None, after: str, lines: tuple[int, int]) -> Change:
    return Change(path, before, after, ranges=((lines[0], lines[0], *lines),))


GO_TEST = (
    'package billing\n\nimport "testing"\n\n'
    "func TestPart(t *testing.T) {\n}\n\n"
    "func TestCapped(t *testing.T) {\n\tif Refund(15, 10) != 10 {\n\t\tt.Fatal()\n\t}\n}\n"
)


def test_go_tests_run_by_package_and_name(tmp_path):
    (tmp_path / "go.mod").write_text("module example.com/shop\n", encoding="utf-8")
    change = _change("billing/refunds_test.go", GO_TEST[:60], GO_TEST, (7, 12))

    chosen = from_commit._tests(tmp_path, [change], None)

    assert chosen.cmd == ("go", "test", "./billing", "-run", "^(TestCapped)$")
    assert chosen.cwd == ""


def test_jest_is_chosen_from_the_package_and_runs_the_test_file(tmp_path):
    (tmp_path / "web").mkdir()
    (tmp_path / "web" / "package.json").write_text(
        json.dumps({"devDependencies": {"jest": "^30.0.0"}}), encoding="utf-8"
    )
    after = 'test("part", () => {});\n\ntest("never more than paid", () => {\n  x();\n});\n'
    change = _change("web/src/refunds.test.js", after[:24], after, (2, 5))

    chosen = from_commit._tests(tmp_path, [change], None)

    assert chosen.cmd == ("npx", "jest", "src/refunds.test.js")
    assert chosen.cwd == "web"
    assert chosen.names == ("never more than paid",)


def test_a_test_in_a_class_is_named_as_pytest_names_it():
    after = "class TestRefunds:\n    def test_capped(self):\n        assert refund(15, 10) == 10\n"

    assert from_commit._enclosing(after.split("\n"), 2, runners.PYTEST) == (
        "TestRefunds::test_capped"
    )


def test_a_failing_test_is_the_commits_only_by_its_whole_name():
    jest = "  ● refund \u203a caps\n  ● refund \u203a caps the payment\n"
    vitest = (
        " FAIL  src/refunds.test.js > refund > caps\n"
        " FAIL  src/refunds.test.js > refund > caps the payment\n"
    )
    node = "not ok 1 - caps\nnot ok 2 - caps the payment\n✖ caps (1.234ms)\n"

    assert from_commit.expected(runners.JEST, jest, ["caps"]) == ("● refund \u203a caps",)
    assert from_commit.expected(runners.VITEST, vitest, ["caps"]) == (
        "FAIL src/refunds.test.js > refund > caps",
    )
    assert from_commit.expected(runners.NODE, node, ["caps"]) == (
        "not ok 1 - caps",
        "✖ caps",
    )


def test_a_commit_that_changes_no_code_is_refused(tmp_path):
    whole = "\n\ndef test_whole():\n    assert refund(5, 5) == 5\n"
    root = repo(tmp_path, {"tests/test_refunds.py": TEST + whole})

    with pytest.raises(CommitError, match="changes no code"):
        build(root)


def test_a_name_that_is_no_commit_is_refused(tmp_path):
    root = repo(tmp_path, {"refunds.py": FIXED, "tests/test_refunds.py": TEST + CAPPED})

    with pytest.raises(CommitError, match="is not a commit"):
        from_commit.build(root, "no-such-commit", prefix=PYTEST)


def test_the_first_commit_is_refused(tmp_path):
    root = tmp_path / "repo"
    root.mkdir()
    git(root, "init", "-q")
    commit(root, {"refunds.py": FIXED, "tests/test_refunds.py": TEST + CAPPED}, "refunds")

    with pytest.raises(CommitError, match="has no parent"):
        build(root)


def test_tests_for_two_runners_need_cmd_to_choose(tmp_path):
    root = repo(
        tmp_path,
        {
            "refunds.py": FIXED,
            "tests/test_refunds.py": TEST + CAPPED,
            "web/refunds.test.js": 'test("caps", () => {});\n',
        },
    )

    with pytest.raises(CommitError, match="more than one runner"):
        from_commit.build(root, "HEAD", prefix=None)


def test_tests_in_two_projects_are_refused(tmp_path):
    jest = json.dumps({"devDependencies": {"jest": "^30.0.0"}})
    changes = []
    for folder in ("web", "admin"):
        (tmp_path / folder).mkdir()
        (tmp_path / folder / "package.json").write_text(jest, encoding="utf-8")
        changes.append(_change(f"{folder}/refunds.test.js", None, 'test("caps");\n', (0, 1)))

    with pytest.raises(CommitError, match="2 different projects"):
        from_commit._tests(tmp_path, changes, None)


def test_test_files_no_runner_runs_are_refused(tmp_path):
    change = _change("tests/RefundsTest.java", None, "class RefundsTest {}\n", (0, 1))

    with pytest.raises(CommitError, match="knows no runner"):
        from_commit._tests(tmp_path, [change], None)


def test_test_files_that_hold_no_tests_are_refused(tmp_path):
    change = _change("tests/conftest.py", None, "import refunds\n", (0, 1))

    with pytest.raises(CommitError, match="no test file that pytest runs"):
        from_commit._tests(tmp_path, [change], None)


def test_a_file_deleted_since_is_reported(tmp_path):
    root = repo(
        tmp_path,
        {"refunds.py": FIXED, "notes.py": "NOTE = 2\n", "tests/test_refunds.py": TEST + CAPPED},
        before={"notes.py": "NOTE = 1\n"},
    )
    commit(root, {"notes.py": None}, "notes: gone")

    result = from_commit.build(root, "HEAD~1", prefix=PYTEST)

    gone = [item for item in result.outcomes if item.file == "notes.py"]
    assert gone and gone[0].reason == "the file is no longer there"
    assert [m.file for m in result.mutations] == ["refunds.py"]


def test_a_fix_rewritten_since_is_reported(tmp_path):
    root = repo(tmp_path, {"refunds.py": FIXED, "tests/test_refunds.py": TEST + CAPPED})
    shorter = "def refund(amount, paid):\n    return min(amount, paid)\n"
    commit(root, {"refunds.py": shorter}, "refunds: shorter")

    result = from_commit.build(root, "HEAD~1", prefix=PYTEST)

    assert not result.mutations
    assert result.outcomes[0].reason == "the fixed text is not in the file any more"


def test_a_fix_found_twice_even_with_its_surroundings_is_reported(tmp_path):
    root = repo(tmp_path, {"refunds.py": FIXED, "tests/test_refunds.py": TEST + CAPPED})
    commit(root, {"refunds.py": FIXED + "\n\n" + FIXED}, "refunds: twice")

    result = from_commit.build(root, "HEAD~1", prefix=PYTEST)

    assert not result.mutations
    assert result.outcomes[0].reason == (
        "the fixed text appears 2 times, even with the lines around it"
    )


def test_a_fix_whose_surroundings_changed_is_reported(tmp_path):
    whole = FIXED.replace("    return amount\n", "    return int(amount)\n")
    root = repo(tmp_path, {"refunds.py": FIXED, "tests/test_refunds.py": TEST + CAPPED})
    commit(root, {"refunds.py": whole + "\n\n" + whole}, "refunds: twice, in whole numbers")

    result = from_commit.build(root, "HEAD~1", prefix=PYTEST)

    assert not result.mutations
    assert result.outcomes[0].reason == "the code around the fix has changed since the commit"


def test_a_file_that_is_not_utf8_is_left_alone(tmp_path):
    root = repo(
        tmp_path,
        {
            "refunds.py": FIXED,
            "names.py": b"CAFE = 'caf\xe9!'\n",
            "tests/test_refunds.py": TEST + CAPPED,
        },
        before={"names.py": b"CAFE = 'caf\xe9'\n"},
    )

    result = build(root)

    assert "names.py: not UTF-8 text" in result.skipped
    assert [m.file for m in result.mutations] == ["refunds.py"]


def test_changes_a_few_lines_apart_are_one_hunk(tmp_path):
    before = "def refund(amount, paid):\n    given = amount\n    fee = 0\n    return given - fee\n"
    after = (
        "def refund(amount, paid):\n"
        "    given = min(amount, paid)\n"
        "    fee = 0\n"
        "    return given + fee\n"
    )
    root = repo(
        tmp_path,
        {"refunds.py": after, "tests/test_refunds.py": TEST + CAPPED},
        before={"refunds.py": before},
    )

    (outcome,) = build(root).outcomes

    assert outcome.mutation is not None
    assert outcome.mutation.old == (
        "    given = min(amount, paid)\n    fee = 0\n    return given + fee"
    )
