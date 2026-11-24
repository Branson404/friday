#!/usr/bin/env bash
set +ax
set -euo pipefail
umask 077

usage() {
    cat <<'EOF'
Usage: ./install.sh [--dry-run] [--non-interactive] [--channels slack,telegram]
                    [--provider claude|codex] [--reconfigure] [--uninstall] [-h]

--dry-run          Show planned actions without making changes or calling channel APIs.
--non-interactive  Read setup values from the environment and skip prompts.
--channels LIST    Select slack, telegram, or both (comma-separated).
--provider NAME    Select claude (default) or codex.
--reconfigure      Allow replacing existing credential settings.
--uninstall        Stop and disable Friday and remove its user unit while keeping config and data.
Non-interactive environment variables (only for settings being configured):
  FRIDAY_INSTALL_PROVIDER (if --provider is omitted)
  FRIDAY_INSTALL_CHANNELS (if --channels is omitted)
  FRIDAY_INSTALL_CLAUDE_CODE_OAUTH_TOKEN
  FRIDAY_INSTALL_SLACK_BOT_TOKEN, FRIDAY_INSTALL_SLACK_APP_TOKEN, FRIDAY_INSTALL_SLACK_OWNER_ID
  FRIDAY_INSTALL_TELEGRAM_BOT_TOKEN, FRIDAY_INSTALL_TELEGRAM_ALLOWED_USERS
EOF
}

die() { printf 'Error: %s\n' "$*" >&2; exit 1; }
plan() { printf '[dry-run] %s\n' "$*"; }
run() {
    if (( dry_run )); then
        printf '[dry-run]'
        printf ' %q' "$@"
        printf '\n'
    else
        "$@"
    fi
}
dry_run=0 non_interactive=0 reconfigure=0 uninstall=0 channels='' provider=''
while (( $# )); do
    case $1 in
        --dry-run) dry_run=1 ;;
        --non-interactive) non_interactive=1 ;;
        --channels)
            [[ -n ${2-} && $2 != -* ]] || die '--channels needs slack, telegram, or slack,telegram.'
            channels=$2
            shift ;;
        --provider)
            [[ -n ${2-} && $2 != -* ]] || die '--provider needs claude or codex.'
            provider=$2
            shift ;;
        --reconfigure) reconfigure=1 ;;
        --uninstall) uninstall=1 ;;
        -h|--help) usage; exit 0 ;;
        *) die 'Unknown option. Run ./install.sh -h.' ;;
    esac
    shift
done
export -n FRIDAY_INSTALL_CLAUDE_CODE_OAUTH_TOKEN FRIDAY_INSTALL_SLACK_BOT_TOKEN \
    FRIDAY_INSTALL_SLACK_APP_TOKEN FRIDAY_INSTALL_TELEGRAM_BOT_TOKEN

root=$(cd -P -- "$(dirname -- "${BASH_SOURCE[0]}")" >/dev/null && pwd -P)
cd -- "$root"
[[ $root != *$'\n'* && $root != *$'\r'* ]] || die 'The checkout path must fit on one systemd unit line.'
unit="$HOME/.config/systemd/user/friday.service"
systemd_available() { systemctl --user show-environment >/dev/null 2>&1; }
systemd_hint='systemctl --user is unavailable. Use a systemd login session for your Linux user.'

if (( uninstall )); then
    systemd_available || die "$systemd_hint"
    if (( dry_run )) || [[ -e $unit || -L $unit ]]; then
        run systemctl --user disable --now friday.service
        run rm -- "$unit"
        run systemctl --user daemon-reload
    fi
    printf 'Friday config and data are kept.\n'
    exit 0
fi

if [[ -z $provider ]]; then
    if (( non_interactive )); then
        provider=${FRIDAY_INSTALL_PROVIDER-}
    elif (( ! dry_run )); then
        read -rp 'AI provider (claude or codex) [claude]: ' provider || die 'Select an AI provider.'
    fi
    provider=${provider:-claude}
fi
case $provider in
    claude|codex) ;;
    *) die 'Select claude or codex as the AI provider.' ;;
esac

missing=()
[[ $OSTYPE == linux* ]] || missing+=('Linux is required. Run the installer on a Linux host.')
systemd_available || missing+=("$systemd_hint")
if ! python3 -c 'import sys; sys.exit(sys.version_info < (3, 12))' >/dev/null 2>&1; then
    missing+=('Python 3.12 or newer is required. Install it and put python3 on PATH.')
fi
if [[ $provider == claude ]]; then
    if ! type -P claude >/dev/null || ! claude --version >/dev/null 2>&1; then
        missing+=('Claude Code is unavailable. Install Claude Code and put a working claude on PATH.')
    fi
