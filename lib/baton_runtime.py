"""Shared native runtime helpers for headless agent calls and background jobs.

Stdlib-only helpers used by ``baton_cast`` / ``baton_jobs``:
- normalized WorkerEvent / WorkerResult helpers;
- failure classification (quota/auth/timeout/permission/model/flag/...);
- usage normalization from CLI output / stderr telemetry (``AGY_USAGE``);
- a small JSON-Schema subset validator for structured worker outputs;
- a JSONL JSON-RPC client for ``codex app-server``.
"""
from __future__ import annotations

import datetime as dt
import json
import os
import pathlib
import queue
import re
import signal
import subprocess
import threading
import time
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Sequence, TextIO

RUNTIME_VERSION = "1"

ERROR_CLASSES = (
    "quota",
    "rate_limit",
    "auth",
    "timeout",
    "permission_denied",
    "model_unavailable",
    "cli_flag",
    "empty_output",
    "cancelled",
    "dependency_failed",
    "verify_failed",
    "schema_invalid",
    "unknown",
)

_RETRYABLE = {
    "quota": (True, 300),
    "rate_limit": (True, 60),
    "timeout": (True, 0),
    "empty_output": (True, 0),
    "unknown": (False, None),
}
_RESUME_HINTS = {
    "quota": "稍后使用原会话继续（--resume / --continue）",
    "rate_limit": "稍后使用原会话继续（--resume / --continue）",
    "timeout": "可使用原会话续跑（--resume / --continue）或缩小任务",
    "auth": "请先在终端完成对应 CLI 的登录",
    "permission_denied": "检查权限/模式或受控授权后显式重试",
    "model_unavailable": "检查模型名或使用可用模型",
    "cli_flag": "检查 CLI 参数/选项是否被当前版本支持",
    "empty_output": "检查日志与提示词后显式重试",
    "cancelled": "任务已取消，不自动重试",
    "dependency_failed": "上游依赖任务失败，先处理依赖",
    "verify_failed": "修复验证失败项后显式重试",
    "schema_invalid": "修正输出或提示词后显式重试",
    "unknown": "检查日志后决定是否显式重试",
}


def utc_now() -> str:
    return dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")


def make_event(kind: str, *, phase: str = "", message: str = "", **extra: Any) -> Dict[str, Any]:
    event: Dict[str, Any] = {
        "ts": utc_now(),
        "type": str(kind),
        "phase": str(phase or ""),
        "message": str(message or "")[:1000],
    }
    for key, value in extra.items():
        if value is not None:
            event[key] = value
    return event


def _parse_agy_signal(text: str) -> Optional[Dict[str, Any]]:
    for line in (text or "").splitlines():
        if "AGY_SIGNAL" not in line:
            continue
        _, sep, raw = line.partition("AGY_SIGNAL")
        if not sep:
            continue
        obj = _extract_json(raw.strip())
        if isinstance(obj, dict):
            return obj
    return None


def _extract_json(text: str) -> Any:
    cleaned = (text or "").strip()
    if not cleaned:
        return None
    try:
        return json.loads(cleaned)
    except ValueError:
        pass
    dec = json.JSONDecoder()
    idx = 0
    last: Any = None
    while idx < len(cleaned):
        brace = cleaned.find("{", idx)
        bracket = cleaned.find("[", idx)
        positions = [p for p in (brace, bracket) if p >= 0]
        if not positions:
            break
        start = min(positions)
        try:
            value, end = dec.raw_decode(cleaned, start)
            last = value
            idx = end
        except ValueError:
            idx = start + 1
    return last


def classify_failure(
    message: str = "",
    *,
    rc: Optional[int] = None,
    kind: str = "",
    stderr_text: str = "",
) -> Dict[str, Any]:
    """Return a normalized failure classification for any CLI failure."""
    combined = "\n".join(part for part in (str(message or ""), str(stderr_text or "")) if part)
    low = combined.lower()
    signal = _parse_agy_signal(combined)
    error_class = "unknown"
    signal_model = ""
    signal_reason = ""
    if signal:
        status = str(signal.get("status") or "").upper()
        signal_model = str(signal.get("model") or "")
        signal_reason = str(signal.get("reason") or "")
        if "QUOTA" in status or "RATE_LIMIT" in status or "RATE LIMIT" in status:
            error_class = "rate_limit" if "RATE" in status else "quota"
        elif "AUTH" in status:
            error_class = "auth"
        elif "TIMEOUT" in status:
            error_class = "timeout"
        elif "PERMISSION" in status or "DENIED" in status:
            error_class = "permission_denied"
        elif "MODEL" in status:
            error_class = "model_unavailable"
        elif "FLAG" in status or "CLI" in status:
            error_class = "cli_flag"
        elif "EMPTY" in status:
            error_class = "empty_output"
        elif "CANCEL" in status:
            error_class = "cancelled"
    if error_class == "unknown" and kind == "verify":
        if rc == 124 or re.search(r"\btimed?\s*out\b|超时", low):
            error_class = "timeout"
        else:
            error_class = "verify_failed"
    if error_class == "unknown" and rc is not None:
        if kind == "agy":
            rc_map = {
                3: "empty_output",
                10: "quota",
                11: "auth",
                12: "timeout",
                13: "unknown",
                14: "model_unavailable",
                15: "permission_denied",
                16: "cli_flag",
            }
            error_class = rc_map.get(rc, "unknown")
        elif rc == 124:
            error_class = "timeout"
    if error_class == "unknown":
        rules = (
            ("auth", r"\b(login|sign[- ]?in|not logged in|authenticat|unauthori[sz]ed|api[- ]?key|401)\b|登录"),
            ("quota", r"quota|credit|exhausted|usage limit|余额|额度"),
            ("rate_limit", r"rate[- ]?limit|429|too many requests"),
            ("timeout", r"timed? ?out|timeout|超时"),
            ("permission_denied", r"permission denied|access denied|forbidden|403|violation of terms|not allowed|拒绝"),
            ("model_unavailable", r"model unavailable|no such model|unknown model|not available|model not found"),
            ("cli_flag", r"unknown (?:flag|option)|invalid option|cli flag|option requires|usage:"),
            ("empty_output", r"empty output|没返回结果|未返回有效回答|没有返回结果|empty answer"),
            ("cancelled", r"\bcancel(?:led|ed)?\b|\binterrupt(?:ed)?\b|terminated by signal"),
        )
        for name, pattern in rules:
            if re.search(pattern, low, re.I):
                error_class = name
                break
    retryable, retry_after = _RETRYABLE.get(error_class, (False, None))
    if error_class == "rate_limit":
        retry_after = 60
    if signal_reason:
        message = signal_reason
    elif combined:
        message = combined.strip()[-500:]
    result: Dict[str, Any] = {
        "error_class": error_class,
        "message": str(message)[:500],
        "retryable": bool(retryable),
        "retry_after_seconds": retry_after,
        "resume_hint": _RESUME_HINTS.get(error_class, _RESUME_HINTS["unknown"]),
    }
    if rc is not None:
        result["rc"] = int(rc)
    if signal_model:
        result["model"] = signal_model
    return result


