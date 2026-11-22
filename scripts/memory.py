#!/usr/bin/env python3
"""Friday's stateful memory (SQLite): standing memories, improvement signals, proposals, change log.

DB: ~/friday/data/friday.db (separate from the read-only conversation archive).

  memory.py recall [--kind K] [--q TEXT]        # active memories, compact (run at session start)
  memory.py remember KIND "text" [--key K]      # KIND: rule | delegation | preference | fact | lesson
                                                #   mind kinds: mission | constraint | owner-profile | understanding
                                                #               | hypothesis | decision
  memory.py update ID "text"                    # revise an entry (old text kept in memory_history); use for
                                                #   `understanding`, `hypothesis`; never rewrite the owner's own words
  memory.py forget ID                           # retire (soft delete, kept for history)
  memory.py experiment add "title" --hypothesis H --cost-inr N --cost-hours N --success S --kill K
  memory.py experiment list [--all]             # open experiments by default
  memory.py experiment close ID won|lost|killed|parked "result / what we learned"
  memory.py signal add AREA SEVERITY "note"     # SEVERITY: low | med | high
  memory.py signal list [--all]                 # open signals by default
  memory.py signal close ID [note]
  memory.py proposal add "title" --why W --risk R --rollback B [--signals 1,2]
  memory.py proposal list [--all]
  memory.py proposal decide ID approved|rejected|done [note]   # only after the admin decides
  memory.py log ACTION TARGET [--tier N] [--backup PATH] [--result TEXT]   # audit trail of changes made
  memory.py log list [N]
"""
import argparse, os, sqlite3, sys
from datetime import datetime, timezone
from pathlib import Path

DB = Path(__file__).resolve().parents[1] / "data/friday.db"
KINDS = {"rule", "delegation", "preference", "fact", "lesson",
         # the "mind" layer: what Friday knows about the owner's direction. Goals live here, never in CLAUDE.md.
         "mission", "constraint", "owner-profile", "understanding", "hypothesis", "decision"}

SCHEMA = """
CREATE TABLE IF NOT EXISTS memory(
  id INTEGER PRIMARY KEY, kind TEXT NOT NULL, key TEXT, content TEXT NOT NULL,
  status TEXT NOT NULL DEFAULT 'active', created TEXT NOT NULL, updated TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS signals(
  id INTEGER PRIMARY KEY, area TEXT NOT NULL, severity TEXT NOT NULL, note TEXT NOT NULL,
  status TEXT NOT NULL DEFAULT 'open', created TEXT NOT NULL, closed TEXT, close_note TEXT);
CREATE TABLE IF NOT EXISTS proposals(
  id INTEGER PRIMARY KEY, title TEXT NOT NULL, why TEXT, risk TEXT, rollback TEXT, signal_ids TEXT,
  status TEXT NOT NULL DEFAULT 'proposed', created TEXT NOT NULL, decided TEXT, decision_note TEXT);
CREATE TABLE IF NOT EXISTS changelog(
  id INTEGER PRIMARY KEY, ts TEXT NOT NULL, action TEXT NOT NULL, target TEXT NOT NULL,
  tier INTEGER, backup TEXT, result TEXT);
CREATE TABLE IF NOT EXISTS memory_history(
  id INTEGER PRIMARY KEY, memory_id INTEGER NOT NULL, old_content TEXT NOT NULL, ts TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS experiments(
  id INTEGER PRIMARY KEY, title TEXT NOT NULL, hypothesis TEXT, cost_inr REAL, cost_hours REAL,
  success TEXT, kill TEXT, status TEXT NOT NULL DEFAULT 'open', result TEXT, created TEXT NOT NULL, closed TEXT);
CREATE INDEX IF NOT EXISTS idx_mem_status ON memory(status, kind);
CREATE INDEX IF NOT EXISTS idx_sig_status ON signals(status);
"""


def now():
    return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")


