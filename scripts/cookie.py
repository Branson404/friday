#!/usr/bin/env python3
"""Cookie store: saved references to tasks, agent sessions and pending work (see SOUL.md and the `cookies` skill).

A cookie is a pointer plus a checkpoint, not the work itself. Store: ~/friday/data/cookies/<slug>/cookie.json (+ cookie.md view, + artifacts).

  cookie.py list
  cookie.py show  <ref>          # full details (objective, context, progress, completed, pending, process, references)
  cookie.py state <ref>          # exact state when paused or last saved
  cookie.py save  [--json FILE]  # upsert from JSON (file or stdin); merges by name; lists are replaced when given
  cookie.py resume <ref>         # prints the resume plan and honesty note; the agent then does the restore
  cookie.py mark  <ref> status [note]   # set status (saved|paused|active|pending|resumed|done) and log a note
  cookie.py delete <ref> [--purge-artifacts]   # removes the reference and metadata only
<ref> = list number, cookie id, name, or a unique part of the name.
"""
import json, re, secrets, shutil, sys
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1] / "data/cookies"
STATUSES = {"saved", "paused", "active", "pending", "resumed", "done"}
KINDS = {"session", "task", "pending", "other"}


def now():
    return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")


def slug(name):
    return re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-") or "cookie"


def load_all():
    out = []
    for d in sorted(ROOT.glob("*/cookie.json")):
        try:
            c = json.loads(d.read_text())
            c["_dir"] = d.parent
            out.append(c)
        except Exception:
            pass
    out.sort(key=lambda c: (c.get("created", ""), c.get("name", "")))
    return out


def find(ref):
    cs = load_all()
    if ref.isdigit() and 1 <= int(ref) <= len(cs):
        return cs[int(ref) - 1]
    low = ref.lower()
    for key in ("id", "name"):
        for c in cs:
            if str(c.get(key, "")).lower() == low:
                return c
    hits = [c for c in cs if low in c.get("name", "").lower() or low == c["_dir"].name]
    if len(hits) == 1:
        return hits[0]
    sys.exit(f"cookie not found or ambiguous: {ref!r} ({len(hits)} matches). Use `cookie.py list`.")


def render_md(c):
    def bullets(xs):
        return "\n".join(f"- {x}" for x in xs) if xs else "- none"
    ctx = c.get("context") or {}
    proc = c.get("process") or {}
    ses = c.get("session_ref") or {}
    pause = c.get("pause") or {}
    lines = [f"# Cookie: {c['name']}", "",
             f"- ID: `{c['id']}`  |  Kind: {c.get('kind')}  |  Status: **{c.get('status')}**",
             f"- Created: {c.get('created')}  |  Updated: {c.get('updated')}",
             f"- Description: {c.get('description', '')}", "",
             "## Objective", c.get("objective", ""), "",
             "## Progress", c.get("progress", ""), "",
             "## Completed", bullets(c.get("completed")), "",
             "## Pending", bullets(c.get("pending")), "",
             "## Context", "\n".join(f"- {k}: {v}" for k, v in ctx.items()) or "- none", "",
             "## Process / session",
             f"- Process: pid {proc.get('pid', 'n/a')}, command `{proc.get('command', 'n/a')}`, state when saved: {proc.get('state', 'n/a')}",
             f"- Session reference: {ses.get('type', 'n/a')} `{ses.get('id', 'n/a')}`; resume command: `{ses.get('resume_cmd', 'n/a')}`",
             f"- Pause: method {pause.get('method', 'n/a')}; graceful: {pause.get('graceful', 'n/a')}; {pause.get('notes', '')}",
             f"- Restore fidelity: **{c.get('restore_fidelity', 'checkpoint')}** (exact = the original session resumes; checkpoint = a new run continues from the saved state)", "",
             "## References", bullets(c.get("links")), ""]
    if c.get("checkpoint"):
        lines += ["## Checkpoint notes", c["checkpoint"], ""]
    if c.get("log"):
        lines += ["## Log", bullets([f"{e['t']}: {e['note']}" for e in c["log"]]), ""]
    return "\n".join(lines)


def write(c):
    d = c.pop("_dir", None) or ROOT / slug(c["name"])
    d.mkdir(parents=True, exist_ok=True)
    c["updated"] = now()
    (d / "cookie.json").write_text(json.dumps(c, indent=2, ensure_ascii=False))
    (d / "cookie.md").write_text(render_md(c))
    c["_dir"] = d


