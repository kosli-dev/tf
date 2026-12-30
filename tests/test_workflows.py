"""Tests for the reusable workflows."""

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
    ("build-lambda.yml", "build"),
    ("deploy-lambda.yml", "plan"),
]

# The jobs whose Kosli commands are the point of the job, so a failed exchange
# fails them. The plan of a Lambda deploy only reads from Kosli, to name a
# commit in its summary, and goes on without.
REPORTING_JOBS = [job for job in KOSLI_JOBS if job != ("deploy-lambda.yml", "plan")]

API_KEY_SECRET = "${{ secrets.kosli_api_token }}"
CREDENTIALS_ACTION = "kosli-dev/configure-kosli-credentials"
SERVICE_ACCOUNT_INPUT = "${{ inputs.kosli_service_account }}"


def _workflow(name):
    return yaml.safe_load((WORKFLOWS / name).read_text())


def _job(name, job_id):
    return _workflow(name)["jobs"][job_id]


def _runs_kosli(step):
    # At the start of a line, after `env -u NAME`, or inside `$(`.
    return re.search(r"(?:^|[\s(])kosli[ \t]+[a-z]", step.get("run", ""), re.MULTILINE) is not None


def _exchanges_credentials(step):
    return step.get("uses", "").startswith(CREDENTIALS_ACTION + "@")


def _conditions(step):
    """The terms of a step's `if`, all of which must hold for it to run."""
    return {term.strip() for term in step["if"].split("&&")} if "if" in step else set()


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
    @pytest.mark.parametrize(
        "workflow",
        ["plan.yml", "apply.yml", "base.yml", "build-lambda.yml", "deploy-lambda.yml"],
    )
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

    @pytest.mark.parametrize("workflow", ["build-lambda.yml", "deploy-lambda.yml"])
    def test_api_key_secret_is_optional(self, workflow):
        # A caller with a service account has no key to pass.
        secrets = _workflow(workflow)[True]["workflow_call"]["secrets"]

        assert not secrets["kosli_api_token"].get("required", False)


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

    def test_job_exchanges_credentials(self, workflow, job_id):
        steps = _job(workflow, job_id)["steps"]

        assert any(_exchanges_credentials(step) for step in steps)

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


@pytest.mark.parametrize("workflow,job_id", REPORTING_JOBS)
class TestExchangeInAJobThatReportsToKosli:
    def test_runs_when_the_commands_after_it_do_and_an_account_is_named(
        self, workflow, job_id
    ):
        steps = _job(workflow, job_id)["steps"]

        for exchange, command in zip(steps, steps[1:]):
            if _exchanges_credentials(exchange):
                assert _conditions(exchange) == _conditions(command) | {
                    "inputs.kosli_service_account != ''"
                }

    def test_fails_the_job_when_it_fails(self, workflow, job_id):
        exchanges = [s for s in _job(workflow, job_id)["steps"] if _exchanges_credentials(s)]

        assert not [exchange for exchange in exchanges if "continue-on-error" in exchange]


class TestControlDecisionsOfALambdaBuild:
    """build-lambda.yml hands its control decisions to a workflow in another
    repository. A job cannot pass on a token it made, so that workflow makes
    its own exchange."""

    def _job(self):
        return _job("build-lambda.yml", "attest-control-decisions")

    def test_service_account_is_passed_on(self):
        assert self._job()["with"]["service_account"] == SERVICE_ACCOUNT_INPUT

    def test_api_key_is_still_passed_on(self):
        assert self._job()["secrets"]["api_token"] == API_KEY_SECRET

    def test_called_workflow_may_ask_for_an_identity_token(self):
        # The called job asks for these two and no more. Without the first,
        # GitHub refuses to start the caller's workflow.
        assert self._job()["permissions"] == {"id-token": "write", "contents": "read"}

    def test_called_workflow_is_pinned_to_a_commit(self):
        assert re.fullmatch(
            r"kosli-dev/sdlc-policies/\.github/workflows/evaluate-policy\.yml@[0-9a-f]{40}",
            self._job()["uses"],
        )


