import json
import shlex
import shutil
import stat
import subprocess
import sys
from pathlib import Path

import pytest


ROOT = Path(__file__).resolve().parents[1]
VALUES = {
    "FRIDAY_INSTALL_CHANNELS": "slack,telegram",
    "FRIDAY_INSTALL_CLAUDE_CODE_OAUTH_TOKEN": "fake-claude-secret",
    "FRIDAY_INSTALL_SLACK_BOT_TOKEN": "xoxb-fake-slack-secret",
    "FRIDAY_INSTALL_SLACK_APP_TOKEN": "xapp-fake-slack-secret",
    "FRIDAY_INSTALL_SLACK_OWNER_ID": "U012345678",
    "FRIDAY_INSTALL_TELEGRAM_BOT_TOKEN": "12345:fake-telegram-secret",
    "FRIDAY_INSTALL_TELEGRAM_ALLOWED_USERS": "12345",
}


def executable(path, body):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("#!/bin/bash\n" + body + "\n", encoding="utf-8")
    path.chmod(0o700)


@pytest.fixture
def checkout(tmp_path):
    repo = tmp_path / "checkout with spaces %"
    home = tmp_path / "home"
    commands = tmp_path / "commands"
    home.mkdir()
    commands.mkdir()
    (repo / "systemd").mkdir(parents=True)
    (repo / "bin").mkdir()
    shutil.copy2(ROOT / "install.sh", repo / "install.sh")
    shutil.copy2(ROOT / "systemd/friday.service", repo / "systemd/friday.service")
    shutil.copy2(ROOT / "bin/friday_providers.py", repo / "bin/friday_providers.py")
    for command in ("bash", "dirname", "grep", "ln", "mkdir", "mktemp", "rm", "timeout"):
        (commands / command).symlink_to(shutil.which(command))
    executable(commands / "claude", '[[ "$*" == --version ]]')
    executable(commands / "systemctl", '[[ $1 == --user ]] || exit 1\n'
               '[[ ! -v FRIDAY_INSTALL_CLAUDE_CODE_OAUTH_TOKEN && ! -v FRIDAY_INSTALL_SLACK_BOT_TOKEN'
               ' && ! -v FRIDAY_INSTALL_SLACK_APP_TOKEN && ! -v FRIDAY_INSTALL_TELEGRAM_BOT_TOKEN ]] || exit 1\n'
               'if [[ $2 != show-environment ]]; then printf "%s\\n" "$*" >> "$HOME/systemctl.log"; fi')
    # Simulate a supported interpreter for preflight and run the unit renderer with host Python.
    executable(commands / "python3", 'if [[ $1 == -c ]]; then exit 0; fi\n'
               f'exec {shlex.quote(sys.executable)} "$@"')
    env = {"HOME": str(home), "PATH": str(commands), "TMPDIR": str(tmp_path), "USER": "test-user"}
    return repo, env


def run_install(repo, env, *args, answers=None):
    return subprocess.run(["./install.sh", *args], cwd=repo, env=env,
                          input=answers, capture_output=True, text=True, timeout=10)


def test_install_script_syntax():
    subprocess.run(["bash", "-n", "install.sh"], cwd=ROOT, check=True)


def test_dry_run_does_not_write_or_print_tokens(checkout, tmp_path):
    repo, env = checkout

    def snapshot():
        return {
            path.relative_to(tmp_path): (
                path.readlink() if path.is_symlink() else path.read_bytes() if path.is_file() else None,
                path.lstat().st_mode,
            )
            for path in tmp_path.rglob("*")
        }

    before = snapshot()
    result = run_install(repo, env | VALUES, "--dry-run", "--non-interactive")
    output = result.stdout + result.stderr
    assert not any(value in output for key, value in VALUES.items() if key.endswith("_TOKEN"))
    assert result.returncode == 0, output
    assert "set-tokens" in output
    assert "getMe" in output
    assert '"provider": "claude"' in output
    assert "claude setup-token" in output
    assert "systemctl --user enable --now friday.service" in output
    assert snapshot() == before


@pytest.fixture
def codex_checkout(checkout, tmp_path):
    repo, env = checkout
    commands = Path(env["PATH"])
    (commands / "claude").unlink()
    executable(commands / "codex", 'printf "%s\n" "$*" > "$HOME/codex-ran"; exit 1')
    cache = tmp_path / "models.json"
    cache.write_text(json.dumps({"models": [{
        "visibility": "list",
        "slug": "fixture-model",
        "supported_reasoning_levels": [{"effort": "low"}, {"effort": "high"}],
    }]}), encoding="utf-8")
    env["FRIDAY_CODEX_MODELS_CACHE"] = str(cache)
    return repo, env


