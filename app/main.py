from __future__ import annotations

import base64
import html
import json
import re
from urllib.error import HTTPError, URLError
from urllib.parse import quote
from urllib.request import Request, urlopen

from fastapi import FastAPI, HTTPException

from config import ConfigLoadError, build_summary, load_runtime_bundle


app = FastAPI(
    title="Mail Triage Agent",
    version="0.1.0",
    description="Docker runtime scaffold for Gmail triage and routing.",
)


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

    return {"status": "sent"}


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
        "prompt": prompt,
        "max_tokens": max_tokens,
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
        with urlopen(request, timeout=90) as response:
            body = response.read().decode("utf-8", "replace")
    except HTTPError as exc:
        raise HTTPException(status_code=502, detail=f"Local model endpoint returned {exc.code}.") from exc
    except URLError as exc:
        raise HTTPException(status_code=502, detail=f"Local model request failed: {exc.reason}") from exc

    try:
        result = json.loads(body)
    except json.JSONDecodeError as exc:
        raise HTTPException(status_code=502, detail="Local model returned invalid JSON.") from exc

    choices = result.get("choices", [])
    text = ""
    if choices and isinstance(choices[0], dict):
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


@app.post("/triage/gmail/test-email")
def triage_gmail_test_email() -> dict:
    bundle = _load_bundle_or_raise()
    runtime = bundle["runtime"]
    integrations = runtime.get("integrations", {})
    gmail = integrations.get("gmail", {})
    discord = integrations.get("discord", {})
    access_token = _exchange_gmail_refresh_token(gmail)
    query = str(gmail.get("test_query", "")).strip() or 'subject:"Mail triage test" newer_than:7d'

    list_url = (
        "https://gmail.googleapis.com/gmail/v1/users/me/messages"
        f"?q={quote(query, safe='')}&maxResults=1"
    )
    listed = _gmail_api_get(access_token, list_url)
    messages = listed.get("messages", [])
    if not messages:
        return {
            "status": "no_messages",
            "query": query,
            "discord_sent": False,
        }

    message_id = str(messages[0].get("id", ""))
    message = _gmail_api_get(
        access_token,
        "https://gmail.googleapis.com/gmail/v1/users/me/messages/"
        f"{quote(message_id, safe='')}?format=full",
    )

    subject = _message_header(message, "Subject")
    sender = _message_header(message, "From")
    date_value = _message_header(message, "Date")
    text = _extract_message_text(message.get("payload", {}))
    text_for_model = text[:3000]

    prompt = (
        "You are a cautious email triage agent. Analyze the email and return a compact Czech summary.\n"
        "Return these fields in plain text: priority, route_agent, requested_task, suggested_next_action.\n"
        "Use route_agent as one of: urgent, semi-urgent, other.\n\n"
        f"Subject: {subject}\n"
        f"From: {_mask_email(sender)}\n"
        f"Body: {text_for_model}\n"
    )
    model_result = _call_local_completion(runtime, prompt, max_tokens=256)
    model_text = model_result["text"][:800]

    discord_content = (
        "Mail triage test processed\n"
        f"Subject: {subject[:160]}\n"
        f"From: {_mask_email(sender)}\n"
        f"Model: {model_result['model']}\n"
        f"Summary: {model_text[:1200]}"
    )
    discord_sent = _send_discord_message(discord, discord_content)

    return {
        "status": "processed",
        "query": query,
        "subject": subject[:200],
        "from": _mask_email(sender),
        "date": date_value,
        "body_chars": len(text),
        "model": model_result["model"],
        "model_response_preview": model_text,
        "discord_sent": discord_sent,
    }