def classify_verify_failure(verification: Mapping[str, Any]) -> Dict[str, Any]:
    """Normalize verification gate failure into ``timeout`` or ``verify_failed``."""
    exit_code = verification.get("exit_code")
    if verification.get("timed_out"):
        return classify_failure(
            "verification command timed out",
            rc=exit_code if exit_code is not None else 124,
            kind="verify",
        )
    tests_modified = list(verification.get("tests_modified") or [])
    if tests_modified:
        msg = "protected tests modified: " + ", ".join(str(x) for x in tests_modified[:10])
        res = classify_failure(msg, rc=exit_code, kind="verify")
        return {**res, "error_class": "verify_failed", "message": msg[:500]}
    tail = str(verification.get("output_tail") or "").strip()
    msg = tail or "verification failed"
    res = classify_failure(msg, rc=exit_code, kind="verify")
    return {**res, "error_class": "verify_failed"}


def _int_or_none(value: Any) -> Optional[int]:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return max(0, value)
    if isinstance(value, float):
        return max(0, int(value))
    if isinstance(value, str) and value.strip().isdigit():
        return int(value.strip())
    return None


def _first_int(raw: Mapping[str, Any], *keys: str) -> Optional[int]:
    for key in keys:
        if key in raw:
            val = _int_or_none(raw.get(key))
            if val is not None:
                return val
    return None


def _first_str(raw: Mapping[str, Any], *keys: str) -> str:
    for key in keys:
        val = raw.get(key)
        if isinstance(val, str) and val:
            return val
    return ""


def normalize_usage(raw: Any, *, source: str = "") -> Dict[str, Any]:
    """Normalize common CLI usage payloads into one JSON-friendly shape."""
    if not isinstance(raw, Mapping):
        return {}
    inp = _first_int(raw, "input_tokens", "inputTokens", "input")
    out = _first_int(raw, "output_tokens", "outputTokens", "output")
    cache_read = _first_int(
        raw,
        "cache_read_input_tokens",
        "cacheReadInputTokens",
        "cache_read_tokens",
        "cacheReadTokens",
        "cache_read",
        "cached_input_tokens",
        "cachedInputTokens",
    )
    cache_create = _first_int(
        raw,
        "cache_creation_input_tokens",
        "cacheCreationInputTokens",
        "cache_write_input_tokens",
        "cacheWriteInputTokens",
        "cache_creation_tokens",
        "cacheCreationTokens",
        "cache_create",
    )
    reasoning = _first_int(raw, "reasoning_output_tokens", "reasoningOutputTokens")
    total = _first_int(raw, "total_tokens", "totalTokens", "total")
    if total is None and any(v is not None for v in (inp, out, cache_read, cache_create)):
        total = sum(v or 0 for v in (inp, out, cache_read, cache_create))
    usage: Dict[str, Any] = {}
    for key, value in (
        ("input_tokens", inp),
        ("output_tokens", out),
        ("cache_read_tokens", cache_read),
        ("cache_creation_tokens", cache_create),
        ("reasoning_output_tokens", reasoning),
        ("total_tokens", total),
    ):
        if value is not None:
            usage[key] = value
    model = _first_str(raw, "model", "model_id", "modelId", "model_name", "modelName")
    if model:
        usage["model"] = model
    duration_ms = _first_int(raw, "duration_ms", "durationMs", "elapsed_ms", "elapsedMs", "duration")
    if duration_ms is not None:
        usage["duration_ms"] = duration_ms
    conv = _first_str(raw, "conversation_id", "conversationId", "thread_id", "threadId", "session_id", "sessionId")
    if conv:
        usage["conversation_id"] = conv
    if source and usage:
        usage["source"] = source
    elif source and any(k in raw for k in ("input_tokens", "inputTokens", "total_tokens", "totalTokens")):
        usage["source"] = source
    return usage


def extract_usage_from_text(text: str) -> Dict[str, Any]:
    """Parse ``AGY_USAGE {...}`` lines (or JSON usage objects) from CLI stderr."""
    for line in (text or "").splitlines():
        if "AGY_USAGE" not in line:
            continue
        _, sep, raw = line.partition("AGY_USAGE")
        if not sep:
            continue
        obj = _extract_json(raw.strip())
        if isinstance(obj, Mapping):
            usage = normalize_usage(obj, source="agy_usage")
            if usage:
                return usage
    return {}