class TestPlanOfALambdaDeploy:
    """The plan reads one thing from Kosli, the commit of the running code,
    for its summary. It has always gone on without when it had no key."""

    def _steps(self):
        return _job("deploy-lambda.yml", "plan")["steps"]

    def _exchange(self):
        (exchange,) = [s for s in self._steps() if _exchanges_credentials(s)]
        return exchange

    def test_exchange_runs_when_an_account_and_a_flow_are_named(self):
        assert _conditions(self._exchange()) == {
            "inputs.kosli_service_account != ''",
            "inputs.kosli_flow != ''",
        }

    def test_failed_exchange_does_not_stop_the_deploy(self):
        assert self._exchange()["continue-on-error"] is True

    def test_cli_is_installed_for_a_key_or_a_service_account(self):
        (setup,) = [s for s in self._steps() if "setup-cli-action" in s.get("uses", "")]

        assert setup["if"] == (
            "inputs.kosli_flow != '' && "
            "(env.KOSLI_API_TOKEN != '' || inputs.kosli_service_account != '')"
        )

    def test_script_reads_a_token_that_may_be_unset(self):
        # The script runs under `set -u`. With a service account and no
        # exchange, or a failed one, nothing has set the variable.
        (script,) = [s["run"] for s in self._steps() if _runs_kosli(s)]

        assert "set -euo pipefail" in script
        assert re.findall(r"\$\{?KOSLI_API_TOKEN[^\s\"]*", script) == ["${KOSLI_API_TOKEN:-}"] * 2


ALL_WORKFLOWS = sorted(p.name for p in WORKFLOWS.iterdir() if p.suffix in (".yml", ".yaml"))


@pytest.mark.parametrize("name", ALL_WORKFLOWS)
def test_no_script_has_an_expression_pasted_into_it(name):
    pasted = [
        (job_id, step.get("name", step.get("uses")))
        for job_id, job in _workflow(name)["jobs"].items()
        for step in job.get("steps", [])
        if "${{" in step.get("run", "")
    ]

    assert pasted == []


SCRIPT_INPUTS = {
    "base.yml": {
        "environment": "${{ inputs.environment }}",
        "COMPONENT_NAME": "${{ inputs.component_name }}",
        "SHA": "${{ github.event.pull_request.head.sha }}",
        "TF_VARS": "${{ inputs.tf_vars }}",
        "TRAIL_TEMPLATE_FILE": "${{ inputs.kosli_template_file }}",
    },
    "apply.yml": {
        "STATE_REGION": "${{ inputs.aws_region }}",
        "STATE_FILE_NAME": "${{ inputs.tf_state_file_name }}",
        "DRIFT_SHA": "${{ inputs.ref || github.event.pull_request.head.sha || github.sha }}",
    },
    "build-lambda.yml": {
        "PACKAGE_NAME": "${{ inputs.package_name }}",
        "SYFT": "${{ steps.syft.outputs.cmd }}",
    },
    "detect-drift.yml": {
        "STATE_REGION": "${{ inputs.aws_region }}",
        "environment": "${{ inputs.environment }}",
        "BASELINE_SHA": "${{ needs.fetch-baseline.outputs.sha }}",
    },
}


def _reads(script, name):
    """Whether a script reads a variable before setting it itself."""
    first = re.search(rf"\$\{{?{name}\b|(?<![\w$]){name}=", script)
    return first is not None and first.group().startswith("$")


@pytest.mark.parametrize(
    "workflow,name", [(w, n) for w, names in SCRIPT_INPUTS.items() for n in names]
)
def test_scripts_are_given_the_values_they_read(workflow, name):
    expected = SCRIPT_INPUTS[workflow][name]
    workflow_env = _workflow(workflow).get("env") or {}
    given = [
        (job_id, step.get("name"), {**(job.get("env") or {}), **(step.get("env") or {})})
        for job_id, job in _workflow(workflow)["jobs"].items()
        for step in job.get("steps", [])
        if _reads(step.get("run", ""), name)
    ]

    assert given
    assert [
        (job_id, step)
        for job_id, step, env in given
        if {**workflow_env, **env}.get(name) != expected
    ] == []


def _base_step(name):
    (step,) = [s for s in _job("base.yml", "terraform")["steps"] if s.get("name") == name]
    return step


def _run_script(step, env, tmp_path):
    """Run a step's script and return the finished process and GITHUB_ENV bytes."""
    env_file = tmp_path / "github_env"
    env_file.touch()
    result = subprocess.run(
        ["bash", "-e", "-c", step["run"]],
        env={"PATH": os.environ["PATH"], "GITHUB_ENV": str(env_file), **env},
        capture_output=True,
        text=True,
    )
    return result, env_file.read_bytes()


EXAMPLE_ENVIRONMENTS = [
    "staging", "prod", "prod-eu", "dev", "eu-west-1", "team_a",
    "app.v2", "Sandbox", "sandbox", "beta", "9lives",
]

