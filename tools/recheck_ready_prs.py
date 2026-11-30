"""Take ``ready-for-arita`` off a PR whose migrations clash with the new main (issue #215).

    python tools/recheck_ready_prs.py check --findings findings.json
    python tools/recheck_ready_prs.py apply findings.json [--dry-run]

A green "Migration chain" check on a PR is only as fresh as the main it ran against. When Arita
merges several PRs in a row, a PR further down the list can still carry ``ready-for-arita``
while its migration now clashes with main (Sprint 5 retro, 26 Nov). The workflow
``.github/workflows/recheck-ready-prs.yml`` runs this script every time main moves.

``check`` only reads. It lists the open PRs with ``ready-for-arita`` and, for each one, builds
in local git objects the commit Arita's merge would make: the new main, merged with the PR's
base branch when the PR is built on another open PR's branch, merged with the PR's head. It
runs ``tools/check_migrations.py`` on the migrations of that commit, the same rule as the CI
step "Migration chain", and writes one finding per PR to a JSON file. It never checks out the
PR, never pushes and never changes anything on GitHub. If main itself already clashes, it
stops before looking at any PR, because then every PR would look wrong.

``apply`` only changes labels and comments. For each PR that clashes it removes
``ready-for-arita`` from the PR and from the issue the PR closes, puts ``status:in-progress``
on that issue when it then has no status label (an open issue carries exactly one), and posts
one comment on the PR. The comment carries a hidden marker with the main commit, so a second
run for the same main does not post it again. A PR that does not clash, or that changed since
the check, is left alone.

The two modes run in two jobs, so the job that reads PR migration files (Alembic imports them)
has no token that can write, and the job that can write never runs PR code.

The script reads ``GITHUB_TOKEN`` and ``GITHUB_REPOSITORY`` from the environment, uses the
GitHub REST API only and needs nothing but the standard library and git. The check itself needs
Alembic, like ``tools/check_migrations.py``.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import tempfile
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Iterable
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Protocol

TOOLS = Path(__file__).resolve().parent
LABEL = "ready-for-arita"
IN_PROGRESS = "status:in-progress"
STATUS_LABELS = (
    "status:ready",
    "status:in-progress",
    "status:in-review",
    "status:qa-passed",
    LABEL,
)
MAIN = "main"
MIGRATIONS = "src/argus/db/migrations"
REF_PREFIX = "refs/recheck"
API = "https://api.github.com"
MARKER_PREFIX = "<!-- argus-recheck-ready-prs main="
# The words GitHub reads as "this PR closes that issue", followed by the issue number.
CLOSES = re.compile(r"\b(?:close[sd]?|fix(?:e[sd])?|resolve[sd]?)\s*:?\s+#(\d+)\b", re.IGNORECASE)
# The synthetic merge commits only live in the runner's local repository, but git wants a name.
IDENTITY = {
    "GIT_AUTHOR_NAME": "ready PR recheck",
    "GIT_AUTHOR_EMAIL": "recheck@localhost",
    "GIT_COMMITTER_NAME": "ready PR recheck",
    "GIT_COMMITTER_EMAIL": "recheck@localhost",
}

CLASH = "clash"
CLEAN = "clean"
NOT_CHECKED = "not checked"


class RecheckError(Exception):
    """Something the script cannot carry on from."""


class GitHub(Protocol):
    def get(self, path: str, params: dict[str, str] | None = None) -> Any: ...

    def post(self, path: str, body: dict[str, Any]) -> Any: ...

    def delete(self, path: str) -> None: ...


class RestGitHub:
    """The few REST calls the script needs, with the built in token of the workflow run."""

    def __init__(self, token: str, repository: str, api: str = API) -> None:
        self.token = token
        self.base = f"{api}/repos/{repository}"

    def _call(self, method: str, path: str, body: dict[str, Any] | None = None) -> Any:
        data = json.dumps(body).encode() if body is not None else None
        request = urllib.request.Request(  # noqa: S310 (fixed https URL of the GitHub API)
            self.base + path,
            data=data,
            method=method,
            headers={
                "Accept": "application/vnd.github+json",
                "Authorization": f"Bearer {self.token}",
                "X-GitHub-Api-Version": "2022-11-28",
                "User-Agent": "argus-recheck-ready-prs",
            },
        )
        try:
            with urllib.request.urlopen(request, timeout=30) as response:  # noqa: S310
                text = response.read().decode()
        except urllib.error.HTTPError as error:
            if method == "DELETE" and error.code == 404:
                # The label is already gone, for example because someone took it off by hand.
                return None
            raise RecheckError(f"{method} {path} failed with HTTP {error.code}") from error
        return json.loads(text) if text else None

    def get(self, path: str, params: dict[str, str] | None = None) -> Any:
        if params:
            path = f"{path}?{urllib.parse.urlencode(params)}"
        return self._call("GET", path)

    def post(self, path: str, body: dict[str, Any]) -> Any:
        return self._call("POST", path, body)

    def delete(self, path: str) -> None:
        self._call("DELETE", path)


def pages(github: GitHub, path: str, params: dict[str, str]) -> Iterable[dict[str, Any]]:
    page = 1
    while True:
        items = github.get(path, {**params, "per_page": "100", "page": str(page)})
        yield from items
        if len(items) < 100:
            return
        page += 1


def label_names(item: dict[str, Any]) -> list[str]:
    return [label["name"] for label in item.get("labels", [])]


def label_path(number: int, label: str) -> str:
    return f"/issues/{number}/labels/{urllib.parse.quote(label, safe='')}"


def ready_prs(github: GitHub) -> list[int]:
    """The open PRs that carry ``ready-for-arita`` right now, lowest number first."""
    items = pages(github, "/issues", {"state": "open", "labels": LABEL})
    return sorted(item["number"] for item in items if "pull_request" in item)


def closed_issues(body: str | None) -> list[int]:
    """The issues a PR description closes with a closing keyword, in order, no repeats."""
    found: list[int] = []
    for match in CLOSES.finditer(body or ""):
        number = int(match.group(1))
        if number not in found:
            found.append(number)
    return found


# ---------------------------------------------------------------- check: git, read only


class Git:
    """Builds Arita's merge in git objects only. No worktree, no checkout, no push."""

    def __init__(self, repo: Path, remote: str = "origin") -> None:
        self.repo = repo
        self.remote = remote

    def run(self, *args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
        result = subprocess.run(  # noqa: S603 (fixed git commands, no shell)
            ["git", *args],  # noqa: S607 (git from the runner's PATH)
            cwd=self.repo,
            capture_output=True,
            text=True,
            env={**os.environ, **IDENTITY},
            check=False,
        )
        if check and result.returncode != 0:
            raise RecheckError(f"git {' '.join(args)} failed: {result.stderr.strip()}")
        return result

    def fetch(self, remote_ref: str, local_ref: str) -> str | None:
        """Fetch one ref into a local one and return its commit, or None when it is missing."""
        result = self.run(
            "fetch", "--quiet", "--no-tags", self.remote, f"+{remote_ref}:{local_ref}", check=False
        )
        if result.returncode != 0:
            return None
        return self.run("rev-parse", local_ref).stdout.strip()

    def merge(self, ours: str, theirs: str) -> str | None:
        """The merge commit of the two, the way "Create a merge commit" makes it, or None."""
        result = self.run("merge-tree", "--write-tree", ours, theirs, check=False)
        if result.returncode == 1:
            return None
        if result.returncode != 0:
            raise RecheckError(f"git merge-tree failed: {result.stderr.strip()}")
        tree = result.stdout.splitlines()[0].strip()
        commit = self.run(
            "commit-tree", tree, "-p", ours, "-p", theirs, "-m", "recheck merge"
        ).stdout.strip()
        return commit

    def write_migrations(self, commit: str, target: Path) -> Path:
        """Copy the migration files of a commit into ``target`` and return that folder."""
        folder = target / "migrations"
        (folder / "versions").mkdir(parents=True)
        listing = self.run("ls-tree", "-r", "--name-only", commit, "--", f"{MIGRATIONS}/versions")
        for name in listing.stdout.splitlines():
            if not name.endswith(".py"):
                continue
            text = self.run("show", f"{commit}:{name}").stdout
            (folder / "versions" / Path(name).name).write_text(text, encoding="utf-8")
        return folder


def migration_problems(git: Git, commit: str) -> list[str]:
    """What ``tools/check_migrations.py`` says about the migrations of a commit."""
    with tempfile.TemporaryDirectory(prefix="recheck-") as temp:
        folder = git.write_migrations(commit, Path(temp))
        # Alembic imports the migration files, so the check runs without the token.
        env = {key: value for key, value in os.environ.items() if key != "GITHUB_TOKEN"}
        result = subprocess.run(  # noqa: S603 (our own check, no shell)
            [sys.executable, str(TOOLS / "check_migrations.py"), str(folder)],
            capture_output=True,
            text=True,
            env=env,
            check=False,
        )
    if result.returncode == 0:
        return []
    prefix = "Migration clash: "
    lines = [line.strip() for line in result.stdout.splitlines()]
    found = [line.removeprefix(prefix) for line in lines if line.startswith(prefix)]
    if found:
        return found
    # Not a clash the check names, for example an error. Keep its words, without the temp path.
    other = [line.replace(temp, "") for line in (result.stdout + result.stderr).splitlines()]
    return [line for line in other if line.strip()][-3:] or ["The migration check failed."]


@dataclass
class Finding:
    number: int
    head: str = ""
    base: str = MAIN
    status: str = NOT_CHECKED
    problems: list[str] = field(default_factory=list)
    note: str = ""


@dataclass
class Findings:
    main: str
    prs: list[Finding] = field(default_factory=list)

    def to_json(self) -> str:
        return json.dumps(asdict(self), separators=(",", ":"))

    @classmethod
    def from_json(cls, text: str) -> Findings:
        data = json.loads(text)
        return cls(data["main"], [Finding(**item) for item in data["prs"]])


def check_pr(github: GitHub, git: Git, main: str, number: int) -> Finding:
    pr = github.get(f"/pulls/{number}")
    finding = Finding(number, head=pr["head"]["sha"], base=pr["base"]["ref"])
    head = git.fetch(f"refs/pull/{number}/head", f"{REF_PREFIX}/pr-{number}")
    if head is None:
        finding.note = "could not fetch the PR's head"
        return finding
    finding.head = head
    target = main
    if finding.base != MAIN:
        base = git.fetch(f"refs/heads/{finding.base}", f"{REF_PREFIX}/base-{number}")
        if base is None:
            finding.note = f"its base branch {finding.base} is gone"
            return finding
        stacked = git.merge(main, base)
        if stacked is None:
            finding.note = f"its base branch {finding.base} has a merge conflict with main"
            return finding
        target = stacked
    merged = git.merge(target, head)
    if merged is None:
        finding.note = "it has a merge conflict, GitHub shows that on the PR"
        return finding
    finding.problems = migration_problems(git, merged)
    finding.status = CLASH if finding.problems else CLEAN
    return finding


def check(github: GitHub, git: Git) -> Findings:
    main = git.fetch(f"refs/heads/{MAIN}", f"{REF_PREFIX}/main")
    if main is None:
        raise RecheckError("Could not fetch main.")
    broken = migration_problems(git, main)
    if broken:
        raise RecheckError(
            "The migrations on main itself clash, so no PR was checked: " + "; ".join(broken)
        )
    findings = Findings(main)
    for number in ready_prs(github):
        findings.prs.append(check_pr(github, git, main, number))
    return findings


# ---------------------------------------------------------- apply: labels and comments only


def marker(main: str) -> str:
    return f"{MARKER_PREFIX}{main} -->"


def comment(finding: Finding, main: str) -> str:
    where = f"main at `{main[:7]}`"
    if finding.base != MAIN:
        where += f" merged with its base branch `{finding.base}`"
    clashes = "\n".join(f"- {problem}" for problem in finding.problems)
    return (
        f"{marker(main)}\n"
        f"Main moved, and this PR's migrations now clash with it. I merged this PR on top of "
        f"{where}, the way Arita will merge it, and `tools/check_migrations.py` found:\n\n"
        f"{clashes}\n\n"
        f"So I took `{LABEL}` off this PR and off the issue it closes, and it has left Arita's "
        f'"Ready for Arita" view.\n\n'
        "**What to do:** the author rechains the migration (next free number, `down_revision` "
        "on the highest migration in main or in the PR below it) and updates the branch from "
        "main. After a short re-check on the new head, QA adds "
        f"`{LABEL}` again, or the reviewer on a docs PR.\n\n"
        "_Posted by the workflow Recheck ready PRs (#215)._"
    )


@dataclass
class Applied:
    number: int
    status: str
    removed_from: list[int] = field(default_factory=list)
    moved_to_in_progress: list[int] = field(default_factory=list)
    commented: bool = False
    note: str = ""


def already_posted(github: GitHub, number: int, main: str) -> bool:
    wanted = marker(main)
    return any(
        wanted in (item.get("body") or "")
        for item in pages(github, f"/issues/{number}/comments", {})
    )


def apply_one(github: GitHub, finding: Finding, main: str, *, dry_run: bool) -> Applied:
    applied = Applied(finding.number, finding.status, note=finding.note)
    if finding.status != CLASH:
        return applied
    pr = github.get(f"/pulls/{finding.number}")
    if pr.get("state") != "open" or pr["head"]["sha"] != finding.head:
        applied.status = NOT_CHECKED
        applied.note = "changed since the check, left alone"
        return applied
    if LABEL in label_names(pr):
        applied.removed_from.append(finding.number)
    for number in closed_issues(pr.get("body")):
        issue = github.get(f"/issues/{number}")
        names = label_names(issue)
        if "pull_request" in issue or issue.get("state") != "open" or LABEL not in names:
            continue
        applied.removed_from.append(number)
        if not any(name in names for name in STATUS_LABELS if name != LABEL):
            applied.moved_to_in_progress.append(number)
    applied.commented = not already_posted(github, finding.number, main)
    if dry_run:
        return applied
    for number in applied.removed_from:
        github.delete(label_path(number, LABEL))
    for number in applied.moved_to_in_progress:
        github.post(f"/issues/{number}/labels", {"labels": [IN_PROGRESS]})
    if applied.commented:
        github.post(f"/issues/{finding.number}/comments", {"body": comment(finding, main)})
    return applied


def apply(github: GitHub, findings: Findings, *, dry_run: bool = False) -> list[Applied]:
    return [apply_one(github, finding, findings.main, dry_run=dry_run) for finding in findings.prs]


def report(findings: Findings, applied: list[Applied], *, dry_run: bool) -> str:
    lines = [f"## Ready PRs checked against main `{findings.main[:7]}`", ""]
    if not applied:
        lines.append(f"No open PR has `{LABEL}`.")
    verb = "would take" if dry_run else "took"
    for item in applied:
        if item.status == CLEAN:
            lines.append(f"- #{item.number}: no clash, left alone.")
        elif item.status == CLASH:
            where = ", ".join(f"#{n}" for n in item.removed_from) or "nowhere, it was already off"
            text = f"- #{item.number}: migration clash, {verb} `{LABEL}` off {where}"
            if item.moved_to_in_progress:
                moved = ", ".join(f"#{n}" for n in item.moved_to_in_progress)
                text += f", `{IN_PROGRESS}` on {moved}"
            text += ", posted the comment." if item.commented else ", comment was already there."
            lines.append(text)
        else:
            lines.append(f"- #{item.number}: not checked ({item.note}), left alone.")
    return "\n".join(lines) + "\n"


def github_from_env() -> RestGitHub:
    token = os.environ.get("GITHUB_TOKEN", "")
    repository = os.environ.get("GITHUB_REPOSITORY", "")
    if not token or not repository:
        raise RecheckError("GITHUB_TOKEN and GITHUB_REPOSITORY must be set.")
    return RestGitHub(token, repository)


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    modes = parser.add_subparsers(dest="mode", required=True)
    read = modes.add_parser("check", help="check every ready PR on top of main, change nothing")
    read.add_argument("--findings", type=Path, required=True, help="where to write the result")
    write = modes.add_parser("apply", help="take the label off the PRs that clash")
    write.add_argument("findings", type=Path)
    write.add_argument("--dry-run", action="store_true", help="only print what would change")
    args = parser.parse_args(argv)

    try:
        github = github_from_env()
        if args.mode == "check":
            findings = check(github, Git(Path.cwd()))
            args.findings.write_text(findings.to_json(), encoding="utf-8")
            for finding in findings.prs:
                print(f"#{finding.number}: {finding.status} {finding.note}".rstrip())
            return 0
        findings = Findings.from_json(args.findings.read_text(encoding="utf-8"))
        text = report(findings, apply(github, findings, dry_run=args.dry_run), dry_run=args.dry_run)
    except RecheckError as error:
        print(error, file=sys.stderr)
        return 1
    print(text)
    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary:
        with open(summary, "a", encoding="utf-8") as handle:
            handle.write(text)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
