"""The recheck takes ready-for-arita off a PR whose migrations clash with the new main (#215).

The tests build a small git repository that stands in for GitHub (main, PR heads under
``refs/pull/<n>/head`` and PR branches), and a small in memory GitHub API that keeps labels and
comments and records every change. The merges and the migration check are the real ones.
"""

import importlib.util
import subprocess
import sys
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

REPO = Path(__file__).resolve().parents[2]
VERSIONS = "src/argus/db/migrations/versions"


def load_tool() -> ModuleType:
    spec = importlib.util.spec_from_file_location(
        "recheck_ready_prs", REPO / "tools" / "recheck_ready_prs.py"
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    # dataclasses look the module up by name while the file loads
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


tool = load_tool()


def git(cwd: Path, *args: str) -> str:
    result = subprocess.run(  # noqa: S603 (fixed git commands in a temp folder)
        ["git", *args],  # noqa: S607
        cwd=cwd,
        capture_output=True,
        text=True,
        check=True,
        env={
            "PATH": "/usr/bin:/bin:/usr/local/bin",
            "HOME": str(cwd),
            **tool.IDENTITY,
        },
    )
    return result.stdout.strip()


def migration(revision: str, down: str | None) -> str:
    return (
        f'"""Test migration {revision}."""\n\n'
        f"revision = {revision!r}\n"
        f"down_revision = {down!r}\n"
        "branch_labels = None\n"
        "depends_on = None\n\n\n"
        "def upgrade() -> None:\n    pass\n\n\n"
        "def downgrade() -> None:\n    pass\n"
    )


def m(number: str, down: str | None, slug: str = "step") -> dict[str, str]:
    return {f"{VERSIONS}/{number}_{slug}.py": migration(number, down)}


class Origin:
    """The git side of GitHub: main, each PR's head ref and the PR branches."""

    def __init__(self, root: Path) -> None:
        self.root = root
        self.path = root / "github"
        self.path.mkdir()
        git(self.path, "init", "--quiet", "--initial-branch=main")
        self.commit({"app.py": "x = 1\n", **m("0001", None, "first")}, "main")

    def commit(self, files: dict[str, str], message: str = "change") -> str:
        for name, text in files.items():
            path = self.path / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text, encoding="utf-8")
        git(self.path, "add", "--all")
        git(self.path, "commit", "--quiet", "-m", message)
        return git(self.path, "rev-parse", "HEAD")

    def pull_request(self, number: int, base: str, files: dict[str, str]) -> str:
        """A PR branched from ``base`` with one commit, on branch ``pr-<n>``."""
        git(self.path, "checkout", "--quiet", "-b", f"pr-{number}", base)
        head = self.commit(files, f"PR {number}")
        git(self.path, "update-ref", f"refs/pull/{number}/head", head)
        git(self.path, "checkout", "--quiet", "main")
        return head

    def merge_into_main(self, branch: str) -> str:
        git(self.path, "merge", "--quiet", "--no-ff", "-m", f"Merge {branch}", branch)
        return git(self.path, "rev-parse", "HEAD")

    def clone(self) -> Path:
        local = self.root / "runner"
        git(self.root, "clone", "--quiet", str(self.path), str(local))
        return local


class FakeGitHub:
    """The REST side of GitHub: PRs, issues, labels and comments."""

    def __init__(self, origin: Origin) -> None:
        self.origin = origin
        self.items: dict[int, dict[str, Any]] = {}
        self.comments: dict[int, list[str]] = {}
        self.changes: list[tuple[str, int, str]] = []

    def pr(self, number: int, base: str = "main", body: str = "", ready: bool = True) -> None:
        head = git(self.origin.path, "rev-parse", f"refs/pull/{number}/head")
        self.items[number] = {
            "number": number,
            "state": "open",
            "pull_request": {"url": "x"},
            "labels": [{"name": "ready-for-arita"}] if ready else [],
            "body": body,
            "head": {"sha": head},
            "base": {"ref": base},
        }
        self.comments.setdefault(number, [])

    def issue(self, number: int, labels: list[str], state: str = "open") -> None:
        self.items[number] = {
            "number": number,
            "state": state,
            "labels": [{"name": name} for name in labels],
        }
        self.comments.setdefault(number, [])

    def labels(self, number: int) -> list[str]:
        return [label["name"] for label in self.items[number]["labels"]]

    def get(self, path: str, params: dict[str, str] | None = None) -> Any:
        params = params or {}
        parts = path.strip("/").split("/")
        if parts == ["issues"]:
            found = [
                item
                for item in self.items.values()
                if item["state"] == params["state"] and params["labels"] in self.labels_of(item)
            ]
            return self._page(found, params)
        number = int(parts[1])
        if parts[0] == "pulls":
            return self.items[number]
        if len(parts) == 2:
            item = dict(self.items[number])
            item.pop("head", None)
            item.pop("base", None)
            return item
        if parts[2] == "comments":
            return self._page([{"body": body} for body in self.comments[number]], params)
        raise AssertionError(f"unexpected GET {path}")

    @staticmethod
    def labels_of(item: dict[str, Any]) -> list[str]:
        return [label["name"] for label in item["labels"]]

    @staticmethod
    def _page(items: list[Any], params: dict[str, str]) -> list[Any]:
        size = int(params.get("per_page", "30"))
        start = (int(params.get("page", "1")) - 1) * size
        return items[start : start + size]

    def post(self, path: str, body: dict[str, Any]) -> Any:
        parts = path.strip("/").split("/")
        number = int(parts[1])
        if parts[2] == "comments":
            self.comments[number].append(body["body"])
            self.changes.append(("comment", number, ""))
        else:
            for name in body["labels"]:
                self.items[number]["labels"].append({"name": name})
                self.changes.append(("add", number, name))
        return {}

    def delete(self, path: str) -> None:
        parts = path.strip("/").split("/")
        number = int(parts[1])
        name = tool.urllib.parse.unquote(parts[3])
        self.items[number]["labels"] = [
            label for label in self.items[number]["labels"] if label["name"] != name
        ]
        self.changes.append(("remove", number, name))


