"""The rules check on the deploy and preview workflows (tools/check_pipeline.py, #81).

The real workflows must pass. Each broken copy below must fail, so the check can be trusted.
"""

import importlib.util
import shutil
from collections.abc import Callable
from pathlib import Path
from types import ModuleType

import pytest

REPO = Path(__file__).resolve().parents[2]


def load_check() -> ModuleType:
    spec = importlib.util.spec_from_file_location(
        "check_pipeline", REPO / "tools" / "check_pipeline.py"
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


check_pipeline = load_check()


def copy_repo(tmp_path: Path) -> Path:
    for relative in (
        ".github/workflows/deploy.yml",
        ".github/workflows/infra-preview.yml",
        ".github/workflows/demo.yml",
        ".github/workflows/recheck-ready-prs.yml",
        "tools/deploy.py",
        "tools/recheck_ready_prs.py",
    ):
        target = tmp_path / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy(REPO / relative, target)
    shutil.copytree(REPO / "tools" / "azure", tmp_path / "tools" / "azure")
    return tmp_path


def edit(root: Path, relative: str, change: Callable[[str], str]) -> None:
    path = root / relative
    before = path.read_text(encoding="utf-8")
    after = change(before)
    assert after != before, "the test did not change the file"
    path.write_text(after, encoding="utf-8")


DEPLOY = ".github/workflows/deploy.yml"
PREVIEW = ".github/workflows/infra-preview.yml"
DEMO = ".github/workflows/demo.yml"


@pytest.mark.req("NF-04", "NF-06")
def test_the_real_workflows_keep_the_rules() -> None:
    assert check_pipeline.check(REPO) == []
    assert check_pipeline.main([str(REPO)]) == 0


@pytest.mark.req("NF-06")
def test_a_stored_azure_secret_fails(tmp_path: Path) -> None:
    root = copy_repo(tmp_path)
    edit(
        root,
        DEPLOY,
        lambda s: s.replace(
            "          client-id: ${{ vars.AZURE_CLIENT_ID }}\n",
            "          creds: ${{ secrets.AZURE_CREDENTIALS }}\n",
        ),
    )
    problems = check_pipeline.check(root)
    assert any("reads a GitHub secret" in p for p in problems)
    assert any("other inputs than the three IDs (extra: creds)" in p for p in problems)


def test_a_deploy_on_pull_requests_fails(tmp_path: Path) -> None:
    root = copy_repo(tmp_path)
    edit(root, DEPLOY, lambda s: s.replace("  workflow_dispatch:\n", "  pull_request:\n"))
    assert "deploy.yml may only run after CI or by hand" in check_pipeline.check(root)


def test_a_deploy_without_the_main_guard_fails(tmp_path: Path) -> None:
    root = copy_repo(tmp_path)
    edit(root, DEPLOY, lambda s: s.replace("github.ref == 'refs/heads/main' && ", ""))
    assert any("must require main" in p for p in check_pipeline.check(root))


def test_new_image_before_the_migrations_fails(tmp_path: Path) -> None:
    root = copy_repo(tmp_path)
    edit(
        root,
        DEPLOY,
        lambda s: s.replace(
            "ARGUS_APP_IMAGE: ${{ steps.current.outputs.image }}",
            "ARGUS_APP_IMAGE: ${{ steps.image.outputs.image }}",
        ),
    )
    assert any("with the running image" in p for p in check_pipeline.check(root))


def test_moving_the_migrations_after_the_release_fails(tmp_path: Path) -> None:
    root = copy_repo(tmp_path)
    edit(root, DEPLOY, lambda s: s.replace("id: migrate", "id: migrate-later"))
    assert any("in the order" in p for p in check_pipeline.check(root))


def test_carrying_on_after_a_failed_migration_fails(tmp_path: Path) -> None:
    root = copy_repo(tmp_path)
    edit(
        root,
        DEPLOY,
        lambda s: s.replace(
            "        id: migrate\n", "        id: migrate\n        continue-on-error: true\n"
        ),
    )
    assert any("may not continue on error" in p for p in check_pipeline.check(root))


@pytest.mark.req("NF-01")
def test_touching_the_retention_lock_fails(tmp_path: Path) -> None:
    root = copy_repo(tmp_path)
    edit(
        root,
        "tools/azure/apply_infra.sh",
        lambda s: s.replace(
            "    --parameters infra/main.bicepparam \\\n",
            "    --parameters infra/main.bicepparam retentionLocked=true \\\n",
        ),
    )
    assert any("the retention lock" in p for p in check_pipeline.check(root))


@pytest.mark.req("NF-04")
@pytest.mark.parametrize(
    "line",
    [
        "az keyvault secret show --vault-name kv --name wise-api-token",
        "curl https://api.wise.com/v3/profiles",
    ],
)
def test_reading_a_secret_or_calling_wise_fails(tmp_path: Path, line: str) -> None:
    root = copy_repo(tmp_path)
    edit(root, DEPLOY, lambda s: s.replace("az acr login", f"{line}\n          az acr login"))
    problems = check_pipeline.check(root)
    assert any(p.startswith("deploy.yml mentions") for p in problems)


@pytest.mark.req("NF-04")
def test_a_wise_call_in_the_deploy_helper_fails(tmp_path: Path) -> None:
    root = copy_repo(tmp_path)
    edit(
        root,
        "tools/deploy.py",
        lambda s: s.replace('APP_ROLE = "argus_app"', 'APP_ROLE = "argus_app"\nWISE = "wise"'),
    )
    assert any("tools/deploy.py mentions Wise" in p for p in check_pipeline.check(root))


@pytest.mark.parametrize(
    "line",
    [
        "az deployment group create --resource-group x --parameters infra/main.bicepparam",
        "docker push registry/argus:1",
        "alembic upgrade head",
        "az containerapp update --name x --image y",
    ],
)
def test_a_preview_that_changes_something_fails(tmp_path: Path, line: str) -> None:
    root = copy_repo(tmp_path)
    edit(
        root,
        PREVIEW,
        lambda s: s.replace(
            '        run: az bicep install --version "$BICEP_VERSION"\n',
            "        run: |\n"
            '          az bicep install --version "$BICEP_VERSION"\n'
            f"          {line}\n",
        ),
    )
    assert any(p.startswith("infra-preview.yml must not make") for p in check_pipeline.check(root))


def test_a_token_permission_without_a_sign_in_fails(tmp_path: Path) -> None:
    root = copy_repo(tmp_path)
    edit(
        root,
        PREVIEW,
        lambda s: s.replace(
            "permissions:\n  contents: read\n",
            "permissions:\n  contents: read\n  id-token: write\n",
            1,
        ),
    )
    assert any("'contents: read'" in p for p in check_pipeline.check(root))


@pytest.mark.req("NF-01")
@pytest.mark.parametrize(
    "line",
    [
        "az storage container immutability-policy delete --account-name st --container-name c",
        "az deployment group create --resource-group x --mode Complete --template-file t.json",
    ],
)
def test_getting_around_the_lock_fails(tmp_path: Path, line: str) -> None:
    root = copy_repo(tmp_path)
    edit(root, DEPLOY, lambda s: s.replace("az acr login", f"{line}\n          az acr login"))
    assert "deploy.yml mentions the locked document store" in check_pipeline.check(root)


def test_deploying_without_the_tip_of_main_check_fails(tmp_path: Path) -> None:
    root = copy_repo(tmp_path)
    edit(root, DEPLOY, lambda s: s.replace(' --main-tip "$tip"', ""))
    assert any("tip of main" in p for p in check_pipeline.check(root))


@pytest.mark.parametrize("step_id", ["release", "migrate", "smoke"])
def test_a_condition_on_a_deploy_step_fails(tmp_path: Path, step_id: str) -> None:
    root = copy_repo(tmp_path)
    edit(
        root,
        DEPLOY,
        lambda s: s.replace(
            f"        id: {step_id}\n", f"        id: {step_id}\n        if: always()\n"
        ),
    )
    assert f"deploy.yml step {step_id} may not have its own if condition" in (
        check_pipeline.check(root)
    )


@pytest.mark.req("NF-03")
def test_a_bare_alembic_call_fails(tmp_path: Path) -> None:
    root = copy_repo(tmp_path)
    edit(
        root, DEPLOY, lambda s: s.replace("python tools/deploy.py migrate", "alembic upgrade head")
    )
    problems = check_pipeline.check(root)
    assert "deploy.yml migrate step must run tools/deploy.py migrate" in problems
    assert any("keeps row data out of the log" in p for p in problems)


def test_a_firewall_rule_left_open_quietly_fails(tmp_path: Path) -> None:
    root = copy_repo(tmp_path)
    edit(
        root,
        DEPLOY,
        lambda s: s.replace(
            '--name "$RULE" --yes\n',
            '--name "$RULE" --yes \\\n            || echo "::warning::left open"\n',
        ),
    )
    assert "deploy.yml must fail when the database firewall cannot be closed" in (
        check_pipeline.check(root)
    )


def test_a_smoke_step_that_does_not_run_the_smoke_test_fails(tmp_path: Path) -> None:
    root = copy_repo(tmp_path)
    edit(
        root,
        DEPLOY,
        lambda s: s.replace(
            'run: python tools/deploy.py smoke --url "$APP_URL" --build "$COMMIT"',
            "run: echo skipped",
        ),
    )
    assert "deploy.yml smoke step must run tools/deploy.py smoke" in check_pipeline.check(root)


def test_new_stand_ins_before_the_migrations_fail(tmp_path: Path) -> None:
    root = copy_repo(tmp_path)
    edit(
        root,
        DEPLOY,
        lambda s: s.replace(
            "          ARGUS_APP_PORT: ${{ steps.current.outputs.port }}\n",
            "          ARGUS_APP_PORT: ${{ steps.current.outputs.port }}\n"
            "          ARGUS_DEMO_IMAGE: ${{ steps.image.outputs.demo_image }}\n",
        ),
    )
    assert check_pipeline.check(root) == [
        "deploy.yml must not hand the stand ins a new image before the migrations"
    ]


def test_a_release_without_the_new_stand_ins_fails(tmp_path: Path) -> None:
    root = copy_repo(tmp_path)
    edit(
        root,
        DEPLOY,
        lambda s: s.replace(
            "          ARGUS_DEMO_IMAGE: ${{ steps.image.outputs.demo_image }}\n", ""
        ),
    )
    assert check_pipeline.check(root) == [
        "deploy.yml must deploy the stand ins from the demo image it just pushed"
    ]


@pytest.mark.req("NF-04")
def test_a_demo_reset_without_the_demo_mode_check_fails(tmp_path: Path) -> None:
    root = copy_repo(tmp_path)
    edit(root, DEMO, lambda s: s.replace('grep -qx "demo=true"', 'grep -qx "demo=.*"'))
    assert check_pipeline.check(root) == [
        "demo.yml must check that the running app is in demo mode first"
    ]


@pytest.mark.req("NF-04")
def test_sending_an_email_before_the_demo_mode_check_fails(tmp_path: Path) -> None:
    root = copy_repo(tmp_path)
    send = '          tools/azure/run_job.sh "$SEED_JOB" 600 python -m argus.demo send "$EMAIL"\n'
    early = "      - name: Send early\n        run: |\n" + send
    edit(
        root,
        DEMO,
        lambda s: s.replace(
            "      - uses: actions/checkout@v4\n", early + "      - uses: actions/checkout@v4\n"
        ),
    )
    assert check_pipeline.check(root) == [
        "demo.yml must check that the running app is in demo mode first"
    ]


@pytest.mark.req("NF-04")
def test_a_chosen_email_pasted_into_the_shell_fails(tmp_path: Path) -> None:
    root = copy_repo(tmp_path)
    edit(
        root,
        DEMO,
        lambda s: s.replace('argus.demo send "$EMAIL"', "argus.demo send ${{ inputs.email }}"),
    )
    assert check_pipeline.check(root) == [
        "demo.yml must hand the chosen email to the shell through env"
    ]


@pytest.mark.req("NF-04")
def test_a_demo_workflow_that_runs_on_its_own_fails(tmp_path: Path) -> None:
    root = copy_repo(tmp_path)
    edit(
        root,
        DEMO,
        lambda s: s.replace("on:\n  workflow_dispatch:", "on:\n  push:\n  workflow_dispatch:"),
    )
    assert check_pipeline.check(root) == ["demo.yml may only run by hand"]


def test_a_demo_workflow_off_main_fails(tmp_path: Path) -> None:
    root = copy_repo(tmp_path)
    edit(root, DEMO, lambda s: s.replace("    if: github.ref == 'refs/heads/main'\n", ""))
    assert check_pipeline.check(root) == ["demo.yml job demo must run on main only"]


@pytest.mark.req("NF-06")
def test_a_demo_workflow_with_a_stored_secret_fails(tmp_path: Path) -> None:
    root = copy_repo(tmp_path)
    edit(
        root,
        DEMO,
        lambda s: s.replace(
            "          PGUSER: ${{ vars.ARGUS_DATABASE_ADMIN_NAME }}\n",
            "          PGUSER: ${{ vars.ARGUS_DATABASE_ADMIN_NAME }}\n"
            "          PGPASSWORD: ${{ secrets.DATABASE_PASSWORD }}\n",
        ),
    )
    assert check_pipeline.check(root) == [
        "demo.yml reads a GitHub secret; Azure sign in must use OpenID Connect"
    ]


@pytest.mark.parametrize(
    ("line", "problem"),
    [
        ("          alembic upgrade head\n", "its own SQL or migrations"),
        ('          psql --command "delete from audit_event"\n', "its own SQL or migrations"),
        ("          docker push somewhere/argus:latest\n", "an image push"),
        ("          tools/azure/apply_infra.sh demo\n", "a deployment"),
    ],
)
def test_a_demo_workflow_that_does_more_than_seed_and_reset_fails(
    tmp_path: Path, line: str, problem: str
) -> None:
    root = copy_repo(tmp_path)
    edit(
        root,
        DEMO,
        lambda s: s.replace(
            "          python -m argus.demo reset\n",
            "          python -m argus.demo reset\n" + line,
        ),
    )
    assert check_pipeline.check(root) == [f"demo.yml must not make {problem}"]


@pytest.mark.req("NF-04")
def test_a_wise_call_in_the_demo_workflow_fails(tmp_path: Path) -> None:
    root = copy_repo(tmp_path)
    edit(
        root,
        DEMO,
        lambda s: s.replace(
            "          python -m argus.demo reset\n",
            "          python -m argus.demo reset\n          curl https://api.wise.com/v1/me\n",
        ),
    )
    assert check_pipeline.check(root) == ["demo.yml mentions Wise"]


@pytest.mark.req("NF-04")
@pytest.mark.parametrize(
    ("old", "new"),
    [
        (
            "          ARGUS_DEMO: ${{ steps.target.outputs.demo }}\n",
            '          ARGUS_DEMO: "true"\n',
        ),
        (
            "          python -m argus.demo reset\n",
            "          ARGUS_DEMO=true python -m argus.demo reset\n",
        ),
    ],
)
def test_a_demo_reset_with_demo_mode_written_in_fails(tmp_path: Path, old: str, new: str) -> None:
    root = copy_repo(tmp_path)
    edit(root, DEMO, lambda s: s.replace(old, new))
    assert check_pipeline.check(root) == [
        "demo.yml must hand the reset the running app's own ARGUS_DEMO, so the reset checks "
        "demo mode again"
    ]


def test_a_demo_workflow_in_the_deploy_queue_fails(tmp_path: Path) -> None:
    root = copy_repo(tmp_path)
    edit(root, DEMO, lambda s: s.replace("group: demo-production", "group: deploy-production"))
    assert check_pipeline.check(root) == [
        "demo.yml needs a concurrency group of its own, not the deploy's"
    ]


def test_a_demo_reset_that_splits_a_tsv_list_fails(tmp_path: Path) -> None:
    root = copy_repo(tmp_path)
    edit(
        root,
        DEMO,
        lambda s: s.replace(
            "--query principalId --output tsv",
            "--query '[name, principalId]' --output tsv",
        ),
    )
    assert "demo.yml must read the app identity's object ID with --query principalId" in (
        check_pipeline.check(root)
    )


FILTER_LINE = (
    "            | sed -E 's/[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\\.[A-Za-z]+/(address hidden)/g' \\\n"
)


def without_filter(text: str) -> str:
    return text.replace(FILTER_LINE, "")


def filter_after_tee(text: str) -> str:
    """The filter moved behind tee, so the log already holds the address."""
    return without_filter(text).replace(
        "| tee what-if.txt", "| tee what-if.txt | sed -E 's/x/(address hidden)/g'"
    )


@pytest.mark.req("NF-03")
@pytest.mark.parametrize("change", [without_filter, filter_after_tee])
def test_a_preview_that_prints_email_addresses_fails(
    tmp_path: Path, change: Callable[[str], str]
) -> None:
    root = copy_repo(tmp_path)
    before = (root / PREVIEW).read_text(encoding="utf-8")
    edit(root, PREVIEW, change)
    assert (root / PREVIEW).read_text(encoding="utf-8") != before

    assert any("must hide email addresses" in p for p in check_pipeline.check(root))


# Email addresses of people are GitHub secrets, never variables (#167, compliance on PR 178)


@pytest.mark.req("NF-03")
@pytest.mark.parametrize("workflow", [DEPLOY, PREVIEW])
def test_an_address_read_as_a_variable_fails(tmp_path: Path, workflow: str) -> None:
    root = copy_repo(tmp_path)
    edit(
        root,
        workflow,
        lambda s: s.replace("${{ secrets.ARGUS_DIGEST_TO }}", "${{ vars.ARGUS_DIGEST_TO }}"),
    )
    assert any(
        "reads ARGUS_DIGEST_TO as a GitHub variable" in p for p in check_pipeline.check(root)
    )


@pytest.mark.req("NF-06")
def test_a_secret_that_is_no_address_fails_even_in_env(tmp_path: Path) -> None:
    root = copy_repo(tmp_path)
    edit(
        root,
        PREVIEW,
        lambda s: s.replace("${{ secrets.ARGUS_DIGEST_TO }}", "${{ secrets.WISE_API_TOKEN }}"),
    )
    assert any(
        p == "infra-preview.yml reads a GitHub secret; Azure sign in must use OpenID Connect"
        for p in check_pipeline.check(root)
    )


@pytest.mark.req("NF-03")
@pytest.mark.parametrize(
    "change",
    [
        lambda s: s.replace("Refuse email addresses stored as GitHub variables", "Check things"),
        lambda s: s.replace(" || vars.ARGUS_STATEMENT_SENDERS != ''", ""),
        lambda s: s.replace('then run Deploy again."\n          exit 1', 'then run Deploy again."'),
    ],
)
def test_a_deploy_that_does_not_refuse_addresses_as_variables_fails(
    tmp_path: Path, change: Callable[[str], str]
) -> None:
    root = copy_repo(tmp_path)
    before = (root / DEPLOY).read_text(encoding="utf-8")
    edit(root, DEPLOY, change)
    assert (root / DEPLOY).read_text(encoding="utf-8") != before

    assert any(
        "must start by refusing email addresses stored as GitHub variables" in p
        for p in check_pipeline.check(root)
    )


@pytest.mark.req("NF-06")
@pytest.mark.parametrize(
    "expression", ["${{ secrets['WISE_API_TOKEN'] }}", "${{ toJSON(secrets) }}"]
)
def test_secrets_read_any_other_way_fail(tmp_path: Path, expression: str) -> None:
    root = copy_repo(tmp_path)
    edit(
        root,
        PREVIEW,
        lambda s: s.replace("${{ secrets.ARGUS_DIGEST_TO }}", expression),
    )
    assert "infra-preview.yml reads a GitHub secret; Azure sign in must use OpenID Connect" in (
        check_pipeline.check(root)
    )


RECHECK = ".github/workflows/recheck-ready-prs.yml"
RECHECK_SCRIPT = "tools/recheck_ready_prs.py"


@pytest.mark.parametrize(
    ("relative", "old", "new", "problem"),
    [
        (
            RECHECK,
            "  workflow_dispatch:\n",
            "  pull_request_target:\n  workflow_dispatch:\n",
            "may only run on a push to main or by hand",
        ),
        (RECHECK, "      issues: read\n", "      issues: write\n", "job check may only hold"),
        (RECHECK, "      contents: read\n", "      contents: write\n", "job check may only hold"),
        (RECHECK, "permissions: {}\n", "permissions: write-all\n", "no permissions by default"),
        (
            RECHECK,
            "          ref: main\n          persist-credentials: false",
            "          ref: ${{ github.event.pull_request.head.sha }}\n"
            "          persist-credentials: false",
            "job apply may only check out main",
        ),
        (
            RECHECK,
            "          printf '%s' \"$FINDINGS\"",
            "          git push origin HEAD\n          printf '%s' \"$FINDINGS\"",
            "must not make a push",
        ),
        (
            RECHECK_SCRIPT,
            "    for number in applied.removed_from:\n",
            '    github.post(f"/pulls/{finding.number}/reviews", {"event": "APPROVE"})\n'
            "    for number in applied.removed_from:\n",
            "must not make a review or approval",
        ),
        (
            RECHECK_SCRIPT,
            "    for number in applied.removed_from:\n",
            '    github.post(f"/pulls/{finding.number}/merge", {})\n'
            "    for number in applied.removed_from:\n",
            "must not make a merge",
        ),
        (
            RECHECK_SCRIPT,
            '        return self._call("POST", path, body)\n',
            '        return self._call("PATCH", path, body)\n',
            "must not make a change to a PR",
        ),
    ],
)
def test_the_recheck_can_only_read_code_and_change_labels(
    tmp_path: Path, relative: str, old: str, new: str, problem: str
) -> None:
    root = copy_repo(tmp_path)
    edit(root, relative, lambda s: s.replace(old, new, 1))
    assert any(problem in p for p in check_pipeline.check(root))
