from __future__ import annotations

import asyncio
import base64
from datetime import datetime, timezone
from email.message import EmailMessage
from email.utils import formatdate, make_msgid, parseaddr
import html
import json
from pathlib import Path
import re
import threading
import time
from typing import Any, Literal
from urllib.error import HTTPError, URLError
from urllib.parse import quote
from urllib.request import Request, urlopen

from fastapi import Body, FastAPI, HTTPException
from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

from config import ConfigLoadError, build_summary, load_runtime_bundle


app = FastAPI(
    title="Mail Triage Agent",
    version="0.1.0",
    description="Docker runtime scaffold for Gmail triage and routing.",
)

_worker_started = False
_worker_lock = threading.Lock()
_processed_state_lock = threading.Lock()
_instruction_cache_lock = threading.Lock()
_instruction_cache: dict[str, Any] = {
    "expires_at": 0.0,
    "source": {},
    "instructions": [],
}
_discord_bot_started = False
_discord_bot_lock = threading.Lock()

_CONTRACT_VERSION = "2.0"
_ALLOWED_CATEGORIES = {"job_offer", "relevant_other", "commercial", "update", "unknown"}
_ALLOWED_ROUTE_AGENTS = {"urgent", "semi-urgent", "other"}
_ALLOWED_PROCESSING_STATUSES = {"processed", "needs_data", "failed"}
_ALLOWED_APPROVAL_STATUSES = {"pending", "needs_data", "approved", "rejected", "failed"}
_ALLOWED_FEEDBACK_DECISIONS = {"approved", "rejected", "needs_data", "revise_draft"}
_RESERVATION_TTL_SECONDS = 900
_ROUTE_TO_BY_AGENT = {
    "urgent": "urgent_agent",
    "semi-urgent": "semi_urgent_agent",
    "other": "other_agent",
}
_AGENT_BY_ROUTE_TO = {value: key for key, value in _ROUTE_TO_BY_AGENT.items()}