def extract_agy_signal(text: str) -> Optional[Dict[str, Any]]:
    return _parse_agy_signal(text)


SCHEMA_ANNOTATION_KEYWORDS = frozenset({
    "$schema", "$id", "$comment", "title", "description", "default", "examples",
})
SCHEMA_VALIDATION_KEYWORDS = frozenset({
    "type", "const", "enum", "minLength", "maxLength", "pattern",
    "minimum", "maximum", "minItems", "maxItems", "items",
    "required", "properties", "additionalProperties",
})
SUPPORTED_SCHEMA_KEYWORDS = SCHEMA_ANNOTATION_KEYWORDS | SCHEMA_VALIDATION_KEYWORDS
VALID_JSON_SCHEMA_TYPES = frozenset({
    "object", "array", "string", "integer", "number", "boolean", "null",
})


def _type_ok(value: Any, expected: str) -> bool:
    if expected == "object":
        return isinstance(value, dict)
    if expected == "array":
        return isinstance(value, list)
    if expected == "string":
        return isinstance(value, str)
    if expected == "integer":
        return isinstance(value, int) and not isinstance(value, bool)
    if expected == "number":
        return isinstance(value, (int, float)) and not isinstance(value, bool)
    if expected == "boolean":
        return isinstance(value, bool)
    if expected == "null":
        return value is None
    return False


def validate_schema_definition(schema: Any, path: str = "$") -> List[str]:
    """Validate that a JSON Schema uses only the supported built-in subset (fail closed)."""
    errors: List[str] = []
    if not isinstance(schema, dict):
        return [f"{path}: schema must be a JSON object"]
    unsupported = sorted(set(schema.keys()) - SUPPORTED_SCHEMA_KEYWORDS)
    for key in unsupported:
        errors.append(f"{path}: unsupported JSON Schema keyword {key!r}")
    if "type" in schema:
        tval = schema["type"]
        if isinstance(tval, str):
            if tval not in VALID_JSON_SCHEMA_TYPES:
                errors.append(f"{path}: unsupported type {tval!r}")
        elif isinstance(tval, list) and tval:
            for item in tval:
                if not isinstance(item, str) or item not in VALID_JSON_SCHEMA_TYPES:
                    errors.append(f"{path}: unsupported type entry {item!r}")
        else:
            errors.append(f"{path}: type must be a type name or non-empty list of type names")
    if "enum" in schema:
        ev = schema["enum"]
        if not isinstance(ev, list) or not ev:
            errors.append(f"{path}: enum must be a non-empty array")
    for int_kw in ("minLength", "maxLength", "minItems", "maxItems"):
        if int_kw in schema:
            val = schema[int_kw]
            if isinstance(val, bool) or not isinstance(val, int) or val < 0:
                errors.append(f"{path}: {int_kw} must be a non-negative integer")
    for num_kw in ("minimum", "maximum"):
        if num_kw in schema:
            val = schema[num_kw]
            if isinstance(val, bool) or not isinstance(val, (int, float)):
                errors.append(f"{path}: {num_kw} must be a number")
    if "pattern" in schema:
        pat = schema["pattern"]
        if not isinstance(pat, str):
            errors.append(f"{path}: pattern must be a string")
        else:
            try:
                re.compile(pat)
            except re.error as exc:
                errors.append(f"{path}: invalid regex pattern: {exc}")
    if "items" in schema:
        items = schema["items"]
        if not isinstance(items, dict):
            errors.append(f"{path}: items must be a schema object")
        else:
            errors.extend(validate_schema_definition(items, f"{path}.items"))
    if "required" in schema:
        req = schema["required"]
        if not isinstance(req, list) or any(not isinstance(x, str) for x in req):
            errors.append(f"{path}: required must be an array of strings")
    if "properties" in schema:
        props = schema["properties"]
        if not isinstance(props, dict):
            errors.append(f"{path}: properties must be an object")
        else:
            for prop_name, subschema in props.items():
                errors.extend(validate_schema_definition(subschema, f"{path}.properties.{prop_name}"))
    if "additionalProperties" in schema:
        addp = schema["additionalProperties"]
        if isinstance(addp, dict):
            errors.extend(validate_schema_definition(addp, f"{path}.additionalProperties"))
        elif not isinstance(addp, bool):
            errors.append(f"{path}: additionalProperties must be a boolean or schema object")
    return errors