REAL_COMPONENT_NAMES = [
    "", "web", "dashboard", "creator", "www.kosli.com", "differ", "languages-start-points",
]

ODD_NAMES = [
    "my env",
    "a;b",
    "prod;id",
    "$(id)",
    "`id`",
    "prod\nid",
    "prod\n",
    "\nprod",
    "../x",
    ".x",
    "a/b",
    "-x",
    "_x",
    "a\rb",
    "PATH=/x",
]


class TestCheckInputs:
    def test_is_the_second_step(self):
        assert _job("base.yml", "terraform")["steps"][1]["name"] == "Check inputs"

    def test_always_runs(self):
        assert "if" not in _base_step("Check inputs")

    @pytest.mark.parametrize("environment", EXAMPLE_ENVIRONMENTS)
    @pytest.mark.parametrize("component_name", REAL_COMPONENT_NAMES)
    def test_passes_the_values_in_use(self, environment, component_name, tmp_path):
        result, exported = _run_script(
            _base_step("Check inputs"),
            {"environment": environment, "COMPONENT_NAME": component_name},
            tmp_path,
        )

        assert result.returncode == 0, result.stdout + result.stderr
        assert exported == b""

    @pytest.mark.parametrize("environment", ODD_NAMES + [""])
    def test_fails_on_an_environment_that_is_not_a_plain_name(self, environment, tmp_path):
        result, _ = _run_script(
            _base_step("Check inputs"),
            {"environment": environment, "COMPONENT_NAME": ""},
            tmp_path,
        )

        assert result.returncode != 0
        assert "environment must" in result.stdout

    @pytest.mark.parametrize("component_name", ODD_NAMES)
    def test_fails_on_a_component_name_that_is_not_a_plain_name(
        self, component_name, tmp_path
    ):
        result, _ = _run_script(
            _base_step("Check inputs"),
            {"environment": "staging", "COMPONENT_NAME": component_name},
            tmp_path,
        )

        assert result.returncode != 0
        assert "component_name must" in result.stdout

    @pytest.mark.parametrize("value", ["$(id)", "prod\nPATH=/x", "a;b"])
    def test_does_not_print_the_environment_value(self, value, tmp_path):
        result, _ = _run_script(
            _base_step("Check inputs"),
            {"environment": value, "COMPONENT_NAME": ""},
            tmp_path,
        )

        assert result.returncode != 0
        assert value not in result.stdout + result.stderr

    @pytest.mark.parametrize("value", ["$(id)", "svc\nPATH=/x", "a;b"])
    def test_does_not_print_the_component_name_value(self, value, tmp_path):
        result, _ = _run_script(
            _base_step("Check inputs"),
            {"environment": "prod", "COMPONENT_NAME": value},
            tmp_path,
        )

        assert result.returncode != 0
        assert "component_name must" in result.stdout
        assert value not in result.stdout + result.stderr


class TestComponentName:
    @pytest.mark.parametrize(
        "component_name",
        [
            "svc\nPATH=/somewhere/bin",
            "svc\nBASH_ENV=/somewhere/env.sh",
            "svc\nTF_VAR_x<<EOF\nline\nEOF",
        ],
    )
    def test_sets_nothing_but_the_component_name(self, component_name, tmp_path):
        env = {"environment": "staging", "COMPONENT_NAME": component_name}
        steps = [
            s
            for s in _job("base.yml", "terraform")["steps"]
            if s.get("name") in ("Check inputs", "Export component name")
        ]
        exported = b""
        for step in steps:
            result, exported = _run_script(step, env, tmp_path)
            if result.returncode != 0:
                break

        assert set(_read_env_file(exported.decode())) <= {"TF_COMPONENT_NAME"}


