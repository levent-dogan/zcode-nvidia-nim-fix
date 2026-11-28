"""Local OpenAI-compatible proxy for NVIDIA NIM chat completions."""

from __future__ import annotations

import argparse
import http.client
import ipaddress
import json
import logging
import math
import os
import re
import select
import socket
import ssl
import time
from dataclasses import dataclass
from functools import partial
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import BoundedSemaphore
from typing import Any, Callable
from urllib.parse import ParseResult, urlparse

from nvidia_nim_proxy import __version__
from nvidia_nim_proxy.credentials import (
    API_KEY_MODE_CLIENT as API_KEY_MODE_CLIENT,
    API_KEY_MODE_ENV as API_KEY_MODE_ENV,
    API_KEY_MODE_POOL as API_KEY_MODE_POOL,
    CredentialBroker,
    extract_bearer_token as extract_bearer_token,
    fingerprint_secret as fingerprint_secret,
    load_pool_keys,
)
from nvidia_nim_proxy.key_pool import (
    POOL_CANCEL_POLL_SECONDS,
    POOL_RETRYABLE_STATUSES,
    NvidiaKeyPool,
    PoolQueueFullError,
    PoolUnavailableError,
    PoolWaitCancelledError,
    PoolWaitTimeoutError,
)
from nvidia_nim_proxy.model_catalog import (
    DEFAULT_REFRESH_SECONDS,
    ModelCatalog,
    fetch_nvidia_catalog,
)
from nvidia_nim_proxy.opencode_sync import OpenCodeModelSync
from nvidia_nim_proxy.sanitizer import ProviderContext, sanitize_chat_completion_body
from nvidia_nim_proxy.scheduler import (
    QueueCancelledError,
    QueueFullError,
    QueueWaitTimeoutError,
    RequestScheduler,
)
from nvidia_nim_proxy.upstream import (
    UpstreamHTTPConnection,
    UpstreamHTTPSConnection,
    UpstreamProxy,
    validate_upstream_proxy,
)


DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 18787
DEFAULT_UPSTREAM_BASE_URL = "https://integrate.api.nvidia.com/v1"
DEFAULT_UPSTREAM_TIMEOUT_SECONDS = 300
DEFAULT_MAX_CONCURRENT_PER_KEY = 1
DEFAULT_MAX_QUEUE_PER_KEY = 4
DEFAULT_MAX_TOTAL_QUEUED = 32
DEFAULT_QUEUE_WAIT_SECONDS = 180
DEFAULT_RATE_LIMIT_COOLDOWN_SECONDS = 60
DEFAULT_MAX_5XX_FAILOVERS = 1
POOL_RETRY_MAX_BACKOFF_SECONDS = 30
MAX_REQUEST_BYTES = 10 * 1024 * 1024
MAX_JSON_DEPTH = 128
STREAM_CHUNK_SIZE = 8192
STREAM_DIAGNOSTIC_SCAN_BYTES = 8 * 1024
STREAM_DIAGNOSTIC_SCAN_EVENTS = 8
SSE_COMMENT_EVENT = re.compile(rb"(?::[^\r\n]*\r?\n)+\r?\n")
HOP_BY_HOP_RESPONSE_HEADERS = {
    "connection",
    "keep-alive",
    "proxy-authenticate",
    "proxy-authorization",
    "te",
    "trailer",
    "transfer-encoding",
    "upgrade",
}
CLIENT_DISCONNECT_ERRORS = (BrokenPipeError, ConnectionAbortedError, ConnectionResetError)
UPSTREAM_TRANSPORT_ERRORS = (OSError, http.client.HTTPException)
TOOL_CALL_LEAK_MARKERS = (b"<tool_call", b"</tool_call", b"&lt;tool_call", b"&lt;/tool_call")
TOOL_CALL_TEXT_DIAGNOSTIC = (
    "Provider/model compatibility issue: NVIDIA NIM returned tool-call markup as normal "
    "assistant text instead of real OpenAI-compatible tool_calls. The proxy did not execute "
    "that text. Use this model for normal chat, or switch ZCode to a provider/model that "
    "supports real OpenAI tool calls for agentic file and command workflows."
)

logger = logging.getLogger("zcode-nim-proxy")


def finite_json_float(value: str) -> float:
    """Reject non-finite JSON extensions and overflowing numeric literals."""
    parsed = float(value)
    if not math.isfinite(parsed):
        raise ValueError("non-finite JSON number")
    return parsed


def validate_json_depth(body: dict[str, Any]) -> None:
    """Bound container nesting independently of Python's decoder recursion limit."""
    frames = [iter(body.values())]
    while frames:
        for child in frames[-1]:
            if not isinstance(child, (dict, list)):
                continue
            if len(frames) >= MAX_JSON_DEPTH:
                raise ValueError("invalid JSON request body: nesting limit exceeded")
            frames.append(iter(child.values() if isinstance(child, dict) else child))
            break
        else:
            frames.pop()


class ProxyConfig:
    """Runtime settings for the local proxy."""

    def __init__(
        self,
        upstream_base_url: str,
        api_key: str | None,
        tool_call_text_mode: str = "diagnostic",
        api_key_mode: str = API_KEY_MODE_ENV,
        upstream_timeout_seconds: int = DEFAULT_UPSTREAM_TIMEOUT_SECONDS,
        local_client_key: str | None = None,
        pool_keys: tuple[str, ...] = (),
        max_concurrent_per_key: int = DEFAULT_MAX_CONCURRENT_PER_KEY,
        max_queue_per_key: int = DEFAULT_MAX_QUEUE_PER_KEY,
        max_total_queued: int = DEFAULT_MAX_TOTAL_QUEUED,
        queue_wait_seconds: int = DEFAULT_QUEUE_WAIT_SECONDS,
        rate_limit_cooldown_seconds: int = DEFAULT_RATE_LIMIT_COOLDOWN_SECONDS,
        max_5xx_failovers: int = DEFAULT_MAX_5XX_FAILOVERS,
        model_catalog: ModelCatalog | None = None,
        pool_retry_loop: bool = False,
        upstream_proxy: UpstreamProxy | None = None,
    ) -> None:
        normalized_upstream_base_url = upstream_base_url.rstrip("/")
        validate_upstream_base_url(normalized_upstream_base_url)
        if pool_retry_loop and api_key_mode != API_KEY_MODE_POOL:
            raise ValueError("pool retry loop requires Pool API key mode")
        self.upstream_base_url = normalized_upstream_base_url
        self.api_key = api_key
        self.tool_call_text_mode = tool_call_text_mode
        self.api_key_mode = api_key_mode
        self.upstream_timeout_seconds = upstream_timeout_seconds
        self.upstream_proxy = upstream_proxy
        self.model_catalog = model_catalog
        self.credential_broker = CredentialBroker(
            mode=api_key_mode,
            env_api_key=api_key,
            local_client_key=local_client_key,
        )
        self.request_scheduler = RequestScheduler(
            max_concurrent_per_key=max_concurrent_per_key,
            max_queue_per_key=max_queue_per_key,
            max_total_queued=max_total_queued,
            queue_wait_seconds=queue_wait_seconds,
        )
        self.key_pool = (
            NvidiaKeyPool(
                pool_keys,
                max_concurrent_per_key=max_concurrent_per_key,
                max_total_queued=max_total_queued,
                queue_wait_seconds=queue_wait_seconds,
                default_cooldown_seconds=rate_limit_cooldown_seconds,
                max_5xx_failovers=max_5xx_failovers,
                honor_retryable_5xx_retry_after=pool_retry_loop,
            )
            if api_key_mode == API_KEY_MODE_POOL
            else None
        )
        # Between rounds a request holds neither a key lease nor a queue ticket.
        self.pool_retry_slots = (
            BoundedSemaphore(max_total_queued + len(pool_keys) * max_concurrent_per_key)
            if pool_retry_loop else None
        )


