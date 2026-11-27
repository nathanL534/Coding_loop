"""Client that reaches the host bridge over HTTP (TCP proxy via socat).

Transport was previously a Unix socket bind-mount. OrbStack does not forward
Unix socket connections across the macOS→Linux VM boundary, so we switched to
two socat TCP forwarders:
  - 127.0.0.1:7888 -> /tmp/claude-bridge.sock  (host-side testing, loopback-only)
  - 0.0.0.0:7889   -> /tmp/claude-bridge.sock  (Docker-facing, all interfaces)
Inside the container the bridge is reached via http://host.docker.internal:7889
(set via BRIDGE_URL env var in docker-compose.yml). host.docker.internal resolves
to OrbStack's virtual host-gateway IP (0.250.250.254).
"""
from __future__ import annotations

import os
from dataclasses import dataclass

import httpx


@dataclass(frozen=True)
class CompleteResult:
    request_id: str
    content: str
    model: str
    cost_usd: float
    duration_ms: int


class BridgeUnavailable(Exception):
    pass


class BridgeClient:
    """All Claude calls from the container go through this."""

    def __init__(self, base_url: str | None = None, timeout: float = 180.0) -> None:
        url = base_url or os.environ.get("BRIDGE_URL", "http://host.docker.internal:7888")
        self._base_url = url
        self._client = httpx.AsyncClient(base_url=url, timeout=timeout)

    async def close(self) -> None:
        await self._client.aclose()

    async def health(self) -> dict:
        try:
            r = await self._client.get("/v1/health")
        except httpx.HTTPError as e:
            raise BridgeUnavailable(f"bridge unreachable: {e}") from e
        r.raise_for_status()
        return r.json()

    async def budget(self) -> dict:
        r = await self._client.get("/v1/budget")
        r.raise_for_status()
        return r.json()

    async def complete(
        self,
        *,
        prompt: str,
        system: str | None = None,
        model: str | None = None,
        tools: list[dict] | None = None,
        max_turns: int | None = None,
        task_id: str | None = None,
        inbox_token: str | None = None,
        cost_estimate_usd: float = 0.05,
    ) -> CompleteResult:
        """Autonomy is decided by the bridge. Pass the inbox_token from a
        prior /v1/inbox delivery to mark this call as user-initiated."""
        body: dict = {
            "prompt": prompt,
            "cost_estimate_usd": cost_estimate_usd,
        }
        if system is not None:
            body["system"] = system
        if model is not None:
            body["model"] = model
        if tools is not None:
            body["tools"] = tools
        if max_turns is not None:
            body["max_turns"] = max_turns
        if task_id is not None:
            body["task_id"] = task_id
        if inbox_token is not None:
            body["inbox_token"] = inbox_token

        try:
            r = await self._client.post("/v1/complete", json=body)
        except httpx.HTTPError as e:
            raise BridgeUnavailable(f"bridge unreachable: {e}") from e
        r.raise_for_status()
        data = r.json()
        return CompleteResult(
            request_id=data["request_id"],
            content=data["content"],
            model=data["model"],
            cost_usd=data["cost_usd"],
            duration_ms=data["duration_ms"],
        )

    async def notify(self, text: str) -> None:
        r = await self._client.post("/v1/notify", json={"text": text})
        r.raise_for_status()

    async def approve(
        self, *, action: str, reason: str, cost_estimate_usd: float = 0.0, timeout_seconds: int = 3600
    ) -> bool:
        r = await self._client.post(
            "/v1/approve-required",
            json={
                "action": action,
                "reason": reason,
                "cost_estimate_usd": cost_estimate_usd,
                "timeout_seconds": timeout_seconds,
            },
            timeout=timeout_seconds + 30,
        )
        if r.status_code == 408:
            return False
        r.raise_for_status()
        return bool(r.json()["approved"])

    async def inbox(self, timeout: float = 25.0) -> dict | None:
        try:
            r = await self._client.get("/v1/inbox", params={"timeout": timeout}, timeout=timeout + 10)
        except httpx.HTTPError as e:
            raise BridgeUnavailable(f"bridge unreachable: {e}") from e
        # 503 means bridge is up but the inbox gateway (Telegram) is unavailable.
        # Treat as "no message" so the caller can retry rather than crash.
        if r.status_code == 503:
            return None
        r.raise_for_status()
        return r.json().get("msg")