class TestTerraformVariables:
    @pytest.mark.parametrize(
        "tf_vars,exported",
        [
            (
                "TF_VAR_TAGGED_IMAGE=123456789012.dkr.ecr.eu-central-1.amazonaws.com/example:latest",
                {"TF_VAR_TAGGED_IMAGE": "123456789012.dkr.ecr.eu-central-1.amazonaws.com/example:latest"},
            ),
            (
                "TF_VAR_TAGGED_IMAGE=123456789012.dkr.ecr.eu-central-1.amazonaws.com/service:1a2b3c4"
                "@sha256:" + "0" * 64 + "\n",
                {
                    "TF_VAR_TAGGED_IMAGE": "123456789012.dkr.ecr.eu-central-1.amazonaws.com/service:1a2b3c4"
                    "@sha256:" + "0" * 64
                },
            ),
            (
                "TF_VAR_role_name=ExampleRole\n",
                {"TF_VAR_role_name": "ExampleRole"},
            ),
            ("TF_CLI_ARGS_plan=-lock-timeout=5m", {"TF_CLI_ARGS_plan": "-lock-timeout=5m"}),
            ("TF_CLI_ARGS_apply=-lock-timeout=5m", {"TF_CLI_ARGS_apply": "-lock-timeout=5m"}),
            ("TF_CLI_ARGS=-no-color", {"TF_CLI_ARGS": "-no-color"}),
            ("TF_CLI_ARGS_state_list=-id=x", {"TF_CLI_ARGS_state_list": "-id=x"}),
            ("\n\nTF_VAR_a=1\n\n   \nTF_VAR_b=2\n", {"TF_VAR_a": "1", "TF_VAR_b": "2"}),
            ("# image\nTF_VAR_a=1", {"TF_VAR_a": "1"}),
            ("TF_VAR_a=1\r\nTF_VAR_b=2\r\n", {"TF_VAR_a": "1", "TF_VAR_b": "2"}),
            ("TF_VAR_a=1\r\n\r\n#x\r\n", {"TF_VAR_a": "1"}),
            ("TF_VAR_x=a<<b", {"TF_VAR_x": "a<<b"}),
            ("TF_VAR_a=", {"TF_VAR_a": ""}),
            ("TF_VAR_my-var=1", {"TF_VAR_my-var": "1"}),
            ("TF_VAR_a=$(id) `id` \"; x", {"TF_VAR_a": "$(id) `id` \"; x"}),
        ],
    )
    def test_exports_terraform_variables(self, tf_vars, exported, tmp_path):
        result, written = _run_script(
            _base_step("Export Terraform variables"), {"TF_VARS": tf_vars}, tmp_path
        )

        assert result.returncode == 0, result.stdout + result.stderr
        assert b"\r" not in written
        assert _read_env_file(written.decode()) == exported

    @pytest.mark.parametrize(
        "tf_vars",
        [
            "TF_VAR_ok=1\nPATH=/somewhere/bin",
            "BASH_ENV=/somewhere/env.sh",
            "TF_VAR_multi<<EOF\nline1\nEOF",
            "TF_VAR_ok=1\r\nPATH=/somewhere/bin\r\n",
            "  TF_VAR_a=1",
            "tf_var_a=1",
            "TF_VAR_=1",
            "TF_VAR_a b=1",
            "TF_CLI_ARGSX=1",
            "TF_VAR_a",
            "environment=prod",
            "TF_VAR_ok=1\nenvironment=prod\nTF_VAR_also_ok=2",
        ],
    )
    def test_refuses_anything_else_and_exports_nothing(self, tf_vars, tmp_path):
        result, written = _run_script(
            _base_step("Export Terraform variables"), {"TF_VARS": tf_vars}, tmp_path
        )

        assert result.returncode != 0
        assert "tf_vars line" in result.stdout
        assert written == b""


