#!/usr/bin/env python3
"""Ask Claude Sonnet 5.5 (high effort) for read-only advice. Advice only: Claude gets NO tools and cannot touch files.

usage:
  advise.py "question" [file ...]            # question as an argument, optional files as context
  echo "question + context" | advise.py -    # question on stdin
Prints the advice, or a line starting with ADVICE UNAVAILABLE and the reason (then carry on without it).
Guards: <=12 calls/hour, 20 s apart, <=60k chars, credential-like files refused, key-like strings redacted.
"""
import json, os, re, subprocess, sys, time
from pathlib import Path

MODEL, EFFORT = "claude-sonnet-5-5", "high"
DATA = Path(__file__).resolve().parents[4] / "data"
LOG = DATA / "advise/advise.log"
SCRATCH = LOG.parent / "scratch"
MAX_CHARS, MAX_FILE, MAX_PER_HOUR, GAP_S, TIMEOUT_S = 60000, 14000, 12, 20, 300
BAD_PATH = re.compile(r"(^|/)(\.env[^/]*|id_(rsa|ed25519)[^/]*|auth\.json|credentials[^/]*|.*\.(pem|key|p12)|\.npmrc|\.netrc)$|/\.ssh/|/\.aws/|/\.claude/|/\.codex/", re.I)
SECRET = re.compile(r"(sk-[A-Za-z0-9_\-]{16,}|ghp_[A-Za-z0-9]{20,}|AKIA[0-9A-Z]{16}|xox[baprs]-[A-Za-z0-9\-]{10,}|eyJ[A-Za-z0-9_\-]{20,}\.[A-Za-z0-9_\-]{10,}\.[A-Za-z0-9_\-]{10,}|(?i:(password|secret|token|api[_-]?key)\s*[:=]\s*\S{8,}))")

PREAMBLE = (
    "You are a senior engineer advising a coding agent. "
    "You can read only what is pasted below and cannot run anything. Give direct, decision-ready advice: the recommended approach first, "
    "then the 2-4 biggest risks or mistakes to avoid, then concrete next steps. Prefer the simplest design that is production-safe. "
    "If the question lacks facts you need, state your assumption instead of asking. Under 450 words. No preamble."
)


def unavailable(why):
    print(f"ADVICE UNAVAILABLE: {why}. Continue with your own best judgement and note the open question in the progress file.")
    sys.exit(0)


def log(status, chars, secs):
    LOG.parent.mkdir(parents=True, exist_ok=True)
    with LOG.open("a") as f:
        f.write(json.dumps({"t": int(time.time()), "status": status, "chars": chars, "secs": round(secs, 1)}) + "\n")


def recent():
    try:
        rows = [json.loads(l) for l in LOG.read_text().splitlines()[-50:]]
    except Exception:
        return []
    return [r for r in rows if time.time() - r["t"] < 3600]


def main():
    if os.environ.get("FRIDAY_OFFLINE") == "1":
        unavailable("Friday is offline")
    args = sys.argv[1:]
    if not args:
        unavailable("no question given")
    question = sys.stdin.read() if args[0] == "-" else args[0]
    parts = [PREAMBLE, "## Question\n" + question.strip()]
    for p in ([] if args[0] == "-" else args[1:]):
        path = Path(p).expanduser().resolve()
        if BAD_PATH.search(str(path)):
            unavailable(f"refusing credential-like path {path.name}")
        try:
            text = path.read_text(errors="replace")
        except Exception as e:
            unavailable(f"cannot read {p}: {e}")
        if len(text) > MAX_FILE:
            text = text[:MAX_FILE] + f"\n[... truncated {len(text) - MAX_FILE} chars]"
        parts.append(f"## File: {p}\n```\n{text}\n```")
    prompt = SECRET.sub("[REDACTED]", "\n\n".join(parts))[:MAX_CHARS]
    rows = recent()
    if len(rows) >= MAX_PER_HOUR:
        unavailable(f"rate limit reached ({MAX_PER_HOUR}/hour)")
    if rows:
        remaining = GAP_S - (time.time() - rows[-1]["t"])
        if remaining > 0:
            time.sleep(remaining)
    SCRATCH.mkdir(parents=True, exist_ok=True)
    t0 = time.time()
    try:
        r = subprocess.run(["claude", "-p", "--model", MODEL, "--effort", EFFORT, "--tools", "",
                            "--safe-mode", "--strict-mcp-config", "--no-session-persistence"],
                           input=prompt, capture_output=True, text=True, timeout=TIMEOUT_S, cwd=SCRATCH)
    except OSError:
        unavailable("Claude Code could not be started")
    except subprocess.TimeoutExpired:
        log("timeout", len(prompt), time.time() - t0)
        unavailable(f"Claude did not answer within {TIMEOUT_S}s")
    out = (r.stdout or "").strip()
    if r.returncode != 0 or not out:
        log("error", len(prompt), time.time() - t0)
        unavailable("Claude call failed")
    if re.search(r"usage limit|rate limit|limit reached", out[:200], re.I):
        log("limit", len(prompt), time.time() - t0)
        unavailable("Claude usage limit reached")
    log("ok", len(prompt), time.time() - t0)
    print(f"[Advice from {MODEL}, {EFFORT} effort]\n{out}")


if __name__ == "__main__":
    main()