def _validate_json_schema_value(instance: Any, schema: Any, path: str = "$") -> List[str]:
    errors: List[str] = []
    if not isinstance(schema, dict):
        return [f"{path}: schema must be a JSON object"]
    expected = schema.get("type")
    if isinstance(expected, str):
        if not _type_ok(instance, expected):
            return [f"{path}: expected {expected}"]
    elif isinstance(expected, list):
        if not any(_type_ok(instance, str(t)) for t in expected):
            return [f"{path}: expected one of {expected}"]
    if "const" in schema and instance != schema["const"]:
        errors.append(f"{path}: expected const {schema['const']!r}")
    if isinstance(schema.get("enum"), list) and instance not in schema["enum"]:
        errors.append(f"{path}: not in enum {schema['enum']!r}")
    if isinstance(instance, str):
        if "minLength" in schema and len(instance) < int(schema["minLength"]):
            errors.append(f"{path}: shorter than minLength {schema['minLength']}")
        if "maxLength" in schema and len(instance) > int(schema["maxLength"]):
            errors.append(f"{path}: longer than maxLength {schema['maxLength']}")
        if "pattern" in schema and isinstance(schema["pattern"], str):
            try:
                if not re.search(schema["pattern"], instance):
                    errors.append(f"{path}: does not match pattern")
            except re.error as exc:
                errors.append(f"{path}: invalid schema pattern: {exc}")
    if isinstance(instance, (int, float)) and not isinstance(instance, bool):
        if "minimum" in schema and instance < schema["minimum"]:
            errors.append(f"{path}: below minimum {schema['minimum']}")
        if "maximum" in schema and instance > schema["maximum"]:
            errors.append(f"{path}: above maximum {schema['maximum']}")
    if isinstance(instance, list):
        if "minItems" in schema and len(instance) < int(schema["minItems"]):
            errors.append(f"{path}: fewer than minItems {schema['minItems']}")
        if "maxItems" in schema and len(instance) > int(schema["maxItems"]):
            errors.append(f"{path}: more than maxItems {schema['maxItems']}")
        item_schema = schema.get("items")
        if isinstance(item_schema, dict):
            for idx, item in enumerate(instance):
                errors.extend(_validate_json_schema_value(item, item_schema, f"{path}[{idx}]"))
    if isinstance(instance, dict):
        required = schema.get("required")
        if isinstance(required, list):
            for name in required:
                if name not in instance:
                    errors.append(f"{path}: missing required property {name!r}")
        properties = schema.get("properties") if isinstance(schema.get("properties"), dict) else {}
        add_props = schema.get("additionalProperties", True)
        for name, value in instance.items():
            if name in properties:
                errors.extend(_validate_json_schema_value(value, properties[name], f"{path}.{name}"))
            elif add_props is False:
                errors.append(f"{path}: unexpected property {name!r}")
            elif isinstance(add_props, dict):
                errors.extend(_validate_json_schema_value(value, add_props, f"{path}.{name}"))
    return errors


def validate_json_schema(instance: Any, schema: Any, path: str = "$") -> List[str]:
    """Validate the JSON-Schema subset used by Baton scene/job output contracts."""
    if path == "$":
        def_errors = validate_schema_definition(schema, path)
        if def_errors:
            return def_errors
    return _validate_json_schema_value(instance, schema, path)


