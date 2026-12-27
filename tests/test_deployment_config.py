"""Deployment defaults in the Compose files and the daily workflow.

Static checks (YAML only, no Docker or GitHub needed) that pin the
production-hardening decisions so they aren't undone by accident:

* the production API is published on loopback unless explicitly opened;
* Redis (unused by the app, no password) is never published on the host;
* the daily workflow gives write access and secrets only where needed, and
  keeps its state after a failed or timed-out pipeline step.
"""

import os
import subprocess
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parent.parent


def _compose(name):
    return yaml.safe_load((ROOT / name).read_text(encoding="utf-8"))["services"]


def _app(services):
    (key,) = [k for k in services if "bioanalyzer" in k.lower()]
    return services[key]


def test_production_api_port_defaults_to_loopback():
    ports = _app(_compose("docker-compose.prod.yml"))["ports"]
    assert ports == [
        "${BIOANALYZER_BIND_ADDRESS:-127.0.0.1}:${BIOANALYZER_PORT:-8000}:8000"
    ]


def test_production_compose_runs_in_production_mode():
    env = _app(_compose("docker-compose.prod.yml"))["environment"]
    assert "ENVIRONMENT=production" in env  # -> API keys required by default


def test_development_api_port_keeps_its_old_default_but_is_configurable():
    ports = _app(_compose("docker-compose.yml"))["ports"]
    assert ports == [
        "${BIOANALYZER_BIND_ADDRESS:-0.0.0.0}:${BIOANALYZER_PORT:-8000}:8000"
    ]


@pytest.mark.parametrize(
    "compose_file", ["docker-compose.yml", "docker-compose.prod.yml"]
)
def test_redis_is_not_published_on_the_host(compose_file):
    services = _compose(compose_file)
    assert "ports" not in services["redis"]
    # Still on the app's network, so containers can reach redis:6379.
    assert services["redis"]["networks"] == _app(services)["networks"]


# --------------------------------------------------------------------------- #
# .github/workflows/curator-daily-update.yml
# --------------------------------------------------------------------------- #


@pytest.fixture(scope="module")
def workflow():
    path = ROOT / ".github" / "workflows" / "curator-daily-update.yml"
    return yaml.safe_load(path.read_text(encoding="utf-8"))


def _steps(workflow):
    return {s.get("name"): s for s in workflow["jobs"]["analyze-and-publish"]["steps"]}


def test_write_permission_only_on_the_publishing_job(workflow):
    assert workflow["permissions"] == {"contents": "read"}
    assert "permissions" not in workflow["jobs"]["check-secrets"]
    assert workflow["jobs"]["analyze-and-publish"]["permissions"] == {
        "contents": "write"
    }


def test_secrets_are_not_exposed_to_the_whole_job(workflow):
    job_env = workflow["jobs"]["analyze-and-publish"].get("env", {})
    assert not any("secrets." in str(v) for v in job_env.values())
    install = _steps(workflow)["Install dependencies"]
    assert "secrets." not in yaml.safe_dump(install)


def test_checkout_does_not_persist_the_token(workflow):
    checkout = _steps(workflow)["Checkout"]
    assert checkout["with"]["persist-credentials"] is False
    commit = _steps(workflow)["Commit candidate papers"]
    assert commit["env"]["GH_TOKEN"] == "${{ github.token }}"
    assert "extraheader" in commit["run"]
    assert "git config --global" not in commit["run"]


def test_state_is_committed_after_failed_or_timed_out_runs(workflow):
    steps = _steps(workflow)
    assert steps["Run candidate pipeline"]["id"] == "pipeline"
    assert (
        steps["Commit candidate papers"]["if"]
        == "${{ !cancelled() && steps.pipeline.outcome != 'skipped' }}"
    )
    # The step's own timeout must fire before the job's, or the job is
    # cancelled and the commit step never runs.
    job_timeout = workflow["jobs"]["analyze-and-publish"]["timeout-minutes"]
    assert steps["Run candidate pipeline"]["timeout-minutes"] < job_timeout


def test_runs_never_overlap(workflow):
    assert workflow["concurrency"] == {
        "group": "curator-daily-update",
        "cancel-in-progress": False,
    }


def test_only_the_data_files_are_committed(workflow):
    run = _steps(workflow)["Commit candidate papers"]["run"]
    assert "git add -A" not in run and "git add ." not in run
    assert "data/candidate_papers.csv data/candidate_papers_state.json" in run


# --------------------------------------------------------------------------- #
# Round 4: manual-run controls, failure-safe publishing, pinned versions
# --------------------------------------------------------------------------- #


def test_manual_runs_can_cap_papers_and_turn_publishing_off(workflow):
    inputs = workflow[True]["workflow_dispatch"]["inputs"]  # YAML 1.1: on -> True
    assert inputs["publish"] == {
        "description": inputs["publish"]["description"],
        "type": "boolean",
        "required": False,
        "default": True,
    }
    assert inputs["max_pmids"]["default"] == "500"
    env = workflow["jobs"]["analyze-and-publish"]["env"]
    assert (
        env["PUBLISH"]
        == "${{ github.event_name != 'workflow_dispatch' || inputs.publish }}"
    )
    run = _steps(workflow)["Run candidate pipeline"]["run"]
    assert '--max-pmids-per-run "$MAX_PMIDS"' in run
    # Stops screening before the step's own timeout.
    minutes = int(run.split("--max-runtime-minutes")[1].split()[0])
    assert minutes < _steps(workflow)["Run candidate pipeline"]["timeout-minutes"]