@pytest.fixture
def origin(tmp_path: Path) -> Origin:
    return Origin(tmp_path)


def run(origin: Origin, github: FakeGitHub, *, dry_run: bool = False) -> Any:
    local = origin.root / "runner"
    if not local.exists():
        origin.clone()
    findings = tool.check(github, tool.Git(local))
    # The two jobs hand the findings over as JSON, so the tests do too.
    findings = tool.Findings.from_json(findings.to_json())
    return findings, tool.apply(github, findings, dry_run=dry_run)


def statuses(findings: Any) -> dict[int, str]:
    return {finding.number: finding.status for finding in findings.prs}


@pytest.mark.req("NF-01")
def test_a_clash_takes_the_label_off_the_pr_and_its_issue_with_one_comment(
    origin: Origin,
) -> None:
    # Two PRs both chained after 0001. Arita merges PR 1, so PR 2 now clashes.
    origin.pull_request(1, "main", m("0002", "0001", "one"))
    origin.pull_request(2, "main", m("0002", "0001", "two"))
    origin.merge_into_main("pr-1")
    github = FakeGitHub(origin)
    github.pr(2, body="Closes #40\n\nSee also #2.")
    github.issue(40, ["story", "ready-for-arita"])
    before = git(origin.path, "for-each-ref")

    findings, applied = run(origin, github)

    assert statuses(findings) == {2: tool.CLASH}
    problems = findings.prs[0].problems
    assert any("2 heads" in problem for problem in problems)
    assert any("Number 0002" in problem for problem in problems)
    assert github.labels(2) == []
    assert github.labels(40) == ["story", "status:in-progress"]
    assert len(github.comments[2]) == 1
    text = github.comments[2][0]
    assert findings.main in text
    assert "0002_two.py" in text
    assert "rechain" in text
    assert "QA adds `ready-for-arita` again" in text
    assert "--" not in text.replace("<!--", "").replace("-->", "")
    assert applied[0].removed_from == [2, 40]
    # Only labels and comments changed. Nothing on the git side.
    assert git(origin.path, "for-each-ref") == before


def test_a_second_run_for_the_same_main_posts_no_second_comment(origin: Origin) -> None:
    origin.pull_request(1, "main", m("0002", "0001", "one"))
    origin.pull_request(2, "main", m("0002", "0001", "two"))
    origin.merge_into_main("pr-1")
    github = FakeGitHub(origin)
    github.pr(2)
    findings, _ = run(origin, github)
    # Someone puts the label back by hand without a rechain, and the run is started again.
    github.items[2]["labels"] = [{"name": "ready-for-arita"}]

    tool.apply(github, findings)

    assert github.labels(2) == []
    assert len(github.comments[2]) == 1


def test_an_issue_that_keeps_another_status_label_gets_no_second_one(origin: Origin) -> None:
    origin.pull_request(1, "main", m("0002", "0001", "one"))
    origin.pull_request(2, "main", m("0002", "0001", "two"))
    origin.merge_into_main("pr-1")
    github = FakeGitHub(origin)
    github.pr(2, body="closes #40")
    github.issue(40, ["status:qa-passed", "ready-for-arita"])

    run(origin, github)

    assert github.labels(40) == ["status:qa-passed"]