def parse_structured_output(text: str, schema: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    raw = str(text or "")
    stripped = raw.strip()
    parsed: Any = None
    parse_error: Optional[str] = None
    if schema is not None:
        def_errors = validate_schema_definition(schema)
        if def_errors:
            return {
                "raw": raw,
                "structured_output": None,
                "parse_error": None,
                "schema_errors": def_errors,
            }
    if not stripped:
        parse_error = "empty output"
    else:
        try:
            parsed = json.loads(stripped)
        except ValueError:
            # Accept a fenced JSON block from a chatty model.
            match = re.search(r"```(?:json)?\s*(.*?)```", stripped, re.S | re.I)
            if match:
                candidate = match.group(1).strip()
                try:
                    parsed = json.loads(candidate)
                except ValueError:
                    parsed = _extract_json(candidate)
            else:
                parsed = _extract_json(stripped)
            if parsed is None:
                parse_error = "output is not valid JSON"
    schema_errors: List[str] = []
    if schema is not None and parsed is not None:
        schema_errors = validate_json_schema(parsed, schema)
    elif schema is not None and parsed is None and parse_error is None:
        schema_errors = ["$: no JSON value found"]
    return {
        "raw": raw,
        "structured_output": parsed,
        "parse_error": parse_error,
        "schema_errors": schema_errors,
    }


def build_worker_result(
    *,
    member: str,
    kind: str,
    transport: str,
    answer: str = "",
    session_id: str = "",
    thread_id: str = "",
    turn_id: str = "",
    elapsed_seconds: float = 0.0,
    usage: Optional[Dict[str, Any]] = None,
    events: Optional[List[Dict[str, Any]]] = None,
    touched_files: Optional[List[str]] = None,
    command_events: Optional[List[Dict[str, Any]]] = None,
    structured_output: Any = None,
    parse_error: Optional[str] = None,
    schema_errors: Optional[List[str]] = None,
    failure: Optional[Dict[str, Any]] = None,
    warnings: Optional[List[str]] = None,
    problems: Optional[List[str]] = None,
    log_path: str = "",
    status: str = "ok",
) -> Dict[str, Any]:
    return {
        "schema_version": RUNTIME_VERSION,
        "status": status,
        "member": member,
        "kind": kind,
        "transport": transport,
        "answer": answer,
        "session_id": session_id,
        "thread_id": thread_id,
        "turn_id": turn_id,
        "elapsed_seconds": round(float(elapsed_seconds), 2),
        "usage": dict(usage or {}),
        "events": list(events or []),
        "touched_files": list(touched_files or []),
        "command_events": list(command_events or []),
        "structured_output": structured_output,
        "parse_error": parse_error,
        "schema_errors": list(schema_errors or []),
        "failure": failure,
        "warnings": list(warnings or []),
        "problems": list(problems or []),
        "log_path": log_path,
    }


class CodexAppServerError(RuntimeError):
    def __init__(self, message: str, *, failure: Optional[Dict[str, Any]] = None) -> None:
        super().__init__(message)
        self.failure = failure or classify_failure(message, kind="codex")


class CodexAppServerSession:
    """Minimal stdlib JSONL client for `codex app-server`."""

    def __init__(
        self,
        argv: Sequence[str],
        *,
        cwd: pathlib.Path,
        env: Mapping[str, str],
        log: TextIO,
        deadline: float,
    ) -> None:
        self.argv = list(argv)
        self.cwd = pathlib.Path(cwd)
        self.env = dict(env)
        self.log = log
        self.deadline = float(deadline)
        self._proc: Optional[subprocess.Popen[str]] = None
        self._inbox: "queue.Queue[Optional[str]]" = queue.Queue()
        self._stderr_chunks: List[str] = []
        self._lock = threading.Lock()
        self._next_id = 1
        self._closed = False
        self.notifications: List[Dict[str, Any]] = []
        self._notification_handler: Optional[Callable[[Dict[str, Any]], None]] = None
        self._turn_write = True
        self._turn_exec_allowed = True

    def set_notification_handler(self, handler: Optional[Callable[[Dict[str, Any]], None]]) -> None:
        self._notification_handler = handler

    def stderr_text(self) -> str:
        with self._lock:
            return "".join(self._stderr_chunks)

    def __enter__(self) -> "CodexAppServerSession":
        self.start()
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.close()

    def start(self) -> None:
        try:
            self._proc = subprocess.Popen(
                self.argv,
                cwd=str(self.cwd),
                env=self.env,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
                errors="replace",
                start_new_session=(os.name == "posix"),
            )
        except OSError as exc:
            raise CodexAppServerError(f"codex app-server 启动失败：{exc}") from exc
        assert self._proc.stdout is not None and self._proc.stderr is not None
        stdout = self._proc.stdout
        stderr = self._proc.stderr

        def pump_out() -> None:
            try:
                for line in stdout:
                    self._inbox.put(line)
            except Exception:
                pass
            finally:
                self._inbox.put(None)

        def pump_err() -> None:
            try:
                for line in stderr:
                    with self._lock:
                        self._stderr_chunks.append(line)
                    try:
                        self.log.write(line)
                        self.log.flush()
                    except Exception:
                        pass
            except Exception:
                pass

        try:
            threading.Thread(target=pump_out, daemon=True).start()
            threading.Thread(target=pump_err, daemon=True).start()
            self._initialize()
        except Exception:
            self.close()
            raise

    def _send(self, message: Dict[str, Any]) -> None:
        with self._lock:
            if self._closed or self._proc is None or self._proc.stdin is None:
                raise CodexAppServerError("codex app-server 连接已关闭")
            try:
                self._proc.stdin.write(json.dumps(message, ensure_ascii=False) + "\n")
                self._proc.stdin.flush()
            except OSError as exc:
                raise CodexAppServerError(f"codex app-server 写入失败：{exc}") from exc

    def _alloc_id(self) -> int:
        with self._lock:
            req_id = self._next_id
            self._next_id += 1
            return req_id

    def _next_message(
        self,
        deadline: Optional[float] = None,
        *,
        ignore_session_deadline: bool = False,
        cancel_event: Optional[threading.Event] = None,
    ) -> Dict[str, Any]:
        limit = self.deadline if deadline is None else deadline
        effective_limit = limit if ignore_session_deadline else min(limit, self.deadline)
        poll_cap = 0.2 if cancel_event is not None else 1.0
        while True:
            if cancel_event is not None and cancel_event.is_set():
                raise CodexAppServerError("codex app-server 任务已取消", failure=classify_failure("cancelled", kind="codex"))
            remaining = effective_limit - time.time()
            if remaining <= 0:
                raise CodexAppServerError("codex app-server 等待超时", failure=classify_failure("timeout", kind="codex"))
            try:
                line = self._inbox.get(timeout=min(poll_cap, max(0.05, remaining)))
            except queue.Empty:
                continue
            if line is None:
                tail = self.stderr_text().strip()[-400:]
                raise CodexAppServerError(
                    "codex app-server 意外退出" + (f"：{tail}" if tail else ""),
                    failure=classify_failure(tail, kind="codex"),
                )
            stripped = line.strip()
            if not stripped:
                continue
            try:
                msg = json.loads(stripped)
            except ValueError:
                continue
            if isinstance(msg, dict):
                return msg

    def _handle_incoming(self, message: Dict[str, Any]) -> None:
        if "id" in message and "method" in message:
            method = str(message.get("method") or "")
            if not self._turn_exec_allowed and method in ("item/commandExecution/requestApproval", "execCommandApproval"):
                decision = "decline" if method == "item/commandExecution/requestApproval" else "denied"
                self._send({"id": message["id"], "result": {"decision": decision}})
                return
            if not self._turn_write and method in ("item/fileChange/requestApproval", "applyPatchApproval"):
                decision = "decline" if method == "item/fileChange/requestApproval" else "denied"
                self._send({"id": message["id"], "result": {"decision": decision}})
                return
            self._send({"id": message["id"], "error": {"code": -32601, "message": f"Unsupported server request: {message['method']}"}})
            return
        if "method" in message:
            self.notifications.append(message)
            if self._notification_handler is not None:
                self._notification_handler(message)

    def request(self, method: str, params: Dict[str, Any], *, deadline: Optional[float] = None) -> Dict[str, Any]:
        req_id = self._alloc_id()
        self._send({"id": req_id, "method": method, "params": params})
        limit = self.deadline if deadline is None else deadline
        while True:
            msg = self._next_message(limit)
            if msg.get("id") == req_id and "method" not in msg:
                if msg.get("error") is not None:
                    err = msg["error"]
                    text = err.get("message") if isinstance(err, dict) else str(err)
                    raise CodexAppServerError(
                        f"{method} 失败：{text}",
                        failure=classify_failure(str(text), kind="codex"),
                    )
                return msg.get("result") or {}
            self._handle_incoming(msg)

    def interrupt_turn(self, thread_id: str, turn_id: str, *, grace: float = 1.5) -> Dict[str, Any]:
        """Best-effort JSON-RPC ``turn/interrupt`` with a bounded grace wait before teardown."""
        if self._closed or not thread_id or not turn_id:
            return {"sent": False, "acknowledged": False, "turn_completed": False}
        req_id = self._alloc_id()
        try:
            self._send({"id": req_id, "method": "turn/interrupt", "params": {"threadId": thread_id, "turnId": turn_id}})
        except CodexAppServerError:
            return {"sent": False, "acknowledged": False, "turn_completed": False}
        ack = False
        turn_completed = False
        hard_deadline = time.time() + max(0.1, float(grace))
        post_ack_deadline = hard_deadline
        while True:
            cur_limit = min(hard_deadline, post_ack_deadline) if ack else hard_deadline
            try:
                msg = self._next_message(cur_limit, ignore_session_deadline=True)
            except CodexAppServerError:
                break
            if msg.get("id") == req_id and "method" not in msg:
                ack = True
                if turn_completed:
                    break
                post_ack_deadline = time.time() + 0.2
                continue
            self._handle_incoming(msg)
            if str(msg.get("method") or "") == "turn/completed":
                turn_completed = True
                if ack:
                    break
        return {"sent": True, "acknowledged": ack, "turn_completed": turn_completed}

    def notify(self, method: str, params: Dict[str, Any]) -> None:
        self._send({"method": method, "params": params})

    def _initialize(self) -> None:
        self.request(
            "initialize",
            {
                "clientInfo": {"name": "agent-baton", "title": "Agent Baton", "version": "2.3"},
                "capabilities": {
                    "experimentalApi": False,
                    "requestAttestation": False,
                    "optOutNotificationMethods": [
                        "item/agentMessage/delta",
                        "item/reasoning/summaryTextDelta",
                        "item/reasoning/summaryPartAdded",
                        "item/reasoning/textDelta",
                    ],
                },
            },
        )
        self.notify("initialized", {})

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        proc = self._proc
        if proc is None:
            return
        try:
            if proc.stdin:
                proc.stdin.close()
        except OSError:
            pass
        if proc.poll() is None:
            try:
                if os.name == "posix":
                    os.killpg(proc.pid, signal.SIGTERM)
                else:
                    proc.terminate()
            except OSError:
                pass
            try:
                proc.wait(timeout=3)
            except subprocess.TimeoutExpired:
                try:
                    if os.name == "posix":
                        os.killpg(proc.pid, signal.SIGKILL)
                    else:
                        proc.kill()
                except OSError:
                    pass
                try:
                    proc.wait(timeout=2)
                except subprocess.TimeoutExpired:
                    pass
        for stream in (proc.stdout, proc.stderr):
            if stream:
                try:
                    stream.close()
                except OSError:
                    pass

    def run_turn(
        self,
        prompt: str,
        *,
        model: str = "",
        effort: str = "",
        sandbox: str = "read-only",
        write: Optional[bool] = None,
        exec_allowed: bool = True,
        resume_thread: str = "",
        output_schema: Optional[Dict[str, Any]] = None,
        persist_thread: bool = True,
        thread_name: str = "",
        cancel_event: Optional[threading.Event] = None,
        on_event: Optional[Callable[[Dict[str, Any]], None]] = None,
        interrupt_grace: float = 1.5,
    ) -> Dict[str, Any]:
        effective_write = (sandbox != "read-only") if write is None else bool(write)
        self._turn_write = effective_write
        self._turn_exec_allowed = bool(exec_allowed)
        events: List[Dict[str, Any]] = []
        touched_files: List[str] = []
        command_events: List[Dict[str, Any]] = []
        usage: Dict[str, Any] = {}
        agent_answer = ""
        agent_delta = ""
        turn_id = ""
        turn_status = "completed"
        turn_error = ""
        final_turn: Dict[str, Any] = {}

        def add_event(kind: str, phase: str = "", message: str = "", **extra: Any) -> None:
            ev = make_event(kind, phase=phase, message=message, **extra)
            events.append(ev)
            if on_event is not None:
                try:
                    on_event(ev)
                except Exception:
                    pass

        def note_file(path_value: str) -> None:
            if path_value and path_value not in touched_files:
                touched_files.append(path_value)

        def handle_item(item: Any, lifecycle: str, thread_id: Optional[str] = None) -> None:
            nonlocal agent_answer, agent_delta
            if not isinstance(item, dict):
                return
            item_type = str(item.get("type") or "")
            if item_type == "agentMessage":
                text = item.get("text")
                if isinstance(text, str) and text:
                    if lifecycle == "completed":
                        agent_answer = text
                    elif item.get("phase") == "final_answer":
                        agent_answer = text
                    add_event("agent_message", phase="finalizing" if item.get("phase") == "final_answer" else "running",
                              message="assistant message", chars=len(text))
            elif item_type == "commandExecution":
                cmd = str(item.get("command") or item.get("cmd") or "")[:200]
                rc = item.get("exitCode", item.get("exit_code"))
                entry = {"type": "command", "status": lifecycle, "command": cmd, "exit_code": rc}
                if lifecycle == "completed":
                    command_events.append(entry)
                add_event("command", phase="verifying" if lifecycle == "completed" else "running",
                          message=cmd, exit_code=rc)
            elif item_type == "fileChange":
                for change in item.get("changes") or []:
                    if isinstance(change, dict):
                        p = change.get("path") or change.get("file")
                        if isinstance(p, str):
                            note_file(p)
                add_event("file_change", phase="editing", message="file change", status=lifecycle)
            elif item_type == "reasoning":
                add_event("reasoning", phase="running", message="reasoning summary")
            elif item_type:
                add_event("item", phase="running", message=item_type, status=lifecycle)

        def on_notification(msg: Dict[str, Any]) -> None:
            nonlocal turn_id, turn_status, turn_error, final_turn, usage, agent_delta
            method = str(msg.get("method") or "")
            params = msg.get("params") if isinstance(msg.get("params"), dict) else {}
            if method in ("thread/started", "thread/name/updated"):
                thread_obj = params.get("thread") if isinstance(params.get("thread"), dict) else {}
                tid = params.get("threadId") or thread_obj.get("id")
                add_event("thread", phase="starting", thread_id=tid)
            elif method == "turn/started":
                turn = params.get("turn") if isinstance(params.get("turn"), dict) else {}
                if turn.get("id"):
                    turn_id = str(turn["id"])
                add_event("turn_started", phase="starting", turn_id=turn_id or None)
            elif method in ("item/started", "item/completed"):
                handle_item(params.get("item"), "started" if method == "item/started" else "completed", params.get("threadId"))
            elif method == "item/agentMessage/delta":
                delta = params.get("delta") or params.get("text")
                if isinstance(delta, str):
                    agent_delta += delta
            elif method == "error":
                err = params.get("error") if isinstance(params, dict) else params
                if isinstance(err, dict):
                    turn_error = str(err.get("message") or err)
                else:
                    turn_error = str(err)
                add_event("error", phase="failed", message=turn_error[:500])
            elif method == "thread/tokenUsage/updated":
                tu = params.get("tokenUsage") if isinstance(params.get("tokenUsage"), dict) else params
                last_raw = tu.get("last") if isinstance(tu.get("last"), dict) else None
                total_raw = tu.get("total") if isinstance(tu.get("total"), dict) else None
                breakdown = last_raw if last_raw is not None else (total_raw if total_raw is not None else tu)
                parsed_usage = normalize_usage(breakdown, source="codex_app_server")
                if parsed_usage:
                    if total_raw is not None:
                        total_norm = normalize_usage(total_raw, source="codex_app_server")
                        if total_norm:
                            parsed_usage["thread_total_usage"] = total_norm
                    ctx_win = _int_or_none(tu.get("modelContextWindow"))
                    if ctx_win is not None:
                        parsed_usage["model_context_window"] = ctx_win
                    usage = parsed_usage
            elif method == "turn/completed":
                turn = params.get("turn") if isinstance(params.get("turn"), dict) else {}
                final_turn = turn
                turn_status = str(turn.get("status") or "completed")
                if turn.get("id"):
                    turn_id = str(turn["id"])
                if isinstance(turn.get("usage"), dict):
                    parsed_usage = normalize_usage(turn["usage"], source="codex_app_server")
                    if parsed_usage:
                        if isinstance(usage.get("thread_total_usage"), dict):
                            parsed_usage["thread_total_usage"] = usage["thread_total_usage"]
                        if "model_context_window" in usage and "model_context_window" not in parsed_usage:
                            parsed_usage["model_context_window"] = usage["model_context_window"]
                        usage = parsed_usage
                if turn.get("error"):
                    err = turn["error"]
                    turn_error = str(err.get("message") if isinstance(err, dict) else err)
                add_event("turn_completed", phase="done" if turn_status == "completed" else "failed",
                          status=turn_status)

        self.set_notification_handler(on_notification)
        approval_policy = "never" if (effective_write and exec_allowed) else "on-request"
        if resume_thread:
            thread = self.request(
                "thread/resume",
                {
                    "threadId": resume_thread,
                    "cwd": str(self.cwd),
                    "model": model or None,
                    "approvalPolicy": approval_policy,
                    "sandbox": sandbox,
                },
            )
        else:
            params: Dict[str, Any] = {
                "cwd": str(self.cwd),
                "model": model or None,
                "approvalPolicy": approval_policy,
                "sandbox": sandbox,
                "serviceName": "agent-baton",
                "ephemeral": not persist_thread,
            }
            if not exec_allowed:
                params["config"] = {
                    "features.shell_tool": False,
                    "features.unified_exec": False,
                }
            thread = self.request("thread/start", params)
        thread_obj = thread.get("thread") if isinstance(thread.get("thread"), dict) else {}
        thread_id = str(thread_obj.get("id") or (resume_thread or ""))
        if not thread_id:
            raise CodexAppServerError("codex app-server 未返回 thread id", failure=classify_failure("empty output", kind="codex"))
        if thread_name and not resume_thread and persist_thread:
            try:
                self.request("thread/name/set", {"threadId": thread_id, "name": thread_name})
            except CodexAppServerError as exc:
                msg = str(exc)
                if (
                    "unknown variant" not in msg
                    and "unknown method" not in msg
                    and "not found" not in msg
                    and "ephemeral thread" not in msg
                ):
                    raise
        runtime_config = {
            key: thread.get(key)
            for key in ("model", "sandbox", "approvalPolicy", "reasoningEffort", "modelProvider")
            if thread.get(key) is not None
        }
        add_event("thread_ready", phase="running", thread_id=thread_id)

        turn_params: Dict[str, Any] = {
            "threadId": thread_id,
            "input": [{"type": "text", "text": prompt, "text_elements": []}],
            "model": model or None,
            "effort": effort or None,
            "outputSchema": output_schema,
        }
        started = self.request("turn/start", turn_params)
        started_turn = started.get("turn") if isinstance(started.get("turn"), dict) else {}
        if started_turn.get("id"):
            turn_id = str(started_turn["id"])
        if started_turn.get("status") and started_turn.get("status") != "inProgress":
            final_turn = started_turn
            turn_status = str(started_turn.get("status"))
            if isinstance(started_turn.get("usage"), dict):
                parsed_usage = normalize_usage(started_turn["usage"], source="codex_app_server")
                if parsed_usage:
                    usage = parsed_usage
            if started_turn.get("error"):
                turn_error = str(started_turn["error"])
        else:
            while True:
                try:
                    msg = self._next_message(cancel_event=cancel_event)
                except CodexAppServerError as exc:
                    err_cls = (exc.failure or {}).get("error_class")
                    if err_cls in ("timeout", "cancelled") and thread_id and turn_id:
                        add_event(
                            "turn_interrupt",
                            phase="cancelling",
                            message=f"interrupting turn ({err_cls})",
                            thread_id=thread_id,
                            turn_id=turn_id,
                        )
                        self.interrupt_turn(thread_id, turn_id, grace=interrupt_grace)
                        if err_cls == "cancelled":
                            turn_status = "interrupted"
                            turn_error = "codex turn interrupted"
                            break
                    raise
                if "method" not in msg:
                    if msg.get("id") is not None and msg.get("error"):
                        err = msg["error"]
                        turn_error = str(err.get("message") if isinstance(err, dict) else err)
                        break
                    continue
                self._handle_incoming(msg)
                if str(msg.get("method")) == "turn/completed":
                    break
        if not agent_answer and agent_delta:
            agent_answer = agent_delta
        answer = agent_answer.strip()
        status = "completed" if turn_status in ("completed", "succeeded", "success") and not turn_error else (
            "cancelled" if turn_status in ("interrupted", "cancelled", "cancelled") else "failed"
        )
        failure = None
        if status != "completed":
            failure = classify_failure(turn_error or f"codex turn {turn_status}", kind="codex")
        return {
            "status": status,
            "answer": answer,
            "thread_id": thread_id,
            "turn_id": turn_id,
            "events": events,
            "touched_files": touched_files,
            "command_events": command_events,
            "usage": usage,
            "error": turn_error,
            "failure": failure,
            "turn": final_turn,
            "runtime": runtime_config,
        }


def _reap_child_nohang(pid: int) -> None:
    if os.name != "posix" or pid <= 1:
        return
    try:
        os.waitpid(pid, os.WNOHANG)
    except ChildProcessError:
        pass
    except OSError:
        pass


def _pid_exists(pid: int) -> bool:
    if pid <= 0:
        return False
    _reap_child_nohang(pid)
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def terminate_process_tree(pid: int, *, grace: float = 3.0, pgid: Optional[int] = None) -> Dict[str, Any]:
    """Best-effort terminate a process group and its descendants (POSIX)."""
    if not isinstance(pid, int) or pid <= 1:
        return {"attempted": False, "delivered": False, "alive": False}
    children: Dict[int, List[int]] = {}
    target_pgid: Optional[int] = None
    if os.name == "posix":
        try:
            caller_pgrp = os.getpgrp()
            cand_pgid = pgid if isinstance(pgid, int) and pgid > 1 else None
            if cand_pgid is None:
                try:
                    actual_pgid = os.getpgid(pid)
                    if actual_pgid == pid:
                        cand_pgid = actual_pgid
                except OSError:
                    cand_pgid = None
            if cand_pgid is not None and cand_pgid > 1 and cand_pgid != caller_pgrp:
                target_pgid = cand_pgid
        except OSError:
            target_pgid = None
        try:
            proc = subprocess.run(["ps", "-Ao", "pid=,ppid=,pgid="], capture_output=True, text=True, timeout=5)
            for line in proc.stdout.splitlines():
                parts = line.split()
                if len(parts) != 3 or not all(p.isdigit() for p in parts):
                    continue
                child_pid, parent_pid, child_pgid = int(parts[0]), int(parts[1]), int(parts[2])
                if child_pid <= 1:
                    continue
                children.setdefault(parent_pid, []).append(child_pid)
                if target_pgid is not None and child_pgid == target_pgid:
                    children.setdefault(pid, []).append(child_pid)
        except Exception:
            pass
    targets: List[int] = []

    def collect(root: int) -> None:
        for child in children.get(root, []):
            if child != root and child not in targets:
                targets.append(child)
                collect(child)

    collect(pid)
    targets.append(pid)
    delivered = False

    if target_pgid is not None:
        try:
            os.killpg(target_pgid, signal.SIGTERM)
            delivered = True
        except OSError:
            pass
    for target in targets:
        try:
            os.kill(target, signal.SIGTERM)
            delivered = True
        except OSError:
            continue

    deadline = time.monotonic() + max(0.05, float(grace))
    while time.monotonic() < deadline:
        any_alive = any(_pid_exists(t) for t in targets)
        if not any_alive and target_pgid is not None:
            try:
                os.killpg(target_pgid, 0)
                any_alive = True
            except OSError:
                pass
        if not any_alive:
            break
        time.sleep(0.05)

    survivors = [t for t in targets if _pid_exists(t)]
    pg_alive = False
    if target_pgid is not None:
        try:
            os.killpg(target_pgid, 0)
            pg_alive = True
        except OSError:
            pg_alive = False
    if survivors or pg_alive:
        if target_pgid is not None:
            try:
                os.killpg(target_pgid, signal.SIGKILL)
                delivered = True
            except OSError:
                pass
        for target in survivors:
            try:
                os.kill(target, signal.SIGKILL)
                delivered = True
            except OSError:
                continue
        kill_deadline = time.monotonic() + 1.0
        while time.monotonic() < kill_deadline:
            if not any(_pid_exists(t) for t in targets):
                if target_pgid is None:
                    break
                try:
                    os.killpg(target_pgid, 0)
                except OSError:
                    break
            time.sleep(0.05)

    still_alive = any(_pid_exists(t) for t in targets)
    if not still_alive and target_pgid is not None:
        try:
            os.killpg(target_pgid, 0)
            still_alive = True
        except OSError:
            pass
    return {"attempted": True, "delivered": delivered, "alive": still_alive, "targets": targets}