def conn(*, read_only: bool = False) -> sqlite3.Connection:
    if read_only:
        if DB.exists():
            c = sqlite3.connect(DB.resolve().as_uri() + "?mode=ro", uri=True, timeout=10)
        else:
            c = sqlite3.connect(":memory:")
            c.executescript(SCHEMA)
    else:
        DB.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        fd = os.open(DB, os.O_CREAT | os.O_WRONLY, 0o600)
        os.close(fd)
        c = sqlite3.connect(DB, timeout=10)
        c.execute("PRAGMA journal_mode=WAL")
        c.executescript(SCHEMA)
    c.row_factory = sqlite3.Row
    return c


def die(msg):
    sys.exit(f"error: {msg}")


def main():
    a = sys.argv[1:]
    if not a or a[0] in ("-h", "--help"):
        print(__doc__)
        return
    cmd, rest = a[0], a[1:]
    read_only = (cmd == "recall" or cmd == "log" and rest[:1] == ["list"]
                 or cmd in {"signal", "proposal", "experiment"} and (not rest or rest[0] == "list"))
    c = conn(read_only=read_only)

    if cmd == "recall":
        p = argparse.ArgumentParser(); p.add_argument("--kind"); p.add_argument("--q")
        o = p.parse_args(rest)
        sql, args = "SELECT * FROM memory WHERE status='active'", []
        if o.kind: sql += " AND kind=?"; args.append(o.kind)
        if o.q: sql += " AND (content LIKE ? OR key LIKE ?)"; args += [f"%{o.q}%"] * 2
        rows = c.execute(sql + " ORDER BY kind, id", args).fetchall()
        for r in rows:
            print(f"#{r['id']} [{r['kind']}]{' ' + r['key'] + ':' if r['key'] else ''} {r['content']}")
        if not rows: print("(no memories)")

    elif cmd == "remember":
        p = argparse.ArgumentParser(); p.add_argument("kind"); p.add_argument("text"); p.add_argument("--key")
        o = p.parse_args(rest)
        if o.kind not in KINDS: die(f"kind must be one of {sorted(KINDS)}")
        cur = c.execute("INSERT INTO memory(kind,key,content,created,updated) VALUES(?,?,?,?,?)",
                        (o.kind, o.key, o.text, now(), now()))
        c.commit(); print(f"saved memory #{cur.lastrowid}")

    elif cmd == "update":
        if len(rest) < 2: die('update ID "new text"')
        mid = int(rest[0])
        row = c.execute("SELECT content FROM memory WHERE id=? AND status='active'", (mid,)).fetchone()
        if not row: die("no such active memory")
        c.execute("INSERT INTO memory_history(memory_id,old_content,ts) VALUES(?,?,?)", (mid, row["content"], now()))
        c.execute("UPDATE memory SET content=?, updated=? WHERE id=?", (rest[1], now(), mid))
        c.commit(); print(f"updated memory #{mid} (old text kept in history)")

    elif cmd == "experiment":
        sub, r = (rest[0], rest[1:]) if rest else ("list", [])
        if sub == "add":
            p = argparse.ArgumentParser(); p.add_argument("title")
            p.add_argument("--hypothesis", required=True); p.add_argument("--cost-inr", type=float, default=0)
            p.add_argument("--cost-hours", type=float, default=0)
            p.add_argument("--success", required=True); p.add_argument("--kill", required=True)
            o = p.parse_args(r)
            cur = c.execute("INSERT INTO experiments(title,hypothesis,cost_inr,cost_hours,success,kill,created) "
                            "VALUES(?,?,?,?,?,?,?)",
                            (o.title, o.hypothesis, o.cost_inr, o.cost_hours, o.success, o.kill, now()))
            c.commit(); print(f"experiment #{cur.lastrowid} (proposal only; the owner decides whether to run it)")
        elif sub == "list":
            q = "SELECT * FROM experiments" + ("" if "--all" in r else " WHERE status='open'") + " ORDER BY id"
            for s in c.execute(q):
                print(f"#{s['id']} [{s['status']}] {s['title']} | if: {s['hypothesis']} | cost: Rs{s['cost_inr']:g} + {s['cost_hours']:g}h"
                      f" | win: {s['success']} | kill: {s['kill']}" + (f" | result: {s['result']}" if s['result'] else ""))
        elif sub == "close":
            if len(r) < 2 or r[1] not in ("won", "lost", "killed", "parked"): die("experiment close ID won|lost|killed|parked [result]")
            c.execute("UPDATE experiments SET status=?, result=?, closed=? WHERE id=?",
                      (r[1], " ".join(r[2:]) or None, now(), int(r[0]))); c.commit(); print(r[1])
        else: die("experiment add|list|close")

    elif cmd == "forget":
        if not rest: die("forget ID")
        n = c.execute("UPDATE memory SET status='retired', updated=? WHERE id=?", (now(), int(rest[0]))).rowcount
        c.commit(); print("retired" if n else "no such id")

    elif cmd == "signal":
        sub, r = (rest[0], rest[1:]) if rest else ("list", [])
        if sub == "add":
            if len(r) < 3 or r[1] not in ("low", "med", "high"): die('signal add AREA low|med|high "note"')
            cur = c.execute("INSERT INTO signals(area,severity,note,created) VALUES(?,?,?,?)", (r[0], r[1], r[2], now()))
            c.commit(); print(f"signal #{cur.lastrowid}")
        elif sub == "list":
            q = "SELECT * FROM signals" + ("" if "--all" in r else " WHERE status='open'") + " ORDER BY id"
            for s in c.execute(q): print(f"#{s['id']} [{s['status']}] {s['area']}/{s['severity']}: {s['note']}")
        elif sub == "close":
            c.execute("UPDATE signals SET status='closed', closed=?, close_note=? WHERE id=?",
                      (now(), " ".join(r[1:]) or None, int(r[0]))); c.commit(); print("closed")
        else: die("signal add|list|close")

    elif cmd == "proposal":
        sub, r = (rest[0], rest[1:]) if rest else ("list", [])
        if sub == "add":
            p = argparse.ArgumentParser(); p.add_argument("title")
            for f in ("--why", "--risk", "--rollback", "--signals"): p.add_argument(f)
            o = p.parse_args(r)
            cur = c.execute("INSERT INTO proposals(title,why,risk,rollback,signal_ids,created) VALUES(?,?,?,?,?,?)",
                            (o.title, o.why, o.risk, o.rollback, o.signals, now()))
            c.commit(); print(f"proposal #{cur.lastrowid}")
        elif sub == "list":
            q = "SELECT * FROM proposals" + ("" if "--all" in r else " WHERE status='proposed'") + " ORDER BY id"
            for s in c.execute(q):
                print(f"#{s['id']} [{s['status']}] {s['title']} | why: {s['why']} | risk: {s['risk']} | rollback: {s['rollback']}")
        elif sub == "decide":
            if len(r) < 2 or r[1] not in ("approved", "rejected", "done"): die("proposal decide ID approved|rejected|done [note]")
            c.execute("UPDATE proposals SET status=?, decided=?, decision_note=? WHERE id=?",
                      (r[1], now(), " ".join(r[2:]) or None, int(r[0]))); c.commit(); print(r[1])
        else: die("proposal add|list|decide")

    elif cmd == "log":
        if rest and rest[0] == "list":
            n = int(rest[1]) if len(rest) > 1 else 20
            for s in c.execute("SELECT * FROM changelog ORDER BY id DESC LIMIT ?", (n,)):
                print(f"#{s['id']} {s['ts']} T{s['tier']} {s['action']} {s['target']} | backup: {s['backup']} | {s['result']}")
        else:
            p = argparse.ArgumentParser(); p.add_argument("action"); p.add_argument("target")
            p.add_argument("--tier", type=int); p.add_argument("--backup"); p.add_argument("--result")
            o = p.parse_args(rest)
            c.execute("INSERT INTO changelog(ts,action,target,tier,backup,result) VALUES(?,?,?,?,?,?)",
                      (now(), o.action, o.target, o.tier, o.backup, o.result)); c.commit(); print("logged")
    else:
        die(f"unknown command {cmd}")


if __name__ == "__main__":
    main()
