import json
import re
from collections import Counter
from pathlib import Path

from tools import gen_command_table

ROOT = Path(__file__).resolve().parents[1]


def test_command_reference_lists_each_registered_command_once_in_its_tier():
    commands = json.loads((ROOT / "config/commands.json").read_text(encoding="utf-8"))
    expected = Counter((entry["tier"], entry["name"]) for entry in commands)
    document = (ROOT / "docs/COMMANDS.md").read_text(encoding="utf-8")
    observed = Counter()
    tier = None
    for line in document.splitlines():
        heading = re.fullmatch(r"## .+ \(`(local|prompt|na)`\)", line)
        if heading:
            tier = heading[1]
        row = re.match(r"^\| `([a-z0-9_-]+)` \|", line)
        if row:
            observed[tier, row[1]] += 1
    assert sum(expected.values()) == 108
    assert set(expected.values()) == {1}
    assert observed == expected


def test_registration_and_current_arguments_in_default_render():
    document = gen_command_table.render(ROOT)
    rows = {line.split(" | ", 1)[0]: line for line in document.splitlines() if line.startswith("| `")}
    assert "`/approve`, `!approve`" in rows["| `approve`"]
    assert "`/status`" not in rows["| `status`"]
    assert "`!status`" in rows["| `status`"]
    assert "registered Friday wrapper" in document
    assert r"<json\|md\|html> <history-id>" in rows["| `save`"]


def test_cli_can_use_manifest_and_write_same_output(tmp_path, monkeypatch, capsys):
    (tmp_path / "config").mkdir()
    (tmp_path / "docs").mkdir()
    commands = [{"tier": "local", "name": "help", "aliases": ["h"], "handler": "help", "args_hint": ""}]
    (tmp_path / "config/commands.json").write_text(json.dumps(commands), encoding="utf-8")
    manifest = tmp_path / "manifest.json"
    manifest.write_text(json.dumps({
        "features": {"slash_commands": [{"command": "/friday"}, {"command": "/h"}]},
    }), encoding="utf-8")
    monkeypatch.setattr(gen_command_table, "ROOT", tmp_path)

    args = ["--manifest", str(manifest)]
    gen_command_table.main(args)
    output = capsys.readouterr().out
    assert "registered Friday wrapper" in output
    assert "`/h`, `!help`" in output
    assert "owner registers" not in output
    gen_command_table.main([*args, "--write"])
    assert (tmp_path / "docs/COMMANDS.md").read_text(encoding="utf-8") == output
