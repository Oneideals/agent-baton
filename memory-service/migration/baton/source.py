"""Read-only legacy BATON source snapshot and manifest builder (M5b).

The snapshotter acquires the legacy file locks in shared non-blocking mode,
copies the authorized global/project source files into an isolated directory,
validates every memory event strictly and records:

* source file identity, original path, snapshot path, digest and byte size;
* project registry identity, host-bound aliases and stable project scope id;
* every memory event occurrence (source id, file digest, line, original seq,
  old read order, event id, content hash and legacy metadata fields).

It never writes to the source root and refuses missing, corrupt, locked,
ambiguous or concurrently changing sources.
"""
from __future__ import annotations

import json
import os
import pathlib
import shutil
import stat
import tempfile
from dataclasses import dataclass
from typing import Any

try:  # POSIX
    import fcntl
except ImportError:  # pragma: no cover - this repository targets macOS/Linux
    fcntl = None  # type: ignore[assignment]

from .common import (
    MigrationError,
    SCOPE_ID_RE,
    atomic_write_json,
    canonical_bytes,
    derive_scope_id,
    is_directory_non_symlink,
    is_regular_non_symlink,
    parse_ts,
    sha256_bytes,
    sha256_text,
    sha256_value,
    utcnow,
)

MEMORY_CATEGORIES = {
    "preference", "decision", "plan", "project", "progress", "lesson",
}
MEMORY_STATES = {"active", "superseded"}
EVENT_KINDS = {
    "start", "heartbeat", "finish", "abort", "resolve", "workbench", "import",
    "memory", "checkpoint", "rollback", "commit", "amend", "handoff", "pickup",
    "handoff_dismiss", "lease_drift", "fleet_dispatch", "fleet_apply",
}
ISSUE_STATES = {"open", "resolved", "superseded"}
MAX_METADATA = 256 * 1024
MAX_TEXT = 16000
MAX_EVENT_FIELD = 4000


@dataclass
class _FileSpec:
    source_id: str
    role: str
    path: pathlib.Path
    snapshot_path: str
    project_host: str | None = None
    project_scope_id: str | None = None
    aliases: tuple[str, ...] = ()


class _SourceLocks:
    def __init__(self) -> None:
        self._fds: list[int] = []

    def acquire(self, path: pathlib.Path) -> None:
        if not os.path.lexists(path):
            return
        if not is_regular_non_symlink(path):
            raise MigrationError("unsafe_source_lock", f"source lock is not a regular file: {path.name}")
        fd = os.open(path, os.O_RDONLY)
        try:
            if fcntl is not None:
                try:
                    fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
                except OSError as exc:
                    raise MigrationError(
                        "source_busy", f"legacy writer holds the source lock: {path.name}"
                    ) from exc
        except BaseException:
            os.close(fd)
            raise
        self._fds.append(fd)

    def release(self) -> None:
        while self._fds:
            fd = self._fds.pop()
            try:
                if fcntl is not None:
                    fcntl.flock(fd, fcntl.LOCK_UN)
            finally:
                os.close(fd)

    def __enter__(self) -> "_SourceLocks":
        return self

    def __exit__(self, *_exc) -> None:
        self.release()


def _scope_path(value: Any, label: str) -> str:
    if (
        not isinstance(value, str)
        or not os.path.isabs(value)
        or value == "/"
        or str(pathlib.PurePath(value)) != value
        or ".." in pathlib.PurePath(value).parts
        or "\x00" in value
    ):
        raise MigrationError("invalid_scope_path", f"{label} must be an exact absolute non-root path")
    return value


def _validate_project_metadata(path: pathlib.Path, host: pathlib.Path) -> dict[str, Any]:
    if path.stat().st_size > MAX_METADATA:
        raise MigrationError("project_metadata_invalid", "memory-scopes.json is too large")
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise MigrationError("project_metadata_invalid", f"invalid memory-scopes.json: {exc}") from exc
    if (
        not isinstance(data, dict)
        or data.get("version") != 1
        or data.get("project") != str(host)
        or not isinstance(data.get("old_projects"), list)
        or len(data["old_projects"]) > 1024
    ):
        raise MigrationError("project_metadata_invalid", "invalid or wrong-host memory scope metadata")
    scope_id = data.get("scope_id")
    if scope_id is not None and (not isinstance(scope_id, str) or not SCOPE_ID_RE.fullmatch(scope_id)):
        raise MigrationError("project_metadata_invalid", "invalid stable scope_id in memory scope metadata")
    aliases: list[str] = []
    for item in data["old_projects"]:
        alias = _scope_path(item, "old project alias")
        if alias == str(host):
            raise MigrationError("project_identity_ambiguous", "old project alias equals the current host")
        if os.path.lexists(alias):
            try:
                alias_target = str(pathlib.Path(alias).resolve(strict=True))
            except OSError as exc:
                raise MigrationError(
                    "project_identity_ambiguous",
                    "old project alias exists but cannot be resolved safely",
                    details={"alias": alias, "host": str(host)},
                ) from exc
            if alias_target != str(host):
                raise MigrationError(
                    "project_identity_ambiguous",
                    "old project alias still exists on disk; ownership cannot be inferred safely",
                    details={"alias": alias, "host": str(host)},
                )
            # A host-installation symlink such as ~/.agent-baton may resolve to this
            # project itself. It is still a valid historical scope alias, not a
            # competing project identity.
        aliases.append(alias)
    if len(set(aliases)) != len(aliases):
        raise MigrationError("project_identity_ambiguous", "duplicate old project aliases")
    return {
        "project": str(host),
        "old_projects": aliases,
        "scope_id": scope_id or derive_scope_id(host),
    }


