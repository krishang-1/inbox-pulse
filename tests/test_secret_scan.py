"""Tests for scripts/secret_scan.py.

Fake secrets are assembled at runtime so the literal patterns never appear in
this repository's own history (which the scan also covers).
"""

import importlib.util
import shutil
import subprocess
import sys

import pytest

from tests.conftest import ROOT

pytestmark = pytest.mark.skipif(shutil.which("git") is None, reason="git not installed")

spec = importlib.util.spec_from_file_location("secret_scan", ROOT / "scripts" / "secret_scan.py")
scan = importlib.util.module_from_spec(spec)
sys.modules["secret_scan"] = scan  # dataclasses look the module up here
spec.loader.exec_module(scan)

GROQ = "gsk" + "_" + "Q7" * 15
OPENROUTER = "sk-" + "or-v1-" + "ab12" * 8
GOOGLE = "AI" + "za" + "Sy" + "X" * 33
APP_PW = "qwer" + "tyui" + "opas" + "dfgh"
PHONE_PLUS = "+" + "91 " + "98" + "123 45678"
PHONE_BARE = "91" + "7012345678"
CALLMEBOT = "apikey" + "=" + "7654321"
IMAP_USER = "someone.private" + "@" + "example.org"


def sh(repo, *args):
    subprocess.run(
        ["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@example.com",
         "-c", "commit.gpgsign=false", *args],
        check=True, capture_output=True,
    )


@pytest.fixture
def repo(tmp_path):
    r = tmp_path / "repo"
    r.mkdir()
    sh(r, "init", "-q")
    (r / ".gitignore").write_text(".env\nconfig.yaml\nstate/\n", encoding="utf-8")
    (r / "README.md").write_text("hello\n", encoding="utf-8")
    sh(r, "add", "-A")
    sh(r, "commit", "-q", "-m", "init")
    return r


def commit_file(repo, name, text, msg="add"):
    path = repo / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    sh(repo, "add", "-f", name)
    sh(repo, "commit", "-q", "-m", msg)
    out = subprocess.run(["git", "-C", str(repo), "rev-parse", "HEAD"], capture_output=True, text=True, check=True)
    return out.stdout.strip()


def run_scan(repo, capsys, env_file=None):
    code = scan.main(["--repo", str(repo), "--env-file", str(env_file or repo / "nope.env")])
    return code, capsys.readouterr().out


def test_clean_repo(repo, capsys):
    code, out = run_scan(repo, capsys)
    assert code == 0 and "secret scan: clean" in out and "skipped" in out


@pytest.mark.parametrize(
    "secret,kind",
    [
        (GROQ, "groq api key"),
        (OPENROUTER, "openrouter api key"),
        (GOOGLE, "google api key"),
        (f"IMAP_APP_PASSWORD={APP_PW}", "app password"),
        ("IMAP_APP_PASSWORD = '" + " ".join(["qwer", "tyui", "opas", "dfgh"]) + "'", "app password"),
        (f"call me on {PHONE_PLUS}", "+91 phone number"),
        (f"CALLMEBOT_PHONE={PHONE_BARE}", "91XXXXXXXXXX phone number"),
        (f"https://api.callmebot.com/whatsapp.php?phone=1&{CALLMEBOT}", "apikey= value"),
    ],
)
def test_patterns_found_with_file_and_commit_never_value(repo, capsys, secret, kind):
    sha = commit_file(repo, "src/settings.py", f"x = 1\nvalue = '{secret}'\n")
    code, out = run_scan(repo, capsys)
    assert code == 1
    assert f"FOUND {kind}: src/settings.py @ {sha[:10]}" in out
    assert secret not in out and secret.split("=")[-1].strip("'") not in out


def test_secret_removed_later_is_still_found_in_history(repo, capsys):
    sha = commit_file(repo, "keys.txt", GROQ + "\n", "oops")
    commit_file(repo, "keys.txt", "gone\n", "remove key")
    code, out = run_scan(repo, capsys)
    assert code == 1 and f"keys.txt @ {sha[:10]}" in out


def test_secret_in_commit_message(repo, capsys):
    (repo / "a.txt").write_text("a\n", encoding="utf-8")
    sh(repo, "add", "a.txt")
    sh(repo, "commit", "-q", "-m", f"debug with {GROQ}")
    code, out = run_scan(repo, capsys)
    assert code == 1 and "FOUND groq api key: (commit message)" in out and GROQ not in out


@pytest.mark.parametrize("name", [".env", "config.yaml", "state/state.json", "sub/.env"])
def test_tracked_private_files(repo, capsys, name):
    commit_file(repo, name, "x\n")
    code, out = run_scan(repo, capsys)
    assert code == 1 and f"FOUND tracked file that must stay private: {name}" in out


def test_gitignore_must_cover_private_paths(repo, capsys):
    (repo / ".gitignore").write_text("state/\n", encoding="utf-8")
    code, out = run_scan(repo, capsys)
    assert code == 1 and "not covered by .gitignore: .env" in out and "config.yaml" in out


def test_placeholders_not_flagged(repo, capsys):
    example = (ROOT / ".env.example").read_text(encoding="utf-8")
    commit_file(repo, ".env.example", example)
    commit_file(repo, "code.py", "self._apikey = apikey.strip()\nparams = {'apikey': key}\n")
    code, out = run_scan(repo, capsys)
    assert code == 0, out


def test_imap_user_from_env_file_found_but_not_printed(repo, capsys, tmp_path):
    env = tmp_path / "local.env"
    env.write_text(f"IMAP_HOST=imap.gmail.com\nIMAP_USER={IMAP_USER}\n", encoding="utf-8")
    code, out = run_scan(repo, capsys, env)
    assert code == 0 and "IMAP_USER check: not found" in out
    sha = commit_file(repo, "notes.md", f"my login is {IMAP_USER.upper()}\n")
    code, out = run_scan(repo, capsys, env)
    assert code == 1 and "IMAP_USER check: FOUND" in out and f"FOUND IMAP_USER value: notes.md @ {sha[:10]}" in out
    assert IMAP_USER not in out.lower()


def test_imap_user_as_author_email_reported(repo, capsys, tmp_path):
    env = tmp_path / "local.env"
    env.write_text("IMAP_USER=t@example.com\n", encoding="utf-8")
    code, out = run_scan(repo, capsys, env)
    assert code == 1 and "IMAP_USER value as commit author/committer email" in out
    assert "t@example.com" not in out


def test_not_a_repo(tmp_path, capsys):
    code = scan.main(["--repo", str(tmp_path), "--env-file", str(tmp_path / "x")])
    assert code == 2


def test_this_repository_is_clean(capsys):
    """The real guard: this repo's tracked files and full history must scan clean."""
    if not (ROOT / ".git").exists():
        pytest.skip("not a git checkout")
    code, out = run_scan(ROOT, capsys)
    assert code == 0, out
