"""Shared helpers for the isolated BATON migration rehearsal (M5b).

Only Python's standard library is used.  Nothing in this package reads or
writes a production BATON home; callers must supply explicit isolated source
and destination paths.
"""
from __future__ import annotations

import datetime as dt
import hashlib
import json
import os
import pathlib
import re
import tempfile
from typing import Any

SCOPE_ID_RE = re.compile(r"proj_[0-9a-f]{24}\Z")
GLOBAL_SCOPE_ID_RE = re.compile(r"^[A-Za-z0-9._-]{1,200}$")


class MigrationError(RuntimeError):
    """Fail-closed migration error with a stable machine-readable code."""

    def __init__(self, code: str, message: str, *, details: dict[str, Any] | None = None) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.details = dict(details or {})

    def as_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {"code": self.code, "message": self.message}
        if self.details:
            payload["details"] = self.details
        return payload


def utcnow() -> str:
    return dt.datetime.now(dt.timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def parse_ts(value: Any) -> dt.datetime | None:
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        parsed = dt.datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        return None
    return parsed


def ts_epoch(value: Any) -> float | None:
    parsed = parse_ts(value)
    return parsed.astimezone(dt.timezone.utc).timestamp() if parsed is not None else None


def canonical_bytes(value: Any) -> bytes:
    return json.dumps(
        value, ensure_ascii=False, sort_keys=True, separators=(",", ":")
    ).encode("utf-8")


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha256_value(value: Any) -> str:
    return sha256_bytes(canonical_bytes(value))


def sha256_text(text: str) -> str:
    return sha256_bytes(text.encode("utf-8"))


def read_json(path: pathlib.Path, *, code: str = "unreadable_json") -> Any:
    try:
        raw = path.read_bytes()
    except OSError as exc:
        raise MigrationError(code, f"cannot read {path.name}: {exc}") from exc
    try:
        return json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise MigrationError(code, f"invalid JSON in {path.name}: {exc}") from exc


def atomic_write_bytes(path: pathlib.Path, data: bytes, *, mode: int = 0o600) -> pathlib.Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=f".{path.name}-", suffix=".tmp", dir=str(path.parent))
    owned = True
    try:
        if hasattr(os, "fchmod"):
            os.fchmod(fd, mode)
        with os.fdopen(fd, "wb") as handle:
            owned = False
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, path)
        return path
    finally:
        if owned:
            try:
                os.close(fd)
            except OSError:
                pass
        try:
            os.unlink(tmp)
        except FileNotFoundError:
            pass


def atomic_write_json(path: pathlib.Path, value: Any, *, mode: int = 0o600) -> pathlib.Path:
    text = json.dumps(value, ensure_ascii=False, sort_keys=True, indent=2) + "\n"
    return atomic_write_bytes(path, text.encode("utf-8"), mode=mode)


def derive_scope_id(project: pathlib.Path) -> str:
    project = pathlib.Path(project).expanduser().resolve()
    return "proj_" + hashlib.sha256(str(project).encode("utf-8")).hexdigest()[:24]


def is_regular_non_symlink(path: pathlib.Path) -> bool:
    try:
        info = path.lstat()
    except OSError:
        return False
    import stat as _stat

    return _stat.S_ISREG(info.st_mode) and not path.is_symlink()


def is_directory_non_symlink(path: pathlib.Path) -> bool:
    try:
        info = path.lstat()
    except OSError:
        return False
    import stat as _stat

    return _stat.S_ISDIR(info.st_mode) and not path.is_symlink()