class TestCheckovBaseline:
    def _run_checkov_scan(self, tmp_path, *, baseline, unbaselined_json, baselined_json, cli_text):
        work_dir = tmp_path / "work"
        work_dir.mkdir()
        if baseline:
            (work_dir / ".checkov.baseline").write_text("{}\n")

        fake_bin = tmp_path / "bin"
        fake_bin.mkdir()
        (fake_bin / "tf").write_text("#!/bin/sh\necho '{}'\n")
        (fake_bin / "tf").chmod(0o755)

        unbaselined_payload = tmp_path / "unbaselined.json"
        unbaselined_payload.write_text(unbaselined_json)
        baselined_payload = tmp_path / "baselined.json"
        baselined_payload.write_text(baselined_json)
        cli_payload = tmp_path / "cli.txt"
        cli_payload.write_text(cli_text)

        (fake_bin / "uvx").write_text(
            "#!/usr/bin/env bash\n"
            "set -e\n"
            "out_dir=''\n"
            "has_baseline=0\n"
            "while [ $# -gt 0 ]; do\n"
            "  case \"$1\" in\n"
            "    --output-file-path) out_dir=\"$2\"; shift 2 ;;\n"
            "    --baseline) has_baseline=1; shift 2 ;;\n"
            "    *) shift ;;\n"
            "  esac\n"
            "done\n"
            "mkdir -p \"$out_dir\"\n"
            "if [ \"$has_baseline\" -eq 1 ]; then\n"
            f"  cp {str(baselined_payload)!r} \"$out_dir/results_json.json\"\n"
            f"  cp {str(cli_payload)!r} \"$out_dir/results_cli.txt\"\n"
            "else\n"
            f"  cp {str(unbaselined_payload)!r} \"$out_dir/results_json.json\"\n"
            f"  cp {str(cli_payload)!r} \"$out_dir/results_cli.txt\"\n"
            "fi\n"
        )
        (fake_bin / "uvx").chmod(0o755)

        report_dir = tmp_path / "report_dir"
        report_txt = tmp_path / "staging.checkov.txt"
        report_json = tmp_path / "staging.checkov.json"
        plan_json = tmp_path / "staging.plan.json"

        env = {
            "PATH": f"{fake_bin}:{os.environ['PATH']}",
            "CHECKOV_VERSION": "3.4.3",
            "environment": "staging",
            "PLAN_JSON": str(plan_json),
            "REPORT_DIR": str(report_dir),
            "REPORT_TXT": str(report_txt),
            "REPORT_JSON": str(report_json),
        }
        subprocess.run(
            ["bash", "-e", "-c", _base_step("Checkov scan")["run"]],
            cwd=work_dir,
            env=env,
            check=True,
        )
        return report_json.read_text(), report_txt.read_text()

    def test_baseline_preserves_comment_skipped_checks(self, tmp_path):
        import json

        report_json, report_txt = self._run_checkov_scan(
            tmp_path,
            baseline=True,
            unbaselined_json='{"summary": {"passed": 87, "failed": 14, "skipped": 12, "parsing_errors": 0}}\n',
            baselined_json='{"summary": {"passed": 0, "failed": 0, "skipped": 14, "parsing_errors": 0}}\n',
            cli_text="terraform_plan scan results:\n\nPassed checks: 0, Failed checks: 0, Skipped checks: 14\n",
        )

        summary = json.loads(report_json)["summary"]
        assert summary["passed"] == 87
        assert summary["skipped"] == 26
        assert "Passed checks: 87, Failed checks: 0, Skipped checks: 26" in report_txt

    def test_baseline_preserves_top_level_skipped_without_summary_key(self, tmp_path):
        import json

        report_json, report_txt = self._run_checkov_scan(
            tmp_path,
            baseline=True,
            unbaselined_json='{"passed": 0, "failed": 0, "skipped": 2, "parsing_errors": 0}\n',
            baselined_json='{"passed": 0, "failed": 0, "skipped": 1, "parsing_errors": 0}\n',
            cli_text="Passed checks: 0, Failed checks: 0, Skipped checks: 1\n",
        )

        data = json.loads(report_json)
        assert data["passed"] == 0
        assert data["skipped"] == 3
        assert "Passed checks: 0, Failed checks: 0, Skipped checks: 3" in report_txt

    def test_baseline_with_zero_comment_skipped_keeps_baseline_count(self, tmp_path):
        import json

        report_json, report_txt = self._run_checkov_scan(
            tmp_path,
            baseline=True,
            unbaselined_json='{"summary": {"passed": 87, "failed": 14, "skipped": 0, "parsing_errors": 0}}\n',
            baselined_json='{"summary": {"passed": 0, "failed": 0, "skipped": 14, "parsing_errors": 0}}\n',
            cli_text="Passed checks: 0, Failed checks: 0, Skipped checks: 14\n",
        )

        summary = json.loads(report_json)["summary"]
        assert summary["passed"] == 87
        assert summary["skipped"] == 14
        assert "Passed checks: 87, Failed checks: 0, Skipped checks: 14" in report_txt

    def test_without_baseline_leaves_skipped_untouched(self, tmp_path):
        import json

        report_json, report_txt = self._run_checkov_scan(
            tmp_path,
            baseline=False,
            unbaselined_json='{"summary": {"passed": 87, "failed": 0, "skipped": 12, "parsing_errors": 0}}\n',
            baselined_json="",
            cli_text="Passed checks: 87, Failed checks: 0, Skipped checks: 12\n",
        )

        summary = json.loads(report_json)["summary"]
        assert summary["passed"] == 87
        assert summary["skipped"] == 12
        assert "Passed checks: 87, Failed checks: 0, Skipped checks: 12" in report_txt