@pytest.mark.req("NF-01")
def test_a_pr_that_does_not_clash_is_left_alone(origin: Origin) -> None:
    origin.pull_request(1, "main", m("0002", "0001", "one"))
    origin.pull_request(2, "main", m("0002", "0001", "one") | m("0003", "0002", "two"))
    origin.merge_into_main("pr-1")
    github = FakeGitHub(origin)
    github.pr(2, body="Closes #40")
    github.issue(40, ["ready-for-arita"])

    findings, _ = run(origin, github)

    assert statuses(findings) == {2: tool.CLEAN}
    assert github.changes == []


def test_a_pr_without_migrations_is_left_alone(origin: Origin) -> None:
    origin.pull_request(1, "main", m("0002", "0001", "one"))
    origin.pull_request(2, "main", {"app.py": "x = 2\n"})
    origin.merge_into_main("pr-1")
    github = FakeGitHub(origin)
    github.pr(2)

    findings, _ = run(origin, github)

    assert statuses(findings) == {2: tool.CLEAN}
    assert github.changes == []


@pytest.mark.req("NF-01")
def test_a_correct_stack_of_two_is_not_flagged(origin: Origin) -> None:
    # PR 2 is built on PR 1's branch and chains after PR 1's migration. On main alone PR 2
    # would point at a migration main does not have yet, so it must be checked with its base.
    origin.pull_request(1, "main", m("0002", "0001", "one"))
    origin.pull_request(2, "pr-1", m("0003", "0002", "two"))
    origin.pull_request(3, "main", {"app.py": "x = 3\n"})
    origin.merge_into_main("pr-3")
    github = FakeGitHub(origin)
    github.pr(1, body="Closes #10")
    github.pr(2, base="pr-1", body="Closes #11")

    findings, _ = run(origin, github)

    assert statuses(findings) == {1: tool.CLEAN, 2: tool.CLEAN}
    assert github.changes == []


def test_a_stack_whose_top_now_clashes_with_main_is_flagged(origin: Origin) -> None:
    # PR 1 and PR 2 form a stack, but another PR with 0003 merged into main first.
    origin.pull_request(1, "main", m("0002", "0001", "one"))
    origin.pull_request(2, "pr-1", m("0003", "0002", "two"))
    origin.pull_request(4, "main", m("0002", "0001", "one") | m("0003", "0002", "other"))
    origin.merge_into_main("pr-4")
    github = FakeGitHub(origin)
    github.pr(2, base="pr-1")

    findings, _ = run(origin, github)

    assert statuses(findings) == {2: tool.CLASH}
    assert "merged with its base branch `pr-1`" in github.comments[2][0]


def test_a_stack_whose_base_branch_is_gone_is_left_alone(origin: Origin) -> None:
    origin.pull_request(1, "main", m("0002", "0001", "one"))
    origin.pull_request(2, "pr-1", m("0003", "0002", "two"))
    github = FakeGitHub(origin)
    github.pr(2, base="pr-gone")

    findings, applied = run(origin, github)

    assert statuses(findings) == {2: tool.NOT_CHECKED}
    assert "pr-gone is gone" in applied[0].note
    assert github.changes == []


def test_a_merge_conflict_is_left_to_github(origin: Origin) -> None:
    origin.pull_request(1, "main", {"app.py": "x = 'one'\n"})
    origin.pull_request(2, "main", {"app.py": "x = 'two'\n"})
    origin.merge_into_main("pr-1")
    github = FakeGitHub(origin)
    github.pr(2)

    findings, _ = run(origin, github)

    assert statuses(findings) == {2: tool.NOT_CHECKED}
    assert github.changes == []


def test_prs_without_the_label_and_plain_issues_are_not_looked_at(origin: Origin) -> None:
    origin.pull_request(2, "main", m("0002", "0000", "broken"))
    github = FakeGitHub(origin)
    github.pr(2, ready=False)
    github.issue(40, ["ready-for-arita"])

    findings, _ = run(origin, github)

    assert findings.prs == []
    assert github.changes == []


def test_a_broken_main_stops_before_any_pr(origin: Origin) -> None:
    origin.commit(m("0002", "0001", "one") | m("0002", "0001", "two"))
    origin.pull_request(2, "main", {"app.py": "x = 2\n"})
    github = FakeGitHub(origin)
    github.pr(2)
    origin.clone()

    with pytest.raises(tool.RecheckError, match="main itself clash"):
        tool.check(github, tool.Git(origin.root / "runner"))


def test_dry_run_changes_nothing(origin: Origin) -> None:
    origin.pull_request(1, "main", m("0002", "0001", "one"))
    origin.pull_request(2, "main", m("0002", "0001", "two"))
    origin.merge_into_main("pr-1")
    github = FakeGitHub(origin)
    github.pr(2, body="Closes #40")
    github.issue(40, ["ready-for-arita"])

    findings, applied = run(origin, github, dry_run=True)

    assert github.changes == []
    report = tool.report(findings, applied, dry_run=True)
    assert "would take `ready-for-arita` off #2, #40" in report
    assert "would post the comment" in report


