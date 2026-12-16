"""Tests for how the reusable workflows give the Kosli CLI its credentials."""

import os
import re
import subprocess
from pathlib import Path

import pytest
import yaml

WORKFLOWS = Path(__file__).resolve().parent.parent / ".github" / "workflows"

# Every job that runs Kosli commands with the caller's credentials.
KOSLI_JOBS = [
    ("base.yml", "terraform"),
    ("apply.yml", "reset-drift-detection"),
]

API_KEY_SECRET = "${{ secrets.kosli_api_token }}"
CREDENTIALS_ACTION = "kosli-dev/configure-kosli-credentials"
SERVICE_ACCOUNT_INPUT = "${{ inputs.kosli_service_account }}"


def _workflow(name):
    return yaml.safe_load((WORKFLOWS / name).read_text())


def _job(name, job_id):
    return _workflow(name)["jobs"][job_id]


def _runs_kosli(step):
    return re.search(r"^\s*kosli\s", step.get("run", ""), re.MULTILINE) is not None


def _exchanges_credentials(step):
    return step.get("uses", "").startswith(CREDENTIALS_ACTION + "@")


def _conditions(step):
    """The terms of a step's `if`, all of which must hold for it to run."""
    return {term.strip() for term in step["if"].split("&&")}


def _api_key_variable(step):
    """The name of the variable in which the step is handed the API key."""
    (name,) = [k for k, v in step["env"].items() if v == API_KEY_SECRET]
    return name


def _read_env_file(text):
    """Read a GITHUB_ENV file as the runner does.

    A port of EnvFileKeyValuePairs in actions/runner's FileCommandManager.cs:
    a line is NAME=VALUE, or NAME<<DELIMITER followed by the lines of the
    value and then the delimiter on a line of its own.
    """
    variables = {}
    index = 0

    def read_line():
        nonlocal index
        if index >= len(text):
            return None
        end = text.find("\n", index)
        if end < 0:
            raise ValueError("the last line has no newline")
        line = text[index:end]
        index = end + 1
        return line

    while (line := read_line()) is not None:
        if line == "":
            continue
        equals = line.find("=")
        heredoc = line.find("<<")
        if equals >= 0 and (heredoc < 0 or equals < heredoc):
            name, value = line.split("=", 1)
        elif heredoc >= 0:
            name, delimiter = line.split("<<", 1)
            start = end = index
            while (value_line := read_line()) != delimiter:
                if value_line is None:
                    raise ValueError(f"no matching delimiter {delimiter!r}")
                end = index - 1
            value = text[start:end]
        else:
            raise ValueError(f"invalid format {line!r}")
        variables[name] = value
    return variables


def _run_step(step, env, tmp_path):
    """Run a step's script as the runner does and return what it exported."""
    env_file = tmp_path / "github_env"
    env_file.touch()
    subprocess.run(
        ["bash", "-e", "-c", step["run"]],
        env={"PATH": os.environ["PATH"], "GITHUB_ENV": str(env_file), **env},
        check=True,
    )
    return _read_env_file(env_file.read_text())


