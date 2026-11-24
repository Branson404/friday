"""Provider setting validation and Codex model discovery."""

from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass
from pathlib import Path

MODEL_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:@/+\-]*")
EFFORT_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]*")
PROVIDERS = ("claude", "codex")


class ConfigError(ValueError):
    """Configuration errors safe to show without exposing file contents."""


@dataclass(frozen=True)
class CodexModel:
    slug: str
    display_name: str
    efforts: tuple[str, ...]


@dataclass(frozen=True)
class CodexSettings:
    model: str = "default"
    effort: str = "default"


def codex_models() -> list[CodexModel] | None:
    override = os.environ.get("FRIDAY_CODEX_MODELS_CACHE")
    path = Path(override) if override else Path.home() / ".codex/models_cache.json"
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        entries = data["models"]
    except (OSError, ValueError, RecursionError, KeyError, TypeError):
        return None
    if not isinstance(entries, list):
        return None

    models = []
    for entry in entries:
        if not isinstance(entry, dict) or entry.get("visibility") != "list":
            continue
        slug = entry.get("slug")
        if not isinstance(slug, str) or not MODEL_NAME.fullmatch(slug):
            continue
        levels = entry.get("supported_reasoning_levels", [])
        efforts = tuple(dict.fromkeys(
            level["effort"] for level in levels
            if isinstance(level, dict) and isinstance(level.get("effort"), str)
            and EFFORT_NAME.fullmatch(level["effort"])
        )) if isinstance(levels, list) else ()
        name = entry.get("display_name")
        priority = entry.get("priority")
        models.append((priority if type(priority) is int else float("inf"), CodexModel(
            slug, name if isinstance(name, str) and name else slug, efforts,
        )))
    return [model for _, model in sorted(models, key=lambda item: item[0])]


def validate_codex(model: object, effort: object) -> None:
    models = codex_models()
    model_choices = ["default"]
    if models is not None:
        model_choices.extend(entry.slug for entry in models)
    if (
        not isinstance(model, str) or not MODEL_NAME.fullmatch(model)
        or (models is not None and model not in model_choices)
    ):
        choices = ", ".join(model_choices) if models is not None else "default or a safe model slug"
        raise ConfigError(f"invalid Codex model in config/runtime.json (valid choices: {choices})")

    effort_choices = ["default"]
    if models is not None:
        effort_choices.extend(dict.fromkeys(
            level for entry in models if model == "default" or entry.slug == model
            for level in entry.efforts if level != "default"
        ))
    if (
        not isinstance(effort, str) or not EFFORT_NAME.fullmatch(effort)
        or (models is not None and effort not in effort_choices)
    ):
        choices = ", ".join(effort_choices) if models is not None else "default or a safe effort name"
        raise ConfigError(f"invalid Codex effort in config/runtime.json (valid choices: {choices})")


def codex_exec_command(
    executable: str, root: Path, settings: CodexSettings, prompt: str, *,
    sandbox: str | None, session: str | None = None,
) -> list[str]:
    command = [executable, "exec"]
    if session is not None:
        command.extend(("resume", session))
    command.extend(("--json", "-C", str(root), "--skip-git-repo-check"))
    if settings.model != "default":
        command.extend(("-m", settings.model))
    if settings.effort != "default":
        command.extend(("-c", f"model_reasoning_effort={json.dumps(settings.effort)}"))
    if sandbox is None:
        command.append("--dangerously-bypass-approvals-and-sandbox")
    else:
        command.extend(("--sandbox", sandbox))
    return [*command, "--", prompt]


def codex_agent_message(event: object) -> str | None:
    if not isinstance(event, dict) or event.get("type") != "item.completed":
        return None
    item = event.get("item")
    if isinstance(item, dict) and item.get("type") == "agent_message" and isinstance(item.get("text"), str):
        return item["text"]
    return None