def test_codex_dry_run_lists_models_and_skips_claude(codex_checkout):
    repo, env = codex_checkout
    home = Path(env["HOME"])
    (home / ".codex").mkdir()
    (home / ".codex/auth.json").touch()
    env.update(FRIDAY_INSTALL_PROVIDER="claude", FRIDAY_INSTALL_CHANNELS="telegram",
               FRIDAY_INSTALL_TELEGRAM_BOT_TOKEN=VALUES["FRIDAY_INSTALL_TELEGRAM_BOT_TOKEN"],
               FRIDAY_INSTALL_TELEGRAM_ALLOWED_USERS=VALUES["FRIDAY_INSTALL_TELEGRAM_ALLOWED_USERS"])

    result = run_install(repo, env, "--dry-run", "--non-interactive", "--provider", "codex")
    output = result.stdout + result.stderr
    assert result.returncode == 0, output
    assert "fixture-model (default, low, high)" in output
    assert '"provider": "codex", "codex": {"model": "default", "effort": "default"}' in output
    assert "claude setup-token" not in output
    assert "claude.env" not in output
    assert not (repo / "config").exists()
    assert not (home / "codex-ran").exists()


def test_codex_without_login_reports_fix_hint(codex_checkout):
    repo, env = codex_checkout
    env["FRIDAY_INSTALL_PROVIDER"] = "codex"

    result = run_install(repo, env, "--dry-run", "--non-interactive")
    assert result.returncode == 1
    assert "codex login" in result.stderr
    assert "Claude Code" not in result.stderr


def test_codex_install_saves_selected_settings(codex_checkout):
    repo, env = codex_checkout
    home = Path(env["HOME"])
    (home / ".codex").mkdir()
    (home / ".codex/auth.json").touch()
    executable(repo / ".venv/bin/python", '[[ $1 == -c || $* == "-m pip install -r requirements.txt" ]]')
    executable(repo / "bin/fridayctl", '[[ "$*" == status ]]')
    config = repo / "config"
    config.mkdir()
    (config / "telegram.env").write_text(
        "TELEGRAM_BOT_TOKEN=12345:fixture\nTELEGRAM_ALLOWED_USERS=12345\n", encoding="utf-8",
    )
    runtime = config / "runtime.json"
    runtime.write_text('{"provider": "claude", "model": "claude-model", "codex": {"extra": true}}',
                       encoding="utf-8")

    result = run_install(repo, env, "--channels", "telegram", answers="codex\nfixture-model\nhigh\n")
    assert result.returncode == 0, result.stdout + result.stderr
    assert json.loads(runtime.read_text(encoding="utf-8")) == {
        "provider": "codex", "model": "claude-model",
        "codex": {"model": "fixture-model", "effort": "high", "extra": True},
    }
    assert stat.S_IMODE(runtime.stat().st_mode) == 0o600
    assert not (config / "claude.env").exists()
    assert not (home / "codex-ran").exists()


@pytest.mark.parametrize("has_claude_credentials", [True, False])
def test_generates_user_unit_and_preserves_existing_credentials(checkout, has_claude_credentials):
    repo, env = checkout
    executable(repo / ".venv/bin/python", '[[ $1 == -c || $* == "-m pip install -r requirements.txt" ]]')
    executable(repo / "bin/fridayctl", '[[ "$*" == status ]]')
    template = repo / "systemd/friday.service"
    original = template.read_bytes()
    config = repo / "config"
    config.mkdir()
    telegram_env = config / "telegram.env"
    telegram_credentials = "TELEGRAM_BOT_TOKEN=12345:fixture\nTELEGRAM_ALLOWED_USERS=12345\n"
    telegram_env.write_text(telegram_credentials, encoding="utf-8")
    claude_env = config / "claude.env"
    token_key = "FRIDAY_INSTALL_CLAUDE_CODE_OAUTH_TOKEN"
    claude_token = "existing-claude-token" if has_claude_credentials else VALUES[token_key]
    claude_credentials = f"CLAUDE_CODE_OAUTH_TOKEN={claude_token}\n"
    if has_claude_credentials:
        claude_env.write_text(claude_credentials, encoding="utf-8")
    else:
        env[token_key] = claude_token

    result = run_install(repo, env, "--non-interactive", "--channels", "telegram")
    output = result.stdout + result.stderr
    assert claude_token not in output
    assert result.returncode == 0, output
    home = Path(env["HOME"])
    unit = (home / ".config/systemd/user/friday.service").read_text(encoding="utf-8")
    escaped_repo = str(repo).replace("%", "%%")
    assert f"WorkingDirectory={escaped_repo}\n" in unit
    assert f'ExecStart=:"{escaped_repo}/.venv/bin/python" "{escaped_repo}/bin/fridayd.py"\n' in unit
    assert "%h/friday" not in unit
    assert template.read_bytes() == original
    runtime = config / "runtime.json"
    assert json.loads(runtime.read_text(encoding="utf-8")) == {"provider": "claude"}
    assert stat.S_IMODE(runtime.stat().st_mode) == 0o600
    assert telegram_env.read_text(encoding="utf-8") == telegram_credentials
    assert claude_env.read_text(encoding="utf-8") == claude_credentials
    if not has_claude_credentials:
        assert stat.S_IMODE(claude_env.stat().st_mode) == 0o600
    assert (home / "systemctl.log").read_text(encoding="utf-8").splitlines() == [
        "--user daemon-reload", "--user enable --now friday.service",
    ]


def test_missing_claude_reports_fix_hint(checkout):
    repo, env = checkout
    (Path(env["PATH"]) / "claude").unlink()
    result = run_install(repo, env | VALUES, "--dry-run", "--non-interactive")
    assert result.returncode == 1
    assert "Install Claude Code" in result.stderr
    assert "claude on PATH" in result.stderr
