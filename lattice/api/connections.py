"""Owner-only GET /api/connections: the configured provider logins, read token-free on each request."""

import asyncio
from collections.abc import Callable
from dataclasses import asdict
from datetime import UTC, datetime
import json
from pathlib import Path


from fastapi import APIRouter, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import JSONResponse

from ..worker.quota_refresh import collect_quota
from .private_file import PrivateFileError, read_private_file
from ..worker.provider_usage import Reading, parse_mac, wake_ollama

_HEADERS = {"Cache-Control": "no-store"}
_HOST_LIMIT = 64 * 1024
PROVIDERS = ("claude", "codex")


def _error(detail: str) -> Reading:
    return Reading("error", detail=detail)


def _settings(path: Path | None) -> dict | Reading:
    """Only the provider fields matter; each is checked by its own probe, so one bad field breaks one card."""
    if path is None:
        return Reading("not_set_up", detail="The API was started without --host-config")
    try:
        raw = read_private_file(path, "host.json", _HOST_LIMIT)
    except PrivateFileError:
        return _error("host.json is not owner-private")
    try:
        settings = json.loads(raw) if len(raw) <= _HOST_LIMIT else None
    except (ValueError, RecursionError):
        settings = None
    return settings if isinstance(settings, dict) else _error("host.json is not valid JSON")


def _wake_ollama(host_config: Path | None) -> tuple[int, dict]:
    settings = _settings(host_config)
    if isinstance(settings, Reading):
        return 400, {"error": {"code": "not_configured", "message": settings.detail or "Ollama wake is not configured"}}
    mac = settings.get("ollamaWakeMac")
    broadcast = settings.get("ollamaWakeBroadcast", "255.255.255.255")
    if not isinstance(mac, str) or parse_mac(mac) is None or not isinstance(broadcast, str):
        return 400, {"error": {"code": "not_configured", "message": "ollamaWakeMac is not configured in host.json"}}
    try:
        wake_ollama(mac, broadcast)
    except ValueError:
        return 400, {"error": {"code": "invalid", "message": "Invalid ollamaWakeBroadcast in host.json"}}
    except OSError:
        return 503, {"error": {"code": "unavailable", "message": "Couldn’t send Wake-on-LAN packet"}}
    return 200, {"ok": True}


def _mark_wake(cards: list[dict], settings: dict) -> list[dict]:
    if parse_mac(settings.get("ollamaWakeMac")) is None:
        return cards
    return [{**card, "wakeAvailable": True} if card.get("provider") == "ollama" else card for card in cards]


def create_connections_router(
    owner: Callable[[Request], object], host_config: Path | None,
    require_origin: Callable[[Request], None] | None = None,
) -> APIRouter:
    router = APIRouter()
    lock = asyncio.Lock()  # At most one probe run, one subprocess per provider.

    @router.get("/api/connections")
    async def connections(request: Request) -> JSONResponse:
        await run_in_threadpool(owner, request)
        async with lock:
            await run_in_threadpool(owner, request)  # Again: the session may have been revoked while this one waited.
            settings = await run_in_threadpool(_settings, host_config)
            if isinstance(settings, Reading):
                cards = [{"provider": name, **asdict(settings)} for name in PROVIDERS]
            else:
                assert host_config is not None
                cards = _mark_wake(await run_in_threadpool(collect_quota, host_config.parent, settings), settings)
        checked = datetime.now(UTC).isoformat(timespec="seconds").replace("+00:00", "Z")
        return JSONResponse({"connections": [{**card, "checkedAt": checked} for card in cards]}, headers=_HEADERS)

    @router.post("/api/connections/ollama/wake")
    async def wake(request: Request) -> JSONResponse:
        if require_origin is not None:
            require_origin(request)
        await run_in_threadpool(owner, request)
        status, body = await run_in_threadpool(_wake_ollama, host_config)
        return JSONResponse(body, status_code=status, headers=_HEADERS)

    return router