else
    type -P codex >/dev/null || missing+=('Codex is unavailable. Install the Codex CLI and put codex on PATH.')
    [[ -f $HOME/.codex/auth.json ]] || missing+=('Run codex login as the Friday service user before installing.')
fi
if (( ${#missing[@]} )); then
    printf 'Missing prerequisites:\n' >&2
    printf '  - %s\n' "${missing[@]}" >&2
    exit 1
fi

if [[ -x .venv/bin/python ]] && .venv/bin/python -c 'import sys; sys.exit(sys.version_info < (3, 12))'; then
    printf 'Using existing .venv.\n'
else
    run python3 -m venv .venv
fi
run .venv/bin/python -m pip install -r requirements.txt

has_keys() {
    local file=$1 key
    shift
    for key; do
        grep -IqE "^[[:space:]]*(export[[:space:]]+)?$key[[:space:]]*=[[:space:]]*[^[:space:]]" "$file" || return 1
    done
}

keep_env() {
    local file=$1
    if (( reconfigure )) || [[ ! -e $file && ! -L $file ]]; then
        return 1
    fi
    has_keys "$@" || die "$file is missing required settings. Fill them in or use --reconfigure."
    printf 'Keeping %s.\n' "$file"
}

input() {
    local target=$1 name="FRIDAY_INSTALL_$2" prompt=$3 value=''
    if (( non_interactive )); then
        value=${!name-}
        [[ -n $value ]] || die "Set $name for non-interactive setup."
    else
        if (( dry_run )); then return; fi
        printf '%s ' "$prompt" >&2
        if [[ ${4-} == visible ]]; then
            read -r value || die 'Input ended before setup was complete.'
        else
            read -rs value || die 'Input ended before setup was complete.'
            printf '\n' >&2
        fi
    fi
    [[ -n $value && $value != *[[:space:]]* ]] || die "$name needs a nonempty value without whitespace."
    printf -v "$target" '%s' "$value"
}

write_env() {
    local file=$1 temporary
    shift
    run mkdir -p config
    if (( dry_run )); then plan "Write $file with mode 600."; return; fi
    temporary=$(mktemp config/.friday-env.XXXXXX)
    local -a publish=(ln -T)
    if (( reconfigure )); then publish=(mv -fT); fi
    if ! printf '%s\n' "$@" > "$temporary" || ! "${publish[@]}" -- "$temporary" "$file"; then
        rm -f -- "$temporary"
        die "Could not write $file. Check permissions or use --reconfigure to replace an existing file."
    fi
    rm -f -- "$temporary"
}

if [[ $provider == claude ]] && ! keep_env config/claude.env CLAUDE_CODE_OAUTH_TOKEN; then
    printf 'Run claude setup-token in another terminal to get the Claude Code OAuth token.\n'
    claude_token=''
    input claude_token CLAUDE_CODE_OAUTH_TOKEN 'Claude Code OAuth token:'
    [[ $claude_token =~ ^[A-Za-z0-9_-]+$ ]] || (( dry_run && ! non_interactive )) ||
        die 'Use the token generated by claude setup-token.'
    write_env config/claude.env "CLAUDE_CODE_OAUTH_TOKEN=$claude_token"
    unset claude_token
fi
if [[ -z $channels ]]; then
    if (( non_interactive )); then
        channels=${FRIDAY_INSTALL_CHANNELS-}
        [[ -n $channels ]] || die 'Set FRIDAY_INSTALL_CHANNELS or pass --channels.'
    else
        default=slack
        if has_keys config/telegram.env TELEGRAM_BOT_TOKEN 2>/dev/null; then
            default=telegram
            if has_keys config/slack.env SLACK_BOT_TOKEN 2>/dev/null; then default=slack,telegram; fi
        fi
        if (( ! dry_run )); then
            read -rp "Channels (slack, telegram, or slack,telegram) [$default]: " channels || die 'Select at least one channel.'
        fi
        channels=${channels:-$default}
    fi
fi
case $channels in
    slack|telegram|slack,telegram|telegram,slack) ;;
    *) die 'Select slack, telegram, or slack,telegram.' ;;
esac

if [[ $channels == *slack* ]] && ! keep_env config/slack.env SLACK_BOT_TOKEN SLACK_APP_TOKEN SLACK_ALLOWED_USERS; then
    printf 'Create and install the Slack app and generate its Socket Mode token. See docs/SLACK-APP.md.\n'
    slack_bot='' slack_app='' slack_owner=''
    input slack_bot SLACK_BOT_TOKEN 'Slack bot token (xoxb-…):'
    input slack_app SLACK_APP_TOKEN 'Slack app token (xapp-…):'
    input slack_owner SLACK_OWNER_ID 'Slack owner member ID (U…):' visible
    if (( ! dry_run || non_interactive )); then
        [[ $slack_bot =~ ^xoxb-[A-Za-z0-9_-]+$ && $slack_app =~ ^xapp-[A-Za-z0-9_-]+$ ]] ||
            die 'Slack requires an xoxb bot token and an xapp app token.'
        [[ $slack_owner =~ ^U[A-Z0-9]{8,}$ ]] || die 'Use a valid Slack owner member ID starting with U.'
    fi
    run mkdir -p config
    if (( dry_run )); then
        if [[ -f config/slack.env ]]; then run chmod 600 config/slack.env; fi
        plan 'Verify Slack tokens and configure config/slack.env via tools/slack_app.py set-tokens.'
    else
        (
            # The shell holds the directory descriptor while set-tokens verifies and writes.
            python3 -c 'import fcntl; fcntl.flock(9, fcntl.LOCK_EX)'
            if keep_env config/slack.env SLACK_BOT_TOKEN SLACK_APP_TOKEN SLACK_ALLOWED_USERS; then exit 0; fi
            if [[ -f config/slack.env ]]; then chmod 600 config/slack.env; fi
            NEW_SLACK_BOT_TOKEN=$slack_bot NEW_SLACK_APP_TOKEN=$slack_app NEW_SLACK_OWNER_ID=$slack_owner \
                .venv/bin/python tools/slack_app.py set-tokens --keep-home >/dev/null 2>&1 ||
                die 'Slack setup failed. Check the tokens, Socket Mode scope, and owner ID in docs/SLACK-APP.md.'
        ) 9<config
    fi
    unset slack_bot slack_app slack_owner
fi

telegram_chat() {
    TELEGRAM_SETUP_TOKEN=$telegram_token .venv/bin/python - "$non_interactive" <<'PY'
import json
import os
import sys
import time
from urllib.parse import urlencode
from urllib.request import urlopen

base = "https://api.telegram.org/bot" + os.environ.pop("TELEGRAM_SETUP_TOKEN") + "/"
def call(method, limit, **params):
    with urlopen(base + method, urlencode(params).encode(), timeout=limit) as response:
        body = json.load(response)
    if not body.get("ok"):
        raise ValueError("Telegram rejected the request")
    return body["result"]

try:
    call("getMe", 10)
    if sys.argv[1] == "1":
        sys.exit(0)
    print("Open the bot's private chat, tap Start, and send: friday setup", file=sys.stderr)
    deadline = time.monotonic() + 120
    offset = 0
    while (remaining := deadline - time.monotonic()) > 0:
        for update in call("getUpdates", min(remaining, 15), offset=offset,
                           timeout=min(10, max(0, int(remaining) - 1)), allowed_updates='["message"]'):
            offset = max(offset, update["update_id"] + 1)
            message = update.get("message", {})
            chat = message.get("chat", {})
            sender = message.get("from", {})
            chat_id = chat.get("id", 0)
            if (chat.get("type") == "private" and message.get("text") == "friday setup"
                    and type(chat_id) is int and chat_id > 0 and chat_id == sender.get("id")):
                print(chat_id)
                sys.exit(0)
except (OSError, ValueError, KeyError, TypeError):
    sys.exit("Telegram verification failed. Check the token and stop any other process polling this bot.")
sys.exit("No private Telegram setup message received within 120 seconds.")
PY
}

if [[ $channels == *telegram* ]] && ! keep_env config/telegram.env TELEGRAM_BOT_TOKEN TELEGRAM_ALLOWED_USERS; then
    printf 'Send /newbot to the official @BotFather in Telegram and follow the prompts to get the bot token.\n'
    telegram_token='' telegram_owner=''
    input telegram_token TELEGRAM_BOT_TOKEN 'Telegram bot token:'
    if (( non_interactive )); then
        input telegram_owner TELEGRAM_ALLOWED_USERS 'Telegram private chat ID:' visible
        [[ $telegram_owner =~ ^[1-9][0-9]*$ ]] || die 'FRIDAY_INSTALL_TELEGRAM_ALLOWED_USERS must be one positive numeric Telegram ID.'
    fi
    if (( ! dry_run || non_interactive )); then
        [[ $telegram_token =~ ^[0-9]+:[A-Za-z0-9_-]+$ ]] || die 'Use the bot token provided by @BotFather.'
    fi
    if (( dry_run )); then
        plan 'Verify the Telegram token with getMe.'
        if (( ! non_interactive )); then plan 'Poll Telegram for a private setup message for up to 120 seconds and confirm the chat ID.'; fi
    elif (( non_interactive )); then
        telegram_chat
    else
        telegram_owner=$(telegram_chat)
        printf 'Authorize Telegram private chat %s? [y/N] ' "$telegram_owner" >&2
        read -r answer || die 'Telegram chat confirmation is required.'
        [[ $answer == [yY] || $answer == [yY][eE][sS] ]] || die 'Telegram chat was not confirmed.'
    fi
    write_env config/telegram.env "TELEGRAM_BOT_TOKEN=$telegram_token" "TELEGRAM_ALLOWED_USERS=$telegram_owner"
    unset telegram_token telegram_owner
fi

python3 -B - "$provider" "$dry_run" "$non_interactive" 3<&0 <<'PY'
import fcntl
import json
import os
import sys
from pathlib import Path
from tempfile import NamedTemporaryFile

sys.path.insert(0, "bin")
from friday_providers import ConfigError, codex_models, validate_codex

provider, dry_run, non_interactive = sys.argv[1:]
path = Path("config/runtime.json")
settings = {"provider": provider}

try:
    if provider == "codex":
        models = codex_models()
        if models is None:
            print("Codex models cache unavailable. You can enter a model slug and effort manually.")
        else:
            print("Codex models and reasoning efforts:")
            print("  default (use the Codex CLI defaults)")
            for model in models:
                print(f"  {model.slug} ({', '.join(('default', *model.efforts))})")

        model = effort = "default"
        if dry_run == non_interactive == "0":
            sys.stdin = os.fdopen(3)
            model = input("Codex model [default]: ").strip() or "default"
            effort = input("Codex reasoning effort [default]: ").strip() or "default"
        validate_codex(model, effort)
        settings["codex"] = {"model": model, "effort": effort}

    if dry_run == "1":
        print(f"[dry-run] Update {path} with mode 600: {json.dumps(settings)}")
    else:
        path.parent.mkdir(exist_ok=True)
        directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            fcntl.flock(directory, fcntl.LOCK_EX)
            try:
                runtime = json.loads(path.read_text(encoding="utf-8"))
            except FileNotFoundError:
                runtime = {}
            if not isinstance(runtime, dict):
                raise ConfigError(f"{path} must contain a JSON object.")
            if provider == "codex":
                codex = runtime.get("codex", {})
                if not isinstance(codex, dict):
                    raise ConfigError(f"The codex setting in {path} must contain a JSON object.")
                settings["codex"] = {**codex, **settings["codex"]}
            runtime.update(settings)
            with NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as stream:
                temporary = Path(stream.name)
                try:
                    json.dump(runtime, stream, indent=2)
                    stream.write("\n")
                    stream.close()
                    temporary.replace(path)
                finally:
                    temporary.unlink(missing_ok=True)
        finally:
            os.close(directory)
except ConfigError as error:
    sys.exit(f"Error: {error}")
except EOFError:
    sys.exit("Error: Input ended before Codex setup was complete.")
except (OSError, ValueError, RecursionError):
    sys.exit(f"Error: Could not update {path}. Check that it contains valid JSON and is writable.")
PY

run mkdir -p "${unit%/*}"
if (( dry_run )); then
    plan "Generate $unit from systemd/friday.service for $root."
else
    python3 - "$root" "$unit" <<'PY'
import json
import os
import sys
from pathlib import Path
from tempfile import NamedTemporaryFile

root, unit = sys.argv[1:]
root = root.replace("%", "%%")
template = Path("systemd/friday.service").read_text()
working_directory = root + ("/." if root[-1].isspace() or root.endswith("\\") else "")
template = template.replace("WorkingDirectory=%h/friday", f"WorkingDirectory={working_directory}")
executable = json.dumps(root + "/.venv/bin/python", ensure_ascii=False)
script = json.dumps(root + "/bin/fridayd.py", ensure_ascii=False)
path = json.dumps("PATH=" + os.environ["PATH"].replace("%", "%%"), ensure_ascii=False)
template = template.replace("ExecStart=%h/friday/.venv/bin/python %h/friday/bin/fridayd.py",
                            f"ExecStart=:{executable} {script}\nEnvironment={path}")
with NamedTemporaryFile(mode="w", dir=Path(unit).parent, delete=False) as stream:
    temporary = Path(stream.name)
    try:
        stream.write(template)
        stream.close()
        temporary.replace(unit)
    finally:
        temporary.unlink(missing_ok=True)
PY
fi
run systemctl --user daemon-reload
run systemctl --user enable --now friday.service
printf 'To keep Friday running after logout, run: loginctl enable-linger "%s"\n' "${USER:-$(id -un)}"

if (( dry_run )); then
    plan 'Wait up to 30 seconds for bin/fridayctl status to report success.'
elif ! timeout 30 bash -c 'until bin/fridayctl status >/dev/null 2>&1; do sleep 1; done'; then
    die 'Friday did not become ready within 30 seconds. Check journalctl --user -u friday.service and docs/RUNBOOK.md.'
fi
printf 'Send Friday a DM and try !status.\nLogs: journalctl --user -u friday.service -f\nDocs: docs/CHANNELS.md and docs/RUNBOOK.md\n'