@pytest.mark.parametrize("workflow,job_id", KOSLI_JOBS)
class TestApiKeyReachesTheKosliCommands:
    def test_job_runs_kosli_commands(self, workflow, job_id):
        steps = _job(workflow, job_id)["steps"]

        assert any(_runs_kosli(step) for step in steps)

    def test_first_step_is_given_the_api_key_secret(self, workflow, job_id):
        first = _job(workflow, job_id)["steps"][0]

        assert API_KEY_SECRET in first["env"].values()

    def test_first_step_runs_unless_a_service_account_is_named(self, workflow, job_id):
        # Not on whether a template or a key was passed: without a service
        # account the variable is always set, as it was in the job's env. With
        # one, the key is never exported, so the service account wins.
        first = _job(workflow, job_id)["steps"][0]

        assert first["if"] == "inputs.kosli_service_account == ''"

    @pytest.mark.parametrize(
        "api_key",
        [
            "s3cr3t",
            # Nothing passed: the variable is set, and empty.
            "",
            # One key per host, when kosli_host is a list.
            "key-for-first-host,key-for-second-host",
            "has = signs, $HOME, `ticks`, %s and a \\ backslash",
            "first line\nsecond line",
            "ends with a newline\n",
            "looks like\nANOTHER=variable",
        ],
    )
    def test_first_step_exports_the_api_key_unchanged(
        self, workflow, job_id, api_key, tmp_path
    ):
        first = _job(workflow, job_id)["steps"][0]

        exported = _run_step(first, {_api_key_variable(first): api_key}, tmp_path)

        assert exported == {"KOSLI_API_TOKEN": api_key}

    def test_no_env_block_defines_the_token(self, workflow, job_id):
        # A step's env beats a value written to GITHUB_ENV, and GitHub does not
        # document how the job's or the workflow's env ranks against one, so no
        # env block may define the variable that the first step, or the
        # exchange for a service account, exports.
        job = _job(workflow, job_id)
        env_blocks = [_workflow(workflow).get("env", {}), job.get("env", {})]
        env_blocks += [step.get("env", {}) for step in job["steps"]]

        assert not [env for env in env_blocks if "KOSLI_API_TOKEN" in env]


class TestServiceAccountInput:
    @pytest.mark.parametrize("workflow", ["plan.yml", "apply.yml", "base.yml"])
    def test_is_optional_and_empty_by_default(self, workflow):
        # PyYAML reads the key `on` as the boolean True.
        inputs = _workflow(workflow)[True]["workflow_call"]["inputs"]
        service_account = inputs["kosli_service_account"]

        assert service_account["type"] == "string"
        assert service_account["default"] == ""
        assert not service_account.get("required", False)

    @pytest.mark.parametrize("workflow,job_id", [("plan.yml", "plan"), ("apply.yml", "apply")])
    def test_is_passed_on_to_the_base_workflow(self, workflow, job_id):
        job = _job(workflow, job_id)

        assert job["uses"] == "./.github/workflows/base.yml"
        assert job["with"]["kosli_service_account"] == SERVICE_ACCOUNT_INPUT


@pytest.mark.parametrize("workflow,job_id", KOSLI_JOBS)
class TestServiceAccountSuppliesTheToken:
    def test_every_run_of_kosli_commands_starts_with_an_exchange(self, workflow, job_id):
        # The token lasts five minutes, so nothing that can take long, the
        # apply above all, may sit between an exchange and a Kosli command.
        steps = _job(workflow, job_id)["steps"]

        without_a_fresh_token = [
            step["name"]
            for previous, step in zip(steps, steps[1:])
            if _runs_kosli(step)
            and not (_runs_kosli(previous) or _exchanges_credentials(previous))
        ]

        assert without_a_fresh_token == []

    def test_exchange_runs_when_the_commands_after_it_do_and_an_account_is_named(
        self, workflow, job_id
    ):
        steps = _job(workflow, job_id)["steps"]

        for exchange, command in zip(steps, steps[1:]):
            if _exchanges_credentials(exchange):
                assert _conditions(exchange) == _conditions(command) | {
                    "inputs.kosli_service_account != ''"
                }

    def test_exchange_asks_for_the_callers_host_org_and_service_account(
        self, workflow, job_id
    ):
        exchanges = [s for s in _job(workflow, job_id)["steps"] if _exchanges_credentials(s)]

        # And for no duration: the default lifetime needs no raised limit on
        # the trust rule.
        assert [exchange["with"] for exchange in exchanges] == [
            {
                "host": "${{ inputs.kosli_host }}",
                "org": "${{ inputs.kosli_org }}",
                "service-account": SERVICE_ACCOUNT_INPUT,
            }
        ] * len(exchanges)

    def test_exchange_action_is_pinned_to_a_commit(self, workflow, job_id):
        exchanges = [s for s in _job(workflow, job_id)["steps"] if _exchanges_credentials(s)]

        for exchange in exchanges:
            assert re.fullmatch(rf"{CREDENTIALS_ACTION}@[0-9a-f]{{40}}", exchange["uses"])