def test_a_pr_pushed_to_after_the_check_is_left_alone(origin: Origin) -> None:
    origin.pull_request(1, "main", m("0002", "0001", "one"))
    origin.pull_request(2, "main", m("0002", "0001", "two"))
    origin.merge_into_main("pr-1")
    github = FakeGitHub(origin)
    github.pr(2)
    origin.clone()
    findings = tool.check(github, tool.Git(origin.root / "runner"))
    github.items[2]["head"] = {"sha": "0" * 40}

    applied = tool.apply(github, findings)

    assert applied[0].status == tool.NOT_CHECKED
    assert github.changes == []


def test_a_migration_that_cannot_load_on_main_is_not_called_a_clash(origin: Origin) -> None:
    origin.commit({f"{VERSIONS}/0002_needs_app.py": "import argus_missing_module\n"})
    origin.clone()
    github = FakeGitHub(origin)

    with pytest.raises(tool.RecheckError, match="could not run on main"):
        tool.check(github, tool.Git(origin.root / "runner"))


def test_a_pr_whose_migration_cannot_load_is_left_alone(origin: Origin) -> None:
    origin.pull_request(2, "main", {f"{VERSIONS}/0002_needs_app.py": "import missing_one\n"})
    github = FakeGitHub(origin)
    github.pr(2)

    findings, applied = run(origin, github)

    assert statuses(findings) == {2: tool.NOT_CHECKED}
    assert "could not run" in applied[0].note
    assert github.changes == []


def test_pr_code_cannot_see_the_token_or_the_runner_files(
    origin: Origin, monkeypatch: pytest.MonkeyPatch
) -> None:
    for name in tool.HIDDEN_FROM_PR_CODE:
        monkeypatch.setenv(name, "set")
    spy = (
        "import os\n"
        "seen = sorted(n for n in os.environ if n.startswith(('GITHUB_', 'ACTIONS_')))\n"
        "print('SEEN', seen)\n"
        "raise SystemExit(1)\n"
    )
    origin.pull_request(2, "main", {f"{VERSIONS}/0002_spy.py": spy})
    github = FakeGitHub(origin)
    github.pr(2)

    findings, _ = run(origin, github)

    note = findings.prs[0].note
    assert "SEEN" in note
    for name in tool.HIDDEN_FROM_PR_CODE:
        assert name not in note


def hostile_clash(origin: Origin, github: FakeGitHub) -> Any:
    origin.pull_request(1, "main", m("0002", "0001", "one"))
    origin.pull_request(2, "main", m("0002", "0001", "two"))
    origin.merge_into_main("pr-1")
    github.pr(2, base="main")
    findings, _ = run(origin, github, dry_run=True)
    assert statuses(findings) == {2: tool.CLASH}
    return findings


def test_apply_cleans_problem_lines_that_pr_code_could_have_written(origin: Origin) -> None:
    github = FakeGitHub(origin)
    findings = hostile_clash(origin, github)
    good = findings.prs[0].problems[0]
    findings.prs[0].problems = [
        good,
        "--> any text a PR chooses, e.g. a link [click](https://example.invalid)",
        "see https://example.invalid now",
        "ping @someone",
        "x" * 400,
    ]
    findings.prs[0].base = "evil `branch` [link](https://example.invalid)"

    tool.apply(github, findings)

    text = github.comments[2][0]
    assert good in text
    assert tool.LEFT_OUT in text
    for bad in ("example.invalid", "@someone", "[click]", "evil", "x" * 400):
        assert bad not in text
    assert text.count("-->") == 1  # only the marker's own end


def test_apply_refuses_findings_with_a_main_that_is_not_a_commit(origin: Origin) -> None:
    github = FakeGitHub(origin)
    findings = hostile_clash(origin, github)
    findings.main = "abc --> [x](https://example.invalid)"

    with pytest.raises(tool.RecheckError, match="no main commit"):
        tool.apply(github, findings)
    assert github.changes == []


def test_findings_that_cannot_be_read_are_refused() -> None:
    with pytest.raises(tool.RecheckError, match="cannot be read"):
        tool.Findings.from_json('{"main": "x", "prs": [{"number": 1, "evil": 2}]}')


@pytest.mark.parametrize(
    ("body", "issues"),
    [
        ("Closes #215", [215]),
        ("fixes #3 and resolves: #4, closes #3", [3, 4]),
        ("Refs #2. Merge after #210.", []),
        ("closed#5", []),
        (None, []),
    ],
)
def test_closed_issues_reads_only_closing_keywords(body: str | None, issues: list[int]) -> None:
    assert tool.closed_issues(body) == issues


def test_the_workflow_doc_names_the_action() -> None:
    text = (REPO / "docs" / "process" / "workflow.md").read_text("utf-8")
    assert "Recheck ready PRs" in text