@dataclass(frozen=True)
class UpstreamRequest:
    """Prepared request details for NVIDIA NIM."""

    netloc: str
    path: str
    payload: bytes
    headers: dict[str, str]
    stream: bool
    use_tls: bool
    api_key_fingerprint: str


@dataclass(frozen=True)
class UpstreamAttempt:
    """An opened NVIDIA response and its owning connection."""

    connection: http.client.HTTPConnection
    response: http.client.HTTPResponse
    request: UpstreamRequest
    elapsed_ms: int


@dataclass(frozen=True)
class StreamPrefixScan:
    """Bounded stream prefix used to detect tool-call text leaks."""

    buffered: bytes
    tool_call_text_leak: bool
    upstream_exhausted: bool


class NIMProxyServer(ThreadingHTTPServer):
    """Threaded local server that does not block shutdown on active requests."""

    daemon_threads = True
    allow_reuse_address = True
    model_catalog: ModelCatalog | None = None

    def server_close(self) -> None:
        if self.model_catalog is not None:
            self.model_catalog.stop()
        super().server_close()


def positive_int(value: str) -> int:
    """Parse a positive integer for argparse with a readable error."""

    try:
        parsed = int(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("must be an integer") from exc

    if parsed <= 0:
        raise argparse.ArgumentTypeError("must be greater than 0")
    return parsed


def non_negative_int(value: str) -> int:
    """Parse a non-negative integer for argparse."""

    try:
        parsed = int(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("must be an integer") from exc

    if parsed < 0:
        raise argparse.ArgumentTypeError("must not be negative")
    return parsed


def valid_port(value: str) -> int:
    """Parse a valid TCP port for argparse."""

    parsed = positive_int(value)
    if parsed > 65535:
        raise argparse.ArgumentTypeError("must be between 1 and 65535")
    return parsed


def is_loopback_host(host: str) -> bool:
    """Return true only for explicit localhost or loopback IP bindings."""

    normalized = host.strip().lower()
    if normalized == "localhost":
        return True

    try:
        return ipaddress.ip_address(normalized).is_loopback
    except ValueError:
        return False


def validate_bind_security(host: str, *, allow_remote: bool, api_key_mode: str) -> None:
    """Reject unsafe network exposure of the environment-backed API key."""

    if is_loopback_host(host):
        return
    if not allow_remote:
        raise ValueError(
            "refusing non-loopback bind without --allow-remote; use 127.0.0.1 or localhost"
        )
    if api_key_mode == API_KEY_MODE_ENV:
        raise ValueError(
            "remote binding is not allowed with env API key mode; use client or pool mode"
        )


def validate_upstream_base_url(value: str) -> ParseResult:
    """Return a safe parsed upstream URL or reject secret-bearing URL components."""

    upstream = urlparse(value)
    try:
        port = upstream.port
    except ValueError as exc:
        raise ValueError("invalid upstream base URL") from exc

    if (
        upstream.scheme not in {"http", "https"}
        or upstream.hostname is None
        or port is not None
        and not 1 <= port <= 65535
    ):
        raise ValueError("invalid upstream base URL")
    if (
        upstream.username is not None
        or upstream.password is not None
        or upstream.params
        or upstream.query
        or upstream.fragment
    ):
        raise ValueError(
            "upstream base URL must not contain credentials, parameters, query, or fragment"
        )
    return upstream


def resolve_upstream_api_key(config: ProxyConfig, client_authorization: str | None) -> str:
    """Resolve which NVIDIA API key should be used for the upstream request."""

    return config.credential_broker.resolve_direct_key(client_authorization)


def build_upstream_chat_request(
    body: dict[str, Any],
    config: ProxyConfig,
    *,
    client_authorization: str | None = None,
    api_key_override: str | None = None,
) -> UpstreamRequest:
    """Build the debug-safe upstream request from an already sanitized body."""

    upstream = validate_upstream_base_url(config.upstream_base_url)

    api_key = (
        api_key_override
        if api_key_override is not None
        else resolve_upstream_api_key(config, client_authorization)
    )
    stream = body.get("stream") is True
    upstream_path = f"{upstream.path.rstrip('/')}/chat/completions"
    payload = json.dumps(body, separators=(",", ":")).encode("utf-8")
    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
        "Accept": "text/event-stream" if stream else "application/json",
    }

    return UpstreamRequest(
        netloc=upstream.netloc,
        path=upstream_path,
        payload=payload,
        headers=headers,
        stream=stream,
        use_tls=upstream.scheme == "https",
        api_key_fingerprint=fingerprint_secret(api_key),
    )


def contains_tool_call_text_leak(payload: bytes) -> bool:
    """Detect plain-text tool-call tags without logging response content."""

    lower_payload = payload.lower()
    return any(marker in lower_payload for marker in TOOL_CALL_LEAK_MARKERS)


def parse_completed_sse_events(payload: bytes) -> list[bytes]:
    """Return complete SSE events using normalized line endings."""

    normalized = payload.replace(b"\r\n", b"\n")
    parts = normalized.split(b"\n\n")
    return [event for event in parts[:-1] if event.strip()]


def contains_tool_call_text_leak_in_completion(payload: bytes) -> bool:
    """Inspect assistant content, never structured tool arguments or reasoning."""
    try:
        decoded = json.loads(payload)
    except (ValueError, RecursionError):
        return False
    if not isinstance(decoded, dict) or not isinstance(decoded.get("choices"), list):
        return False
    for choice in decoded["choices"]:
        message = choice.get("message") if isinstance(choice, dict) else None
        content = message.get("content") if isinstance(message, dict) else None
        if isinstance(content, str) and contains_tool_call_text_leak(
            content.encode("utf-8", errors="replace")
        ):
            return True
    return False


def contains_tool_call_text_leak_in_sse(payload: bytes) -> bool:
    """Detect a tool-call text marker even when content spans SSE events."""

    content_fragments: dict[int, list[str]] = {}
    for event in parse_completed_sse_events(payload):
        for line in event.splitlines():
            if not line.startswith(b"data:"):
                continue
            data = line.removeprefix(b"data:").strip()
            if not data or data == b"[DONE]":
                continue
            try:
                decoded = json.loads(data)
            except (ValueError, RecursionError):
                continue
            if not isinstance(decoded, dict):
                continue
            choices = decoded.get("choices")
            if not isinstance(choices, list):
                continue
            for choice in choices:
                if not isinstance(choice, dict):
                    continue
                index = choice.get("index", 0)
                if type(index) is not int:
                    continue
                delta = choice.get("delta")
                if not isinstance(delta, dict):
                    continue
                content = delta.get("content")
                if isinstance(content, str):
                    content_fragments.setdefault(index, []).append(content)

    return any(
        contains_tool_call_text_leak("".join(fragments).encode("utf-8", errors="replace"))
        for fragments in content_fragments.values()
    )


def read_stream_prefix_for_tool_call_detection(
    read_chunk: Callable[[int], bytes],
    *,
    max_scan_bytes: int = STREAM_DIAGNOSTIC_SCAN_BYTES,
    forward_comment: Callable[[bytes], None] | None = None,
) -> StreamPrefixScan:
    """Inspect a bounded SSE prefix for markup in assistant content only."""

    buffered = bytearray()
    forwarded = 0

    while len(buffered) < max_scan_bytes:
        read_size = min(STREAM_CHUNK_SIZE, max_scan_bytes - len(buffered))
        chunk = read_chunk(read_size)
        if not chunk:
            return StreamPrefixScan(
                buffered=bytes(buffered[forwarded:]),
                tool_call_text_leak=False,
                upstream_exhausted=True,
            )

        buffered.extend(chunk)
        buffered_bytes = bytes(buffered)
        # A leading SSE comment is a heartbeat, never assistant/tool content.
        if forward_comment is not None:
            while match := SSE_COMMENT_EVENT.match(buffered_bytes, forwarded):
                forward_comment(match.group())
                forwarded = match.end()
        if contains_tool_call_text_leak_in_sse(buffered_bytes):
            return StreamPrefixScan(
                buffered=buffered_bytes[forwarded:],
                tool_call_text_leak=True,
                upstream_exhausted=False,
            )
        if len(parse_completed_sse_events(buffered_bytes)) >= STREAM_DIAGNOSTIC_SCAN_EVENTS:
            return StreamPrefixScan(
                buffered=buffered_bytes[forwarded:],
                tool_call_text_leak=False,
                upstream_exhausted=False,
            )

    return StreamPrefixScan(
        buffered=bytes(buffered[forwarded:]),
        tool_call_text_leak=False,
        upstream_exhausted=False,
    )


def build_tool_call_text_diagnostic_response(*, stream: bool) -> bytes:
    """Build an OpenAI-shaped diagnostic response without including leaked content."""

    created = int(time.time())
    response_id = f"zcode-nim-proxy-diagnostic-{created}"

    if not stream:
        payload = {
            "id": response_id,
            "object": "chat.completion",
            "created": created,
            "model": "nvidia-nim-proxy",
            "choices": [
                {
                    "index": 0,
                    "message": {
                        "role": "assistant",
                        "content": TOOL_CALL_TEXT_DIAGNOSTIC,
                    },
                    "finish_reason": "stop",
                }
            ],
        }
        return json.dumps(payload, separators=(",", ":")).encode("utf-8")

    first_chunk = {
        "id": response_id,
        "object": "chat.completion.chunk",
        "created": created,
        "model": "nvidia-nim-proxy",
        "choices": [
            {
                "index": 0,
                "delta": {
                    "role": "assistant",
                    "content": TOOL_CALL_TEXT_DIAGNOSTIC,
                },
                "finish_reason": None,
            }
        ],
    }
    final_chunk = {
        "id": response_id,
        "object": "chat.completion.chunk",
        "created": created,
        "model": "nvidia-nim-proxy",
        "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
    }
    lines = (
        f"data: {json.dumps(first_chunk, separators=(',', ':'))}\n\n"
        f"data: {json.dumps(final_chunk, separators=(',', ':'))}\n\n"
        "data: [DONE]\n\n"
    )
    return lines.encode("utf-8")


def build_health_payload(config: ProxyConfig) -> dict[str, Any]:
    """Build aggregate health state without credentials or fingerprints."""

    scheduler_snapshot = config.request_scheduler.snapshot()
    active = scheduler_snapshot.active
    queued = scheduler_snapshot.queued
    payload: dict[str, Any] = {
        "status": "ok",
        "version": __version__,
        "upstream": config.upstream_base_url,
        "mode": config.api_key_mode,
    }
    if config.upstream_proxy is not None:
        payload["upstream_proxy"] = (
            f"{config.upstream_proxy.scheme}://"
            f"{config.upstream_proxy.host}:{config.upstream_proxy.port}"
        )

    if config.key_pool is not None:
        pool_snapshot = config.key_pool.snapshot()
        active += pool_snapshot.active
        queued += pool_snapshot.queued
        payload["key_pool"] = {
            "total": pool_snapshot.total,
            "available": pool_snapshot.available,
            "cooling_down": pool_snapshot.cooling_down,
            "quarantined": pool_snapshot.quarantined,
            "active": pool_snapshot.active,
        }

    payload["queue"] = {"active": active, "queued": queued}
    payload["model_catalog"] = (
        config.model_catalog.snapshot() if config.model_catalog else {"status": "disabled"}
    )
    return payload


class NIMProxyHandler(BaseHTTPRequestHandler):
    """HTTP handler that accepts OpenAI-compatible requests and forwards to NIM."""

    server_version = f"ZCodeNIMProxy/{__version__}"
    config: ProxyConfig

    def do_GET(self) -> None:  # noqa: N802 - required by BaseHTTPRequestHandler
        self._client_response_started = False
        if self.path == "/health":
            self._send_json(200, build_health_payload(self.config))
            return

        if self.path.rstrip("/") == "/v1/models":
            authorization = self.headers.get("Authorization")
            try:
                if self.config.api_key_mode == API_KEY_MODE_POOL:
                    self.config.credential_broker.authorize_pool_client(authorization)
                elif self.config.api_key_mode == API_KEY_MODE_CLIENT:
                    self.config.credential_broker.resolve_direct_key(authorization)
            except PermissionError:
                self._send_proxy_error(
                    401, code="invalid_api_key", message="Invalid or missing local bearer credential"
                )
                return
            catalog = self.config.model_catalog
            if catalog is None:
                self._send_proxy_error(
                    503, code="model_catalog_disabled", message="Model discovery is disabled"
                )
                return
            payload = catalog.payload()
            if payload is None:
                self._send_proxy_error(
                    503,
                    code="model_catalog_unavailable",
                    message="Model catalog is not available yet",
                    retry_after="5",
                )
                return
            self._send_json(200, payload, headers={"Cache-Control": "no-store"})
            return

        self._send_json(404, {"error": "not_found"})

    def do_POST(self) -> None:  # noqa: N802 - required by BaseHTTPRequestHandler
        self._client_response_started = False
        if self.path != "/v1/chat/completions":
            self._send_json(404, {"error": "not_found"})
            return

        try:
            request_body = self._read_json_body()
        except ValueError as exc:
            self._send_json(400, {"error": str(exc)})
            return

        context = ProviderContext(
            provider_name="nvidia-nim",
            provider_code="nim",
            base_url=self.config.upstream_base_url,
        )
        sanitized = sanitize_chat_completion_body(request_body, context)

        if sanitized.mapped_keys:
            logger.info("Mapped NVIDIA NIM request keys: %s", ", ".join(sanitized.mapped_keys))
        if sanitized.stripped_keys:
            logger.info(
                "Stripped unsupported NVIDIA NIM request keys: %s",
                ", ".join(sanitized.stripped_keys),
            )

        if sanitized.reasoning_policy:
            logger.debug("NVIDIA NIM reasoning policy: %s", sanitized.reasoning_policy)

        logger.debug(
            "Forwarding chat completion request model=%r stream=%r stripped_keys=%s",
            sanitized.body.get("model"),
            sanitized.body.get("stream"),
            sanitized.stripped_keys,
        )

        try:
            self._forward_to_nim(
                sanitized.body,
                client_authorization=self.headers.get("Authorization"),
            )
        except CLIENT_DISCONNECT_ERRORS:
            logger.info("Client disconnected before proxy response completed")

    def log_message(self, fmt: str, *args: Any) -> None:
        logger.info("%s - %s", self.client_address[0], fmt % args)

    def _read_json_body(self) -> dict[str, Any]:
        content_length_header = self.headers.get("Content-Length")
        if content_length_header is None:
            raise ValueError("missing Content-Length")

        try:
            content_length = int(content_length_header)
        except ValueError as exc:
            raise ValueError("invalid Content-Length") from exc

        if content_length < 0 or content_length > MAX_REQUEST_BYTES:
            raise ValueError("request body too large")

        raw_body = self.rfile.read(content_length)
        try:
            decoded = json.loads(
                raw_body.decode("utf-8"), parse_float=finite_json_float,
                parse_constant=finite_json_float,
            )
        except (ValueError, RecursionError) as exc:
            raise ValueError("invalid JSON request body") from exc

        if not isinstance(decoded, dict):
            raise ValueError("JSON request body must be an object")

        validate_json_depth(decoded)
        return decoded

    def _forward_to_nim(
        self,
        body: dict[str, Any],
        *,
        client_authorization: str | None,
    ) -> None:
        try:
            if self.config.api_key_mode == API_KEY_MODE_POOL:
                self._forward_from_pool(body, client_authorization=client_authorization)
            else:
                self._forward_direct(body, client_authorization=client_authorization)
        except (QueueCancelledError, PoolWaitCancelledError):
            self.close_connection = True
            logger.info("Queue event=client_disconnected model=%r", body.get("model"))

    def _forward_direct(
        self,
        body: dict[str, Any],
        *,
        client_authorization: str | None,
    ) -> None:
        try:
            upstream_request = build_upstream_chat_request(
                body,
                self.config,
                client_authorization=client_authorization,
            )
        except PermissionError:
            self._send_json(
                401,
                {
                    "error": {
                        "code": "missing_client_bearer_token",
                        "message": (
                            "configure an NVIDIA API key in the ZCode provider API key "
                            "field or use --api-key-mode env"
                        ),
                    }
                },
            )
            return
        except ValueError:
            self._send_proxy_error(
                500,
                code="invalid_upstream_configuration",
                message="invalid upstream base URL or API key configuration",
            )
            return

        model = str(body.get("model", ""))
        try:
            lease = self.config.request_scheduler.acquire(
                upstream_request.api_key_fingerprint,
                model,
                cancelled=self._client_disconnected,
            )
        except QueueFullError as exc:
            logger.warning(
                "Queue event=queue_full scope=%s model=%r api_key_fingerprint=%s",
                exc.scope,
                model,
                upstream_request.api_key_fingerprint,
            )
            self._send_proxy_error(
                429,
                code="proxy_queue_full",
                message=f"{exc.scope} request queue is full",
                retry_after="5",
            )
            return
        except QueueWaitTimeoutError:
            logger.warning(
                "Queue event=queue_timeout model=%r api_key_fingerprint=%s",
                model,
                upstream_request.api_key_fingerprint,
            )
            self._send_proxy_error(
                504,
                code="proxy_queue_timeout",
                message="request timed out while waiting in the per-key queue",
            )
            return

        logger.info(
            (
                "Queue event=admitted model=%r api_key_fingerprint=%s "
                "position=%s wait_ms=%s"
            ),
            model,
            upstream_request.api_key_fingerprint,
            lease.queue_position,
            lease.wait_ms,
        )
        try:
            if self._client_disconnected():
                raise QueueCancelledError("client disconnected before upstream attempt")
            self._perform_direct_attempt(body, upstream_request)
        finally:
            lease.release()
            logger.info(
                "Queue event=released model=%r api_key_fingerprint=%s",
                model,
                upstream_request.api_key_fingerprint,
            )

    def _perform_direct_attempt(
        self,
        body: dict[str, Any],
        upstream_request: UpstreamRequest,
    ) -> None:
        try:
            attempt = self._open_upstream_attempt(upstream_request)
        except UPSTREAM_TRANSPORT_ERRORS as exc:
            self._handle_relay_transport_error(body, upstream_request, exc)
            return

        try:
            self._log_upstream_response(
                attempt.response,
                body=body,
                upstream_request=upstream_request,
                elapsed_ms=attempt.elapsed_ms,
            )
            self._relay_upstream_response(
                attempt.response,
                stream=upstream_request.stream,
            )
        except UPSTREAM_TRANSPORT_ERRORS as exc:
            self._handle_relay_transport_error(body, upstream_request, exc)
        finally:
            attempt.connection.close()

    def _forward_from_pool(
        self,
        body: dict[str, Any],
        *,
        client_authorization: str | None,
    ) -> None:
        try:
            self.config.credential_broker.authorize_pool_client(
                client_authorization
            )
        except PermissionError:
            self._send_proxy_error(
                401,
                code="invalid_local_proxy_key",
                message="missing or incorrect local proxy bearer token",
            )
            return

        key_pool = self.config.key_pool
        if key_pool is None:
            self._send_proxy_error(
                500,
                code="invalid_pool_configuration",
                message="NVIDIA key pool is not configured",
            )
            return

        loop_slots = self.config.pool_retry_slots
        if loop_slots is None:
            self._run_pool_request(body, key_pool, retry_loop=False)
        elif loop_slots.acquire(blocking=False):
            try:
                self._run_pool_request(body, key_pool, retry_loop=True)
            finally:
                loop_slots.release()
        else:
            self._send_proxy_error(
                429,
                code="proxy_queue_full",
                message="NVIDIA key pool retry loop capacity is full",
                retry_after="5",
            )

    def _client_disconnected(self) -> bool:
        # Probe without consuming client bytes or writing headers that would commit a retry.
        try:
            readable, _, _ = select.select([self.connection], [], [], 0)
            return bool(readable and not self.connection.recv(1, socket.MSG_PEEK))
        except (OSError, ValueError):
            return True

    def _wait_for_pool_retry_round(self, seconds: int) -> bool:
        deadline = time.monotonic() + seconds
        while not self._client_disconnected():
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return True
            time.sleep(min(remaining, POOL_CANCEL_POLL_SECONDS))
        return False

    def _run_pool_request(
        self, body: dict[str, Any], key_pool: NvidiaKeyPool, *, retry_loop: bool
    ) -> None:
        model = str(body.get("model", ""))
        attempted: set[str] = set()
        five_xx_failovers = 0
        backoff_seconds = 2

        while True:
            if (
                retry_loop
                and attempted
                and not key_pool.has_untried_candidate(frozenset(attempted))
                and key_pool.has_untried_candidate(frozenset())
            ):
                logger.info("Queue event=retry_round model=%r backoff_seconds=%s", model, backoff_seconds)
                if not self._wait_for_pool_retry_round(backoff_seconds):
                    raise PoolWaitCancelledError("client disconnected during retry backoff")
                attempted.clear()
                backoff_seconds = min(backoff_seconds * 2, POOL_RETRY_MAX_BACKOFF_SECONDS)
            try:
                lease = key_pool.acquire(
                    frozenset(attempted),
                    cancelled=self._client_disconnected,
                    wait_forever=retry_loop,
                )
            except PoolQueueFullError:
                logger.warning("Queue event=queue_full scope=pool model=%r", model)
                self._send_proxy_error(
                    429,
                    code="proxy_queue_full",
                    message="NVIDIA key pool request queue is full",
                    retry_after="5",
                )
                return
            except PoolWaitTimeoutError:
                logger.warning("Queue event=queue_timeout scope=pool model=%r", model)
                self._send_proxy_error(
                    504,
                    code="proxy_queue_timeout",
                    message="request timed out while waiting for an NVIDIA key",
                )
                return
            except PoolUnavailableError:
                if retry_loop and attempted and key_pool.has_untried_candidate(frozenset()):
                    # A different request may have quarantined the last untried key.
                    continue
                logger.warning("Queue event=pool_unavailable model=%r", model)
                self._send_proxy_error(
                    503,
                    code="nvidia_key_pool_unavailable",
                    message="no healthy untried NVIDIA key is available",
                    retry_after="5",
                )
                return

            attempted.add(lease.fingerprint)
            logger.info(
                (
                    "Queue event=admitted scope=pool model=%r "
                    "api_key_fingerprint=%s position=%s wait_ms=%s attempt=%s"
                ),
                model,
                lease.fingerprint,
                lease.queue_position,
                lease.wait_ms,
                len(attempted),
            )
            attempt: UpstreamAttempt | None = None
            try:
                if self._client_disconnected():
                    raise PoolWaitCancelledError("client disconnected before upstream attempt")
                try:
                    upstream_request = build_upstream_chat_request(
                        body,
                        self.config,
                        api_key_override=lease.secret,
                    )
                except ValueError:
                    self._send_proxy_error(
                        500,
                        code="invalid_upstream_configuration",
                        message="invalid upstream base URL",
                    )
                    return
                try:
                    attempt = self._open_upstream_attempt(upstream_request)
                except UPSTREAM_TRANSPORT_ERRORS as exc:
                    if isinstance(exc, socket.gaierror) or (retry_loop and isinstance(exc, ssl.SSLError)):
                        # DNS/TLS failures are shared by every key.
                        self._handle_relay_transport_error(body, upstream_request, exc)
                        return
                    can_failover = (
                        retry_loop
                        or (
                            five_xx_failovers < key_pool.max_5xx_failovers
                            and key_pool.has_untried_candidate(frozenset(attempted))
                        )
                    )
                    if can_failover:
                        if not retry_loop:
                            five_xx_failovers += 1
                        logger.warning(
                            (
                                "Queue event=failover reason=transport_error model=%r "
                                "api_key_fingerprint=%s attempt=%s error=%s"
                            ),
                            model,
                            lease.fingerprint,
                            len(attempted),
                            exc.__class__.__name__,
                        )
                        lease.release()
                        continue

                    self._log_upstream_transport_error(
                        body,
                        upstream_request,
                        error=exc.__class__.__name__,
                    )
                    status_code = 504 if isinstance(exc, TimeoutError) else 502
                    error_code = (
                        "upstream_timeout"
                        if status_code == 504
                        else "upstream_request_failed"
                    )
                    self._send_proxy_error(
                        status_code,
                        code=error_code,
                        message="NVIDIA NIM upstream request failed",
                    )
                    return

                retry_after = attempt.response.getheader("Retry-After")
                status = attempt.response.status
                if self._client_disconnected():
                    lease.release(status=status, retry_after=retry_after)
                    raise PoolWaitCancelledError("client disconnected during upstream attempt")
                self._log_upstream_response(
                    attempt.response,
                    body=body,
                    upstream_request=upstream_request,
                    elapsed_ms=attempt.elapsed_ms,
                )
                if retry_loop:
                    should_failover = status in POOL_RETRYABLE_STATUSES or (
                        status in {401, 403}
                        and key_pool.has_untried_candidate(frozenset({lease.fingerprint}))
                    )
                else:
                    should_failover = (
                        key_pool.should_failover(status, five_xx_failovers=five_xx_failovers)
                        and key_pool.has_untried_candidate(frozenset(attempted))
                    )
                if should_failover:
                    if not retry_loop and 500 <= status <= 599:
                        five_xx_failovers += 1
                    logger.warning(
                        (
                            "Queue event=failover status=%s model=%r "
                            "api_key_fingerprint=%s attempt=%s"
                        ),
                        attempt.response.status,
                        model,
                        lease.fingerprint,
                        len(attempted),
                    )
                    lease.release(
                        status=attempt.response.status,
                        retry_after=retry_after,
                    )
                    continue

                try:
                    self._relay_upstream_response(
                        attempt.response,
                        stream=upstream_request.stream,
                    )
                except UPSTREAM_TRANSPORT_ERRORS as exc:
                    if self._client_response_has_started():
                        self._handle_relay_transport_error(
                            body,
                            upstream_request,
                            exc,
                        )
                        lease.release(
                            status=attempt.response.status,
                            retry_after=retry_after,
                        )
                        return

                    can_failover = (
                        200 <= status <= 299
                        and (not retry_loop or not isinstance(exc, ssl.SSLError))
                        and (
                            retry_loop
                            or (
                                five_xx_failovers < key_pool.max_5xx_failovers
                                and key_pool.has_untried_candidate(frozenset(attempted))
                            )
                        )
                    )
                    if can_failover:
                        if not retry_loop:
                            five_xx_failovers += 1
                        logger.warning(
                            (
                                "Queue event=failover reason=response_read_error model=%r "
                                "api_key_fingerprint=%s attempt=%s error=%s"
                            ),
                            model,
                            lease.fingerprint,
                            len(attempted),
                            exc.__class__.__name__,
                        )
                        lease.release()
                        continue

                    self._handle_relay_transport_error(
                        body,
                        upstream_request,
                        exc,
                    )
                    lease.release()
                    return
                lease.release(
                    status=attempt.response.status,
                    retry_after=retry_after,
                )
                return
            finally:
                try:
                    if attempt is not None:
                        attempt.connection.close()
                finally:
                    lease.release_if_active()
                logger.info(
                    "Queue event=released scope=pool model=%r api_key_fingerprint=%s",
                    model,
                    lease.fingerprint,
                )

    def _open_upstream_attempt(
        self,
        upstream_request: UpstreamRequest,
    ) -> UpstreamAttempt:
        connection: http.client.HTTPConnection
        if self.config.upstream_proxy is not None:
            connection_cls = (
                UpstreamHTTPSConnection
                if upstream_request.use_tls
                else UpstreamHTTPConnection
            )
            connection = connection_cls(
                upstream_request.netloc,
                proxy=self.config.upstream_proxy,
                timeout=self.config.upstream_timeout_seconds,
            )
        else:
            direct_cls = (
                http.client.HTTPSConnection
                if upstream_request.use_tls
                else http.client.HTTPConnection
            )
            connection = direct_cls(
                upstream_request.netloc,
                timeout=self.config.upstream_timeout_seconds,
            )
        started_at = time.monotonic()
        try:
            connection.request(
                "POST",
                upstream_request.path,
                body=upstream_request.payload,
                headers=upstream_request.headers,
            )
            upstream_response = connection.getresponse()
        except BaseException:
            connection.close()
            raise

        return UpstreamAttempt(
            connection=connection,
            response=upstream_response,
            request=upstream_request,
            elapsed_ms=int((time.monotonic() - started_at) * 1000),
        )

    def _log_upstream_transport_error(
        self,
        body: dict[str, Any],
        upstream_request: UpstreamRequest,
        *,
        error: str,
    ) -> None:
        logger.error(
            (
                "NVIDIA NIM transport error model=%r stream=%r "
                "api_key_fingerprint=%s error=%s"
            ),
            body.get("model"),
            body.get("stream"),
            upstream_request.api_key_fingerprint,
            error,
        )

    def _client_response_has_started(self) -> bool:
        return bool(getattr(self, "_client_response_started", False))

    def _begin_client_response(self) -> None:
        self._client_response_started = True

    def _handle_relay_transport_error(
        self,
        body: dict[str, Any],
        upstream_request: UpstreamRequest,
        exc: OSError | http.client.HTTPException,
    ) -> None:
        if self._client_response_has_started():
            logger.error(
                (
                    "HTTP relay failed after client response started; model=%r stream=%r "
                    "api_key_fingerprint=%s error=%s"
                ),
                body.get("model"),
                upstream_request.stream,
                upstream_request.api_key_fingerprint,
                exc.__class__.__name__,
            )
            self.close_connection = True
            return

        self._log_upstream_transport_error(
            body,
            upstream_request,
            error=exc.__class__.__name__,
        )
        if isinstance(exc, socket.gaierror):
            self._send_proxy_error(
                502,
                code="upstream_dns_error",
                message=(
                    "Cannot resolve the NVIDIA NIM upstream hostname. Check this "
                    "computer's DNS and network connection; switching API keys "
                    "does not fix DNS resolution."
                ),
            )
        elif isinstance(exc, TimeoutError):
            self._send_proxy_error(
                504,
                code="upstream_timeout",
                message="timed out while waiting for NVIDIA NIM",
            )
        else:
            self._send_proxy_error(
                502,
                code="upstream_request_failed",
                message="failed to relay the NVIDIA NIM response",
            )

    def _log_upstream_response(
        self,
        upstream_response: http.client.HTTPResponse,
        *,
        body: dict[str, Any],
        upstream_request: UpstreamRequest,
        elapsed_ms: int,
    ) -> None:
        retry_after = upstream_response.getheader("Retry-After")
        message = (
            "NVIDIA NIM upstream response status=%s reason=%r elapsed_ms=%s "
            "model=%r stream=%r api_key_fingerprint=%s retry_after=%r"
        )
        args = (
            upstream_response.status,
            upstream_response.reason,
            elapsed_ms,
            body.get("model"),
            upstream_request.stream,
            upstream_request.api_key_fingerprint,
            retry_after,
        )

        if upstream_response.status == 429 or upstream_response.status >= 500:
            logger.warning(message, *args)
        else:
            logger.debug(message, *args)

    def _relay_upstream_response(
        self,
        upstream_response: http.client.HTTPResponse,
        *,
        stream: bool,
    ) -> None:
        if not stream:
            response_body = upstream_response.read()
            if contains_tool_call_text_leak_in_completion(response_body):
                logger.warning(
                    "Upstream response contains plain-text tool_call tags. "
                    "This usually means the selected model is not emitting real OpenAI tool_calls."
                )
                if (
                    self.config.tool_call_text_mode == "diagnostic"
                    and 200 <= upstream_response.status < 300
                ):
                    self._send_tool_call_text_diagnostic(stream=False)
                    return
            NIMProxyHandler._begin_client_response(self)
            self.send_response(upstream_response.status, upstream_response.reason)
            for header, value in upstream_response.getheaders():
                if header.lower() not in HOP_BY_HOP_RESPONSE_HEADERS and header.lower() != "content-length":
                    self.send_header(header, value)
            self.send_header("Content-Length", str(len(response_body)))
            self.end_headers()
            self.wfile.write(response_body)
            return

        if self.config.tool_call_text_mode == "diagnostic" and 200 <= upstream_response.status < 300:
            # Commit the accepted response before waiting for the model's first token.
            NIMProxyHandler._begin_client_response(self)
            self.send_response(upstream_response.status, upstream_response.reason)
            for header, value in upstream_response.getheaders():
                if header.lower() not in HOP_BY_HOP_RESPONSE_HEADERS and header.lower() != "content-length":
                    self.send_header(header, value)
            if not upstream_response.getheader("Content-Type"):
                self.send_header("Content-Type", "text/event-stream")
            self.end_headers()
            self.close_connection = True

            def forward_comment(comment: bytes) -> None:
                self.wfile.write(comment)
                self.wfile.flush()

            prefix_scan = read_stream_prefix_for_tool_call_detection(
                upstream_response.read1, forward_comment=forward_comment,
            )
            if prefix_scan.tool_call_text_leak:
                logger.warning(
                    "Streaming response contains plain-text tool_call tags. "
                    "Returning readable diagnostic response instead of raw tool-call markup."
                )
                self.wfile.write(build_tool_call_text_diagnostic_response(stream=True))
                self.wfile.flush()
                return
            if prefix_scan.buffered:
                self.wfile.write(prefix_scan.buffered)
                self.wfile.flush()

            if not prefix_scan.upstream_exhausted:
                self._relay_remaining_stream_after_headers(
                    upstream_response,
                    warn_on_tool_call_text=True,
                )

            return

        NIMProxyHandler._begin_client_response(self)
        self.send_response(upstream_response.status, upstream_response.reason)
        for header, value in upstream_response.getheaders():
            if header.lower() not in HOP_BY_HOP_RESPONSE_HEADERS:
                self.send_header(header, value)
        self.end_headers()

        self._relay_remaining_stream_after_headers(
            upstream_response,
            warn_on_tool_call_text=True,
        )

        self.close_connection = True

    def _relay_remaining_stream(
        self,
        upstream_response: http.client.HTTPResponse,
        *,
        warn_on_tool_call_text: bool = False,
    ) -> None:
        tool_call_warning_logged = False

        while True:
            try:
                chunk = upstream_response.read1(STREAM_CHUNK_SIZE)
            except http.client.IncompleteRead as exc:
                # The upstream dropped the chunked stream mid-answer. Response headers
                # were already relayed, so the only correct move is to pass on the
                # bytes that did arrive and end the response; retrying or failing over
                # would replay nothing and lose these trailing bytes.
                logger.warning(
                    "NVIDIA NIM stream ended before the payload completed; relaying %s trailing bytes",
                    len(exc.partial),
                )
                if exc.partial:
                    self.wfile.write(exc.partial)
                    self.wfile.flush()
                return
            if not chunk:
                break
            if (
                warn_on_tool_call_text
                and not tool_call_warning_logged
                and contains_tool_call_text_leak_in_sse(chunk)
            ):
                logger.warning(
                    "Streaming response contains plain-text tool_call tags. "
                    "This usually means the selected model is not emitting real OpenAI tool_calls."
                )
                tool_call_warning_logged = True
            self.wfile.write(chunk)
            self.wfile.flush()

    def _relay_remaining_stream_after_headers(
        self,
        upstream_response: http.client.HTTPResponse,
        *,
        warn_on_tool_call_text: bool,
    ) -> None:
        """Relay an established stream without attempting a second HTTP status."""

        try:
            self._relay_remaining_stream(
                upstream_response,
                warn_on_tool_call_text=warn_on_tool_call_text,
            )
        except TimeoutError:
            logger.error("NVIDIA NIM stream stalled after the response started; closing connection")
            self.close_connection = True

    def _send_proxy_error(
        self,
        status_code: int,
        *,
        code: str,
        message: str,
        retry_after: str | None = None,
    ) -> None:
        headers = {"Retry-After": retry_after} if retry_after is not None else None
        self._send_json(
            status_code,
            {"error": {"code": code, "message": message}},
            headers=headers,
        )

    def _send_json(
        self,
        status_code: int,
        payload: dict[str, Any],
        *,
        headers: dict[str, str] | None = None,
    ) -> None:
        response_body = json.dumps(payload, separators=(",", ":")).encode("utf-8")
        try:
            NIMProxyHandler._begin_client_response(self)
            self.send_response(status_code)
            self.send_header("Content-Type", "application/json")
            for name, value in (headers or {}).items():
                self.send_header(name, value)
            self.send_header("Content-Length", str(len(response_body)))
            self.end_headers()
            self.wfile.write(response_body)
        except CLIENT_DISCONNECT_ERRORS:
            logger.info("Client disconnected before JSON response could be sent; status=%s", status_code)

    def _send_tool_call_text_diagnostic(self, *, stream: bool) -> None:
        response_body = build_tool_call_text_diagnostic_response(stream=stream)
        try:
            NIMProxyHandler._begin_client_response(self)
            self.send_response(200)
            self.send_header("Cache-Control", "no-cache")
            if stream:
                self.send_header("Content-Type", "text/event-stream")
            else:
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(response_body)))
            self.end_headers()
            self.wfile.write(response_body)
            self.wfile.flush()
        except CLIENT_DISCONNECT_ERRORS:
            logger.info("Client disconnected before diagnostic response could be sent")