def test_inputs_are_checked_before_anything_is_installed(workflow):
    names = [s.get("name") for s in workflow["jobs"]["analyze-and-publish"]["steps"]]
    assert names.index("Check inputs") < names.index("Install dependencies")


@pytest.mark.parametrize(
    "lookback, max_pmids, ok",
    [
        ("0", "500", True),
        ("90", "2000", True),
        ("91", "500", False),
        ("0", "0", False),
        ("0", "2001", False),
        ("", "500", False),
        ("-1", "500", False),
        ("08", "500", False),
        ("7", "99999999999999999999", False),
        ("7; id", "500", False),
    ],
)
def test_input_check_accepts_only_bounded_numbers(workflow, lookback, max_pmids, ok):
    run = subprocess.run(
        ["bash", "-e", "-c", _steps(workflow)["Check inputs"]["run"]],
        env={
            "PATH": os.environ["PATH"],
            "LOOKBACK_DAYS": lookback,
            "MAX_PMIDS": max_pmids,
            "PUBLISH": "false",
            "GITHUB_REF_NAME": "test",
        },
        capture_output=True,
    )
    assert (run.returncode == 0) is ok


def test_daily_job_screens_without_an_api_server(workflow):
    text = yaml.safe_dump(workflow)
    assert "scripts/candidate_daily_pipeline.py" in text
    assert "scripts/main.py" not in text and "BIOANALYZER_API_URL" not in text


def test_only_the_pipeline_step_gets_secrets(workflow):
    with_secrets = [
        name
        for name, step in _steps(workflow).items()
        if "secrets." in yaml.safe_dump(step)
    ]
    assert with_secrets == ["Run candidate pipeline"]


def test_failed_runs_never_publish_the_csv(workflow):
    run = _steps(workflow)["Commit candidate papers"]["run"]
    success_branch, failure_branch = run.split("else", 1)
    assert '[ "$PIPELINE_OUTCOME" = "success" ]' in success_branch
    assert (
        "data/candidate_papers.csv data/candidate_papers_state.json" in success_branch
    )
    failure_files = failure_branch.split('files="')[1].split('"')[0]
    assert failure_files == "data/candidate_papers_state.json"
    assert 'if [ "$PUBLISH" != "true" ]' in run
    assert 'if [ "$REF_TYPE" != "branch" ]' in run
    assert 'push origin "HEAD:$GITHUB_REF_NAME"' in run


def test_output_files_are_kept_as_an_artifact(workflow):
    step = _steps(workflow)["Keep output files"]
    assert step["uses"].startswith("actions/upload-artifact@")
    assert step["with"]["path"].split() == [
        "data/candidate_papers.csv",
        "data/candidate_papers_state.json",
    ]


@pytest.fixture(scope="module")
def notify_workflow():
    path = ROOT / ".github" / "workflows" / "notify-curator-desk.yml"
    return yaml.safe_load(path.read_text("utf-8"))


def test_curator_desk_is_notified_for_the_new_and_the_old_csv(
    notify_workflow, workflow
):
    on = notify_workflow[True]  # YAML 1.1: on -> True
    assert on["push"]["paths"] == [
        "data/candidate_papers.csv",
        "data/curator_predictions.csv",
    ]
    assert on["workflow_run"]["workflows"] == [workflow["name"]]


def test_curator_desk_is_only_notified_for_the_default_branch(notify_workflow):
    condition = notify_workflow["jobs"]["notify"]["if"]
    assert (
        "github.event.workflow_run.head_branch == github.event.repository.default_branch"
        in condition
    )


@pytest.mark.parametrize(
    "path", sorted((ROOT / ".github" / "workflows").glob("*.yml")), ids=lambda p: p.name
)
def test_actions_are_pinned_to_full_commit_shas(path):
    import re

    uses = re.findall(r"uses:\s*(\S+)", path.read_text("utf-8"))
    unpinned = [
        u for u in uses if not re.fullmatch(r"[\w.-]+/[\w./-]+@[0-9a-f]{40}", u)
    ]
    assert unpinned == []


def test_dependency_installs_use_the_lock_file(workflow):
    assert _steps(workflow)["Install dependencies"]["run"] == (
        "pip install -r requirements.txt -c requirements.lock.txt"
    )
    dockerfile = (ROOT / "Dockerfile").read_text("utf-8")
    assert "-r requirements.txt -c requirements.lock.txt" in dockerfile


def test_lock_file_pins_every_requirement():
    import re

    lock = {}
    for line in (ROOT / "requirements.lock.txt").read_text("utf-8").splitlines():
        if line and not line.startswith("#"):
            name, version = line.split("==")
            lock[name.lower().replace("_", "-")] = version
    required = []
    for line in (ROOT / "requirements.txt").read_text("utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith(("#", "-")):
            continue
        name = re.split(r"[<>=!~\[; ]", line, maxsplit=1)[0]
        required.append(name.lower().replace("_", "-"))
    assert [r for r in required if r not in lock] == []
