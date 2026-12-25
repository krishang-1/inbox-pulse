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