def build_server(host: str, port: int, config: ProxyConfig) -> NIMProxyServer:
    """Build a configured HTTP server instance."""

    class ConfiguredNIMProxyHandler(NIMProxyHandler):
        pass

    ConfiguredNIMProxyHandler.config = config
    server = NIMProxyServer((host, port), ConfiguredNIMProxyHandler)
    server.model_catalog = config.model_catalog
    return server


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Run the ZCode NVIDIA NIM compatibility proxy.")
    parser.add_argument("--host", default=os.getenv("NIM_PROXY_HOST", DEFAULT_HOST))
    parser.add_argument(
        "--port",
        type=valid_port,
        default=os.getenv("NIM_PROXY_PORT", str(DEFAULT_PORT)),
    )
    parser.add_argument(
        "--upstream-base-url",
        default=os.getenv("NIM_PROXY_UPSTREAM_BASE_URL", DEFAULT_UPSTREAM_BASE_URL),
        help="NVIDIA NIM OpenAI-compatible base URL.",
    )
    parser.add_argument(
        "--tool-call-text-mode",
        choices=("diagnostic", "pass"),
        default=os.getenv("NIM_PROXY_TOOL_CALL_TEXT_MODE", "diagnostic"),
        help="How to handle model output that contains plain-text <tool_call> markup.",
    )
    parser.add_argument(
        "--api-key-mode",
        choices=(API_KEY_MODE_ENV, API_KEY_MODE_CLIENT, API_KEY_MODE_POOL),
        default=os.getenv("NIM_PROXY_API_KEY_MODE", API_KEY_MODE_ENV),
        help=(
            "Use 'env' for NVIDIA_API_KEY, 'client' for each ZCode provider key, "
            "or 'pool' for a local bearer token backed by numbered NVIDIA keys."
        ),
    )
    parser.add_argument(
        "--upstream-timeout-seconds",
        type=positive_int,
        default=os.getenv(
            "NIM_PROXY_UPSTREAM_TIMEOUT_SECONDS",
            str(DEFAULT_UPSTREAM_TIMEOUT_SECONDS),
        ),
        help="Seconds to wait for NVIDIA NIM to start responding before returning 504.",
    )
    parser.add_argument(
        "--upstream-proxy",
        default=os.getenv("NIM_PROXY_UPSTREAM_PROXY"),
        help=(
            "Optional socks5://host:port or http://host:port proxy used for all "
            "upstream traffic; the proxy resolves the NVIDIA hostname."
        ),
    )
    parser.add_argument(
        "--max-concurrent-per-key",
        type=positive_int,
        default=os.getenv(
            "NIM_PROXY_MAX_CONCURRENT_PER_KEY",
            str(DEFAULT_MAX_CONCURRENT_PER_KEY),
        ),
        help="Maximum active upstream requests for one NVIDIA key.",
    )
    parser.add_argument(
        "--max-queue-per-key",
        type=positive_int,
        default=os.getenv(
            "NIM_PROXY_MAX_QUEUE_PER_KEY",
            str(DEFAULT_MAX_QUEUE_PER_KEY),
        ),
        help="Maximum waiting requests for one client/env NVIDIA key.",
    )
    parser.add_argument(
        "--max-total-queued",
        type=positive_int,
        default=os.getenv(
            "NIM_PROXY_MAX_TOTAL_QUEUED",
            str(DEFAULT_MAX_TOTAL_QUEUED),
        ),
        help="Maximum waiting requests across the proxy process.",
    )
    parser.add_argument(
        "--queue-wait-seconds",
        type=positive_int,
        default=os.getenv(
            "NIM_PROXY_QUEUE_WAIT_SECONDS",
            str(DEFAULT_QUEUE_WAIT_SECONDS),
        ),
        help="Maximum time a request may wait for queue admission.",
    )
    parser.add_argument(
        "--rate-limit-cooldown-seconds",
        type=positive_int,
        default=os.getenv(
            "NIM_PROXY_RATE_LIMIT_COOLDOWN_SECONDS",
            str(DEFAULT_RATE_LIMIT_COOLDOWN_SECONDS),
        ),
        help="Fallback NVIDIA key cooldown when Retry-After is absent.",
    )
    parser.add_argument(
        "--max-5xx-failovers",
        type=non_negative_int,
        default=os.getenv(
            "NIM_PROXY_MAX_5XX_FAILOVERS",
            str(DEFAULT_MAX_5XX_FAILOVERS),
        ),
        help="Alternate NVIDIA keys tried after an upstream 5xx or transport error.",
    )
    parser.add_argument(
        "--pool-retry-loop",
        action="store_true",
        help="Retry transient failures across successive key rounds while the client waits (pool only).",
    )
    parser.add_argument(
        "--allow-remote",
        action="store_true",
        help="Allow binding to a non-loopback host. Unsafe with env API key mode.",
    )
    parser.add_argument("--debug", action="store_true", help="Enable debug-safe request logging.")
    parser.add_argument(
        "--no-model-discovery", action="store_true",
        help="Disable public NVIDIA model catalog refresh and /v1/models.",
    )
    parser.add_argument(
        "--model-refresh-seconds", type=positive_int, default=DEFAULT_REFRESH_SECONDS,
        help="Public catalog refresh interval (minimum 30 seconds, default 21600).",
    )
    parser.add_argument(
        "--opencode-config", type=Path,
        help="Opt in to add-only nim-local model sync in this OpenCode .json file.",
    )
    return parser.parse_args()


