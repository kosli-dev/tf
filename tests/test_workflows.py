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


def _workflow(name):
    return yaml.safe_load((WORKFLOWS / name).read_text())


def _job(name, job_id):
    return _workflow(name)["jobs"][job_id]


def _runs_kosli(step):
    return re.search(r"^\s*kosli\s", step.get("run", ""), re.MULTILINE) is not None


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
        # env block may define the variable that the first step exports.
        job = _job(workflow, job_id)
        env_blocks = [_workflow(workflow).get("env", {}), job.get("env", {})]
        env_blocks += [step.get("env", {}) for step in job["steps"]]

        assert not [env for env in env_blocks if "KOSLI_API_TOKEN" in env]