def cmd_list():
    cs = load_all()
    if not cs:
        print("No cookies saved.")
    for i, c in enumerate(cs, 1):
        print(f"{i}. {c['name']} [{c.get('status')}] ({c.get('kind')}): {c.get('description', '')}")


def cmd_save(args):
    raw = Path(args[args.index("--json") + 1]).read_text() if "--json" in args else sys.stdin.read()
    p = json.loads(raw)
    if not p.get("name"):
        sys.exit("save needs a name")
    cs = {c["name"].lower(): c for c in load_all()}
    c = cs.get(p["name"].lower())
    if c:
        c.update({k: v for k, v in p.items() if v not in (None, "")})
    else:
        c = {"id": f"ck-{datetime.now(timezone.utc):%Y%m%d}-{secrets.token_hex(2)}", "created": now(), "log": []}
        c.update(p)
    c.setdefault("kind", "task"); c.setdefault("status", "saved"); c.setdefault("restore_fidelity", "checkpoint")
    if c["kind"] not in KINDS or c["status"] not in STATUSES:
        print(f"note: kind {c['kind']!r} / status {c['status']!r} outside the standard set; kept as given.", file=sys.stderr)
    c.setdefault("log", []).append({"t": now(), "note": f"saved ({c['status']})"})
    write(c)
    print(f"saved cookie {c['name']!r} id {c['id']} status {c['status']} at {c['_dir']}")


def cmd_show(ref, state_only=False):
    c = find(ref)
    if state_only:
        print(f"{c['name']} [{c.get('status')}] saved {c.get('updated')}, fidelity {c.get('restore_fidelity')}")
        print("Progress:", c.get("progress", ""))
        print("Process:", json.dumps(c.get("process", {})))
        print("Context:", json.dumps(c.get("context", {})))
        print("Pending:", "; ".join(c.get("pending", [])) or "none")
        return
    print(render_md(c))


def cmd_resume(ref):
    c = find(ref)
    ses = c.get("session_ref") or {}
    print(f"RESUME PLAN for {c['name']!r} (status {c.get('status')}, fidelity {c.get('restore_fidelity')})")
    print("1. Check live state first: working tree, branch, commit and processes named in `show`; no other agent may be editing.")
    print("2. Do not repeat completed work. Continue with: " + ("; ".join(c.get("pending", [])) or "see objective/progress"))
    if ses.get("resume_cmd"):
        print("3. Resume command (exact session if still available, otherwise continue from the checkpoint): " + ses["resume_cmd"])
    if c.get("restore_fidelity") != "exact":
        print("NOTE: the original execution state cannot be restored byte for byte; say so and continue from the saved checkpoint.")
    print("4. After resuming, run: cookie.py mark <ref> resumed \"what was resumed\"; when finished mark it done.")


def cmd_mark(ref, status, note=""):
    c = find(ref)
    c["status"] = status
    c.setdefault("log", []).append({"t": now(), "note": f"status -> {status}" + (f": {note}" if note else "")})
    write(c)
    print(f"{c['name']} -> {status}")


def cmd_delete(ref, purge):
    c = find(ref)
    d = c["_dir"]
    keep = [p.name for p in d.iterdir() if p.name not in ("cookie.json", "cookie.md")]
    if purge or not keep:
        shutil.rmtree(d)
        print(f"deleted cookie {c['name']!r} and its folder")
    else:
        (d / "cookie.json").unlink(); (d / "cookie.md").unlink()
        print(f"deleted cookie {c['name']!r} (reference and metadata); kept artifacts in {d}: {', '.join(keep)}")
    print("The underlying work (repo, sessions, processes) was not touched.")


def main():
    a = sys.argv[1:]
    if not a or a[0] in ("-h", "--help"):
        print(__doc__); return
    ROOT.mkdir(parents=True, exist_ok=True)
    op = a[0]
    if op == "list": cmd_list()
    elif op == "save": cmd_save(a[1:])
    elif op == "show" and len(a) > 1: cmd_show(a[1])
    elif op == "state" and len(a) > 1: cmd_show(a[1], True)
    elif op == "resume" and len(a) > 1: cmd_resume(a[1])
    elif op == "mark" and len(a) > 2: cmd_mark(a[1], a[2], " ".join(a[3:]))
    elif op == "delete" and len(a) > 1: cmd_delete(a[1], "--purge-artifacts" in a)
    else: print(__doc__)


main()