class FeedbackDraftEdits(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    recipient: str | None = Field(default=None, max_length=320)
    subject_line: str | None = Field(default=None, max_length=255)
    body_html: str | None = Field(default=None, max_length=40000)
    body_plain: str | None = Field(default=None, max_length=20000)
    tone: str | None = Field(default=None, max_length=120)

    def non_empty_values(self) -> dict[str, str]:
        values = self.model_dump()
        return {
            key: value.strip()
            for key, value in values.items()
            if isinstance(value, str) and value.strip()
        }


class FeedbackPayload(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    contract_version: str = Field(default="1.0", max_length=16)
    decision: Literal["approved", "rejected", "needs_data", "revise_draft"]
    corrected_category: Literal["job_offer", "relevant_other", "commercial", "update", "unknown"]
    operator_notes: str = Field(min_length=3, max_length=4000)
    draft_edits: FeedbackDraftEdits
    reviewed_by: str | None = Field(default=None, max_length=120)

    @model_validator(mode="after")
    def validate_payload(self) -> "FeedbackPayload":
        if self.contract_version != "1.0":
            raise ValueError("feedback contract_version must be '1.0'.")

        if not isinstance(self.reviewed_by, str) or not self.reviewed_by.strip():
            raise ValueError("reviewed_by is required for operator feedback.")

        if self.decision == "revise_draft" and not self.draft_edits.non_empty_values():
            raise ValueError("draft_edits must contain at least one non-empty field when decision is revise_draft.")

        return self


class DecisionPayload(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    decision: Literal["approved", "rejected", "needs_data", "revise_draft"]
    operator_notes: str = Field(default="Operator decision from approval workflow.", max_length=4000)
    reviewed_by: str = Field(default="operator", min_length=1, max_length=120)
    draft_edits: FeedbackDraftEdits = Field(default_factory=FeedbackDraftEdits)


def _load_bundle_or_raise() -> dict:
    try:
        return load_runtime_bundle()
    except ConfigLoadError as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from exc


@app.get("/")
def read_root() -> dict:
    bundle = _load_bundle_or_raise()
    return {
        "service": "mail-triage-agent",
        "status": "ok",
        "summary": build_summary(bundle),
    }


@app.get("/healthz")
def healthz() -> dict:
    bundle = _load_bundle_or_raise()
    return {
        "status": "ok",
        "summary": build_summary(bundle),
    }


@app.get("/workflow")
def workflow() -> dict:
    bundle = _load_bundle_or_raise()
    return bundle["workflow"]


@app.get("/config-summary")
def config_summary() -> dict:
    bundle = _load_bundle_or_raise()
    return build_summary(bundle)


@app.post("/notifications/discord/test")
def send_discord_test_notification() -> dict:
    bundle = _load_bundle_or_raise()
    discord = (
        bundle["runtime"]
        .get("integrations", {})
        .get("discord", {})
    )

    if not discord.get("enabled", False):
        raise HTTPException(status_code=400, detail="Discord integration is disabled.")

    if _discord_approvals_enabled(discord):
        channel_id = str(discord.get("channel_id", "")).strip()
        _discord_api_request(
            discord,
            "POST",
            f"/channels/{quote(channel_id, safe='')}/messages",
            {"content": "Mail Triage Agent test notification: Discord bot approvals are connected."},
        )
        return {"status": "sent", "mode": "bot_channel"}

    webhook_url = str(discord.get("webhook_url", "")).strip()
    if not webhook_url:
        raise HTTPException(status_code=400, detail="Discord webhook URL is not configured.")

    payload = {
        "content": "Mail Triage Agent test notification: runtime is connected.",
        "username": str(discord.get("username", "Mail Triage Agent")).strip() or "Mail Triage Agent",
    }
    request = Request(
        webhook_url,
        data=json.dumps(payload).encode("utf-8"),
        headers={
            "Content-Type": "application/json",
            "User-Agent": "WireGuard-Mail-Triage-Agent/0.1",
        },
        method="POST",
    )

    try:
        with urlopen(request, timeout=15) as response:
            status_code = response.status
    except HTTPError as exc:
        raise HTTPException(status_code=502, detail=f"Discord webhook returned {exc.code}.") from exc
    except URLError as exc:
        raise HTTPException(status_code=502, detail=f"Discord webhook request failed: {exc.reason}") from exc

    if status_code not in (200, 204):
        raise HTTPException(status_code=502, detail=f"Discord webhook returned {status_code}.")

    return {"status": "sent", "mode": "webhook"}


def _send_discord_message(discord: dict, content: str) -> bool:
    if not discord.get("enabled", False):
        return False

    webhook_url = str(discord.get("webhook_url", "")).strip()
    if not webhook_url:
        return False

    payload = {
        "content": content[:1900],
        "username": str(discord.get("username", "Mail Triage Agent")).strip() or "Mail Triage Agent",
    }
    request = Request(
        webhook_url,
        data=json.dumps(payload).encode("utf-8"),
        headers={
            "Content-Type": "application/json",
            "User-Agent": "WireGuard-Mail-Triage-Agent/0.1",
        },
        method="POST",
    )

    try:
        with urlopen(request, timeout=15) as response:
            return response.status in (200, 204)
    except (HTTPError, URLError):
        return False


def _discord_approvals_enabled(discord: dict) -> bool:
    return (
        bool(discord.get("enabled", False))
        and bool(discord.get("approvals_enabled", False))
        and bool(str(discord.get("bot_token", "")).strip())
        and bool(str(discord.get("channel_id", "")).strip())
    )


def _discord_api_request(discord: dict, method: str, path: str, payload: dict | None = None) -> dict:
    bot_token = str(discord.get("bot_token", "")).strip()
    if not bot_token:
        raise HTTPException(status_code=400, detail="Discord bot token is not configured.")

    data = None
    headers = {
        "Authorization": f"Bot {bot_token}",
        "User-Agent": "WireGuard-Mail-Triage-Agent/0.1",
    }
    if payload is not None:
        data = json.dumps(payload).encode("utf-8")
        headers["Content-Type"] = "application/json"

    request = Request(f"https://discord.com/api/v10{path}", data=data, headers=headers, method=method)
    try:
        with urlopen(request, timeout=20) as response:
            body = response.read().decode("utf-8", "replace")
    except HTTPError as exc:
        detail = exc.read().decode("utf-8", "replace")[:500]
        raise HTTPException(status_code=502, detail=f"Discord API returned {exc.code}: {detail}") from exc
    except URLError as exc:
        raise HTTPException(status_code=502, detail=f"Discord API request failed: {exc.reason}") from exc

    if not body:
        return {}
    try:
        parsed = json.loads(body)
    except json.JSONDecodeError:
        return {"raw": body}
    return parsed if isinstance(parsed, dict) else {"value": parsed}


def _discord_button_components(disabled: bool = False) -> list[dict]:
    return [
        {
            "type": 1,
            "components": [
                {
                    "type": 2,
                    "style": 3,
                    "label": "Schvalit a vytvorit koncept",
                    "custom_id": "mail_triage:approve",
                    "disabled": disabled,
                },
                {
                    "type": 2,
                    "style": 1,
                    "label": "Upravit",
                    "custom_id": "mail_triage:revise",
                    "disabled": disabled,
                },
                {
                    "type": 2,
                    "style": 4,
                    "label": "Zamitnout",
                    "custom_id": "mail_triage:reject",
                    "disabled": disabled,
                },
            ],
        }
    ]


def _format_discord_field(value: Any, limit: int = 1024) -> str:
    text = str(value or "").strip()
    if not text:
        return "-"
    return text[: limit - 3] + "..." if len(text) > limit else text


def _send_discord_approval_message(discord: dict, record: dict) -> tuple[bool, dict]:
    if not _discord_approvals_enabled(discord):
        return False, {}

    channel_id = str(discord.get("channel_id", "")).strip()
    triage = record.get("triage", {}) if isinstance(record.get("triage"), dict) else {}
    analysis = triage.get("analysis", {}) if isinstance(triage.get("analysis"), dict) else {}
    action = triage.get("action", {}) if isinstance(triage.get("action"), dict) else {}
    approval_status = triage.get("approval_status", {}) if isinstance(triage.get("approval_status"), dict) else {}
    draft = triage.get("response_draft", {}) if isinstance(triage.get("response_draft"), dict) else {}

    embed = {
        "title": _format_discord_field(record.get("subject"), 256),
        "description": _format_discord_field(analysis.get("summary_cz", triage.get("requested_task", "")), 2048),
        "color": 0x2F80ED,
        "fields": [
            {"name": "Od", "value": _format_discord_field(record.get("from"), 256), "inline": True},
            {"name": "Kategorie", "value": _format_discord_field(analysis.get("category", triage.get("category")), 128), "inline": True},
            {"name": "Priorita", "value": _format_discord_field(analysis.get("priority", triage.get("priority")), 128), "inline": True},
            {"name": "Route", "value": _format_discord_field(action.get("route_to", triage.get("route_agent")), 128), "inline": True},
            {"name": "Approval", "value": _format_discord_field(approval_status.get("status"), 128), "inline": True},
            {"name": "Message ID", "value": _format_discord_field(record.get("message_id"), 128), "inline": True},
            {"name": "Predmet konceptu", "value": _format_discord_field(draft.get("subject_line"), 256), "inline": False},
            {"name": "Text konceptu", "value": _format_discord_field(draft.get("body_plain"), 1024), "inline": False},
        ],
        "footer": {"text": f"mail_triage_message_id={record.get('message_id')}"},
        "timestamp": record.get("processed_at") or _utc_now(),
    }
    payload = {
        "content": "Mail Triage Agent čeká na rozhodnutí operátora.",
        "embeds": [embed],
        "components": _discord_button_components(),
    }
    response = _discord_api_request(discord, "POST", f"/channels/{quote(channel_id, safe='')}/messages", payload)
    return True, {
        "mode": "bot_components",
        "channel_id": channel_id,
        "message_id": response.get("id"),
        "sent_at": _utc_now(),
    }


def _utc_now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _safe_filename(value: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9_.-]+", "-", value).strip("-")
    return cleaned[:120] or "item"


def _read_json_file(path: Path, default: Any) -> Any:
    if not path.is_file():
        return default

    try:
        with path.open("r", encoding="utf-8") as handle:
            return json.load(handle)
    except (OSError, json.JSONDecodeError):
        return default


def _write_json_file(path: Path, value: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_suffix(path.suffix + ".tmp")
    with tmp_path.open("w", encoding="utf-8", newline="\n") as handle:
        json.dump(value, handle, ensure_ascii=False, indent=2)
        handle.write("\n")
    tmp_path.replace(path)


def _append_jsonl(path: Path, value: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8", newline="\n") as handle:
        handle.write(json.dumps(value, ensure_ascii=False, sort_keys=True))
        handle.write("\n")


def _automation_config(runtime: dict) -> dict:
    return runtime.get("automation", {})


def _google_sheets_config(runtime: dict) -> dict:
    return runtime.get("integrations", {}).get("google_sheets", {})


def _google_sheets_instructions_config(runtime: dict) -> dict:
    sheets = _google_sheets_config(runtime)
    return {
        "enabled": _coerce_bool(sheets.get("instruction_enabled"), False),
        "spreadsheet_id": str(sheets.get("instruction_spreadsheet_id", "")).strip(),
        "range": str(sheets.get("instruction_range", "Instructions!A:F")).strip() or "Instructions!A:F",
        "cache_seconds": int(sheets.get("instruction_cache_seconds", 300) or 300),
    }


def _processed_state(runtime: dict) -> dict:
    state_file = Path(str(_automation_config(runtime).get("state_file", "/workspace/mail-triage-docker/runtime/state/processed-mail.json")))
    state = _read_json_file(state_file, {"messages": {}, "in_progress": {}})
    if not isinstance(state, dict):
        state = {"messages": {}, "in_progress": {}}
    if not isinstance(state.get("messages"), dict):
        state["messages"] = {}
    if not isinstance(state.get("in_progress"), dict):
        state["in_progress"] = {}
    return state


def _save_processed_state(runtime: dict, state: dict) -> None:
    state_file = Path(str(_automation_config(runtime).get("state_file", "/workspace/mail-triage-docker/runtime/state/processed-mail.json")))
    _write_json_file(state_file, state)


def _parse_utc_timestamp(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00")).astimezone(timezone.utc)
    except ValueError:
        return None


def _prune_stale_claims(state: dict, reservation_ttl_seconds: int = _RESERVATION_TTL_SECONDS) -> bool:
    changed = False
    now = datetime.now(timezone.utc)
    in_progress = state.get("in_progress", {})
    for message_id, metadata in list(in_progress.items()):
        claimed_at = _parse_utc_timestamp(metadata.get("claimed_at") if isinstance(metadata, dict) else None)
        if claimed_at is None or (now - claimed_at).total_seconds() > reservation_ttl_seconds:
            in_progress.pop(message_id, None)
            changed = True
    return changed


def _claim_message_processing(runtime: dict, message_id: str, source: str) -> tuple[bool, str]:
    with _processed_state_lock:
        state = _processed_state(runtime)
        changed = _prune_stale_claims(state)

        if message_id in state["messages"]:
            if changed:
                _save_processed_state(runtime, state)
            return False, "already_processed"

        if message_id in state["in_progress"]:
            if changed:
                _save_processed_state(runtime, state)
            return False, "already_reserved"

        state["in_progress"][message_id] = {
            "claimed_at": _utc_now(),
            "source": source,
        }
        _save_processed_state(runtime, state)
        return True, "claimed"


def _mark_message_processed(runtime: dict, message_id: str, result: dict) -> None:
    with _processed_state_lock:
        state = _processed_state(runtime)
        _prune_stale_claims(state)
        state["in_progress"].pop(message_id, None)
        state["messages"][message_id] = {
            "processed_at": _utc_now(),
            "category": result.get("category"),
            "subject": result.get("subject"),
            "backup_path": result.get("backup_path"),
        }
        _save_processed_state(runtime, state)


def _release_message_claim(runtime: dict, message_id: str) -> None:
    with _processed_state_lock:
        state = _processed_state(runtime)
        if message_id in state.get("in_progress", {}):
            state["in_progress"].pop(message_id, None)
            _save_processed_state(runtime, state)


def _forget_processed_message(runtime: dict, message_id: str) -> None:
    with _processed_state_lock:
        state = _processed_state(runtime)
        changed = False
        if message_id in state.get("messages", {}):
            state["messages"].pop(message_id, None)
            changed = True
        if message_id in state.get("in_progress", {}):
            state["in_progress"].pop(message_id, None)
            changed = True
        if changed:
            _save_processed_state(runtime, state)


def _parse_model_json(text: str) -> dict | None:
    cleaned = text.strip()
    cleaned = re.sub(r"^```(?:json)?", "", cleaned, flags=re.IGNORECASE).strip()
    cleaned = re.sub(r"```$", "", cleaned).strip()

    candidates = [cleaned]
    match = re.search(r"\{.*\}", cleaned, re.DOTALL)
    if match:
        candidates.insert(0, match.group(0))

    for candidate in candidates:
        try:
            parsed = json.loads(candidate)
            if isinstance(parsed, dict):
                return parsed
        except json.JSONDecodeError:
            continue
    return _recover_partial_model_json(cleaned)


def _extract_json_object_for_key(text: str, key: str) -> str | None:
    match = re.search(rf'"{re.escape(key)}"\s*:\s*\{{', text)
    if not match:
        return None

    start = text.find("{", match.start())
    if start < 0:
        return None

    depth = 0
    in_string = False
    escaped = False
    for index in range(start, len(text)):
        char = text[index]
        if in_string:
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == '"':
                in_string = False
            continue

        if char == '"':
            in_string = True
        elif char == "{":
            depth += 1
        elif char == "}":
            depth -= 1
            if depth == 0:
                return text[start:index + 1]

    return None


def _extract_json_scalar_for_key(text: str, key: str) -> Any:
    match = re.search(
        rf'"{re.escape(key)}"\s*:\s*('
        r'"(?:\\.|[^"\\])*"|true|false|null|-?\d+(?:\.\d+)?'
        r")",
        text,
        re.IGNORECASE,
    )
    if not match:
        return None

    try:
        return json.loads(match.group(1))
    except json.JSONDecodeError:
        return None


def _recover_partial_model_json(text: str) -> dict | None:
    recovered: dict[str, Any] = {}
    recovered_sections = 0

    for key in ("analysis", "action", "response_draft", "approval_status", "job_market_record"):
        raw_object = _extract_json_object_for_key(text, key)
        if not raw_object:
            continue

        try:
            parsed = json.loads(raw_object)
        except json.JSONDecodeError:
            continue

        if isinstance(parsed, dict):
            recovered[key] = parsed
            recovered_sections += 1

    for key in (
        "category",
        "should_process",
        "language",
        "priority",
        "route_agent",
        "requested_task",
        "suggested_next_action",
    ):
        value = _extract_json_scalar_for_key(text, key)
        if value is not None:
            recovered[key] = value

    if recovered_sections == 0:
        return None

    analysis = recovered.get("analysis", {}) if isinstance(recovered.get("analysis"), dict) else {}
    action = recovered.get("action", {}) if isinstance(recovered.get("action"), dict) else {}
    response_draft = recovered.get("response_draft", {}) if isinstance(recovered.get("response_draft"), dict) else {}

    if "category" not in recovered and analysis.get("category"):
        recovered["category"] = analysis.get("category")
    if "priority" not in recovered and analysis.get("priority"):
        recovered["priority"] = analysis.get("priority")
    if "suggested_next_action" not in recovered:
        recovered["suggested_next_action"] = "Zkontrolovat obnovené části modelové odpovědi a rozhodnout: schválit, upravit, nebo zamítnout."
    if "requested_task" not in recovered:
        recovered["requested_task"] = str(analysis.get("summary_cz", "")).strip() or "Model vrátil částečný JSON; byly obnoveny použitelné sekce."
    if "approval_status" not in recovered:
        recovered["approval_status"] = {
            "status": "needs_data" if str(action.get("type", "")).strip().lower() == "needs_data" else "pending",
            "reviewed_by": None,
            "last_updated": _utc_now(),
        }
    if "processing_status" not in recovered:
        recovered["processing_status"] = "needs_data" if str(action.get("type", "")).strip().lower() == "needs_data" else "processed"
    if "should_process" not in recovered:
        recovered["should_process"] = bool(response_draft.get("body_plain") or response_draft.get("body_html"))
    if "route_agent" not in recovered:
        recovered["route_agent"] = _AGENT_BY_ROUTE_TO.get(str(action.get("route_to", "")).strip().lower(), "other")

    recovered["partial_model_json_recovered"] = True
    return recovered


def _contains_any(value: str, needles: set[str]) -> bool:
    normalized = value.lower()
    return any(needle in normalized for needle in needles)


def _infer_email_language(subject: str, text: str) -> str:
    sample = f"{subject}\n{text}".lower()
    if not sample.strip():
        return "unknown"

    czech_score = 0
    english_score = 0

    if re.search(r"[áčďéěíňóřšťúůýž]", sample):
        czech_score += 3

    czech_markers = {
        "dobrý",
        "dobry",
        "den",
        "prosím",
        "prosim",
        "děkuji",
        "dekuji",
        "zpráva",
        "zprava",
        "pracovní",
        "pracovni",
        "nabídka",
        "nabidka",
        "odpověď",
        "odpoved",
    }
    english_markers = {
        "hello",
        "hi",
        "dear",
        "please",
        "thanks",
        "thank",
        "regards",
        "reply",
        "message",
        "job",
        "role",
        "contract",
        "opportunity",
    }

    czech_score += sum(1 for marker in czech_markers if marker in sample)
    english_score += sum(1 for marker in english_markers if marker in sample)

    if english_score > czech_score:
        return "en"
    if czech_score > 0:
        return "cs"
    return "unknown"


def _fallback_triage_result(subject: str, sender: str, text: str, reason: str, raw_model_text: str = "") -> dict:
    subject_text = str(subject).strip()
    body_text = str(text).strip()
    haystack = f"{subject_text}\n{body_text}".lower()
    masked_sender = _mask_email(sender)
    detected_language = _infer_email_language(subject_text, body_text)
    draft_language = "en" if detected_language == "en" else "cs"

    category = "relevant_other"
    priority = "normal"
    route_agent = "other"
    action_type = "reply"
    should_process = True

    if _contains_any(haystack, {"nabidka prace", "pracovni nabidka", "job", "role", "contract", "sazba", "rate", "projekt"}):
        category = "job_offer"
        priority = "high"
        route_agent = "semi-urgent"
        summary_detail = "E-mail pravděpodobně souvisí s pracovní nebo projektovou nabídkou."
        if draft_language == "en":
            draft_body = (
                "Hello,\n\n"
                "thank you for your message and for the opportunity. To assess it properly, could you please share the role, "
                "contract type, workload, remote/on-site setup, start date, and planned budget or day rate? "
                "My indicative minimum day rate follows the triage rules.\n\n"
                "Best regards,\nMichael"
            )
        else:
            draft_body = (
                "Dobrý den,\n\n"
                "děkuji za zprávu a za nabídku. Pro další posouzení prosím doplňte roli, typ spolupráce, "
                "rozsah úvazku, remote/on-site režim, termín nástupu a plánovaný rozpočet nebo denní sazbu. "
                "Orientační minimální sazbu držím na úrovni uvedené v triage pravidlech.\n\n"
                "S pozdravem,\nMichael"
            )
    elif _contains_any(haystack, {"unsubscribe", "newsletter", "sleva", "akce", "promo", "marketing"}):
        category = "commercial"
        priority = "low"
        action_type = "review"
        should_process = False
        summary_detail = "E-mail vypadá jako obchodní nebo marketingové sdělení."
        draft_body = (
            "Bez automatické odpovědi. Zpráva vypadá jako obchodní nebo marketingové sdělení a čeká pouze na kontrolu operátora."
        )
    elif _contains_any(haystack, {"notification", "update", "status", "potvrzeni", "receipt"}):
        category = "update"
        priority = "low"
        action_type = "review"
        should_process = False
        summary_detail = "E-mail vypadá jako informační update nebo systémové potvrzení."
        draft_body = "Bez automatické odpovědi. Zpráva vypadá jako informační update a čeká pouze na kontrolu operátora."
    elif _contains_any(haystack, {"test", "testovaci", "testovací"}):
        summary_detail = "Jde o testovací e-mail pro ověření Mail Triage workflow."
        if draft_language == "en":
            draft_body = (
                "Hello,\n\n"
                "thank you for the test email. The Mail Triage workflow has processed the message and prepared this reply draft for review.\n\n"
                "Best regards,\nMichael"
            )
        else:
            draft_body = (
                "Dobrý den,\n\n"
                "potvrzuji přijetí testovacího e-mailu. Mail Triage workflow zprávu zpracoval a připravil tento návrh odpovědi ke kontrole.\n\n"
                "S pozdravem,\nMichael"
            )
    else:
        summary_detail = "E-mail vyžaduje běžnou lidskou kontrolu a případně krátkou odpověď."
        if draft_language == "en":
            draft_body = (
                "Hello,\n\n"
                "thank you for your message. Please allow me a moment to review it, and I will get back to you with the next step.\n\n"
                "Best regards,\nMichael"
            )
        else:
            draft_body = (
                "Dobrý den,\n\n"
                "děkuji za zprávu. Prosím o chvíli strpení, zprávu jsem přijal a vrátím se k ní s dalším postupem.\n\n"
                "S pozdravem,\nMichael"
            )

    summary_cz = f"{summary_detail} Triage použila záložní pravidla, protože {reason}"
    suggested_next_action = "Zkontrolovat fallback draft a rozhodnout: schválit, upravit, nebo zamítnout."
    subject_line = f"Re: {subject_text}" if subject_text else "Re: zpráva"

    return {
        "processing_status": "processed",
        "category": category,
        "should_process": should_process,
        "language": detected_language if detected_language != "unknown" else "cs",
        "priority": priority,
        "route_agent": route_agent,
        "requested_task": summary_cz,
        "suggested_next_action": suggested_next_action,
        "analysis": {
            "priority": priority,
            "category": category,
            "sentiment": "neutrální",
            "summary_cz": summary_cz,
            "urgency_score": 0.65 if priority == "high" else 0.35 if priority == "low" else 0.5,
        },
        "action": {
            "type": action_type,
            "route_to": _ROUTE_TO_BY_AGENT.get(route_agent, "other_agent"),
            "required_approval": True,
        },
        "response_draft": {
            "recipient": masked_sender,
            "subject_line": subject_line,
            "body_html": _plain_to_html(draft_body),
            "body_plain": draft_body,
            "tone": "profesionální",
        },
        "reply_draft": {
            "subject": subject_line,
            "body": draft_body,
        },
        "approval_status": {
            "status": "pending",
            "reviewed_by": None,
            "last_updated": _utc_now(),
        },
        "approval_request_cz": _build_approval_request(summary_cz, suggested_next_action, "pending"),
        "job_market_record": {
            "fallback_reason": reason,
            "raw_model_preview": raw_model_text[:1000],
        },
    }


def _coerce_bool(value: Any, default: bool) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return value != 0
    if isinstance(value, str):
        normalized = value.strip().lower()
        if normalized in {"1", "true", "yes", "y", "on"}:
            return True
        if normalized in {"0", "false", "no", "n", "off"}:
            return False
    return default


def _plain_to_html(text: str) -> str:
    plain = str(text).strip()
    if not plain:
        return ""
    paragraphs = [segment.strip() for segment in re.split(r"\n\s*\n", plain) if segment.strip()]
    if not paragraphs:
        paragraphs = [plain]
    return "".join(f"<p>{html.escape(paragraph).replace(chr(10), '<br/>')}</p>" for paragraph in paragraphs)


def _normalize_route_agent(value: str) -> str:
    normalized = str(value).strip().lower().replace("_", "-")
    normalized = {
        "urgent-agent": "urgent",
        "semi-urgent-agent": "semi-urgent",
        "other-agent": "other",
    }.get(normalized, normalized)
    if normalized in _ALLOWED_ROUTE_AGENTS:
        return normalized
    return "other"


def _normalize_category(value: str) -> str:
    normalized = str(value).strip().lower()
    if normalized in _ALLOWED_CATEGORIES:
        return normalized
    return "unknown"


def _normalize_processing_status(value: str, default: str = "processed") -> str:
    normalized = str(value).strip().lower()
    if normalized in _ALLOWED_PROCESSING_STATUSES:
        return normalized
    return default


def _normalize_approval_state(value: str, default: str = "pending") -> str:
    normalized = str(value).strip().lower()
    if normalized in _ALLOWED_APPROVAL_STATUSES:
        return normalized
    return default


def _normalize_urgency_score(value: Any, priority: str, route_agent: str) -> float:
    try:
        score = float(value)
    except (TypeError, ValueError):
        priority_key = str(priority).strip().lower()
        fallback_scores = {
            "urgent": 0.95,
            "high": 0.9,
            "semi-urgent": 0.65,
            "medium": 0.6,
            "normal": 0.45,
            "low": 0.25,
            "unknown": 0.5,
        }
        score = fallback_scores.get(priority_key)
        if score is None:
            score = {"urgent": 0.95, "semi-urgent": 0.65, "other": 0.4}.get(route_agent, 0.5)
    return max(0.0, min(1.0, score))


def _normalize_response_draft(result: dict, subject: str, sender: str) -> dict:
    response_draft = result.get("response_draft", {})
    reply_draft = result.get("reply_draft", {})

    if isinstance(response_draft, str):
        response_draft = {"body_plain": response_draft}
    if isinstance(reply_draft, str):
        reply_draft = {
            "subject": f"Re: {subject}",
            "body": reply_draft,
        }

    if not isinstance(response_draft, dict):
        response_draft = {}
    if not isinstance(reply_draft, dict):
        reply_draft = {}

    body_plain = str(
        response_draft.get("body_plain")
        or response_draft.get("body")
        or reply_draft.get("body", "")
    ).strip()
    body_html = str(response_draft.get("body_html", "")).strip() or _plain_to_html(body_plain)
    subject_line = str(
        response_draft.get("subject_line")
        or response_draft.get("subject")
        or reply_draft.get("subject", "")
    ).strip() or f"Re: {subject}"
    recipient = str(response_draft.get("recipient", "")).strip() or _mask_email(sender)
    tone = str(response_draft.get("tone", "")).strip() or "přátelský/profesionální"

    return {
        "recipient": recipient,
        "subject_line": subject_line,
        "body_html": body_html,
        "body_plain": body_plain,
        "tone": tone,
    }


def _build_summary_cz(subject: str, requested_task: str, suggested_next_action: str) -> str:
    summary = str(requested_task).strip() or str(suggested_next_action).strip()
    if summary:
        return summary[:400]
    trimmed_subject = str(subject).strip()
    if trimmed_subject:
        return f"E-mail s předmětem '{trimmed_subject[:160]}' čeká na zpracování."
    return "E-mail čeká na zpracování."


def _build_approval_request(summary_cz: str, suggested_next_action: str, approval_status: str) -> str:
    prefix = {
        "pending": "Ke schválení",
        "needs_data": "Je potřeba doplnit data",
        "approved": "Schváleno",
        "rejected": "Zamítnuto",
        "failed": "Zpracování selhalo",
    }.get(approval_status, "Ke schválení")
    detail = str(suggested_next_action).strip() or str(summary_cz).strip()
    if not detail:
        return prefix
    return f"{prefix}: {detail[:300]}"


def _normalize_triage_result(result: dict, subject: str, sender: str, message_id: str, processed_at: str | None = None) -> dict:
    processed_at = processed_at or _utc_now()
    analysis = result.get("analysis", {}) if isinstance(result.get("analysis"), dict) else {}
    action = result.get("action", {}) if isinstance(result.get("action"), dict) else {}
    approval = result.get("approval_status", {}) if isinstance(result.get("approval_status"), dict) else {}
    job_market_record = result.get("job_market_record", {}) if isinstance(result.get("job_market_record"), dict) else {}
    response_draft = _normalize_response_draft(result, subject, sender)

    route_agent = _normalize_route_agent(
        result.get("route_agent")
        or _AGENT_BY_ROUTE_TO.get(str(action.get("route_to", "")).strip().lower(), "other")
    )
    route_to = str(action.get("route_to", "")).strip() or _ROUTE_TO_BY_AGENT.get(route_agent, "other_agent")
    category = _normalize_category(analysis.get("category") or result.get("category", "unknown"))
    priority = str(analysis.get("priority") or result.get("priority", "unknown")).strip() or "unknown"
    language = str(result.get("language") or analysis.get("language") or "unknown").strip() or "unknown"
    summary_cz = str(analysis.get("summary_cz", "")).strip() or _build_summary_cz(
        subject,
        result.get("requested_task", ""),
        result.get("suggested_next_action", ""),
    )

    inferred_approval_status = "pending"
    if str(action.get("type", "")).strip().lower() == "needs_data":
        inferred_approval_status = "needs_data"
    approval_status = _normalize_approval_state(approval.get("status", ""), inferred_approval_status)
    processing_status = _normalize_processing_status(
        result.get("processing_status") or result.get("status") or (
            "failed" if approval_status == "failed" else "needs_data" if approval_status == "needs_data" else "processed"
        ),
        default="processed",
    )

    should_process = _coerce_bool(result.get("should_process"), category not in {"commercial", "update"})
    if processing_status == "failed":
        should_process = False

    action_type = str(action.get("type", "")).strip().lower()
    if not action_type:
        if processing_status == "needs_data":
            action_type = "needs_data"
        elif response_draft["body_plain"]:
            action_type = "reply"
        else:
            action_type = "review"

    suggested_next_action = str(result.get("suggested_next_action", "")).strip()
    if not suggested_next_action:
        if processing_status == "needs_data":
            suggested_next_action = "Doplnit chybějící podklady a znovu vygenerovat návrh odpovědi."
        elif processing_status == "failed":
            suggested_next_action = "Zkontrolovat zálohu a zopakovat triage se zpřesněnými instrukcemi."
        else:
            suggested_next_action = "Zkontrolovat návrh odpovědi a rozhodnout: schválit, upravit, nebo zamítnout."

    requested_task = str(result.get("requested_task", "")).strip() or summary_cz
    reviewed_by = approval.get("reviewed_by")
    if reviewed_by in ("", [], {}):
        reviewed_by = None
    last_updated = str(approval.get("last_updated", "")).strip() or processed_at
    required_approval = _coerce_bool(action.get("required_approval"), True)

    return {
        "contract_version": _CONTRACT_VERSION,
        "processing_status": processing_status,
        "email_metadata": {
            "original_message_id": str(message_id).strip(),
            "sender": _mask_email(sender),
            "subject": str(subject).strip(),
        },
        "analysis": {
            "priority": priority,
            "category": category,
            "sentiment": str(analysis.get("sentiment", "")).strip() or "neutrální",
            "summary_cz": summary_cz,
            "urgency_score": _normalize_urgency_score(analysis.get("urgency_score"), priority, route_agent),
        },
        "action": {
            "type": action_type,
            "route_to": route_to,
            "required_approval": required_approval,
        },
        "response_draft": response_draft,
        "approval_status": {
            "status": approval_status,
            "reviewed_by": reviewed_by,
            "last_updated": last_updated,
        },
        "category": category,
        "should_process": should_process,
        "language": language,
        "priority": priority,
        "route_agent": route_agent,
        "requested_task": requested_task,
        "suggested_next_action": suggested_next_action,
        "job_market_record": job_market_record,
        "reply_draft": {
            "subject": response_draft["subject_line"],
            "body": response_draft["body_plain"],
        },
        "approval_request_cz": _build_approval_request(summary_cz, suggested_next_action, approval_status),
    }


def _public_triage_response(record: dict) -> dict:
    triage = record.get("triage", {}) if isinstance(record.get("triage"), dict) else {}
    response_draft = triage.get("response_draft", {}) if isinstance(triage.get("response_draft"), dict) else {}
    analysis = triage.get("analysis", {}) if isinstance(triage.get("analysis"), dict) else {}

    return {
        "contract_version": triage.get("contract_version", _CONTRACT_VERSION),
        "message_id": record.get("message_id"),
        "thread_id": record.get("thread_id"),
        "status": triage.get("processing_status", "processed"),
        "category": triage.get("category"),
        "should_process": triage.get("should_process"),
        "subject": str(record.get("subject", ""))[:200],
        "from": record.get("from"),
        "email_metadata": triage.get("email_metadata", {}),
        "analysis": analysis,
        "action": triage.get("action", {}),
        "response_draft": response_draft,
        "approval_status": triage.get("approval_status", {}),
        "backup_path": record.get("backup_path", ""),
        "mempalace_market_path": record.get("mempalace_market_path", ""),
        "discord_sent": bool(record.get("discord_sent", False)),
        "discord_message": record.get("discord_message", {}),
        "gmail_draft": record.get("gmail_draft", {}),
        "instruction_source": record.get("instruction_source", {}),
        "instruction_status": record.get("instruction_status", ""),
        "instruction_count": record.get("instruction_count", 0),
        "draft_preview": str(response_draft.get("body_plain", ""))[:500],
        "summary_cz": analysis.get("summary_cz", ""),
    }


def _normalized_record_contract(record: dict) -> dict:
    normalized = dict(record)
    triage = normalized.get("triage", {}) if isinstance(normalized.get("triage"), dict) else {}
    normalized["triage"] = _normalize_triage_result(
        triage,
        str(normalized.get("subject", "")),
        str(normalized.get("from_raw") or normalized.get("from") or ""),
        str(normalized.get("message_id", "")),
        processed_at=str(normalized.get("processed_at") or _utc_now()),
    )
    return normalized


def _build_triage_prompt(subject: str, sender: str, text: str, min_day_rate_czk: int, instruction_block: str = "") -> str:
    if not instruction_block.strip():
        instruction_block = "Editable Google Sheets instructions status: not_loaded."

    return (
        "You are Mail Triage Agent. Return ONLY valid JSON, no markdown.\n"
        "Return one compact JSON object. Do not add comments, trailing commas, explanations, or text outside JSON.\n"
        "Allowed category values: job_offer, relevant_other, commercial, update, unknown.\n"
        "Set commercial/update should_process=false. If the email needs external data before a reliable reply can be written, set approval_status.status to needs_data and action.type to needs_data.\n"
        "Detect the language of the received email and set the top-level language field to an ISO-style language code such as cs, en, de, sk, or unknown.\n"
        "Write response_draft in the same language as the received email. If the language cannot be determined reliably, write the draft in Czech.\n"
        "Use full Czech diacritics in every Czech analysis, internal recommendation, and Czech draft. Do not use ASCII-only Czech transliteration such as Dobry den, dekuji, odpoved, navrh, or schvaleni.\n"
        "For job_offer ask about role, contract, remote/on-site, workload, budget/rate, and keep the draft in the email's language. If rate is discussed, state minimum requested rate "
        f"{min_day_rate_czk} CZK per man day.\n"
        "Keep analysis.summary_cz, requested_task, suggested_next_action, and approval_request_cz in Czech with diacritics for operator review.\n"
        "JSON keys: analysis, action, response_draft, approval_status, category, should_process, language, priority, route_agent, requested_task, suggested_next_action, job_market_record.\n"
        "analysis must contain priority, category, sentiment, summary_cz, urgency_score.\n"
        "action must contain type, route_to, required_approval. Use route_to values urgent_agent, semi_urgent_agent, other_agent.\n"
        "response_draft must contain recipient, subject_line, body_html, body_plain, tone.\n"
        "approval_status must contain status, reviewed_by, last_updated. status must be one of pending, needs_data, approved, rejected, failed.\n\n"
        "Shape: {\"analysis\":{\"priority\":\"normal\",\"category\":\"relevant_other\",\"sentiment\":\"neutrální\",\"summary_cz\":\"...\",\"urgency_score\":0.5},"
        "\"action\":{\"type\":\"reply\",\"route_to\":\"other_agent\",\"required_approval\":true},"
        "\"response_draft\":{\"recipient\":\"...\",\"subject_line\":\"Re: ...\",\"body_html\":\"<p>...</p>\",\"body_plain\":\"...\",\"tone\":\"profesionální\"},"
        "\"approval_status\":{\"status\":\"pending\",\"reviewed_by\":null,\"last_updated\":null},"
        "\"category\":\"relevant_other\",\"should_process\":true,\"language\":\"cs\",\"priority\":\"normal\",\"route_agent\":\"other\","
        "\"requested_task\":\"...\",\"suggested_next_action\":\"...\",\"job_market_record\":{}}\n\n"
        f"{instruction_block}\n\n"
        f"Subject: {subject}\n"
        f"From: {_mask_email(sender)}\n"
        f"Body:\n{text[:2500]}\n"
    )


@app.post("/models/local/test")
def test_local_model() -> dict:
    bundle = _load_bundle_or_raise()
    local_model = bundle["runtime"].get("models", {}).get("local_gemma", {})
    base_url = str(local_model.get("base_url", "")).strip().rstrip("/")
    model = str(local_model.get("model", "")).strip()

    if not base_url or not model:
        raise HTTPException(status_code=400, detail="Local model base URL or model ID is not configured.")

    payload = {
        "model": model,
        "prompt": "Reply with exactly one word: ready",
        "max_tokens": 8,
        "temperature": 0,
    }
    request = Request(
        f"{base_url}/completions",
        data=json.dumps(payload).encode("utf-8"),
        headers={
            "Content-Type": "application/json",
            "User-Agent": "WireGuard-Mail-Triage-Agent/0.1",
        },
        method="POST",
    )

    try:
        with urlopen(request, timeout=60) as response:
            status_code = response.status
            body = response.read().decode("utf-8", "replace")
    except HTTPError as exc:
        raise HTTPException(status_code=502, detail=f"Local model endpoint returned {exc.code}.") from exc
    except URLError as exc:
        raise HTTPException(status_code=502, detail=f"Local model request failed: {exc.reason}") from exc

    if status_code != 200:
        raise HTTPException(status_code=502, detail=f"Local model endpoint returned {status_code}.")

    try:
        result = json.loads(body)
    except json.JSONDecodeError as exc:
        raise HTTPException(status_code=502, detail="Local model returned invalid JSON.") from exc

    choices = result.get("choices", [])
    text = ""
    if choices and isinstance(choices[0], dict):
        text = str(choices[0].get("text", "")).strip()

    return {
        "status": "ok",
        "model": model,
        "response_preview": text[:120],
    }


def _call_local_completion(runtime: dict, prompt: str, max_tokens: int = 256) -> dict:
    local_model = runtime.get("models", {}).get("local_gemma", {})
    base_url = str(local_model.get("base_url", "")).strip().rstrip("/")
    model = str(local_model.get("model", "")).strip()

    if not base_url or not model:
        raise HTTPException(status_code=400, detail="Local model base URL or model ID is not configured.")

    payload = {
        "model": model,
        "messages": [
            {
                "role": "system",
                "content": "You are a precise mail triage assistant. Follow the requested output format exactly.",
            },
            {
                "role": "user",
                "content": prompt,
            },
        ],
        "max_tokens": max_tokens,
        "temperature": 0,
    }
    request = Request(
        f"{base_url}/chat/completions",
        data=json.dumps(payload).encode("utf-8"),
        headers={
            "Content-Type": "application/json",
            "User-Agent": "WireGuard-Mail-Triage-Agent/0.1",
        },
        method="POST",
    )

    try:
        with urlopen(request, timeout=120) as response:
            body = response.read().decode("utf-8", "replace")
    except HTTPError as exc:
        detail = exc.read().decode("utf-8", "replace")[:300]
        raise HTTPException(status_code=502, detail=f"Local model endpoint returned {exc.code}: {detail}") from exc
    except URLError as exc:
        raise HTTPException(status_code=502, detail=f"Local model request failed: {exc.reason}") from exc

    try:
        result = json.loads(body)
    except json.JSONDecodeError as exc:
        raise HTTPException(status_code=502, detail="Local model returned invalid JSON.") from exc

    choices = result.get("choices", [])
    text = ""
    if choices and isinstance(choices[0], dict):
        message = choices[0].get("message")
        if isinstance(message, dict):
            text = str(message.get("content", "")).strip()
        else:
            text = str(choices[0].get("text", "")).strip()

    return {
        "model": model,
        "text": text,
    }


def _exchange_gmail_refresh_token(gmail: dict) -> str:
    auth = gmail.get("auth", {})
    client_id = str(auth.get("client_id", "")).strip()
    client_secret = str(auth.get("client_secret", "")).strip()
    refresh_token = str(auth.get("refresh_token", "")).strip()

    if not client_id or not client_secret or not refresh_token:
        raise HTTPException(status_code=400, detail="Gmail OAuth credentials are incomplete.")

    form = {
        "client_id": client_id,
        "client_secret": client_secret,
        "refresh_token": refresh_token,
        "grant_type": "refresh_token",
    }
    data = "&".join(f"{key}={quote(str(value), safe='')}" for key, value in form.items()).encode("utf-8")
    request = Request(
        "https://oauth2.googleapis.com/token",
        data=data,
        headers={
            "Content-Type": "application/x-www-form-urlencoded",
            "User-Agent": "WireGuard-Mail-Triage-Agent/0.1",
        },
        method="POST",
    )

    try:
        with urlopen(request, timeout=30) as response:
            body = response.read().decode("utf-8", "replace")
    except HTTPError as exc:
        raise HTTPException(status_code=502, detail=f"Google OAuth token endpoint returned {exc.code}.") from exc
    except URLError as exc:
        raise HTTPException(status_code=502, detail=f"Google OAuth token request failed: {exc.reason}") from exc

    try:
        payload = json.loads(body)
    except json.JSONDecodeError as exc:
        raise HTTPException(status_code=502, detail="Google OAuth token endpoint returned invalid JSON.") from exc

    access_token = str(payload.get("access_token", "")).strip()
    if not access_token:
        raise HTTPException(status_code=502, detail="Google OAuth token endpoint did not return access_token.")

    return access_token


def _google_sheets_values_get(access_token: str, spreadsheet_id: str, range_name: str) -> list[list[Any]]:
    request = Request(
        "https://sheets.googleapis.com/v4/spreadsheets/"
        f"{quote(spreadsheet_id, safe='')}/values/{quote(range_name, safe='')}"
        "?valueRenderOption=FORMATTED_VALUE",
        headers={
            "Authorization": f"Bearer {access_token}",
            "User-Agent": "WireGuard-Mail-Triage-Agent/0.1",
        },
        method="GET",
    )

    try:
        with urlopen(request, timeout=30) as response:
            body = response.read().decode("utf-8", "replace")
    except HTTPError as exc:
        detail = exc.read().decode("utf-8", "replace")[:500]
        raise HTTPException(status_code=502, detail=f"Google Sheets API returned {exc.code}: {detail}") from exc
    except URLError as exc:
        raise HTTPException(status_code=502, detail=f"Google Sheets API request failed: {exc.reason}") from exc

    try:
        payload = json.loads(body)
    except json.JSONDecodeError as exc:
        raise HTTPException(status_code=502, detail="Google Sheets API returned invalid JSON.") from exc

    values = payload.get("values", [])
    return values if isinstance(values, list) else []


def _parse_instruction_rows(rows: list[list[Any]]) -> list[dict[str, Any]]:
    if not rows:
        return []

    header = [str(value).strip().lower() for value in rows[0]]
    index = {name: position for position, name in enumerate(header) if name}

    def cell(row: list[Any], name: str, default: str = "") -> str:
        position = index.get(name)
        if position is None or position >= len(row):
            return default
        return str(row[position]).strip()

    instructions: list[dict[str, Any]] = []
    for row_number, row in enumerate(rows[1:], start=2):
        if not isinstance(row, list):
            continue

        enabled = cell(row, "enabled", "TRUE").lower()
        if enabled in {"false", "0", "no", "n", "off", "ne"}:
            continue

        instruction = cell(row, "instruction")
        if not instruction:
            continue

        try:
            priority = int(float(cell(row, "priority", "0").replace(",", ".")))
        except ValueError:
            priority = 0

        instructions.append({
            "row": row_number,
            "scope": cell(row, "scope", "global") or "global",
            "priority": priority,
            "instruction": instruction,
            "notes": cell(row, "notes"),
            "updated_at": cell(row, "updated_at"),
        })

    instructions.sort(key=lambda item: (-int(item.get("priority", 0)), int(item.get("row", 0))))
    return instructions


def _load_google_sheet_instructions(runtime: dict, force_refresh: bool = False) -> dict:
    config = _google_sheets_instructions_config(runtime)
    source = {
        "enabled": config["enabled"],
        "spreadsheet_id": config["spreadsheet_id"],
        "range": config["range"],
        "cache_seconds": config["cache_seconds"],
    }
    if not config["enabled"]:
        return {"source": source, "instructions": [], "status": "disabled"}
    if not config["spreadsheet_id"]:
        return {"source": source, "instructions": [], "status": "not_configured"}

    now = time.time()
    with _instruction_cache_lock:
        if (
            not force_refresh
            and _instruction_cache.get("expires_at", 0.0) > now
            and _instruction_cache.get("source") == source
        ):
            return {
                "source": source,
                "instructions": list(_instruction_cache.get("instructions", [])),
                "status": "cached",
            }

    gmail = runtime.get("integrations", {}).get("gmail", {})
    access_token = _exchange_gmail_refresh_token(gmail)
    rows = _google_sheets_values_get(access_token, config["spreadsheet_id"], config["range"])
    instructions = _parse_instruction_rows(rows)

    with _instruction_cache_lock:
        _instruction_cache["expires_at"] = now + max(30, config["cache_seconds"])
        _instruction_cache["source"] = source
        _instruction_cache["instructions"] = instructions

    return {"source": source, "instructions": instructions, "status": "loaded"}


def _instruction_prompt_block(instruction_bundle: dict, max_chars: int = 4000) -> str:
    instructions = instruction_bundle.get("instructions", [])
    if not instructions:
        return f"Editable Google Sheets instructions status: {instruction_bundle.get('status', 'unknown')}. No external instructions were loaded."

    lines = [
        "Editable operator instructions loaded from Google Sheets. Follow these unless they conflict with safety, schema, or approval requirements:"
    ]
    for item in instructions:
        lines.append(
            f"- [{item.get('scope', 'global')} priority={item.get('priority', 0)} row={item.get('row')}] "
            f"{item.get('instruction')}"
        )

    return "\n".join(lines)[:max_chars]


@app.get("/integrations/google-sheets/instructions/test")
def test_google_sheets_instructions() -> dict:
    bundle = _load_bundle_or_raise()
    loaded = _load_google_sheet_instructions(bundle["runtime"], force_refresh=True)
    instructions = loaded.get("instructions", [])
    return {
        "status": loaded.get("status"),
        "source": loaded.get("source", {}),
        "instruction_count": len(instructions),
        "instructions_preview": instructions[:5],
    }


@app.get("/integrations/gmail/test")
def test_gmail_integration() -> dict:
    bundle = _load_bundle_or_raise()
    gmail = bundle["runtime"].get("integrations", {}).get("gmail", {})
    access_token = _exchange_gmail_refresh_token(gmail)

    request = Request(
        "https://gmail.googleapis.com/gmail/v1/users/me/profile",
        headers={
            "Authorization": f"Bearer {access_token}",
            "User-Agent": "WireGuard-Mail-Triage-Agent/0.1",
        },
        method="GET",
    )

    try:
        with urlopen(request, timeout=30) as response:
            status_code = response.status
            body = response.read().decode("utf-8", "replace")
    except HTTPError as exc:
        raise HTTPException(status_code=502, detail=f"Gmail API returned {exc.code}.") from exc
    except URLError as exc:
        raise HTTPException(status_code=502, detail=f"Gmail API request failed: {exc.reason}") from exc

    if status_code != 200:
        raise HTTPException(status_code=502, detail=f"Gmail API returned {status_code}.")

    try:
        profile = json.loads(body)
    except json.JSONDecodeError as exc:
        raise HTTPException(status_code=502, detail="Gmail API returned invalid JSON.") from exc

    email_address = str(profile.get("emailAddress", ""))
    masked_email = ""
    if "@" in email_address:
        local, domain = email_address.split("@", 1)
        masked_email = f"{local[:2]}***@{domain}"

    return {
        "status": "ok",
        "email": masked_email,
        "messages_total": profile.get("messagesTotal"),
        "threads_total": profile.get("threadsTotal"),
    }


def _gmail_api_get(access_token: str, url: str) -> dict:
    request = Request(
        url,
        headers={
            "Authorization": f"Bearer {access_token}",
            "User-Agent": "WireGuard-Mail-Triage-Agent/0.1",
        },
        method="GET",
    )

    try:
        with urlopen(request, timeout=30) as response:
            body = response.read().decode("utf-8", "replace")
    except HTTPError as exc:
        raise HTTPException(status_code=502, detail=f"Gmail API returned {exc.code}.") from exc
    except URLError as exc:
        raise HTTPException(status_code=502, detail=f"Gmail API request failed: {exc.reason}") from exc

    try:
        return json.loads(body)
    except json.JSONDecodeError as exc:
        raise HTTPException(status_code=502, detail="Gmail API returned invalid JSON.") from exc


def _gmail_api_post(access_token: str, url: str, payload: dict) -> dict:
    request = Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers={
            "Authorization": f"Bearer {access_token}",
            "Content-Type": "application/json",
            "User-Agent": "WireGuard-Mail-Triage-Agent/0.1",
        },
        method="POST",
    )

    try:
        with urlopen(request, timeout=30) as response:
            body = response.read().decode("utf-8", "replace")
    except HTTPError as exc:
        detail = exc.read().decode("utf-8", "replace")[:500]
        raise HTTPException(status_code=502, detail=f"Gmail API returned {exc.code}: {detail}") from exc
    except URLError as exc:
        raise HTTPException(status_code=502, detail=f"Gmail API request failed: {exc.reason}") from exc

    try:
        parsed = json.loads(body)
    except json.JSONDecodeError as exc:
        raise HTTPException(status_code=502, detail="Gmail API returned invalid JSON.") from exc
    return parsed if isinstance(parsed, dict) else {"value": parsed}


def _message_header(message: dict, name: str) -> str:
    headers = message.get("payload", {}).get("headers", [])
    for header in headers:
        if isinstance(header, dict) and str(header.get("name", "")).lower() == name.lower():
            return str(header.get("value", ""))
    return ""


def _decode_gmail_body(data: str) -> str:
    if not data:
        return ""

    padding = "=" * (-len(data) % 4)
    try:
        return base64.urlsafe_b64decode((data + padding).encode("ascii")).decode("utf-8", "replace")
    except (ValueError, UnicodeDecodeError):
        return ""


def _extract_message_text(payload: dict) -> str:
    mime_type = str(payload.get("mimeType", ""))
    body_data = str(payload.get("body", {}).get("data", ""))

    if body_data and mime_type in ("text/plain", "text/html"):
        text = _decode_gmail_body(body_data)
        if mime_type == "text/html":
            text = re.sub(r"(?is)<(script|style).*?>.*?</\1>", " ", text)
            text = re.sub(r"(?s)<[^>]+>", " ", text)
            text = html.unescape(text)
        return re.sub(r"\s+", " ", text).strip()

    parts = payload.get("parts", [])
    if isinstance(parts, list):
        extracted = [_extract_message_text(part) for part in parts if isinstance(part, dict)]
        return " ".join(part for part in extracted if part).strip()

    return ""


def _mask_email(value: str) -> str:
    match = re.search(r"([A-Z0-9._%+-]+)@([A-Z0-9.-]+\.[A-Z]{2,})", value, re.IGNORECASE)
    if not match:
        return ""

    local = match.group(1)
    domain = match.group(2)
    return f"{local[:2]}***@{domain}"


def _extract_email_address(value: str) -> str:
    parsed = parseaddr(str(value or ""))[1].strip()
    if re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", parsed):
        return parsed

    match = re.search(r"([A-Z0-9._%+-]+@[A-Z0-9.-]+\.[A-Z]{2,})", str(value or ""), re.IGNORECASE)
    return match.group(1) if match else ""


def _list_gmail_messages(access_token: str, query: str, max_results: int) -> list[dict]:
    list_url = (
        "https://gmail.googleapis.com/gmail/v1/users/me/messages"
        f"?q={quote(query, safe='')}&maxResults={max(1, max_results)}"
    )
    listed = _gmail_api_get(access_token, list_url)
    messages = listed.get("messages", [])
    return messages if isinstance(messages, list) else []


def _load_gmail_message(access_token: str, message_id: str) -> dict:
    return _gmail_api_get(
        access_token,
        "https://gmail.googleapis.com/gmail/v1/users/me/messages/"
        f"{quote(message_id, safe='')}?format=full",
    )


def _backup_triage(runtime: dict, record: dict) -> Path:
    backup_dir = Path(str(_automation_config(runtime).get("backup_dir", "/workspace/mail-triage-docker/runtime/backups")))
    timestamp = _safe_filename(record.get("processed_at", _utc_now()))
    message_id = _safe_filename(str(record.get("message_id", "message")))
    path = backup_dir / f"{timestamp}_{message_id}.json"
    _write_json_file(path, record)
    return path


def _find_latest_backup_record(runtime: dict, message_id: str) -> tuple[Path | None, dict | None]:
    backup_dir = Path(str(_automation_config(runtime).get("backup_dir", "/workspace/mail-triage-docker/runtime/backups")))
    safe_message_id = _safe_filename(message_id)
    if not backup_dir.is_dir():
        return None, None

    for path in sorted(backup_dir.glob(f"*_{safe_message_id}.json"), reverse=True):
        record = _read_json_file(path, {})
        if isinstance(record, dict) and str(record.get("message_id", "")).strip() == message_id:
            return path, record

    return None, None


def _build_gmail_draft_raw_message(record: dict, response_draft: dict) -> str:
    recipient = _extract_email_address(str(record.get("from_raw") or record.get("from") or response_draft.get("recipient", "")))
    if not recipient:
        raise HTTPException(status_code=400, detail="Cannot create Gmail draft because the original sender address is unavailable.")

    subject = str(response_draft.get("subject_line", "")).strip() or f"Re: {record.get('subject', 'zprava')}"
    body_plain = str(response_draft.get("body_plain", "")).strip()
    body_html = str(response_draft.get("body_html", "")).strip()
    if not body_plain and not body_html:
        raise HTTPException(status_code=400, detail="Cannot create Gmail draft because response_draft is empty.")

    message = EmailMessage()
    message["To"] = recipient
    message["Subject"] = subject
    message["Date"] = formatdate(localtime=False)
    message["Message-ID"] = make_msgid(domain="mail-triage.local")

    original_message_id = str(record.get("rfc822_message_id", "")).strip()
    if original_message_id:
        message["In-Reply-To"] = original_message_id
        message["References"] = original_message_id

    if body_plain:
        message.set_content(body_plain)
        if body_html:
            message.add_alternative(body_html, subtype="html")
    else:
        message.set_content(re.sub(r"(?s)<[^>]+>", " ", body_html).strip() or " ")
        message.add_alternative(body_html, subtype="html")

    return base64.urlsafe_b64encode(message.as_bytes()).decode("ascii").rstrip("=")


def _create_gmail_draft_for_record(runtime: dict, record: dict) -> dict:
    existing_draft = record.get("gmail_draft", {}) if isinstance(record.get("gmail_draft"), dict) else {}
    if existing_draft.get("status") == "created" and existing_draft.get("draft_id"):
        return existing_draft

    triage = record.get("triage", {}) if isinstance(record.get("triage"), dict) else {}
    response_draft = triage.get("response_draft", {}) if isinstance(triage.get("response_draft"), dict) else {}
    gmail = runtime.get("integrations", {}).get("gmail", {})
    access_token = _exchange_gmail_refresh_token(gmail)
    message_payload: dict[str, Any] = {"raw": _build_gmail_draft_raw_message(record, response_draft)}
    thread_id = str(record.get("thread_id", "")).strip()
    if thread_id:
        message_payload["threadId"] = thread_id

    result = _gmail_api_post(
        access_token,
        "https://gmail.googleapis.com/gmail/v1/users/me/drafts",
        {"message": message_payload},
    )
    return {
        "status": "created",
        "mode": "poc_gmail_draft",
        "draft_id": result.get("id"),
        "message_id": (result.get("message") or {}).get("id") if isinstance(result.get("message"), dict) else None,
        "thread_id": (result.get("message") or {}).get("threadId") if isinstance(result.get("message"), dict) else thread_id,
        "created_at": _utc_now(),
    }


def _is_retryable_model_parse_failure(record: dict | None) -> bool:
    if not isinstance(record, dict):
        return False

    triage = record.get("triage", {}) if isinstance(record.get("triage"), dict) else {}
    if triage.get("processing_status") != "failed":
        return False

    failure_text = " ".join(
        str(value)
        for value in (
            triage.get("requested_task", ""),
            triage.get("approval_request_cz", ""),
            record.get("raw_model_text", ""),
        )
    )
    return "Model did not return valid JSON" in failure_text or "validní JSON" in failure_text


def _validate_feedback_payload(payload: dict) -> FeedbackPayload:
    try:
        return FeedbackPayload.model_validate(payload)
    except ValidationError as exc:
        raise HTTPException(status_code=422, detail=exc.errors()) from exc


def _apply_feedback_to_record(record: dict, feedback_payload: FeedbackPayload, feedback_path: Path, created_at: str) -> dict:
    normalized = _normalized_record_contract(record)
    triage = normalized.get("triage", {}) if isinstance(normalized.get("triage"), dict) else {}
    analysis = dict(triage.get("analysis", {})) if isinstance(triage.get("analysis"), dict) else {}
    action = dict(triage.get("action", {})) if isinstance(triage.get("action"), dict) else {}
    approval_status = dict(triage.get("approval_status", {})) if isinstance(triage.get("approval_status"), dict) else {}
    response_draft = dict(triage.get("response_draft", {})) if isinstance(triage.get("response_draft"), dict) else {}
    draft_patch = feedback_payload.draft_edits.non_empty_values()

    analysis["category"] = feedback_payload.corrected_category
    approval_status["status"] = {
        "approved": "approved",
        "rejected": "rejected",
        "needs_data": "needs_data",
        "revise_draft": "pending",
    }[feedback_payload.decision]
    approval_status["reviewed_by"] = feedback_payload.reviewed_by
    approval_status["last_updated"] = created_at

    response_draft.update(draft_patch)
    if draft_patch.get("body_plain") and not draft_patch.get("body_html"):
        response_draft["body_html"] = _plain_to_html(response_draft["body_plain"])

    if feedback_payload.decision == "approved":
        action["type"] = "reply"
        triage["processing_status"] = "processed"
        triage["suggested_next_action"] = "Draft byl schválen operátorem a je připraven pro navazující odeslání mimo MVP runtime."
    elif feedback_payload.decision == "rejected":
        action["type"] = "review"
        triage["processing_status"] = "processed"
        triage["suggested_next_action"] = "E-mail byl zamítnut operátorem. Není plánovaná další automatická akce."
    elif feedback_payload.decision == "needs_data":
        action["type"] = "needs_data"
        triage["processing_status"] = "needs_data"
        triage["suggested_next_action"] = "Operátor požaduje doplnění dat a následné nové vygenerování návrhu odpovědi."
    else:
        action["type"] = "reply"
        triage["processing_status"] = "processed"
        triage["suggested_next_action"] = "Operátor upravil draft. Zkontrolujte novou verzi a rozhodněte o finálním schválení."

    triage["analysis"] = analysis
    triage["action"] = action
    triage["approval_status"] = approval_status
    triage["response_draft"] = response_draft
    triage["category"] = analysis.get("category", triage.get("category"))
    triage["reply_draft"] = {
        "subject": str(response_draft.get("subject_line", "")).strip(),
        "body": str(response_draft.get("body_plain", "")).strip(),
    }
    triage["approval_request_cz"] = _build_approval_request(
        str(analysis.get("summary_cz", "")),
        str(triage.get("suggested_next_action", "")),
        str(approval_status.get("status", "pending")),
    )

    normalized["triage"] = triage
    normalized["latest_feedback"] = {
        "contract_version": feedback_payload.contract_version,
        "created_at": created_at,
        "decision": feedback_payload.decision,
        "corrected_category": feedback_payload.corrected_category,
        "operator_notes": feedback_payload.operator_notes,
        "reviewed_by": feedback_payload.reviewed_by,
        "draft_edits": draft_patch,
        "feedback_path": str(feedback_path),
    }
    return normalized


def _record_operator_decision(
    runtime: dict,
    message_id: str,
    decision: Literal["approved", "rejected", "needs_data", "revise_draft"],
    reviewed_by: str,
    operator_notes: str,
    draft_edits: dict[str, str] | None = None,
    create_gmail_draft: bool = True,
) -> dict:
    backup_path, existing_record = _find_latest_backup_record(runtime, message_id)
    if not backup_path or not existing_record:
        raise HTTPException(status_code=404, detail=f"No triage backup was found for message_id '{message_id}'.")

    normalized_record = _normalized_record_contract(existing_record)
    triage = normalized_record.get("triage", {}) if isinstance(normalized_record.get("triage"), dict) else {}
    analysis = triage.get("analysis", {}) if isinstance(triage.get("analysis"), dict) else {}
    category = _normalize_category(str(analysis.get("category", triage.get("category", "unknown"))))
    feedback_payload = FeedbackPayload(
        contract_version="1.0",
        decision=decision,
        corrected_category=category,
        operator_notes=operator_notes,
        reviewed_by=reviewed_by,
        draft_edits=FeedbackDraftEdits.model_validate(draft_edits or {}),
    )

    feedback_dir = Path(str(_automation_config(runtime).get("feedback_dir", "/workspace/mail-triage-docker/runtime/feedback")))
    created_at = _utc_now()
    feedback_record = {
        "created_at": created_at,
        "message_id": message_id,
        "feedback": feedback_payload.model_dump(mode="json"),
    }
    feedback_path = feedback_dir / f"{_safe_filename(message_id)}_{_safe_filename(created_at)}.json"
    _write_json_file(feedback_path, feedback_record)

    updated_record = _apply_feedback_to_record(normalized_record, feedback_payload, feedback_path, created_at)
    draft_result: dict[str, Any] | None = None
    if create_gmail_draft and decision == "approved":
        draft_result = _create_gmail_draft_for_record(runtime, updated_record)
        updated_record["gmail_draft"] = draft_result
        updated_triage = updated_record.get("triage", {}) if isinstance(updated_record.get("triage"), dict) else {}
        updated_triage["suggested_next_action"] = "PoC režim vytvořil Gmail koncept místo odeslání odpovědi."
        updated_record["triage"] = updated_triage

    _write_json_file(backup_path, updated_record)

    profile_path = Path(str(_automation_config(runtime).get("instruction_profile_path", "/workspace/mail-triage-docker/runtime/instructions/profile.md")))
    profile_path.parent.mkdir(parents=True, exist_ok=True)
    with profile_path.open("a", encoding="utf-8", newline="\n") as handle:
        handle.write(f"\n## Feedback {feedback_record['created_at']} - {message_id}\n\n")
        handle.write("```json\n")
        handle.write(json.dumps(feedback_record["feedback"], ensure_ascii=False, indent=2))
        handle.write("\n```\n")

    return {
        "status": "processed",
        "message_id": message_id,
        "decision": decision,
        "feedback_path": str(feedback_path),
        "instruction_profile_path": str(profile_path),
        "backup_path": str(backup_path),
        "gmail_draft": draft_result or updated_record.get("gmail_draft", {}),
        "approval_status": updated_record.get("triage", {}).get("approval_status", {}),
        "response_draft": updated_record.get("triage", {}).get("response_draft", {}),
    }


def _write_mempalace_market_record(runtime: dict, record: dict) -> Path | None:
    triage = record.get("triage", {})
    if triage.get("category") != "job_offer":
        return None

    market_dir = Path(str(_automation_config(runtime).get("mempalace_market_dir", "/workspace/mempalace/job-market-analysis/import/mail-triage")))
    path = market_dir / "job-offers.jsonl"
    market_record = {
        "type": "mail_triage_job_offer",
        "created_at": record.get("processed_at"),
        "message_id": record.get("message_id"),
        "subject": record.get("subject"),
        "from": record.get("from"),
        "date": record.get("date"),
        "min_day_rate_czk": _automation_config(runtime).get("min_day_rate_czk", 8000),
        "job_market_record": triage.get("job_market_record", {}),
        "response_draft": triage.get("response_draft", {}),
        "reply_draft": triage.get("reply_draft", {}),
        "source_backup": record.get("backup_path"),
    }
    _append_jsonl(path, market_record)
    return path


def _format_triage_discord(record: dict) -> str:
    triage = record.get("triage", {})
    analysis = triage.get("analysis", {}) if isinstance(triage.get("analysis"), dict) else {}
    action = triage.get("action", {}) if isinstance(triage.get("action"), dict) else {}
    approval_status = triage.get("approval_status", {}) if isinstance(triage.get("approval_status"), dict) else {}
    draft = triage.get("response_draft", {}) if isinstance(triage.get("response_draft"), dict) else {}
    draft_body = str(draft.get("body_plain", "")).strip()
    if len(draft_body) > 900:
        draft_body = draft_body[:900] + "..."

    return (
        "Mail triage processed\n"
        f"Processing status: {triage.get('processing_status')}\n"
        f"Category: {analysis.get('category', triage.get('category'))}\n"
        f"Priority: {analysis.get('priority', triage.get('priority'))}\n"
        f"Route: {action.get('route_to', triage.get('route_agent'))}\n"
        f"Subject: {str(record.get('subject', ''))[:160]}\n"
        f"From: {record.get('from')}\n"
        f"Summary: {str(analysis.get('summary_cz', triage.get('requested_task', '')))[:300]}\n"
        f"Next: {str(triage.get('suggested_next_action', ''))[:300]}\n"
        f"Approval: {str(approval_status.get('status', triage.get('approval_request_cz', '')))[:300]}\n"
        f"Draft subject: {str(draft.get('subject_line', triage.get('reply_draft', {}).get('subject', '')))[:160]}\n"
        f"Draft body:\n{draft_body}"
    )


def _process_gmail_message(runtime: dict, access_token: str, message_id: str, source_query: str) -> dict:
    integrations = runtime.get("integrations", {})
    discord = integrations.get("discord", {})
    message = _load_gmail_message(access_token, message_id)

    subject = _message_header(message, "Subject")
    sender = _message_header(message, "From")
    date_value = _message_header(message, "Date")
    rfc822_message_id = _message_header(message, "Message-ID")
    text = _extract_message_text(message.get("payload", {}))
    min_day_rate_czk = int(_automation_config(runtime).get("min_day_rate_czk", 8000) or 8000)

    try:
        instruction_bundle = _load_google_sheet_instructions(runtime)
    except HTTPException as exc:
        instruction_bundle = {
            "status": "failed",
            "source": _google_sheets_instructions_config(runtime),
            "instructions": [],
            "error": str(exc.detail),
        }

    prompt = _build_triage_prompt(
        subject,
        sender,
        text,
        min_day_rate_czk,
        _instruction_prompt_block(instruction_bundle),
    )
    try:
        model_result = _call_local_completion(runtime, prompt, max_tokens=1200)
        parsed = _parse_model_json(model_result["text"])
        if parsed is None:
            parsed = _fallback_triage_result(
                subject,
                sender,
                text,
                "model nevratil validni JSON.",
                model_result["text"],
            )
    except HTTPException as exc:
        model_result = {
            "model": runtime.get("models", {}).get("local_gemma", {}).get("model", "local"),
            "text": str(exc.detail),
        }
        parsed = _fallback_triage_result(
            subject,
            sender,
            text,
            "lokalni model selhal pri klasifikaci.",
            model_result["text"],
        )
    triage = _normalize_triage_result(parsed, subject, sender, message_id)

    record = {
        "processed_at": _utc_now(),
        "contract_version": _CONTRACT_VERSION,
        "source_query": source_query,
        "message_id": message_id,
        "thread_id": message.get("threadId"),
        "subject": subject,
        "from": _mask_email(sender),
        "from_raw": sender,
        "date": date_value,
        "rfc822_message_id": rfc822_message_id,
        "body": text,
        "snippet": message.get("snippet"),
        "model": model_result["model"],
        "raw_model_text": model_result["text"],
        "instruction_source": instruction_bundle.get("source", {}),
        "instruction_status": instruction_bundle.get("status"),
        "instruction_count": len(instruction_bundle.get("instructions", [])),
        "triage": triage,
    }

    backup_path = _backup_triage(runtime, record)
    record["backup_path"] = str(backup_path)
    _write_json_file(backup_path, record)
    mempalace_path = _write_mempalace_market_record(runtime, record)
    if mempalace_path:
        record["mempalace_market_path"] = str(mempalace_path)
        _write_json_file(backup_path, record)

    discord_sent, discord_message = _send_discord_approval_message(discord, record)
    if not discord_sent:
        discord_sent = _send_discord_message(discord, _format_triage_discord(record))
        discord_message = {"mode": "webhook_text"} if discord_sent else {}
    record["discord_sent"] = discord_sent
    record["discord_message"] = discord_message
    _write_json_file(backup_path, record)

    return _public_triage_response(record)


def _process_gmail_query(runtime: dict, query: str, max_results: int) -> dict:
    gmail = runtime.get("integrations", {}).get("gmail", {})
    access_token = _exchange_gmail_refresh_token(gmail)
    state = _processed_state(runtime)
    processed_messages = state["messages"]
    candidates = _list_gmail_messages(access_token, query, max_results=max_results)

    results = []
    skipped = []
    for candidate in candidates:
        message_id = str(candidate.get("id", ""))
        if not message_id:
            continue
        if message_id in processed_messages:
            _, existing_record = _find_latest_backup_record(runtime, message_id)
            if _is_retryable_model_parse_failure(existing_record):
                _forget_processed_message(runtime, message_id)
            else:
                skipped.append({"message_id": message_id, "reason": "already_processed"})
                continue

        claimed, reason = _claim_message_processing(runtime, message_id, "process-once")
        if not claimed:
            if reason == "already_processed":
                _, existing_record = _find_latest_backup_record(runtime, message_id)
                if _is_retryable_model_parse_failure(existing_record):
                    _forget_processed_message(runtime, message_id)
                    claimed, reason = _claim_message_processing(runtime, message_id, "process-once-retry")

            if claimed:
                reason = "claimed"
            else:
                skipped.append({"message_id": message_id, "reason": reason})
                continue

        try:
            result = _process_gmail_message(runtime, access_token, message_id, query)
            _mark_message_processed(runtime, message_id, result)
            results.append(result)
        except Exception:
            _release_message_claim(runtime, message_id)
            raise

    return {
        "query": query,
        "processed_count": len(results),
        "skipped_count": len(skipped),
        "results": results,
        "skipped": skipped,
    }


@app.post("/triage/gmail/test-email")
def triage_gmail_test_email() -> dict:
    bundle = _load_bundle_or_raise()
    runtime = bundle["runtime"]
    gmail = runtime.get("integrations", {}).get("gmail", {})
    access_token = _exchange_gmail_refresh_token(gmail)
    query = str(gmail.get("test_query", "")).strip() or 'subject:"Mail triage test" newer_than:7d'
    messages = _list_gmail_messages(access_token, query, max_results=1)
    if not messages:
        return {
            "contract_version": _CONTRACT_VERSION,
            "status": "no_messages",
            "query": query,
            "discord_sent": False,
        }

    message_id = str(messages[0].get("id", ""))
    claimed, reason = _claim_message_processing(runtime, message_id, "test-email")
    if not claimed:
        backup_path, existing_record = _find_latest_backup_record(runtime, message_id)
        if reason == "already_processed" and _is_retryable_model_parse_failure(existing_record):
            _forget_processed_message(runtime, message_id)
            claimed, reason = _claim_message_processing(runtime, message_id, "test-email-retry")
            if claimed:
                try:
                    result = _process_gmail_message(runtime, access_token, message_id, query)
                    _mark_message_processed(runtime, message_id, result)
                except Exception:
                    _release_message_claim(runtime, message_id)
                    raise

                result["query"] = query
                result["status_reason"] = "reprocessed_after_invalid_model_json"
                return result

        if existing_record:
            existing_record = _normalized_record_contract(existing_record)
            existing_record.setdefault("backup_path", str(backup_path) if backup_path else "")
            result = _public_triage_response(existing_record)
            result["status_reason"] = reason
            result["query"] = query
            return result

        return {
            "contract_version": _CONTRACT_VERSION,
            "status": "failed",
            "message_id": message_id,
            "query": query,
            "discord_sent": False,
            "status_reason": reason,
        }

    try:
        result = _process_gmail_message(runtime, access_token, message_id, query)
        _mark_message_processed(runtime, message_id, result)
    except Exception:
        _release_message_claim(runtime, message_id)
        raise

    result["query"] = query
    return result


@app.post("/triage/gmail/process-once")
def process_gmail_once() -> dict:
    bundle = _load_bundle_or_raise()
    runtime = bundle["runtime"]
    automation = _automation_config(runtime)
    gmail = runtime.get("integrations", {}).get("gmail", {})
    query = str(gmail.get("process_query", "")).strip() or "in:inbox newer_than:14d -category:promotions -category:updates"
    max_per_poll = int(automation.get("max_per_poll", 3) or 3)
    return _process_gmail_query(runtime, query, max_results=max_per_poll)


@app.get("/triage/status")
def triage_status() -> dict:
    bundle = _load_bundle_or_raise()
    runtime = bundle["runtime"]
    automation = _automation_config(runtime)
    state = _processed_state(runtime)
    instruction_config = _google_sheets_instructions_config(runtime)
    return {
        "contract_version": _CONTRACT_VERSION,
        "automation_enabled": bool(automation.get("enabled", False)),
        "max_per_poll": automation.get("max_per_poll", 3),
        "processed_count": len(state.get("messages", {})),
        "in_progress_count": len(state.get("in_progress", {})),
        "reservation_ttl_seconds": _RESERVATION_TTL_SECONDS,
        "state_file": automation.get("state_file"),
        "backup_dir": automation.get("backup_dir"),
        "mempalace_market_dir": automation.get("mempalace_market_dir"),
        "instruction_source": instruction_config,
        "instruction_cache": {
            "loaded_count": len(_instruction_cache.get("instructions", [])),
            "cached": _instruction_cache.get("expires_at", 0.0) > time.time(),
        },
    }


@app.get("/triage/pending")
def triage_pending() -> dict:
    bundle = _load_bundle_or_raise()
    runtime = bundle["runtime"]
    backup_dir = Path(str(_automation_config(runtime).get("backup_dir", "/workspace/mail-triage-docker/runtime/backups")))
    pending = []
    if backup_dir.is_dir():
        for path in sorted(backup_dir.glob("*.json"), reverse=True)[:50]:
            record = _read_json_file(path, {})
            if not isinstance(record, dict):
                continue
            record = _normalized_record_contract(record)
            triage = record.get("triage", {})
            analysis = triage.get("analysis", {}) if isinstance(triage.get("analysis"), dict) else {}
            action = triage.get("action", {}) if isinstance(triage.get("action"), dict) else {}
            approval_status = triage.get("approval_status", {}) if isinstance(triage.get("approval_status"), dict) else {}
            response_draft = triage.get("response_draft", {}) if isinstance(triage.get("response_draft"), dict) else {}
            pending.append({
                "contract_version": triage.get("contract_version", _CONTRACT_VERSION),
                "message_id": record.get("message_id"),
                "subject": record.get("subject"),
                "from": record.get("from"),
                "status": triage.get("processing_status"),
                "category": analysis.get("category", triage.get("category")),
                "priority": analysis.get("priority", triage.get("priority")),
                "summary_cz": analysis.get("summary_cz", ""),
                "route_to": action.get("route_to", ""),
                "approval_status": approval_status,
                "draft_subject": response_draft.get("subject_line", ""),
                "latest_feedback": record.get("latest_feedback", {}),
                "gmail_draft": record.get("gmail_draft", {}),
                "discord_message": record.get("discord_message", {}),
                "backup_path": str(path),
            })
    return {"pending": pending}


@app.post("/triage/feedback/{message_id}")
def triage_feedback(message_id: str, feedback: dict = Body(default_factory=dict)) -> dict:
    bundle = _load_bundle_or_raise()
    runtime = bundle["runtime"]
    validated_feedback = _validate_feedback_payload(feedback)
    backup_path, existing_record = _find_latest_backup_record(runtime, message_id)
    if not backup_path or not existing_record:
        raise HTTPException(status_code=404, detail=f"No triage backup was found for message_id '{message_id}'.")

    feedback_dir = Path(str(_automation_config(runtime).get("feedback_dir", "/workspace/mail-triage-docker/runtime/feedback")))
    created_at = _utc_now()
    record = {
        "created_at": created_at,
        "message_id": message_id,
        "feedback": validated_feedback.model_dump(mode="json"),
    }
    path = feedback_dir / f"{_safe_filename(message_id)}_{_safe_filename(record['created_at'])}.json"
    _write_json_file(path, record)

    updated_backup = _apply_feedback_to_record(existing_record, validated_feedback, path, created_at)
    gmail_draft = {}
    if validated_feedback.decision == "approved":
        gmail_draft = _create_gmail_draft_for_record(runtime, updated_backup)
        updated_backup["gmail_draft"] = gmail_draft
        updated_triage = updated_backup.get("triage", {}) if isinstance(updated_backup.get("triage"), dict) else {}
        updated_triage["suggested_next_action"] = "PoC režim vytvořil Gmail koncept místo odeslání odpovědi."
        updated_backup["triage"] = updated_triage
    _write_json_file(backup_path, updated_backup)

    profile_path = Path(str(_automation_config(runtime).get("instruction_profile_path", "/workspace/mail-triage-docker/runtime/instructions/profile.md")))
    profile_path.parent.mkdir(parents=True, exist_ok=True)
    with profile_path.open("a", encoding="utf-8", newline="\n") as handle:
        handle.write(f"\n## Feedback {record['created_at']} - {message_id}\n\n")
        handle.write("```json\n")
        handle.write(json.dumps(record["feedback"], ensure_ascii=False, indent=2))
        handle.write("\n```\n")

    updated_triage = updated_backup.get("triage", {}) if isinstance(updated_backup.get("triage"), dict) else {}
    return {
        "status": "recorded",
        "path": str(path),
        "instruction_profile_path": str(profile_path),
        "backup_path": str(backup_path),
        "gmail_draft": gmail_draft or updated_backup.get("gmail_draft", {}),
        "approval_status": updated_triage.get("approval_status", {}),
        "response_draft": updated_triage.get("response_draft", {}),
    }


@app.post("/triage/decision/{message_id}")
def triage_decision(message_id: str, decision: DecisionPayload) -> dict:
    bundle = _load_bundle_or_raise()
    runtime = bundle["runtime"]
    return _record_operator_decision(
        runtime=runtime,
        message_id=message_id,
        decision=decision.decision,
        reviewed_by=decision.reviewed_by,
        operator_notes=decision.operator_notes,
        draft_edits=decision.draft_edits.non_empty_values(),
        create_gmail_draft=True,
    )


def _discord_extract_message_id_from_message(message: Any) -> str:
    embeds = getattr(message, "embeds", []) or []
    for embed in embeds:
        footer = getattr(embed, "footer", None)
        footer_text = str(getattr(footer, "text", "") or "")
        match = re.search(r"mail_triage_message_id=([A-Za-z0-9_.-]+)", footer_text)
        if match:
            return match.group(1)

        for field in getattr(embed, "fields", []) or []:
            if str(getattr(field, "name", "")).strip().lower() == "message id":
                value = str(getattr(field, "value", "")).strip()
                if value:
                    return value
    return ""


def _discord_load_record_for_message_id(message_id: str) -> dict:
    bundle = load_runtime_bundle()
    runtime = bundle["runtime"]
    _, record = _find_latest_backup_record(runtime, message_id)
    if not record:
        raise HTTPException(status_code=404, detail=f"No triage backup was found for message_id '{message_id}'.")
    return _normalized_record_contract(record)


def _discord_process_operator_decision(
    message_id: str,
    decision: Literal["approved", "rejected", "needs_data", "revise_draft"],
    reviewed_by: str,
    operator_notes: str,
    draft_edits: dict[str, str] | None = None,
) -> dict:
    bundle = load_runtime_bundle()
    runtime = bundle["runtime"]
    return _record_operator_decision(
        runtime=runtime,
        message_id=message_id,
        decision=decision,
        reviewed_by=reviewed_by,
        operator_notes=operator_notes,
        draft_edits=draft_edits or {},
        create_gmail_draft=True,
    )


def _start_discord_bot_if_configured() -> None:
    global _discord_bot_started
    with _discord_bot_lock:
        if _discord_bot_started:
            return

        try:
            bundle = load_runtime_bundle()
        except Exception as exc:
            print(f"discord approval bot not started: {exc}", flush=True)
            return

        discord_config = bundle["runtime"].get("integrations", {}).get("discord", {})
        if not _discord_approvals_enabled(discord_config):
            return

        try:
            import discord  # type: ignore[import-not-found]
        except ImportError:
            print("discord approval bot not started: discord.py is not installed.", flush=True)
            return

        bot_token = str(discord_config.get("bot_token", "")).strip()

        class RevisionModal(discord.ui.Modal, title="Upravit odpověď"):
            def __init__(self, message_id: str, draft: dict, source_message: Any):
                super().__init__(timeout=600)
                self.message_id = message_id
                self.source_message = source_message
                self.subject_line = discord.ui.TextInput(
                    label="Predmet",
                    custom_id="subject_line",
                    default=str(draft.get("subject_line", ""))[:255],
                    max_length=255,
                    required=True,
                )
                self.body_plain = discord.ui.TextInput(
                    label="Text odpovědi",
                    custom_id="body_plain",
                    default=str(draft.get("body_plain", ""))[:4000],
                    style=discord.TextStyle.paragraph,
                    max_length=4000,
                    required=True,
                )
                self.tone = discord.ui.TextInput(
                    label="Ton",
                    custom_id="tone",
                    default=str(draft.get("tone", "profesionální"))[:120],
                    max_length=120,
                    required=False,
                )
                self.add_item(self.subject_line)
                self.add_item(self.body_plain)
                self.add_item(self.tone)

            async def on_submit(self, interaction: Any) -> None:
                reviewed_by = f"{interaction.user} ({interaction.user.id})"
                draft_edits = {
                    "subject_line": str(self.subject_line.value).strip(),
                    "body_plain": str(self.body_plain.value).strip(),
                    "tone": str(self.tone.value).strip(),
                }
                await interaction.response.defer(ephemeral=True, thinking=True)
                try:
                    result = await asyncio.to_thread(
                        _discord_process_operator_decision,
                        self.message_id,
                        "approved",
                        reviewed_by,
                        "Upraveno a schváleno přes Discord modal. PoC vytvořil Gmail koncept.",
                        draft_edits,
                    )
                except Exception as exc:
                    await interaction.followup.send(f"Zpracovani selhalo: {exc}", ephemeral=True)
                    return

                try:
                    await self.source_message.edit(
                        content="Mail Triage Agent: upraveny koncept byl ulozen do Gmail drafts.",
                        view=None,
                    )
                except Exception:
                    pass
                draft_id = (result.get("gmail_draft") or {}).get("draft_id", "")
                suffix = f" Draft ID: {draft_id}" if draft_id else ""
                await interaction.followup.send(f"Upraveno, schváleno a uloženo jako Gmail koncept.{suffix}", ephemeral=True)

        class ApprovalView(discord.ui.View):
            def __init__(self):
                super().__init__(timeout=None)

            @discord.ui.button(
                label="Schvalit a vytvorit koncept",
                style=discord.ButtonStyle.success,
                custom_id="mail_triage:approve",
            )
            async def approve(self, interaction: Any, _button: Any) -> None:
                message_id = _discord_extract_message_id_from_message(interaction.message)
                if not message_id:
                    await interaction.response.send_message("Nelze najit Mail Triage message_id.", ephemeral=True)
                    return

                reviewed_by = f"{interaction.user} ({interaction.user.id})"
                await interaction.response.defer(ephemeral=True, thinking=True)
                try:
                    result = await asyncio.to_thread(
                        _discord_process_operator_decision,
                        message_id,
                        "approved",
                        reviewed_by,
                        "Schvaleno pres Discord. PoC vytvoril Gmail koncept.",
                        {},
                    )
                except Exception as exc:
                    await interaction.followup.send(f"Zpracovani selhalo: {exc}", ephemeral=True)
                    return

                try:
                    await interaction.message.edit(
                        content="Mail Triage Agent: schváleno a uloženo do Gmail drafts.",
                        view=None,
                    )
                except Exception:
                    pass
                draft_id = (result.get("gmail_draft") or {}).get("draft_id", "")
                suffix = f" Draft ID: {draft_id}" if draft_id else ""
                await interaction.followup.send(f"Schvaleno a ulozeno jako Gmail koncept.{suffix}", ephemeral=True)

            @discord.ui.button(label="Upravit", style=discord.ButtonStyle.primary, custom_id="mail_triage:revise")
            async def revise(self, interaction: Any, _button: Any) -> None:
                message_id = _discord_extract_message_id_from_message(interaction.message)
                if not message_id:
                    await interaction.response.send_message("Nelze najit Mail Triage message_id.", ephemeral=True)
                    return

                try:
                    record = await asyncio.to_thread(_discord_load_record_for_message_id, message_id)
                except Exception as exc:
                    await interaction.response.send_message(f"Nelze nacist draft: {exc}", ephemeral=True)
                    return

                triage = record.get("triage", {}) if isinstance(record.get("triage"), dict) else {}
                draft = triage.get("response_draft", {}) if isinstance(triage.get("response_draft"), dict) else {}
                await interaction.response.send_modal(RevisionModal(message_id, draft, interaction.message))

            @discord.ui.button(label="Zamitnout", style=discord.ButtonStyle.danger, custom_id="mail_triage:reject")
            async def reject(self, interaction: Any, _button: Any) -> None:
                message_id = _discord_extract_message_id_from_message(interaction.message)
                if not message_id:
                    await interaction.response.send_message("Nelze najit Mail Triage message_id.", ephemeral=True)
                    return

                reviewed_by = f"{interaction.user} ({interaction.user.id})"
                await interaction.response.defer(ephemeral=True, thinking=True)
                try:
                    await asyncio.to_thread(
                        _discord_process_operator_decision,
                        message_id,
                        "rejected",
                        reviewed_by,
                        "Zamitnuto pres Discord.",
                        {},
                    )
                except Exception as exc:
                    await interaction.followup.send(f"Zpracovani selhalo: {exc}", ephemeral=True)
                    return

                try:
                    await interaction.message.edit(content="Mail Triage Agent: zamítnuto.", view=None)
                except Exception:
                    pass
                await interaction.followup.send("Zamitnuto. Gmail koncept nebyl vytvoren.", ephemeral=True)

        class MailTriageDiscordClient(discord.Client):
            async def setup_hook(self) -> None:
                self.add_view(ApprovalView())

        def run_bot() -> None:
            intents = discord.Intents.default()
            client = MailTriageDiscordClient(intents=intents)
            try:
                client.run(bot_token)
            except Exception as exc:
                print(f"discord approval bot stopped: {exc}", flush=True)

        _discord_bot_started = True
        thread = threading.Thread(target=run_bot, name="mail-triage-discord-approvals", daemon=True)
        thread.start()


def _automation_worker() -> None:
    while True:
        try:
            bundle = load_runtime_bundle()
            runtime = bundle["runtime"]
            automation = _automation_config(runtime)
            if bool(automation.get("enabled", False)):
                gmail = runtime.get("integrations", {}).get("gmail", {})
                query = str(gmail.get("process_query", "")).strip() or "in:inbox newer_than:14d -category:promotions -category:updates"
                max_per_poll = int(automation.get("max_per_poll", 3) or 3)
                _process_gmail_query(runtime, query, max_results=max_per_poll)

            poll_seconds = int(runtime.get("integrations", {}).get("gmail", {}).get("poll_seconds", 30) or 30)
            time.sleep(max(15, poll_seconds))
        except Exception as exc:
            print(f"mail triage automation worker error: {exc}", flush=True)
            time.sleep(60)


@app.on_event("startup")
def start_automation_worker() -> None:
    global _worker_started
    _start_discord_bot_if_configured()
    with _worker_lock:
        if _worker_started:
            return
        _worker_started = True
        thread = threading.Thread(target=_automation_worker, name="mail-triage-automation", daemon=True)
        thread.start()
