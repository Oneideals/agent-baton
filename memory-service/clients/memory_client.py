"""Lightweight stdlib client for the Memory API v1 (M2).

Only the ``Idempotency-Key`` header is sent for mutations; the deprecated body
field is stripped from create payloads.  A connection failure raises
``MemoryUnavailable`` so callers can report unavailability instead of treating
it as an empty result.
"""
from __future__ import annotations

import json
import socket
import urllib.error
import urllib.parse
import urllib.request
import uuid
from dataclasses import dataclass


class MemoryUnavailable(RuntimeError):
    """The memory service could not be reached or returned a malformed response."""


@dataclass
class APIResponse:
    status_code: int
    body: dict
    headers: dict[str, str]
    raw: bytes = b""

    @property
    def replayed(self) -> bool:
        return self.headers.get("idempotent-replayed", "").lower() == "true"

    @property
    def ok(self) -> bool:
        return self.status_code < 400


class MemoryClient:
    def __init__(self, base_url: str, token: str, *, timeout: float = 10.0) -> None:
        if not base_url or not token:
            raise ValueError("base_url and token are required")
        self.base_url = base_url.rstrip("/")
        self.token = token
        self.timeout = timeout
        self._opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

    # -- transport ---------------------------------------------------------
    def request(
        self,
        method: str,
        target: str,
        *,
        body: dict | None = None,
        idempotency_key: str | None = None,
        extra_headers: dict[str, str] | None = None,
    ) -> APIResponse:
        url = self.base_url + target
        data = None
        headers = {
            "Authorization": f"Bearer {self.token}",
            "Accept": "application/json",
        }
        if body is not None:
            data = json.dumps(body, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
            headers["Content-Type"] = "application/json"
        if idempotency_key is not None:
            headers["Idempotency-Key"] = idempotency_key
        if extra_headers:
            headers.update(extra_headers)
        request = urllib.request.Request(url, data=data, method=method.upper(), headers=headers)
        try:
            with self._opener.open(request, timeout=self.timeout) as response:
                raw = response.read()
                status = response.status
                response_headers = {k.lower(): v for k, v in response.headers.items()}
        except urllib.error.HTTPError as exc:
            raw = exc.read() or b""
            status = exc.code
            response_headers = {k.lower(): v for k, v in (exc.headers or {}).items()}
        except (urllib.error.URLError, socket.timeout, TimeoutError, OSError) as exc:
            raise MemoryUnavailable(f"memory service unreachable at {self.base_url}: {exc}") from exc
        try:
            parsed = json.loads(raw.decode("utf-8")) if raw else {}
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise MemoryUnavailable("memory service returned a non-JSON response") from exc
        if not isinstance(parsed, dict):
            raise MemoryUnavailable("memory service returned a non-object JSON response")
        return APIResponse(status, parsed, response_headers, raw)

    # -- writes ------------------------------------------------------------
    @staticmethod
    def _mutation(payload: dict, idempotency_key: str | None) -> tuple[dict, str]:
        cleaned = dict(payload)
        body_key = cleaned.pop("idempotency_key", None)
        key = idempotency_key or body_key or ("cli_" + uuid.uuid4().hex)
        return cleaned, key

    def create_memory(self, payload: dict, *, idempotency_key: str | None = None) -> APIResponse:
        cleaned, key = self._mutation(payload, idempotency_key)
        return self.request("POST", "/v1/memories", body=cleaned, idempotency_key=key)

    def revise_memory(self, memory_id: str, payload: dict, *, idempotency_key: str | None = None) -> APIResponse:
        cleaned, key = self._mutation(payload, idempotency_key)
        return self.request(
            "POST",
            f"/v1/memories/{urllib.parse.quote(memory_id, safe='')}/revisions",
            body=cleaned,
            idempotency_key=key,
        )

    def revoke_memory(self, memory_id: str, payload: dict, *, idempotency_key: str | None = None) -> APIResponse:
        cleaned, key = self._mutation(payload, idempotency_key)
        return self.request(
            "POST",
            f"/v1/memories/{urllib.parse.quote(memory_id, safe='')}/revoke",
            body=cleaned,
            idempotency_key=key,
        )

    def delete_memory(
        self,
        memory_id: str,
        *,
        expected_revision: int,
        reason: str = "deleted via API",
        idempotency_key: str | None = None,
    ) -> APIResponse:
        query = urllib.parse.urlencode({"expected_revision": int(expected_revision), "reason": reason})
        return self.request(
            "DELETE",
            f"/v1/memories/{urllib.parse.quote(memory_id, safe='')}?{query}",
            idempotency_key=idempotency_key or ("cli_" + uuid.uuid4().hex),
        )

    def set_visibility(
        self,
        memory_id: str,
        payload: dict,
        *,
        idempotency_key: str | None = None,
    ) -> APIResponse:
        cleaned, key = self._mutation(payload, idempotency_key)
        return self.request(
            "POST",
            f"/v1/memories/{urllib.parse.quote(memory_id, safe='')}/visibility",
            body=cleaned,
            idempotency_key=key,
        )

    # -- reads -------------------------------------------------------------
    def get_memory(self, memory_id: str) -> APIResponse:
        return self.request("GET", f"/v1/memories/{urllib.parse.quote(memory_id, safe='')}")

    def history(self, memory_id: str) -> APIResponse:
        return self.request("GET", f"/v1/memories/{urllib.parse.quote(memory_id, safe='')}/history")

    def search(self, payload: dict) -> APIResponse:
        return self.request("POST", "/v1/search", body=payload)

    def context(self, payload: dict) -> APIResponse:
        return self.request("POST", "/v1/context", body=payload)

    def snapshot(self, payload: dict) -> APIResponse:
        return self.request("POST", "/v1/snapshots", body=payload)

    def status(self) -> APIResponse:
        return self.request("GET", "/v1/status")