def _discover(source_root: pathlib.Path, *, global_scope_id: str) -> tuple[list[_FileSpec], list[dict[str, Any]], _SourceLocks]:
    """Discover sources while holding legacy shared locks.

    Returns specs in legacy read order: archive files sorted, live workbench,
    then registered project event files in registry order.
    """
    if not source_root.is_absolute():
        source_root = source_root.resolve()
    if not source_root.is_dir():
        raise MigrationError("source_missing", "legacy BATON source root does not exist")

    locks = _SourceLocks()
    try:
        # Global registry/workbench/archive share the global lock in legacy BATON.
        locks.acquire(source_root / ".lock")

        registry_path = source_root / "projects.json"
        if not os.path.lexists(registry_path):
            raise MigrationError("source_missing", "projects.json is missing")
        if not is_regular_non_symlink(registry_path):
            raise MigrationError("unsafe_source", "projects.json is not a regular file")
        try:
            registry = json.loads(registry_path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise MigrationError("source_corrupt", f"projects.json is unreadable: {exc}") from exc
        if not isinstance(registry, dict):
            raise MigrationError("source_corrupt", "projects.json must be a JSON object")

        archive_dir = source_root / "archive"
        archive_specs: list[_FileSpec] = []
        if os.path.lexists(archive_dir):
            if not is_directory_non_symlink(archive_dir):
                raise MigrationError("unsafe_source", "archive path is not a directory")
            try:
                names = sorted(
                    entry.name for entry in archive_dir.iterdir()
                    if entry.name.startswith("workbench-") and entry.name.endswith(".jsonl")
                )
            except OSError as exc:
                raise MigrationError("source_corrupt", f"archive directory is unreadable: {exc}") from exc
            for name in names:
                path = archive_dir / name
                if not is_regular_non_symlink(path):
                    raise MigrationError("unsafe_source", f"archive source is not a regular file: {name}")
                archive_specs.append(_FileSpec(
                    source_id=f"global_archive_{name.removesuffix('.jsonl')}",
                    role="global_archive",
                    path=path,
                    snapshot_path=f"files/global/archive/{name}",
                ))

        workbench = source_root / "workbench.jsonl"
        if not os.path.lexists(workbench):
            raise MigrationError("source_missing", "global workbench.jsonl is missing")
        if not is_regular_non_symlink(workbench):
            raise MigrationError("unsafe_source", "global workbench.jsonl is not a regular file")
        workbench_spec = _FileSpec(
            source_id="global_workbench",
            role="global_workbench",
            path=workbench,
            snapshot_path="files/global/workbench.jsonl",
        )

        files: list[_FileSpec] = [
            _FileSpec(
                source_id="projects_registry",
                role="project_registry",
                path=registry_path,
                snapshot_path="files/registry/projects.json",
            ),
            *archive_specs,
            workbench_spec,
        ]
        projects: list[dict[str, Any]] = []
        hosts: set[str] = set()
        scope_owners: dict[str, str] = {}
        alias_owners: dict[str, str] = {}

        for index, (key, info) in enumerate(registry.items()):
            key_path = _scope_path(key, "registered project path")
            if info is not None:
                if not isinstance(info, dict):
                    raise MigrationError("source_corrupt", f"invalid registry entry for {key_path}")
                if "path" in info and info["path"] != key_path:
                    raise MigrationError(
                        "project_identity_ambiguous",
                        "project registry key and stored path differ",
                    )
            path = pathlib.Path(key_path)
            if not os.path.lexists(path):
                raise MigrationError(
                    "source_missing",
                    "registered project path is unavailable; refusing to treat an unmounted project as empty",
                    details={"project": key_path},
                )
            try:
                resolved = path.resolve(strict=True)
            except OSError as exc:
                raise MigrationError("source_missing", f"registered project cannot be resolved: {exc}") from exc
            if not resolved.is_dir():
                raise MigrationError("source_missing", "registered project path is not a directory")
            if str(resolved) != key_path:
                raise MigrationError(
                    "project_identity_ambiguous",
                    "registered project path is not canonical",
                    details={"registry_path": key_path, "resolved_path": str(resolved)},
                )
            host = str(resolved)
            if host in hosts:
                raise MigrationError("project_identity_ambiguous", "duplicate registered project root", details={"host": host})
            hosts.add(host)

            state_dir = resolved / ".agent-baton"
            events_present = False
            metadata_present = False
            aliases: list[str] = []
            scope_id = derive_scope_id(resolved)
            events_spec = None
            metadata_spec = None
            if os.path.lexists(state_dir):
                if not is_directory_non_symlink(state_dir):
                    raise MigrationError("unsafe_source", f"project state directory is unsafe: {host}")
                locks.acquire(state_dir / ".lock")
                metadata_path = state_dir / "memory-scopes.json"
                if os.path.lexists(metadata_path):
                    if not is_regular_non_symlink(metadata_path):
                        raise MigrationError("unsafe_source", "memory-scopes.json is not a regular file")
                    metadata = _validate_project_metadata(metadata_path, resolved)
                    aliases = list(metadata["old_projects"])
                    scope_id = str(metadata["scope_id"])
                    metadata_present = True
                    metadata_spec = _FileSpec(
                        source_id=f"project_{sha256_text(host)[:12]}_scope_metadata",
                        role="project_scope_metadata",
                        path=metadata_path,
                        snapshot_path=f"files/projects/{index:04d}/memory-scopes.json",
                        project_host=host,
                        project_scope_id=scope_id,
                    )
                    files.append(metadata_spec)
                events_path = state_dir / "events.jsonl"
                if not os.path.lexists(events_path):
                    raise MigrationError(
                        "source_missing",
                        "project .agent-baton directory exists but events.jsonl is missing",
                        details={"project": host},
                    )
                if not is_regular_non_symlink(events_path):
                    raise MigrationError("unsafe_source", "project events.jsonl is not a regular file")
                events_present = True
                events_spec = _FileSpec(
                    source_id=f"project_{sha256_text(host)[:12]}_events",
                    role="project_events",
                    path=events_path,
                    snapshot_path=f"files/projects/{index:04d}/events.jsonl",
                    project_host=host,
                    project_scope_id=scope_id,
                    aliases=tuple(aliases),
                )
                files.append(events_spec)
            if scope_id in scope_owners:
                raise MigrationError(
                    "project_identity_ambiguous",
                    "two registered projects declare the same stable scope_id",
                    details={"scope_id": scope_id, "projects": [scope_owners[scope_id], host]},
                )
            if scope_id == global_scope_id:
                raise MigrationError(
                    "project_identity_ambiguous",
                    "project stable scope_id collides with the global scope_id",
                    details={"scope_id": scope_id, "project": host},
                )
            scope_owners[scope_id] = host
            for alias in aliases:
                if alias in alias_owners:
                    raise MigrationError(
                        "project_identity_ambiguous",
                        "old project alias maps to more than one project",
                        details={"alias": alias, "projects": [alias_owners[alias], host]},
                    )
                alias_owners[alias] = host
            projects.append({
                "registry_path": key_path,
                "host_project": host,
                "scope_id": scope_id,
                "old_projects": aliases,
                "metadata_present": metadata_present,
                "events_present": events_present,
                "events_source_id": events_spec.source_id if events_spec else None,
                "metadata_source_id": metadata_spec.source_id if metadata_spec else None,
            })

        # Aliases may not collide with another registered host.
        for alias, owner in alias_owners.items():
            if alias in hosts and alias != owner:
                raise MigrationError(
                    "project_identity_ambiguous",
                    "old project alias equals another registered host",
                    details={"alias": alias, "owner": owner},
                )

        # Legacy read order: archive (sorted), live workbench, projects (registry order).
        ordered: list[_FileSpec] = [
            next(spec for spec in files if spec.role == "project_registry"),
            *archive_specs,
            workbench_spec,
        ]
        for project in projects:
            source_id = project.get("metadata_source_id")
            if source_id:
                ordered.append(next(spec for spec in files if spec.source_id == source_id))
            source_id = project.get("events_source_id")
            if source_id:
                ordered.append(next(spec for spec in files if spec.source_id == source_id))
        return ordered, projects, locks
    except BaseException:
        locks.release()
        raise


def _validate_non_memory_event(event: dict[str, Any], *, spec: _FileSpec, line: int) -> None:
    """Apply the legacy strict ``validate_event`` shape to non-memory records.

    Migration intentionally preserves non-memory records verbatim, but a
    damaged record (including a memory record whose kind was lost or corrupted)
    must stop the snapshot instead of being silently treated as unrelated data.
    """
    def fail(message: str) -> None:
        raise MigrationError(
            "source_corrupt",
            f"invalid event at {spec.path.name}:{line}: {message}",
            details={"source_id": spec.source_id, "line": line},
        )

    kind = event.get("kind")
    if event.get("schema") != 2:
        fail("schema must be 2")
    if kind not in EVENT_KINDS:
        fail("invalid kind")
    event_id = event.get("id")
    if not isinstance(event_id, str) or not event_id:
        fail("missing id")
    if parse_ts(event.get("ts", "")) is None:
        fail("invalid timestamp")
    if not isinstance(event.get("tool"), str) or not event.get("tool"):
        fail("tool must be a non-empty string")
    summary = event.get("summary", "")
    if not isinstance(summary, str):
        fail("summary must be a string")
    if len(summary) > MAX_EVENT_FIELD:
        fail("summary too long")
    if not isinstance(event.get("private", False), bool):
        fail("private must be boolean")
    files = event.get("files", [])
    if not isinstance(files, list) or not all(isinstance(item, str) for item in files):
        fail("files must be a string list")
    issues = event.get("issues", [])
    if not isinstance(issues, list):
        fail("issues must be a list")
    for issue in issues:
        if (
            not isinstance(issue, dict)
            or not isinstance(issue.get("id"), str)
            or not issue.get("id")
            or issue.get("status") not in ISSUE_STATES
            or not isinstance(issue.get("text", ""), str)
        ):
            fail("invalid issue")
    if kind in {"start", "heartbeat", "finish", "abort"} and not isinstance(event.get("session_id"), str):
        fail("session_id required")


def _validate_memory_event(
    event: dict[str, Any],
    *,
    spec: _FileSpec,
    line: int,
    projects_by_file: dict[str, dict[str, Any]],
    global_scope_id: str,
) -> tuple[dict[str, Any], str, str, str | None, str | None]:
    def fail(message: str, details: dict[str, Any] | None = None) -> None:
        raise MigrationError(
            "source_corrupt",
            f"invalid memory event at {spec.path.name}:{line}: {message}",
            details={"source_id": spec.source_id, "line": line, **(details or {})},
        )

    if event.get("schema") != 2:
        fail("schema must be 2")
    event_id = event.get("id")
    if not isinstance(event_id, str) or not event_id.strip() or len(event_id) > 300:
        fail("event id must be a non-empty string of at most 300 characters")
    if parse_ts(event.get("ts")) is None:
        fail("ts must be an ISO 8601 datetime with timezone")
    tool = event.get("tool")
    if not isinstance(tool, str) or not tool.strip():
        fail("tool must be a non-empty string")
    summary = event.get("summary")
    if not isinstance(summary, str) or not summary or len(summary) > MAX_TEXT:
        fail(f"summary must be a non-empty string of at most {MAX_TEXT} characters")
    key = event.get("memory_key")
    if not isinstance(key, str) or not key or len(key) > 200:
        fail("memory_key must be a non-empty string of at most 200 characters")
    if key != key.strip():
        fail("memory_key must not have surrounding whitespace")
    category = event.get("category")
    if category not in MEMORY_CATEGORIES:
        fail("invalid memory category")
    status = event.get("memory_status")
    if status not in MEMORY_STATES:
        fail("invalid memory status")
    if "verified" in event and not isinstance(event["verified"], bool):
        fail("verified must be boolean")
    if "private" in event and not isinstance(event["private"], bool):
        fail("private must be boolean")
    files = event.get("files", [])
    if not isinstance(files, list) or any(not isinstance(item, str) for item in files):
        fail("files must be a list of strings")
    if "scope" in event and event["scope"] is not None and not isinstance(event["scope"], str):
        fail("scope must be a string when present")
    if "source_session" in event and event["source_session"] is not None and not isinstance(event["source_session"], str):
        fail("source_session must be a string when present")
    confidence = event.get("confidence")
    if confidence is not None and confidence not in {"low", "medium", "high"}:
        fail("confidence must be low, medium, or high")
    expires_at = event.get("expires_at")
    if expires_at is not None and parse_ts(expires_at) is None:
        fail("expires_at must be an ISO 8601 datetime with timezone")
    if "superseded_by" in event and event["superseded_by"] is not None and not isinstance(event["superseded_by"], str):
        fail("superseded_by must be a string when present")
    if "seq" in event:
        seq = event.get("seq")
        if not isinstance(seq, int) or isinstance(seq, bool) or seq < 0:
            fail("seq must be a non-negative integer")

    project = event.get("project")
    if spec.role in ("global_archive", "global_workbench"):
        if project not in (None, ""):
            raise MigrationError(
                "identity_unclear",
                "global memory event carries a project identity; refusing to infer ownership",
                details={"source_id": spec.source_id, "line": line, "event_id": event_id},
            )
        scope_id = global_scope_id
        scope_type = "global"
        scope_project = None
        original_project = None
    else:
        project_info = projects_by_file.get(spec.source_id)
        if project_info is None:
            raise MigrationError("identity_unclear", "project event source is not registered")
        host = project_info["host_project"]
        allowed = {host, *project_info.get("old_projects", [])}
        if not isinstance(project, str) or project not in allowed:
            raise MigrationError(
                "unmapped_project_scope",
                "project memory event has an unmapped project identity",
                details={"source_id": spec.source_id, "line": line, "event_id": event_id},
            )
        scope_id = project_info["scope_id"]
        scope_type = "project"
        scope_project = host
        original_project = project
    return event, scope_id, scope_type, scope_project, original_project


def _parse_file(
    spec: _FileSpec,
    data: bytes,
    *,
    projects_by_file: dict[str, dict[str, Any]],
    global_scope_id: str,
) -> tuple[list[dict[str, Any]], int, int, int]:
    if spec.role in ("project_registry", "project_scope_metadata"):
        # Metadata files are already validated JSON objects, not event streams.
        return [], 0, 0, 0
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise MigrationError(
            "source_corrupt",
            f"{spec.path.name} is not valid UTF-8",
            details={"source_id": spec.source_id},
        ) from exc
    lines = text.split("\n")
    entries: list[dict[str, Any]] = []
    events_total = 0
    memory_total = 0
    non_memory_total = 0
    seen_seq: dict[int, int] = {}
    for line_no, line in enumerate(lines, 1):
        if not line.strip():
            continue
        try:
            event = json.loads(line)
        except json.JSONDecodeError as exc:
            raise MigrationError(
                "source_corrupt",
                f"invalid JSON at {spec.path.name}:{line_no}: {exc}",
                details={"source_id": spec.source_id, "line": line_no},
            ) from exc
        if not isinstance(event, dict):
            raise MigrationError(
                "source_corrupt",
                f"JSONL record is not an object at {spec.path.name}:{line_no}",
                details={"source_id": spec.source_id, "line": line_no},
            )
        events_total += 1
        seq = event.get("seq")
        if seq is not None:
            if not isinstance(seq, int) or isinstance(seq, bool) or seq < 0:
                raise MigrationError(
                    "source_corrupt",
                    f"invalid seq at {spec.path.name}:{line_no}",
                    details={"source_id": spec.source_id, "line": line_no},
                )
            if seq in seen_seq:
                raise MigrationError(
                    "sequence_ambiguous",
                    "duplicate seq within one source file",
                    details={"source_id": spec.source_id, "line": line_no, "first_line": seen_seq[seq], "seq": seq},
                )
            seen_seq[seq] = line_no
        if event.get("kind") != "memory":
            _validate_non_memory_event(event, spec=spec, line=line_no)
            non_memory_total += 1
            continue
        memory_total += 1
        parsed = _validate_memory_event(
            event, spec=spec, line=line_no, projects_by_file=projects_by_file,
            global_scope_id=global_scope_id,
        )
        entries.append({
            "line": line_no,
            "event": parsed[0],
            "scope_id": parsed[1],
            "scope_type": parsed[2],
            "scope_project": parsed[3],
            "original_project": parsed[4],
        })
    # A registered project may legitimately have zero events: its state directory
    # can exist with an empty/whitespace-only events.jsonl (for example projects
    # initialized by BATON that never wrote memory events). Global workbench and
    # archive sources remain fail-closed because a wholly empty global history
    # cannot be distinguished from a truncated source.
    if spec.role in ("global_archive", "global_workbench") and events_total == 0:
        raise MigrationError(
            "source_corrupt",
            f"empty event source: {spec.path.name}",
            details={"source_id": spec.source_id, "role": spec.role},
        )
    return entries, events_total, memory_total, non_memory_total


def _snapshot_digest(manifest: dict[str, Any]) -> str:
    identity = {
        "schema_version": 1,
        "tenant_id": manifest["tenant_id"],
        "global_scope_id": manifest["global_scope_id"],
        "files": [
            {
                "source_id": item["source_id"],
                "role": item["role"],
                "original_path": item["original_path"],
                "snapshot_path": item["snapshot_path"],
                "sha256": item["sha256"],
                "bytes": item["bytes"],
                "events": item["events"],
                "memory_events": item["memory_events"],
                "non_memory_events": item["non_memory_events"],
                "project_host": item["project_host"],
                "project_scope_id": item["project_scope_id"],
            }
            for item in manifest["files"]
        ],
        "projects": [
            {
                "registry_path": item["registry_path"],
                "host_project": item["host_project"],
                "scope_id": item["scope_id"],
                "old_projects": item["old_projects"],
                "metadata_present": item["metadata_present"],
                "events_present": item["events_present"],
                "events_source_id": item["events_source_id"],
                "metadata_source_id": item["metadata_source_id"],
            }
            for item in manifest["projects"]
        ],
        "records": [
            {
                "event_id": item["event_id"],
                "content_hash": item["content_hash"],
                "scope_id": item["scope_id"],
                "scope_type": item["scope_type"],
                "scope_project": item["scope_project"],
                "original_project": item["original_project"],
                "key": item["key"],
                "read_order": item["read_order"],
                "source_id": item["source_id"],
                "file_sha256": item["file_sha256"],
                "line": item["line"],
                "seq": item["seq"],
                "event_time": item["event_time"],
                "event_time_epoch": item["event_time_epoch"],
                "legacy_fields": item["legacy_fields"],
                "summary_sha256": item["summary_sha256"],
                "summary_length": item["summary_length"],
            }
            for item in manifest["records"]
        ],
        "duplicates": manifest["duplicates"],
    }
    return sha256_value(identity)


def create_source_snapshot(
    source_root: pathlib.Path | str,
    snapshot_dir: pathlib.Path | str,
    *,
    tenant_id: str = "local",
    global_scope_id: str = "global",
) -> dict[str, Any]:
    """Copy and validate legacy sources under shared locks; return manifest."""
    source_root = pathlib.Path(source_root).expanduser()
    snapshot_dir = pathlib.Path(snapshot_dir).expanduser()
    if not tenant_id:
        raise MigrationError("invalid_request", "tenant_id is required")
    if not isinstance(global_scope_id, str) or not global_scope_id:
        raise MigrationError("invalid_request", "global_scope_id is required")
    if snapshot_dir.exists() and any(snapshot_dir.iterdir()):
        raise MigrationError("snapshot_exists", "snapshot destination must be empty")

    specs, projects, locks = _discover(source_root, global_scope_id=global_scope_id)
    try:
        projects_by_file: dict[str, dict[str, Any]] = {}
        for project in projects:
            if project.get("events_source_id"):
                projects_by_file[project["events_source_id"]] = project
        # Registry digest is captured while the global lock is held.
        read_bytes: dict[str, bytes] = {}
        for spec in specs:
            try:
                read_bytes[spec.source_id] = spec.path.read_bytes()
            except OSError as exc:
                raise MigrationError(
                    "source_missing", f"cannot read source {spec.path.name}: {exc}",
                    details={"source_id": spec.source_id},
                ) from exc

        records: list[dict[str, Any]] = []
        duplicates: list[dict[str, Any]] = []
        duplicate_index: dict[str, dict[str, Any]] = {}
        by_event_id: dict[str, dict[str, Any]] = {}
        manifest_files: list[dict[str, Any]] = []
        read_order = 0
        for spec in specs:
            data = read_bytes[spec.source_id]
            digest = sha256_bytes(data)
            entries, events_total, memory_total, non_memory_total = _parse_file(
                spec, data, projects_by_file=projects_by_file,
                global_scope_id=global_scope_id,
            )
            manifest_files.append({
                "source_id": spec.source_id,
                "role": spec.role,
                "original_path": str(spec.path),
                "snapshot_path": spec.snapshot_path,
                "sha256": digest,
                "bytes": len(data),
                "events": events_total,
                "memory_events": memory_total,
                "non_memory_events": non_memory_total,
                "project_host": spec.project_host,
                "project_scope_id": spec.project_scope_id,
            })
            for entry in entries:
                event = entry["event"]
                event_id = event["id"]
                content_hash = "sha256:" + sha256_value(event)
                location = {
                    "source_id": spec.source_id,
                    "file_sha256": digest,
                    "line": entry["line"],
                    "seq": event.get("seq"),
                    "read_order": read_order,
                }
                existing = by_event_id.get(event_id)
                if existing is not None:
                    if existing["content_hash"] != content_hash:
                        raise MigrationError(
                            "same_id_content_conflict",
                            "the same event id appears with different content",
                            details={
                                "event_id": event_id,
                                "first": {
                                    "source_id": existing["source_id"],
                                    "line": existing["line"],
                                    "content_hash": existing["content_hash"],
                                },
                                "second": location,
                            },
                        )
                    if existing["scope_id"] != entry["scope_id"]:
                        raise MigrationError(
                            "same_id_identity_conflict",
                            "the same event id appears in different project scopes",
                            details={"event_id": event_id, "first_scope": existing["scope_id"],
                                      "second_scope": entry["scope_id"]},
                        )
                    group = duplicate_index.get(event_id)
                    if group is None:
                        group = {
                            "event_id": event_id,
                            "content_hash": content_hash,
                            "canonical": {
                                "source_id": existing["source_id"],
                                "file_sha256": existing["file_sha256"],
                                "line": existing["line"],
                                "seq": existing.get("seq"),
                                "read_order": existing["read_order"],
                            },
                            "locations": [
                                {
                                    "source_id": existing["source_id"],
                                    "file_sha256": existing["file_sha256"],
                                    "line": existing["line"],
                                    "seq": existing.get("seq"),
                                    "read_order": existing["read_order"],
                                }
                            ],
                            "duplicate_locations": [],
                        }
                        duplicate_index[event_id] = group
                        duplicates.append(group)
                    group["locations"].append(dict(location))
                    group["duplicate_locations"].append(dict(location))
                    read_order += 1
                    continue
                summary = event["summary"]
                legacy_fields = {k: v for k, v in event.items() if k != "summary"}
                record = {
                    "event_id": event_id,
                    "content_hash": content_hash,
                    "scope_id": entry["scope_id"],
                    "scope_type": entry["scope_type"],
                    "scope_project": entry["scope_project"],
                    "original_project": entry["original_project"],
                    "key": event["memory_key"],
                    "read_order": read_order,
                    "source_id": spec.source_id,
                    "file_sha256": digest,
                    "line": entry["line"],
                    "seq": event.get("seq"),
                    "event_time": event["ts"],
                    "event_time_epoch": parse_ts(event["ts"]).timestamp(),  # type: ignore[union-attr]
                    "legacy_fields": legacy_fields,
                    "summary_sha256": "sha256:" + sha256_text(summary),
                    "summary_length": len(summary),
                }
                records.append(record)
                by_event_id[event_id] = record
                read_order += 1

        # Detect self-writes while snapshotting by re-reading under the shared locks.
        for spec in specs:
            try:
                current = spec.path.read_bytes()
            except OSError as exc:
                raise MigrationError("source_changed", f"source changed during snapshot: {spec.path.name}") from exc
            if sha256_bytes(current) != sha256_bytes(read_bytes[spec.source_id]):
                raise MigrationError(
                    "source_changed",
                    "source file changed while taking the consistent snapshot",
                    details={"source_id": spec.source_id},
                )

        manifest: dict[str, Any] = {
            "schema_version": 1,
            "created_at": utcnow(),
            "tenant_id": tenant_id,
            "global_scope_id": global_scope_id,
            "source_root": str(source_root.resolve()),
            "files": manifest_files,
            "projects": projects,
            "records": records,
            "duplicates": duplicates,
            "counts": {
                "source_files": len(manifest_files),
                "events_total": sum(item["events"] for item in manifest_files),
                "memory_events_occurrences": sum(item["memory_events"] for item in manifest_files),
                "unique_memory_events": len(records),
                "duplicate_records": sum(len(group["duplicate_locations"]) for group in duplicates),
                "non_memory_events": sum(item["non_memory_events"] for item in manifest_files),
                "projects": len(projects),
            },
        }
        digest = _snapshot_digest(manifest)
        manifest["snapshot_digest"] = digest
        manifest["batch_id"] = "mig_" + digest[:24]

        snapshot_dir.mkdir(parents=True, exist_ok=True)
        for spec in specs:
            target = snapshot_dir / spec.snapshot_path
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(read_bytes[spec.source_id])
            os.chmod(target, 0o400)
        atomic_write_json(snapshot_dir / "manifest.json", manifest)
        return manifest
    finally:
        locks.release()


def verify_snapshot(
    snapshot_dir: pathlib.Path | str,
    *,
    restore_dir: pathlib.Path | str | None = None,
) -> dict[str, Any]:
    snapshot_dir = pathlib.Path(snapshot_dir)
    manifest_path = snapshot_dir / "manifest.json"
    if not os.path.lexists(manifest_path):
        raise MigrationError("snapshot_missing", "snapshot manifest.json is missing")
    if not is_regular_non_symlink(manifest_path):
        raise MigrationError("snapshot_corrupt", "snapshot manifest.json is not a regular file")
    try:
        manifest_bytes = manifest_path.read_bytes()
        manifest = json.loads(manifest_bytes.decode("utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise MigrationError("snapshot_corrupt", f"snapshot manifest is unreadable: {exc}") from exc
    if not isinstance(manifest, dict) or manifest.get("schema_version") != 1:
        raise MigrationError("snapshot_corrupt", "unsupported snapshot manifest")
    required = ("tenant_id", "global_scope_id", "files", "projects", "records", "duplicates")
    if any(key not in manifest for key in required):
        raise MigrationError("snapshot_corrupt", "snapshot manifest is incomplete")
    digest = _snapshot_digest(manifest)
    if digest != manifest.get("snapshot_digest") or manifest.get("batch_id") != "mig_" + digest[:24]:
        raise MigrationError("snapshot_corrupt", "snapshot digest does not match manifest")
    restore_path = pathlib.Path(restore_dir) if restore_dir is not None else None
    if restore_path is not None and os.path.lexists(restore_path):
        if restore_path.is_symlink() or not restore_path.is_dir():
            raise MigrationError("unsafe_restore", "restore destination must be a real directory")
        if any(restore_path.iterdir()):
            raise MigrationError("restore_not_empty", "restore destination must be empty")
    file_checks: list[dict[str, Any]] = []
    verified_files: list[tuple[str, bytes]] = []
    for item in manifest["files"]:
        raw_path = item.get("snapshot_path")
        if not isinstance(raw_path, str) or not raw_path or "\x00" in raw_path:
            raise MigrationError("snapshot_corrupt", "unsafe snapshot path in manifest")
        rel = pathlib.PurePosixPath(raw_path)
        if rel.is_absolute() or ".." in rel.parts or not rel.parts:
            raise MigrationError("snapshot_corrupt", "unsafe snapshot path in manifest")
        # Validate every component under the snapshot root with lstat so an
        # intermediate directory symlink cannot escape the snapshot directory.
        source = snapshot_dir
        for index, part in enumerate(rel.parts):
            source = source / part
            try:
                mode = os.lstat(source).st_mode
            except FileNotFoundError as exc:
                raise MigrationError(
                    "snapshot_corrupt", f"snapshot file missing: {raw_path}"
                ) from exc
            except OSError as exc:
                raise MigrationError(
                    "snapshot_corrupt", f"snapshot path is unreadable: {raw_path}: {exc}"
                ) from exc
            if stat.S_ISLNK(mode):
                raise MigrationError(
                    "snapshot_corrupt", f"snapshot path contains a symlink: {raw_path}"
                )
            final = index == len(rel.parts) - 1
            if final:
                if not stat.S_ISREG(mode) or not is_regular_non_symlink(source):
                    raise MigrationError(
                        "snapshot_corrupt", f"snapshot file is not a regular file: {raw_path}"
                    )
            elif not stat.S_ISDIR(mode):
                raise MigrationError(
                    "snapshot_corrupt", f"snapshot path component is not a directory: {raw_path}"
                )
        data = source.read_bytes()
        actual = sha256_bytes(data)
        if actual != item["sha256"] or len(data) != item["bytes"]:
            raise MigrationError("snapshot_corrupt", f"snapshot file digest mismatch: {item['snapshot_path']}")
        verified_files.append((item["snapshot_path"], data))
        file_checks.append({"source_id": item["source_id"], "sha256": actual, "bytes": len(data)})
    if restore_path is not None:
        parent = restore_path.parent
        parent.mkdir(parents=True, exist_ok=True)
        temp_root = pathlib.Path(tempfile.mkdtemp(prefix=f".{restore_path.name}-", dir=str(parent)))
        try:
            for rel_path, data in verified_files:
                target = temp_root / rel_path
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(data)
                os.chmod(target, 0o400)
                if sha256_bytes(target.read_bytes()) != sha256_bytes(data):
                    raise MigrationError("restore_failed", f"restored file digest mismatch: {rel_path}")
            manifest_target = temp_root / "manifest.json"
            manifest_target.write_bytes(manifest_bytes)
            os.chmod(manifest_target, 0o400)
            if restore_path.exists():
                restore_path.rmdir()
            os.replace(temp_root, restore_path)
        except BaseException:
            shutil.rmtree(temp_root, ignore_errors=True)
            raise
    return {
        "ok": True,
        "batch_id": manifest["batch_id"],
        "snapshot_digest": manifest["snapshot_digest"],
        "files_verified": len(file_checks),
        "restored_to": str(restore_path) if restore_path is not None else None,
        "counts": manifest.get("counts", {}),
    }


def check_source_drift(
    snapshot_dir: pathlib.Path | str,
    source_root: pathlib.Path | str,
) -> dict[str, Any]:
    """Re-snapshot in a throwaway directory and compare with the imported snapshot."""
    verify_snapshot(snapshot_dir)
    old = json.loads((pathlib.Path(snapshot_dir) / "manifest.json").read_text(encoding="utf-8"))
    with tempfile.TemporaryDirectory(prefix="m5b-drift-") as tmp:
        try:
            new = create_source_snapshot(
                source_root, pathlib.Path(tmp) / "snapshot",
                tenant_id=old["tenant_id"], global_scope_id=old["global_scope_id"],
            )
        except MigrationError as exc:
            return {
                "ok": False,
                "drift": True,
                "expected_batch_id": old.get("batch_id"),
                "current_batch_id": None,
                "error": exc.as_dict(),
            }
    changed: list[dict[str, Any]] = []
    old_files = {item["source_id"]: item for item in old["files"]}
    new_files = {item["source_id"]: item for item in new["files"]}
    for source_id in sorted(set(old_files) | set(new_files)):
        left = old_files.get(source_id)
        right = new_files.get(source_id)
        if left is None:
            changed.append({"source_id": source_id, "change": "added"})
        elif right is None:
            changed.append({"source_id": source_id, "change": "removed"})
        elif left["sha256"] != right["sha256"] or left["bytes"] != right["bytes"]:
            changed.append({
                "source_id": source_id,
                "change": "modified",
                "old_sha256": left["sha256"],
                "new_sha256": right["sha256"],
            })
    drift = old.get("snapshot_digest") != new.get("snapshot_digest") or bool(changed)
    return {
        "ok": not drift,
        "drift": drift,
        "expected_batch_id": old.get("batch_id"),
        "current_batch_id": new.get("batch_id"),
        "file_changes": changed,
    }
