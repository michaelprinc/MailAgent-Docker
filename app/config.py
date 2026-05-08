from __future__ import annotations

import os
from functools import lru_cache
from pathlib import Path
from typing import Any

import yaml


class ConfigLoadError(RuntimeError):
    pass


def _read_yaml(path: Path) -> dict[str, Any]:
    if not path.is_file():
        raise ConfigLoadError(f"Configuration file was not found: {path}")

    with path.open("r", encoding="utf-8") as handle:
        data = yaml.safe_load(handle) or {}

    if not isinstance(data, dict):
        raise ConfigLoadError(f"Configuration root must be an object: {path}")

    return data


def _has_value(value: Any) -> bool:
    return isinstance(value, str) and bool(value.strip())


@lru_cache(maxsize=1)
def load_runtime_bundle() -> dict[str, Any]:
    runtime_path = os.environ.get("MAIL_TRIAGE_APP_CONFIG")
    if not runtime_path:
        raise ConfigLoadError("MAIL_TRIAGE_APP_CONFIG is not set.")

    runtime_config = _read_yaml(Path(runtime_path))
    profile_path_value = os.environ.get("MAIL_TRIAGE_WORKFLOW_PROFILE")
    if not profile_path_value:
        profile_path_value = runtime_config.get("paths", {}).get("workflow_profile")

    if not profile_path_value:
        raise ConfigLoadError("MAIL_TRIAGE_WORKFLOW_PROFILE is not set.")

    workflow_profile = _read_yaml(Path(profile_path_value))
    return {
        "runtime": runtime_config,
        "workflow": workflow_profile,
    }


def build_summary(bundle: dict[str, Any]) -> dict[str, Any]:
    runtime = bundle["runtime"]
    workflow = bundle["workflow"]
    integrations = runtime.get("integrations", {})
    models = runtime.get("models", {})
    routing = runtime.get("routing", {})
    automation = runtime.get("automation", {})

    gmail = integrations.get("gmail", {})
    sheets = integrations.get("google_sheets", {})
    telegram = integrations.get("telegram", {})
    discord = integrations.get("discord", {})
    tasks = integrations.get("tasks", {})

    gmail_ready = all(
        _has_value(gmail.get("auth", {}).get(key))
        for key in ("client_id", "client_secret", "refresh_token")
    )
    sheets_ready = all(
        _has_value(sheets.get(key))
        for key in (
            "credentials_json",
            "rules_spreadsheet_id",
            "qa_spreadsheet_id",
            "log_spreadsheet_id",
        )
    )
    sheets_instructions_enabled = bool(sheets.get("instruction_enabled", False))
    sheets_instructions_ready = sheets_instructions_enabled and all(
        _has_value(sheets.get(key))
        for key in ("instruction_spreadsheet_id", "instruction_range")
    )
    telegram_enabled = bool(telegram.get("enabled", False))
    telegram_ready = telegram_enabled and all(
        _has_value(telegram.get(key))
        for key in ("bot_token", "chat_id")
    )
    discord_enabled = bool(discord.get("enabled", False))
    discord_ready = discord_enabled and _has_value(discord.get("webhook_url"))
    discord_approvals_enabled = discord_enabled and bool(discord.get("approvals_enabled", False))
    discord_approvals_ready = discord_approvals_enabled and all(
        _has_value(discord.get(key)) for key in ("bot_token", "channel_id")
    )
    tasks_ready = all(_has_value(tasks.get(key)) for key in ("api_token", "project_id"))

    local_gemma = models.get("local_gemma", {})
    local_gemma_prepared = all(
        _has_value(local_gemma.get(key)) for key in ("base_url", "model")
    )

    workflow_routing = workflow.get("workflow", {}).get("routing", {})
    agents = workflow_routing.get("agents", [])
    agent_ids = [agent.get("id") for agent in agents if isinstance(agent, dict)]

    return {
        "service": runtime.get("service", {}).get("name", "mail-triage-agent"),
        "log_level": runtime.get("service", {}).get("log_level", "INFO"),
        "model_mode": models.get("active_mode", "Configured"),
        "active_provider": models.get("active_provider", "configured"),
        "local_gemma_prepared": local_gemma_prepared,
        "automation": {
            "enabled": bool(automation.get("enabled", False)),
            "max_per_poll": automation.get("max_per_poll", 3),
        },
        "integrations": {
            "gmail_ready": gmail_ready,
            "google_sheets_ready": sheets_ready,
            "google_sheets_instructions_enabled": sheets_instructions_enabled,
            "google_sheets_instructions_ready": sheets_instructions_ready,
            "telegram_enabled": telegram_enabled,
            "telegram_ready": telegram_ready,
            "discord_enabled": discord_enabled,
            "discord_ready": discord_ready,
            "discord_approvals_enabled": discord_approvals_enabled,
            "discord_approvals_ready": discord_approvals_ready,
            "tasks_ready": tasks_ready,
        },
        "routing": {
            "default_agent": routing.get("default_agent", "other"),
            "agents": agent_ids,
        },
    }
