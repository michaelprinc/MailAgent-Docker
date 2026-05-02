from __future__ import annotations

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