def main() -> None:
    args = parse_args()
    if args.pool_retry_loop and args.api_key_mode != API_KEY_MODE_POOL:
        raise SystemExit("--pool-retry-loop requires --api-key-mode pool")
    logging.basicConfig(
        level=logging.DEBUG if args.debug else logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
    )

    api_key = os.getenv("NVIDIA_API_KEY")
    if args.api_key_mode == API_KEY_MODE_ENV and not api_key:
        raise SystemExit("NVIDIA_API_KEY is required")
    local_client_key = os.getenv("NIM_PROXY_CLIENT_KEY")
    pool_keys: tuple[str, ...] = ()
    if args.api_key_mode == API_KEY_MODE_POOL:
        if not local_client_key:
            raise SystemExit("NIM_PROXY_CLIENT_KEY is required in pool mode")
        try:
            pool_keys = load_pool_keys(os.environ)
        except ValueError as exc:
            raise SystemExit(str(exc)) from exc
        if local_client_key in pool_keys:
            raise SystemExit(
                "NIM_PROXY_CLIENT_KEY must be different from every NVIDIA API key"
            )
    try:
        validate_bind_security(
            args.host,
            allow_remote=args.allow_remote,
            api_key_mode=args.api_key_mode,
        )
    except ValueError as exc:
        raise SystemExit(str(exc)) from exc

    try:
        catalog: ModelCatalog | None = None
        upstream_proxy = (
            validate_upstream_proxy(args.upstream_proxy) if args.upstream_proxy else None
        )
        public_upstream = args.upstream_base_url.rstrip("/") == DEFAULT_UPSTREAM_BASE_URL
        if args.opencode_config and (args.no_model_discovery or not public_upstream):
            raise ValueError("OpenCode sync requires discovery against the public NVIDIA endpoint")
        if not args.no_model_discovery and public_upstream:
            if args.opencode_config and not is_loopback_host(args.host):
                raise ValueError("OpenCode GUI sync requires a loopback proxy host")
            sync = (
                OpenCodeModelSync(args.opencode_config, f"http://{args.host}:{args.port}/v1")
                if args.opencode_config else None
            )
            fetcher = (
                partial(fetch_nvidia_catalog, upstream_proxy)
                if upstream_proxy is not None
                else fetch_nvidia_catalog
            )
            catalog = ModelCatalog(
                refresh_seconds=args.model_refresh_seconds,
                on_refresh=sync,
                fetcher=fetcher,
            )
        config = ProxyConfig(
            upstream_base_url=args.upstream_base_url,
            api_key=api_key,
            tool_call_text_mode=args.tool_call_text_mode,
            api_key_mode=args.api_key_mode,
            upstream_timeout_seconds=args.upstream_timeout_seconds,
            local_client_key=local_client_key,
            pool_keys=pool_keys,
            max_concurrent_per_key=args.max_concurrent_per_key,
            max_queue_per_key=args.max_queue_per_key,
            max_total_queued=args.max_total_queued,
            queue_wait_seconds=args.queue_wait_seconds,
            rate_limit_cooldown_seconds=args.rate_limit_cooldown_seconds,
            max_5xx_failovers=args.max_5xx_failovers,
            model_catalog=catalog,
            pool_retry_loop=args.pool_retry_loop,
            upstream_proxy=upstream_proxy,
        )
    except ValueError as exc:
        raise SystemExit(str(exc)) from exc
    try:
        server = build_server(args.host, args.port, config)
    except OSError as exc:
        raise SystemExit(
            f"Cannot listen on {args.host}:{args.port} ({type(exc).__name__}). "
            "Check whether the port is in use or reserved by Windows, then set "
            "NIM_PROXY_PORT to an available port and update the IDE base URL."
        ) from None
    if catalog is not None:
        catalog.start()
        logger.info("Model discovery enabled: background refresh every %s seconds", args.model_refresh_seconds)
    else:
        logger.info("Model discovery disabled (requested or non-public upstream)")
    if args.opencode_config:
        logger.info("OpenCode GUI model sync enabled: credentials preserved")
    logger.info("Listening on http://%s:%s/v1", args.host, args.port)
    logger.info("Forwarding sanitized requests to %s", args.upstream_base_url)
    logger.info("Plain-text tool_call handling mode: %s", args.tool_call_text_mode)
    logger.info("API key mode: %s", args.api_key_mode)
    logger.info("Upstream timeout: %s seconds", args.upstream_timeout_seconds)
    if args.upstream_proxy:
        logger.info("Upstream proxy: %s", args.upstream_proxy)
    logger.info(
        "Queue limits: per_key_active=%s per_key_waiting=%s total_waiting=%s wait_seconds=%s",
        args.max_concurrent_per_key,
        args.max_queue_per_key,
        args.max_total_queued,
        "until client disconnects" if args.pool_retry_loop else args.queue_wait_seconds,
    )
    if args.api_key_mode == API_KEY_MODE_POOL:
        logger.info("Loaded NVIDIA key pool entries: %s", len(pool_keys))
    if args.pool_retry_loop:
        logger.info("Pool retry loop enabled: no round or elapsed time limit; Ctrl+C to stop")
    if not is_loopback_host(args.host):
        logger.warning(
            "Remote %s-mode proxy binding enabled on %s; use TLS termination and firewall controls",
            args.api_key_mode,
            args.host,
        )

    try:
        server.serve_forever()
    except KeyboardInterrupt:
        logger.info("Shutting down")
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
