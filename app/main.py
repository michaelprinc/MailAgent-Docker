from __future__ import annotations

import json
from urllib.error import HTTPError, URLError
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
