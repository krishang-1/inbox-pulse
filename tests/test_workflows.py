import os
import re
import shutil
import subprocess

import pytest
import yaml

from tests.conftest import ROOT

WF = ROOT / ".github" / "workflows"


def load(name):
    data = yaml.safe_load((WF / name).read_text(encoding="utf-8"))
    data["on"] = data.pop(True, data.get("on"))  # YAML 1.1 reads `on:` as True
    return data


def test_check_mail_security_properties():
    wf = load("check-mail.yml")
    assert "pull_request" not in wf["on"] and "pull_request_target" not in wf["on"]
    assert "workflow_dispatch" in wf["on"]
    crons = [s["cron"] for s in wf["on"]["schedule"]]
    assert "7-59/10 * * * *" in crons
    assert wf["permissions"] == {"contents": "read"}
    assert "concurrency" not in wf  # workflow-level groups would let jobs cancel each other

    check = wf["jobs"]["check"]
    assert check["timeout-minutes"] == 5 and "permissions" not in check
    assert check["if"] == "github.event.schedule != '13 3 * * *'"
    assert check["concurrency"] == {"group": "check-mail-state", "cancel-in-progress": False}
    uses = [s.get("uses", "") for s in check["steps"]]
    assert any(u.startswith("actions/cache/restore@") for u in uses)
    assert any(u.startswith("actions/cache/save@") for u in uses)
    restore = next(s for s in check["steps"] if s.get("uses", "").startswith("actions/cache/restore@"))
    assert restore["with"]["key"] == "state-${{ github.run_id }}" and restore["with"]["restore-keys"] == "state-"

    keep = wf["jobs"]["keepalive"]
    assert keep["permissions"] == {"actions": "write"}
    assert "workflow_dispatch" in keep["if"]
    assert keep["concurrency"]["cancel-in-progress"] is False
    assert keep["concurrency"]["group"] != check["concurrency"]["group"]
    assert keep["if"].count("13 3 * * *") == 1 and "13 3 * * *" in crons
    assert "check-mail.yml/enable" in keep["steps"][0]["run"]


def test_actions_pinned_to_sha():
    for name in ("check-mail.yml", "tests.yml"):
        for job in load(name)["jobs"].values():
            for step in job.get("steps", []):
                if "uses" in step:
                    ref = step["uses"].split("@", 1)[1]
                    assert len(ref) == 40, f"{name}: {step['uses']} not pinned to a commit SHA"


def test_tests_workflow_has_no_secrets():
    text = (WF / "tests.yml").read_text(encoding="utf-8")
    assert "secrets." not in text
    assert load("tests.yml")["permissions"] == {"contents": "read"}


# ---------------------------------------------------------------- "not configured" gate

REQUIRED = ["INBOX_PULSE_CONFIG", "IMAP_HOST", "IMAP_USER", "IMAP_APP_PASSWORD", "GROQ_API_KEY"]
CALLMEBOT = ["CALLMEBOT_PHONE", "CALLMEBOT_APIKEY"]
META = ["META_ACCESS_TOKEN", "META_PHONE_NUMBER_ID", "META_TO_NUMBER"]
GATE_IF = "steps.gate.outputs.configured == 'true'"


def gate_step():
    return load("check-mail.yml")["jobs"]["check"]["steps"][0]


def test_gate_is_first_and_gates_every_other_step():
    steps = load("check-mail.yml")["jobs"]["check"]["steps"]
    gate = steps[0]
    assert gate["id"] == "gate" and gate["name"] == "Check required secrets"
    for name in REQUIRED + CALLMEBOT + META:
        assert gate["env"][name] == "${{ secrets.%s }}" % name
        assert f'[ -n "${name}" ]' in gate["run"]
    for step in steps[1:]:
        assert GATE_IF in step.get("if", ""), step.get("name") or step.get("uses")


def test_gate_never_prints_values():
    run = gate_step()["run"]
    for line in run.splitlines():
        if "echo" in line or "printf" in line:
            names = re.findall(r"\$\{?([A-Z_]+)", line)
            assert set(names) <= {"GITHUB_OUTPUT"}, line


def _bash():
    bash = shutil.which("bash")
    if not bash:
        pytest.skip("bash not available")
    return bash


def run_gate(tmp_path, env):
    script = tmp_path / "gate.sh"
    script.write_text(gate_step()["run"], encoding="utf-8", newline="\n")
    (tmp_path / "out.txt").write_text("", encoding="utf-8")
    full = {"PATH": os.environ["PATH"], "GITHUB_OUTPUT": "out.txt", **env}
    proc = subprocess.run([_bash(), "-eo", "pipefail", "gate.sh"], cwd=tmp_path, env=full,
                          capture_output=True, text=True)
    assert proc.returncode == 0, proc.stderr  # always green
    return proc.stdout, (tmp_path / "out.txt").read_text(encoding="utf-8")


VALUES = {name: f"value-of-{name.lower()}" for name in REQUIRED + CALLMEBOT + META}
VALUES["INBOX_PULSE_CONFIG"] = "what_matters_to_me: x\nnotify:\n  provider: callmebot  # callmebot | meta_cloud\n"


def test_gate_all_present(tmp_path):
    out, output = run_gate(tmp_path, {k: VALUES[k] for k in REQUIRED + CALLMEBOT})
    assert out == "" and output.strip() == "configured=true"


def test_gate_counts_missing_without_names_or_values(tmp_path):
    env = {k: VALUES[k] for k in REQUIRED + CALLMEBOT}
    env.pop("GROQ_API_KEY")
    env["CALLMEBOT_APIKEY"] = ""  # empty secret == missing
    out, output = run_gate(tmp_path, env)
    assert out.strip() == "inbox-pulse not configured: missing 2 secret(s), see README > Setup"
    assert output.strip() == "configured=false"
    assert "value-of" not in out


def test_gate_fresh_fork(tmp_path):
    out, output = run_gate(tmp_path, {})
    assert "missing 7 secret(s)" in out and output.strip() == "configured=false"


@pytest.mark.parametrize("line", ["  provider: meta_cloud", "  provider: 'meta_cloud'", '  provider: "meta_cloud"  # paid'])
def test_gate_meta_cloud_needs_meta_not_callmebot(tmp_path, line):
    cfg = f"what_matters_to_me: x\nnotify:\n{line}\n"
    env = {k: VALUES[k] for k in REQUIRED + META} | {"INBOX_PULSE_CONFIG": cfg}
    out, output = run_gate(tmp_path, env)
    assert output.strip() == "configured=true", out
    env.pop("META_TO_NUMBER")
    out, output = run_gate(tmp_path, env)
    assert "missing 1 secret(s)" in out
