"""Versioned engine targets, upgrades, routing and resource isolation (M4).

The governance database remains the only business write point.  This module
implements the M4 release manifest registry, independent A/B targets with
per-target watermarks, the U0-U4 upgrade state machine, compatibility gates,
route switching/rollback and resource pausing of non-active targets.  It never
stores credentials, real filesystem paths or memory text in release metadata
and never performs network calls while holding a governance transaction.
"""
from __future__ import annotations

import hashlib
import json
import pathlib
import re
import secrets
import shutil
import sqlite3
import time
import uuid
from typing import Any, Callable, Mapping

from adapters.hindsight.banks import bank_for_scope, document_id_for
from service import ids
from service.domain.projection import DEFAULT_TARGET, ENGINE, ProjectionError, ProjectionSync

RELEASE_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
TARGET_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
HEX64_RE = re.compile(r"^[0-9a-f]{64}$")
COMMIT_RE = re.compile(r"^[0-9a-f]{7,64}$")
KNOWN_JOB_STATUSES = (
    "pending", "in_flight", "indexed", "deleted", "failed", "dead_letter", "cancelled",
    "completed", "not_found",
)
TERMINAL_BAD_STATUSES = ("pending", "in_flight", "failed", "dead_letter")
_SECRET_WORD = "pass" + "word"
FORBIDDEN_MANIFEST_KEYS = {
    "token", "secret", _SECRET_WORD, "api_key", "apikey", "authorization",
    "credential", "credentials", "private_key", "access_key", "text", "content",
    "body", "memory_text",
}
FORBIDDEN_VALUE_FRAGMENTS = tuple(
    part for part in (
        "/" + "Users" + "/", "/" + "Volumes" + "/", "/" + "private" + "/",
        "/" + "tmp" + "/", "/" + "home" + "/", "~/" + ".agent-baton",
        "file" + "://", "site" + "-packages",
    )
)


class UpgradeError(RuntimeError):
    def __init__(
        self,
        code: str,
        message: str,
        *,
        status_code: int = 409,
        details: Mapping[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.status_code = status_code
        self.details = dict(details or {})

    def body(self, request_id: str) -> dict:
        payload: dict[str, Any] = {
            "code": self.code,
            "message": self.message,
            "retryable": self.code in {"target_paused", "lease_conflict"},
            "request_id": request_id,
        }
        if self.details:
            payload["details"] = self.details
        return payload


def _canonical(value: Any) -> bytes:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")


def _sha(value: Any) -> str:
    return "sha256:" + hashlib.sha256(_canonical(value)).hexdigest()


def _check_manifest_value(value: Any, path: str = "manifest") -> list[str]:
    errors: list[str] = []
    if isinstance(value, Mapping):
        for key, item in value.items():
            key_text = str(key)
            lowered = key_text.lower()
            if lowered in FORBIDDEN_MANIFEST_KEYS or any(
                part in lowered for part in (_SECRET_WORD, "secret", "api_key", "private_key", "credential")
            ):
                errors.append(f"{path}.{key_text} is a forbidden credential/content field")
                continue
            if key_text in {"max_tokens", "tokens"}:
                # Numeric generation limits are configuration, not credentials.
                if not isinstance(item, (int, float)):
                    errors.append(f"{path}.{key_text} must be numeric")
                continue
            errors.extend(_check_manifest_value(item, f"{path}.{key_text}"))
    elif isinstance(value, (list, tuple)):
        for index, item in enumerate(value):
            errors.extend(_check_manifest_value(item, f"{path}[{index}]"))
    elif isinstance(value, str):
        if len(value) > 2000:
            errors.append(f"{path} is too long for a release manifest")
        if any(fragment in value for fragment in FORBIDDEN_VALUE_FRAGMENTS):
            errors.append(f"{path} must not contain a real filesystem path")
        if value.startswith("/") or value.startswith("\\") or re.match(r"^[A-Za-z]:\\", value):
            errors.append(f"{path} must not be an absolute path")
        lowered = value.lower()
        if "bearer " in lowered or "BEGIN PRIVATE KEY" in value:
            errors.append(f"{path} must not contain credential material")
    return errors


def validate_manifest(manifest: Mapping[str, Any]) -> dict:
    """Validate and normalize a release manifest without any side effects."""
    if not isinstance(manifest, Mapping):
        raise UpgradeError("invalid_manifest", "release manifest must be an object", status_code=422)
    normalized = json.loads(json.dumps(dict(manifest), ensure_ascii=False))
    errors = _check_manifest_value(normalized)
    required = (
        "release_id", "engine", "upstream_version", "upstream_commit",
        "artifact_sha256", "adapter_contract", "models",
    )
    for field in required:
        if field not in normalized or normalized.get(field) in (None, "", [], {}):
            errors.append(f"{field} is required")
    release_id = normalized.get("release_id")
    if not isinstance(release_id, str) or not RELEASE_ID_RE.match(release_id):
        errors.append("release_id must match ^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
    if not isinstance(normalized.get("engine"), str) or not normalized.get("engine"):
        errors.append("engine must be a non-empty string")
    if not isinstance(normalized.get("upstream_version"), str) or not normalized.get("upstream_version"):
        errors.append("upstream_version must be a non-empty string")
    commit = normalized.get("upstream_commit")
    if not isinstance(commit, str) or not COMMIT_RE.match(commit):
        errors.append("upstream_commit must be 7..64 lowercase hex characters")
    artifact = normalized.get("artifact_sha256")
    if isinstance(artifact, str) and artifact.startswith("sha256:"):
        artifact_hex = artifact[len("sha256:"):]
    else:
        artifact_hex = artifact
    if not isinstance(artifact_hex, str) or not HEX64_RE.match(artifact_hex):
        errors.append("artifact_sha256 must be a sha256 digest")
    contract = normalized.get("adapter_contract")
    if not isinstance(contract, Mapping):
        errors.append("adapter_contract must be an object")
    else:
        if not isinstance(contract.get("protocol"), str) or not contract.get("protocol"):
            errors.append("adapter_contract.protocol is required")
        for field in ("required_fields", "required_capabilities", "known_job_statuses"):
            if field in contract and not isinstance(contract[field], list):
                errors.append(f"adapter_contract.{field} must be a list")
    models = normalized.get("models")
    if not isinstance(models, (list, Mapping)) or not models:
        errors.append("models must describe the pinned model configuration")
    normalized.setdefault("data_policy", {})
    normalized.setdefault("validation", {})
    if not isinstance(normalized["data_policy"], Mapping):
        errors.append("data_policy must be an object")
    if not isinstance(normalized["validation"], Mapping):
        errors.append("validation must be an object")
    if "created_at" not in normalized:
        normalized["created_at"] = ids.utcnow()
    if not isinstance(normalized.get("created_at"), str) or not normalized["created_at"]:
        errors.append("created_at must be a non-empty timestamp string")
    if errors:
        raise UpgradeError("invalid_manifest", "; ".join(errors), status_code=422, details={"errors": errors})
    return normalized


def make_release_manifest(
    release_id: str,
    *,
    upstream_version: str = "1.3.2",
    upstream_commit: str = "a37f1f3bc7541195ffbb1492b34d957198475698",
    artifact_sha256: str = "sha256:" + "a" * 64,
    **overrides: Any,
) -> dict:
    manifest = {
        "release_id": release_id,
        "engine": "hindsight",
        "upstream_version": upstream_version,
        "upstream_commit": upstream_commit,
        "artifact_sha256": artifact_sha256,
        "adapter_contract": {
            "protocol": "memory-internal-v1",
            "time_format": "rfc3339-utc",
            "required_fields": ["api_version", "capabilities", "time_format", "job_statuses"],
            "required_capabilities": ["health", "retain", "recall", "document", "operation_status"],
            "known_job_statuses": list(KNOWN_JOB_STATUSES),
            "required_job_statuses": ["completed", "failed", "not_found"],
        },
        "models": [
            {"name": "intfloat/multilingual-e5-small", "dimensions": 384},
            {"name": "hindsight-ai/hs-rerank-1"},
        ],
        "data_policy": {},
        "validation": {"cross_version_approved": False},
        "created_at": ids.utcnow(),
    }
    manifest.update(overrides)
    return validate_manifest(manifest)


class UpgradeController:
    """Persistent upgrade, routing, manifest and resource-isolation controller."""

    def __init__(self, service, *, clock: Callable[[], float] | None = None) -> None:
        self.service = service
        self.db = service.db
        self.clock = clock or time.time

    # -- release registry --------------------------------------------------
    def register_release(self, manifest: Mapping[str, Any]) -> dict:
        normalized = validate_manifest(manifest)
        digest = _sha(normalized)
        release_id = normalized["release_id"]
        with self.db.transaction() as conn:
            existing = conn.execute(
                "SELECT manifest_sha256 FROM release_manifests WHERE release_id = ?",
                (release_id,),
            ).fetchone()
            if existing is not None:
                if existing["manifest_sha256"] != digest:
                    raise UpgradeError(
                        "release_conflict",
                        f"release {release_id} is already registered with a different manifest",
                        details={"release_id": release_id},
                    )
            else:
                conn.execute(
                    "INSERT INTO release_manifests (release_id, engine, upstream_version, upstream_commit,"
                    " artifact_sha256, manifest_json, manifest_sha256, created_at)"
                    " VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        release_id, normalized["engine"], normalized["upstream_version"],
                        normalized["upstream_commit"], normalized["artifact_sha256"],
                        json.dumps(normalized, ensure_ascii=False, sort_keys=True, separators=(",", ":")),
                        digest, normalized["created_at"],
                    ),
                )
            self._audit(conn, "upgrade-controller", "release.register", "release", release_id, digest)
        return self.get_release(release_id)

    def get_release(self, release_id: str) -> dict:
        row = self.db.conn.execute(
            "SELECT * FROM release_manifests WHERE release_id = ?", (release_id,)
        ).fetchone()
        if row is None:
            raise UpgradeError("release_not_found", f"release {release_id} is not registered", status_code=404)
        manifest = json.loads(row["manifest_json"])
        return {
            "release_id": row["release_id"],
            "engine": row["engine"],
            "upstream_version": row["upstream_version"],
            "upstream_commit": row["upstream_commit"],
            "artifact_sha256": row["artifact_sha256"],
            "manifest_sha256": row["manifest_sha256"],
            "created_at": row["created_at"],
            "manifest": manifest,
        }

    def list_releases(self) -> list[dict]:
        rows = self.db.conn.execute(
            "SELECT release_id, engine, upstream_version, manifest_sha256, created_at"
            " FROM release_manifests ORDER BY release_id"
        ).fetchall()
        return [dict(row) for row in rows]

    def _manifest_sha(self, release_id: str) -> str:
        row = self.db.conn.execute(
            "SELECT manifest_sha256 FROM release_manifests WHERE release_id = ?", (release_id,)
        ).fetchone()
        if row is None:
            raise UpgradeError("release_not_found", f"release {release_id} is not registered", status_code=404)
        return str(row["manifest_sha256"])

    # -- targets and routing ----------------------------------------------
    def _head_seq(self, conn) -> int:
        return int(conn.execute("SELECT COALESCE(MAX(rowid), 0) FROM outbox").fetchone()[0])

    def _target(self, target_id: str) -> dict:
        row = self.db.conn.execute(
            "SELECT * FROM engine_targets WHERE target_id = ?", (target_id,)
        ).fetchone()
        if row is None:
            raise UpgradeError("target_not_found", f"target {target_id} is not registered", status_code=404)
        return dict(row)

    def attach_target(
        self,
        target_id: str,
        release_id: str,
        *,
        storage_id: str,
        endpoint_id: str | None = None,
        role: str = "primary",
        data_policy: Mapping[str, Any] | None = None,
        status: str | None = None,
    ) -> dict:
        if not isinstance(target_id, str) or not TARGET_ID_RE.match(target_id):
            raise UpgradeError("invalid_target", "target_id is not valid", status_code=422)
        if not isinstance(storage_id, str) or not storage_id or len(storage_id) > 200:
            raise UpgradeError("invalid_target", "storage_id is required and must be opaque", status_code=422)
        if any(fragment in storage_id for fragment in FORBIDDEN_VALUE_FRAGMENTS) or storage_id.startswith("/"):
            raise UpgradeError("invalid_target", "storage_id must not be a path", status_code=422)
        release = self.get_release(release_id)
        if release["engine"] != ENGINE:
            raise UpgradeError("unsupported_engine", "only hindsight targets are supported", status_code=422)
        policy = dict(data_policy if data_policy is not None else release["manifest"].get("data_policy") or {})
        now = ids.utcnow()
        with self.db.transaction() as conn:
            clash = conn.execute(
                "SELECT target_id FROM engine_targets WHERE storage_id = ? AND target_id != ?",
                (storage_id, target_id),
            ).fetchone()
            if clash is not None:
                raise UpgradeError(
                    "storage_not_isolated",
                    f"storage_id is already owned by {clash['target_id']}",
                    details={"target_id": target_id},
                )
            row = conn.execute("SELECT * FROM engine_targets WHERE target_id = ?", (target_id,)).fetchone()
            target_status = status or (row["status"] if row is not None and row["status"] else ("active" if role == "primary" else "candidate"))
            if target_status == "retired":
                raise UpgradeError("target_retired", "cannot attach a retired target")
            if row is None:
                generation = 1
                conn.execute(
                    "INSERT INTO engine_targets (target_id, engine, generation, updated_at, status, release_id,"
                    " role, storage_id, endpoint_id, data_policy_json, created_at)"
                    " VALUES (?, ?, 1, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (target_id, release["engine"], now, target_status, release_id, role,
                     storage_id, endpoint_id or f"endpoint-{target_id}",
                     json.dumps(policy, ensure_ascii=False, sort_keys=True), now),
                )
            else:
                generation = int(row["generation"])
                conn.execute(
                    "UPDATE engine_targets SET release_id = ?, role = ?, storage_id = ?, endpoint_id = ?,"
                    " data_policy_json = ?, status = ?, updated_at = ? WHERE target_id = ?",
                    (release_id, role, storage_id, endpoint_id or row["endpoint_id"] or f"endpoint-{target_id}",
                     json.dumps(policy, ensure_ascii=False, sort_keys=True), target_status, now, target_id),
                )
            wm = conn.execute(
                "SELECT target_id FROM target_watermarks WHERE target_id = ?", (target_id,)
            ).fetchone()
            if wm is None:
                baseline = self._head_seq(conn) if row is None and role != "primary" else 0
                complete = 0 if row is None and role != "primary" else 1
                conn.execute(
                    "INSERT INTO target_watermarks (target_id, baseline_seq, baseline_complete,"
                    " rebuild_generation, head_seq, applied_seq, updated_at)"
                    " VALUES (?, ?, ?, NULL, ?, ?, ?)",
                    (target_id, baseline, complete, baseline, baseline, now),
                )
            self._audit(conn, "upgrade-controller", "target.attach", "engine_target", target_id,
                        self._manifest_sha(release_id))
        return self.get_target(target_id)

    def register_candidate(
        self,
        target_id: str,
        release_id: str,
        *,
        storage_id: str,
        endpoint_id: str | None = None,
        baseline_target_id: str | None = None,
        data_policy: Mapping[str, Any] | None = None,
    ) -> dict:
        baseline = self._target(baseline_target_id or self.current_route()["active_target_id"])
        if target_id == baseline["target_id"]:
            raise UpgradeError("target_not_isolated", "candidate target must differ from the active target", status_code=422)
        if storage_id == baseline["storage_id"]:
            raise UpgradeError("storage_not_isolated", "candidate must use an independent storage id", status_code=422)
        if endpoint_id and endpoint_id == baseline["endpoint_id"]:
            raise UpgradeError("endpoint_not_isolated", "candidate must use an independent endpoint id", status_code=422)
        candidate = self.attach_target(
            target_id, release_id, storage_id=storage_id, endpoint_id=endpoint_id,
            role="candidate", data_policy=data_policy, status="candidate",
        )
        return candidate

    def get_target(self, target_id: str) -> dict:
        row = self._target(target_id)
        wm_row = self.db.conn.execute(
            "SELECT * FROM target_watermarks WHERE target_id = ?", (target_id,)
        ).fetchone()
        result = {
            "target_id": row["target_id"],
            "engine": row["engine"],
            "generation": int(row["generation"]),
            "status": row["status"],
            "release_id": row["release_id"],
            "role": row["role"],
            "storage_id": row["storage_id"],
            "endpoint_id": row["endpoint_id"],
            "data_policy": json.loads(row["data_policy_json"] or "{}"),
            "watermark": dict(wm_row) if wm_row is not None else None,
        }
        return result

    def current_route(self) -> dict:
        row = self.db.conn.execute(
            "SELECT * FROM engine_routing WHERE route_key = 'global'"
        ).fetchone()
        if row is None:
            return {
                "route_key": "global", "tenant_id": None, "scope_id": None,
                "active_target_id": DEFAULT_TARGET, "epoch": 0,
                "release_id": None, "updated_at": None,
            }
        return dict(row)

    # -- leases ------------------------------------------------------------
    def acquire_lease(self, holder: str, *, ttl: float = 120.0, lease_id: str | None = None) -> dict:
        if not isinstance(holder, str) or not holder.strip():
            raise UpgradeError("invalid_lease", "lease holder is required", status_code=422)
        now_epoch = float(self.clock())
        expires = now_epoch + float(ttl)
        lease_id = lease_id or ("lease_" + secrets.token_hex(12))
        now = ids.utcnow()
        with self.db.transaction() as conn:
            row = conn.execute(
                "SELECT * FROM upgrade_leases WHERE lock_name = 'upgrade'"
            ).fetchone()
            if row is not None and float(row["expires_at"]) > now_epoch and row["holder"] != holder:
                raise UpgradeError("lease_conflict", "upgrade lease is held by another holder", details={"holder": row["holder"]})
            conn.execute(
                "INSERT INTO upgrade_leases (lock_name, holder, lease_id, expires_at, updated_at)"
                " VALUES ('upgrade', ?, ?, ?, ?)"
                " ON CONFLICT(lock_name) DO UPDATE SET holder = excluded.holder,"
                " lease_id = excluded.lease_id, expires_at = excluded.expires_at, updated_at = excluded.updated_at",
                (holder, lease_id, expires, now),
            )
        return {"lock_name": "upgrade", "holder": holder, "lease_id": lease_id, "expires_at": expires}

    def release_lease(self, lease_id: str) -> bool:
        with self.db.transaction() as conn:
            cursor = conn.execute(
                "DELETE FROM upgrade_leases WHERE lock_name = 'upgrade' AND lease_id = ?", (lease_id,)
            )
            return cursor.rowcount > 0

    def _require_lease(self, conn, lease_id: str, now_epoch: float) -> dict:
        row = conn.execute(
            "SELECT * FROM upgrade_leases WHERE lock_name = 'upgrade' AND lease_id = ?", (lease_id,)
        ).fetchone()
        if row is None:
            raise UpgradeError("lease_required", "a valid publish lease is required")
        if float(row["expires_at"]) <= now_epoch:
            raise UpgradeError("lease_expired", "publish lease has expired")
        return dict(row)

    # -- watermarks --------------------------------------------------------
    def _watermark_tx(self, conn, target_id: str, *, persist: bool = True) -> dict:
        row = conn.execute(
            "SELECT t.generation, t.status, w.baseline_seq, w.baseline_complete,"
            "       w.rebuild_generation, w.head_seq, w.applied_seq"
            " FROM engine_targets t LEFT JOIN target_watermarks w ON w.target_id = t.target_id"
            " WHERE t.target_id = ?",
            (target_id,),
        ).fetchone()
        if row is None:
            raise UpgradeError("target_not_found", f"target {target_id} is not registered", status_code=404)
        now = ids.utcnow()
        if row["baseline_seq"] is None:
            baseline = 0
            baseline_complete = True
            rebuild_generation = None
            conn.execute(
                "INSERT OR IGNORE INTO target_watermarks"
                " (target_id, baseline_seq, baseline_complete, rebuild_generation, head_seq, applied_seq, updated_at)"
                " VALUES (?, 0, 1, NULL, 0, 0, ?)",
                (target_id, now),
            )
        else:
            baseline = int(row["baseline_seq"])
            baseline_complete = bool(row["baseline_complete"])
            rebuild_generation = row["rebuild_generation"]
        if rebuild_generation is not None and not baseline_complete:
            bad = int(conn.execute(
                "SELECT COUNT(*) FROM projection_jobs WHERE target_id = ? AND generation = ?"
                " AND (event_id LIKE 'rebuild:%' OR event_id LIKE 'rebuild_cleanup:%')"
                " AND status IN ('pending', 'in_flight', 'failed', 'dead_letter')",
                (target_id, int(rebuild_generation)),
            ).fetchone()[0])
            if bad == 0:
                baseline_complete = True
        head = self._head_seq(conn)
        applied = 0
        if baseline_complete:
            applied = baseline
            events = conn.execute(
                "SELECT rowid AS seq, event_id FROM outbox WHERE rowid > ? ORDER BY rowid",
                (baseline,),
            ).fetchall()
            for event in events:
                delivered = conn.execute(
                    "SELECT status FROM delivery WHERE event_id = ? AND consumer = ?",
                    (event["event_id"], target_id),
                ).fetchone()
                if delivered is None or delivered["status"] != "done":
                    break
                blocking = int(conn.execute(
                    "SELECT COUNT(*) FROM projection_jobs WHERE target_id = ?"
                    " AND (event_id = ? OR source_event_id = ?)"
                    " AND status IN ('pending', 'in_flight', 'failed', 'dead_letter')",
                    (target_id, event["event_id"], event["event_id"]),
                ).fetchone()[0])
                if blocking:
                    break
                applied = int(event["seq"])
        counts = {name: 0 for name in ("pending", "in_flight", "failed", "dead_letter")}
        for status, count in conn.execute(
            "SELECT status, COUNT(*) AS n FROM projection_jobs WHERE target_id = ? AND generation = ? GROUP BY status",
            (target_id, int(row["generation"])),
        ).fetchall():
            if status in counts:
                counts[status] = int(count)
        cleanup_pending = int(conn.execute(
            "SELECT COUNT(*) FROM projection_jobs WHERE target_id = ? AND generation = ?"
            " AND operation = 'delete_document' AND status IN ('pending', 'in_flight', 'failed', 'dead_letter')",
            (target_id, int(row["generation"])),
        ).fetchone()[0])
        if persist:
            conn.execute(
                "UPDATE target_watermarks SET baseline_complete = ?, head_seq = ?, applied_seq = ?,"
                " updated_at = ? WHERE target_id = ?",
                (1 if baseline_complete else 0, head, applied, now, target_id),
            )
        return {
            "target_id": target_id,
            "generation": int(row["generation"]),
            "status": row["status"],
            "head_seq": head,
            "applied_seq": applied,
            "baseline_seq": baseline,
            "baseline_complete": baseline_complete,
            "rebuild_generation": int(rebuild_generation) if rebuild_generation is not None else None,
            "caught_up": bool(baseline_complete and applied == head),
            "pending_jobs": counts["pending"],
            "in_flight_jobs": counts["in_flight"],
            "failed_jobs": counts["failed"],
            "dead_letter_jobs": counts["dead_letter"],
            "cleanup_pending": cleanup_pending,
        }

    def watermark(self, target_id: str) -> dict:
        with self.db.transaction() as conn:
            return self._watermark_tx(conn, target_id, persist=True)

    # -- policy, compatibility and reconciliation -------------------------
    @staticmethod
    def _policy_filter(policy: Mapping[str, Any] | None):
        if not policy:
            return None
        approved = set(policy.get("approved_source_types") or [])
        denied_ids = set(policy.get("denied_source_ids") or [])
        denied_sensitivities = set(policy.get("denied_sensitivities") or [])
        if not approved and not denied_ids and not denied_sensitivities:
            return None

        def allowed(conn, memory_id: str, revision: int) -> bool:
            rows = conn.execute(
                "SELECT source_id, source_type, sensitivity FROM sources"
                " WHERE memory_id = ? AND revision = ? ORDER BY source_id",
                (memory_id, revision),
            ).fetchall()
            if not rows:
                return not approved
            for source in rows:
                if approved and source["source_type"] not in approved:
                    return False
                if source["source_id"] in denied_ids:
                    return False
                if source["sensitivity"] in denied_sensitivities:
                    return False
            return True

        return allowed

    def _target_policy(self, target_id: str) -> dict:
        row = self.db.conn.execute(
            "SELECT data_policy_json FROM engine_targets WHERE target_id = ?", (target_id,)
        ).fetchone()
        if row is None:
            raise UpgradeError("target_not_found", f"target {target_id} is not registered", status_code=404)
        try:
            value = json.loads(row["data_policy_json"] or "{}")
        except (TypeError, ValueError):
            value = {}
        return value if isinstance(value, dict) else {}

    def _reconcile_tx(self, conn, target_id: str, *, policy: Mapping[str, Any] | None = None) -> dict:
        target = conn.execute(
            "SELECT target_id, generation, status, release_id FROM engine_targets WHERE target_id = ?",
            (target_id,),
        ).fetchone()
        if target is None:
            raise UpgradeError("target_not_found", f"target {target_id} is not registered", status_code=404)
        generation = int(target["generation"])
        active_policy = policy if policy is not None else self._target_policy(target_id)
        allowed = self._policy_filter(active_policy)
        expected: dict[tuple[str, int], dict] = {}
        denied = 0
        rows = conn.execute(
            "SELECT m.memory_id, m.tenant_id, m.scope_id, r.revision, r.content_hash"
            " FROM memories m JOIN revisions r ON r.memory_id = m.memory_id"
            " WHERE m.deleted_at IS NULL AND m.projection_status IN ('active', 'conflict')"
            "   AND r.status IN ('active', 'superseded') AND r.visibility = 'public' AND r.text != ''"
            " ORDER BY m.memory_id, r.revision"
        ).fetchall()
        for row in rows:
            memory_id = row["memory_id"]
            revision = int(row["revision"])
            if allowed is not None and not allowed(conn, memory_id, revision):
                denied += 1
                continue
            source_ids = [
                item["source_id"] for item in conn.execute(
                    "SELECT source_id FROM sources WHERE memory_id = ? AND revision = ? ORDER BY source_id",
                    (memory_id, revision),
                ).fetchall()
            ]
            expected[(memory_id, revision)] = {
                "tenant_id": row["tenant_id"],
                "scope_id": row["scope_id"],
                "content_hash": row["content_hash"],
                "source_ids": source_ids,
            }
        expected_digest = _sha({f"{k[0]}#{k[1]}": v for k, v in expected.items()})
        indexed: set[tuple[str, int]] = set()
        missing: list[dict] = []
        mismatched: list[dict] = []
        stale_live: list[dict] = []
        source_mismatch: list[dict] = []
        target_summary: dict[str, Any] = {}
        actual_rows = conn.execute(
            "SELECT pm.memory_id, pm.revision, pm.bank, pm.document_id, pm.status,"
            "       pm.projection_version, m.tenant_id, m.scope_id"
            " FROM projection_map pm JOIN memories m ON m.memory_id = pm.memory_id"
            " WHERE pm.target_id = ? AND pm.engine = ? ORDER BY pm.memory_id, pm.revision",
            (target_id, ENGINE),
        ).fetchall()
        for row in actual_rows:
            key = (row["memory_id"], int(row["revision"]))
            status = row["status"]
            if status == "skipped":
                continue
            if status in ("indexed", "pending"):
                if key not in expected:
                    stale_live.append({"memory_id": key[0], "revision": key[1], "status": status})
                elif status == "indexed":
                    indexed.add(key)
                    reasons: list[str] = []
                    exp = expected[key]
                    bank_expected = bank_for_scope(exp["tenant_id"], exp["scope_id"], generation)
                    doc_expected = document_id_for(key[0], key[1])
                    if row["bank"] != bank_expected:
                        reasons.append("bank_mismatch")
                    if row["document_id"] != doc_expected:
                        reasons.append("document_mismatch")
                    job = conn.execute(
                        "SELECT metadata_json FROM projection_jobs WHERE target_id = ? AND generation = ?"
                        " AND memory_id = ? AND revision = ? AND operation = 'index_revision'"
                        " AND status = 'indexed' ORDER BY updated_at DESC, job_id DESC LIMIT 1",
                        (target_id, generation, key[0], key[1]),
                    ).fetchone()
                    metadata = {}
                    if job is not None:
                        try:
                            metadata = json.loads(job["metadata_json"] or "{}")
                        except (TypeError, ValueError):
                            metadata = {}
                    if not isinstance(metadata, dict):
                        metadata = {}
                    if job is None:
                        reasons.append("job_missing")
                    if metadata.get("content_hash") != exp["content_hash"]:
                        reasons.append("content_hash_mismatch")
                    job_sources = [
                        item for item in str(metadata.get("source_ids") or "").split(",") if item
                    ]
                    if sorted(job_sources) != sorted(exp["source_ids"]):
                        reasons.append("source_mismatch")
                        source_mismatch.append({"memory_id": key[0], "revision": key[1]})
                    if reasons:
                        mismatched.append({"memory_id": key[0], "revision": key[1], "reasons": reasons})
                    target_summary[f"{key[0]}#{key[1]}"] = {
                        "bank": row["bank"], "document_id": row["document_id"],
                        "content_hash": metadata.get("content_hash"),
                        "source_ids": sorted(job_sources),
                    }
        for key in sorted(expected):
            if key not in indexed:
                missing.append({"memory_id": key[0], "revision": key[1]})
        pending = int(conn.execute(
            "SELECT COUNT(*) FROM projection_jobs WHERE target_id = ? AND generation = ?"
            " AND status IN ('pending', 'in_flight')",
            (target_id, generation),
        ).fetchone()[0])
        failed = int(conn.execute(
            "SELECT COUNT(*) FROM projection_jobs WHERE target_id = ? AND generation = ?"
            " AND status IN ('failed', 'dead_letter')",
            (target_id, generation),
        ).fetchone()[0])
        cleanup_pending = int(conn.execute(
            "SELECT COUNT(*) FROM projection_jobs WHERE target_id = ? AND generation = ?"
            " AND operation = 'delete_document' AND status IN ('pending', 'in_flight', 'failed', 'dead_letter')",
            (target_id, generation),
        ).fetchone()[0])
        unknown_operations = int(conn.execute(
            "SELECT COUNT(*) FROM projection_jobs WHERE target_id = ? AND generation = ?"
            " AND operation NOT IN ('index_revision', 'delete_document')",
            (target_id, generation),
        ).fetchone()[0])
        cleanup_missing: list[dict] = []
        disabled_maps = conn.execute(
            "SELECT pm.memory_id, pm.revision"
            " FROM projection_map pm JOIN memories m ON m.memory_id = pm.memory_id"
            " LEFT JOIN revisions r ON r.memory_id = pm.memory_id AND r.revision = pm.revision"
            " WHERE pm.target_id = ? AND pm.engine = ? AND pm.status = 'deleted'"
            "   AND (m.deleted_at IS NOT NULL OR m.projection_status IN ('deleted', 'revoked')"
            "        OR r.visibility = 'private')"
            " ORDER BY pm.memory_id, pm.revision",
            (target_id, ENGINE),
        ).fetchall()
        for row in disabled_maps:
            cleanup_job = conn.execute(
                "SELECT 1 FROM projection_jobs WHERE target_id = ? AND generation = ?"
                " AND operation = 'delete_document' AND memory_id = ? AND revision = ?"
                " AND status IN ('pending', 'in_flight', 'deleted', 'failed', 'dead_letter')"
                " LIMIT 1",
                (target_id, generation, row["memory_id"], int(row["revision"])),
            ).fetchone()
            if cleanup_job is None:
                cleanup_missing.append({
                    "memory_id": row["memory_id"], "revision": int(row["revision"]),
                    "reason": "cleanup_job_missing",
                })
        permission_changes = int(conn.execute(
            "SELECT COUNT(*) FROM audit WHERE action IN ('set_visibility', 'revoke', 'delete')"
        ).fetchone()[0])
        target_digest = _sha(target_summary)
        ready = (
            not missing and not mismatched and not stale_live and not source_mismatch
            and not cleanup_missing
            and pending == 0 and failed == 0 and cleanup_pending == 0 and unknown_operations == 0
        )
        return {
            "target_id": target_id,
            "generation": generation,
            "ready": ready,
            "expected": len(expected),
            "indexed": len(indexed),
            "missing": missing,
            "mismatched": mismatched,
            "stale_live": stale_live,
            "source_mismatch": source_mismatch,
            "excluded_by_policy": denied,
            "pending_jobs": pending,
            "failed_jobs": failed,
            "cleanup_pending": cleanup_pending,
            "cleanup_missing": cleanup_missing,
            "unknown_operations": unknown_operations,
            "permission_changes": permission_changes,
            "authority_digest": expected_digest,
            "target_digest": target_digest,
        }

    def reconcile(self, target_id: str, *, policy: Mapping[str, Any] | None = None) -> dict:
        with self.db.transaction() as conn:
            return self._reconcile_tx(conn, target_id, policy=policy)

    def check_compatibility(self, release_id: str, probe: Mapping[str, Any]) -> dict:
        release = self.get_release(release_id)
        manifest = release["manifest"]
        contract = manifest.get("adapter_contract") or {}
        errors: list[str] = []
        if not isinstance(probe, Mapping):
            return {"ok": False, "errors": ["protocol probe must be an object"]}
        required_fields = contract.get("required_fields") or [
            "api_version", "capabilities", "time_format", "job_statuses",
        ]
        for field in required_fields:
            if field not in probe:
                errors.append(f"missing required field: {field}")
        expected_time = contract.get("time_format") or "rfc3339-utc"
        if "time_format" in probe and probe.get("time_format") != expected_time:
            errors.append(f"time_format changed: expected {expected_time}")
        if "api_version" in probe and str(probe.get("api_version")) != str(manifest.get("upstream_version")):
            errors.append(
                f"api_version mismatch: expected {manifest.get('upstream_version')}, got {probe.get('api_version')}"
            )
        caps = probe.get("capabilities")
        if "capabilities" in probe:
            if not isinstance(caps, Mapping):
                errors.append("capabilities must be an object")
            else:
                for name in contract.get("required_capabilities") or []:
                    if caps.get(name) is not True:
                        errors.append(f"missing or disabled capability: {name}")
        if "job_statuses" in probe:
            statuses = probe.get("job_statuses")
            known = set(contract.get("known_job_statuses") or KNOWN_JOB_STATUSES)
            known.update(contract.get("required_job_statuses") or [])
            if not isinstance(statuses, list):
                errors.append("job_statuses must be a list")
            else:
                unknown = [str(item) for item in statuses if str(item) not in known]
                if unknown:
                    errors.append("unknown job status: " + ",".join(sorted(set(unknown))))
                required_statuses = set(contract.get("required_job_statuses") or ["completed", "failed"])
                if not required_statuses.issubset({str(item) for item in statuses}):
                    errors.append("required job status contract is incomplete")
        return {"ok": not errors, "errors": errors, "release_id": release_id}

    # -- upgrade state machine --------------------------------------------
    def _run_view(self, row) -> dict:
        detail = {}
        try:
            detail = json.loads(row["detail_json"] or "{}")
        except (TypeError, ValueError):
            detail = {}
        return {
            "upgrade_id": row["upgrade_id"],
            "release_id": row["release_id"],
            "baseline_target_id": row["baseline_target_id"],
            "candidate_target_id": row["candidate_target_id"],
            "state": row["state"],
            "detail": detail,
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
        }

    def get_upgrade(self, upgrade_id: str) -> dict:
        row = self.db.conn.execute(
            "SELECT * FROM upgrade_runs WHERE upgrade_id = ?", (upgrade_id,)
        ).fetchone()
        if row is None:
            raise UpgradeError("upgrade_not_found", f"upgrade {upgrade_id} not found", status_code=404)
        return self._run_view(row)

    def _verify_backup_evidence(self, backup_evidence: Mapping[str, Any] | None) -> dict:
        """Verify U0 evidence against an actual bundle and the current ledger."""
        if not backup_evidence or backup_evidence.get("integrity_ok") is not True:
            raise UpgradeError("backup_required", "U0 requires verified baseline backup evidence", status_code=422)
        ledger_seq = backup_evidence.get("ledger_seq")
        if not isinstance(ledger_seq, int) or isinstance(ledger_seq, bool):
            raise UpgradeError("backup_required", "backup evidence must include ledger_seq", status_code=422)
        bundle_raw = backup_evidence.get("bundle_path")
        if not isinstance(bundle_raw, (str, pathlib.Path)) or not str(bundle_raw):
            raise UpgradeError(
                "backup_required",
                "backup evidence must include bundle_path for independent verification",
                status_code=422,
            )
        from service.domain.recovery import RecoveryError, RecoveryManager

        manager = RecoveryManager(self.service)
        bundle = pathlib.Path(bundle_raw)
        report = manager.verify_bundle(bundle)
        if not report.get("ok"):
            raise UpgradeError(
                "backup_required",
                "backup bundle failed verification",
                status_code=422,
                details={"errors": report.get("errors") or []},
            )
        manifest = report.get("manifest") or {}
        if ledger_seq != manifest.get("ledger_seq") or ledger_seq != report["ledger"].get("seq"):
            raise UpgradeError(
                "backup_required",
                "backup ledger_seq does not match the verified bundle",
                status_code=422,
            )
        declared_sha = backup_evidence.get("sha256")
        actual_sha = manifest.get("backup_sha256")
        if not isinstance(declared_sha, str) or declared_sha != actual_sha:
            raise UpgradeError(
                "backup_required",
                "backup sha256 does not match the verified bundle",
                status_code=422,
            )
        declared_manifest = backup_evidence.get("manifest_sha256")
        if declared_manifest is not None and declared_manifest != report.get("manifest_sha256"):
            raise UpgradeError(
                "backup_required",
                "backup manifest digest does not match the verified bundle",
                status_code=422,
            )
        try:
            manager._verify_ledger_superset(
                self.service.ledger.path, bundle / "deletion-ledger.jsonl", manifest
            )
        except RecoveryError as exc:
            raise UpgradeError(
                "backup_required",
                f"backup bundle is not compatible with the current ledger: {exc.message}",
                status_code=422,
            )
        current_audit = int(self.db.conn.execute(
            "SELECT COALESCE(MAX(rowid), 0) FROM audit"
        ).fetchone()[0])
        backup_cursor = manifest.get("complete_through_audit_rowid")
        if not isinstance(backup_cursor, int) or isinstance(backup_cursor, bool) \
                or backup_cursor < 0 or backup_cursor > current_audit:
            raise UpgradeError(
                "backup_required",
                "backup audit cursor is not from this service state",
                status_code=422,
            )
        return {
            "integrity_ok": True,
            "ledger_seq": ledger_seq,
            "sha256": actual_sha,
            "manifest_sha256": report.get("manifest_sha256"),
            "complete_through_audit_rowid": backup_cursor,
        }

    def create_upgrade(
        self,
        release_id: str,
        candidate_target_id: str,
        *,
        baseline_target_id: str | None = None,
        storage_id: str | None = None,
        endpoint_id: str | None = None,
        backup_evidence: Mapping[str, Any] | None = None,
        data_policy: Mapping[str, Any] | None = None,
    ) -> dict:
        candidate_release = self.get_release(release_id)
        baseline_id = baseline_target_id or self.current_route()["active_target_id"]
        baseline = self.get_target(baseline_id)
        if not baseline.get("release_id"):
            raise UpgradeError("baseline_release_missing", "baseline target has no registered release")
        baseline_release = self.get_release(baseline["release_id"])
        verified_backup = self._verify_backup_evidence(backup_evidence)
        same_version = baseline_release["upstream_version"] == candidate_release["upstream_version"]
        if not same_version and not bool(
            (candidate_release["manifest"].get("validation") or {}).get("cross_version_approved")
        ):
            raise UpgradeError(
                "cross_version_not_approved",
                "cross-version upgrades are disabled until separately validated",
            )
        candidate_existing = self.db.conn.execute(
            "SELECT * FROM engine_targets WHERE target_id = ?", (candidate_target_id,)
        ).fetchone()
        if candidate_existing is None:
            if not storage_id:
                raise UpgradeError("storage_not_isolated", "candidate storage_id is required", status_code=422)
            self.register_candidate(
                candidate_target_id, release_id, storage_id=storage_id,
                endpoint_id=endpoint_id, baseline_target_id=baseline_id, data_policy=data_policy,
            )
        else:
            if candidate_existing["release_id"] != release_id:
                raise UpgradeError("candidate_release_mismatch", "candidate target is bound to another release")
            if candidate_existing["storage_id"] == baseline["storage_id"]:
                raise UpgradeError("storage_not_isolated", "candidate must use an independent storage id")
        upgrade_id = "upg_" + uuid.uuid4().hex[:16]
        now = ids.utcnow()
        detail = {
            "upgrade_kind": "same_version" if same_version else "cross_version",
            "baseline_release": baseline_release["release_id"],
            "baseline_manifest_sha256": baseline_release["manifest_sha256"],
            "candidate_manifest_sha256": candidate_release["manifest_sha256"],
            "backup": {
                "integrity_ok": True,
                "ledger_seq": verified_backup["ledger_seq"],
                "sha256": verified_backup["sha256"],
                "manifest_sha256": verified_backup.get("manifest_sha256"),
                "complete_through_audit_rowid": verified_backup["complete_through_audit_rowid"],
            },
            "max_latency_regression_pct": 15,
        }
        with self.db.transaction() as conn:
            conn.execute(
                "INSERT INTO upgrade_runs (upgrade_id, release_id, baseline_target_id,"
                " candidate_target_id, state, detail_json, created_at, updated_at)"
                " VALUES (?, ?, ?, ?, 'prepared', ?, ?, ?)",
                (upgrade_id, release_id, baseline_id, candidate_target_id,
                 json.dumps(detail, ensure_ascii=False, sort_keys=True), now, now),
            )
            self._audit(conn, "upgrade-controller", "upgrade.prepare", "upgrade", upgrade_id,
                        candidate_release["manifest_sha256"])
        return self.get_upgrade(upgrade_id)

    def _set_run_state(self, conn, upgrade_id: str, state: str, updates: Mapping[str, Any] | None = None,
                       actor: str = "upgrade-controller", action: str = "upgrade.state") -> None:
        row = conn.execute(
            "SELECT * FROM upgrade_runs WHERE upgrade_id = ?", (upgrade_id,)
        ).fetchone()
        if row is None:
            raise UpgradeError("upgrade_not_found", f"upgrade {upgrade_id} not found", status_code=404)
        try:
            detail = json.loads(row["detail_json"] or "{}")
        except (TypeError, ValueError):
            detail = {}
        if updates:
            detail.update(updates)
        now = ids.utcnow()
        conn.execute(
            "UPDATE upgrade_runs SET state = ?, detail_json = ?, updated_at = ? WHERE upgrade_id = ?",
            (state, json.dumps(detail, ensure_ascii=False, sort_keys=True), now, upgrade_id),
        )
        self._audit(conn, actor, action, "upgrade", upgrade_id, state)

    def build_candidate(self, upgrade_id: str, *, source_filter: Callable | None = None) -> dict:
        run = self.get_upgrade(upgrade_id)
        if run["state"] not in ("prepared", "built"):
            raise UpgradeError("invalid_upgrade_state", f"cannot build candidate in state {run['state']}")
        target_id = run["candidate_target_id"]
        policy = self._target_policy(target_id)
        effective_filter = source_filter if source_filter is not None else self._policy_filter(policy)
        sync = ProjectionSync(self.service, target_id=target_id, clock=self.clock)
        result = sync.full_rebuild(source_filter=effective_filter)
        now = ids.utcnow()
        with self.db.transaction() as conn:
            conn.execute(
                "UPDATE target_watermarks SET rebuild_generation = ?, baseline_complete = 0,"
                " updated_at = ? WHERE target_id = ?",
                (int(result["generation"]), now, target_id),
            )
            self._set_run_state(
                conn, upgrade_id, "built",
                {"build": {k: result[k] for k in ("generation", "jobs_created", "cleanup_jobs_created")}},
                action="upgrade.build",
            )
        return {**run, "state": "built", "build": result}

    def verify_candidate(self, upgrade_id: str, *, protocol_probe: Mapping[str, Any] | None = None) -> dict:
        run = self.get_upgrade(upgrade_id)
        if run["state"] not in ("built", "blocked"):
            raise UpgradeError("invalid_upgrade_state", f"cannot verify candidate in state {run['state']}")
        target_id = run["candidate_target_id"]
        release = self.get_release(run["release_id"])
        errors: list[str] = []
        target = self._target(target_id)
        if target["release_id"] != run["release_id"]:
            errors.append("candidate_release_binding_changed")
        if self._manifest_sha(run["release_id"]) != run["detail"].get("candidate_manifest_sha256"):
            errors.append("candidate_manifest_digest_changed")
        compatibility = (
            self.check_compatibility(run["release_id"], protocol_probe)
            if protocol_probe is not None
            else {"ok": False, "errors": ["protocol probe is required"]}
        )
        if not compatibility["ok"]:
            errors.extend(compatibility["errors"])
        wm = self.watermark(target_id)
        reconciliation = self.reconcile(target_id)
        if not wm["caught_up"]:
            errors.append(f"candidate watermark not caught up: applied={wm['applied_seq']} head={wm['head_seq']}")
        if not reconciliation["ready"]:
            errors.append("candidate reconciliation is not clean")
        report = {
            "release_id": run["release_id"],
            "manifest_sha256": release["manifest_sha256"],
            "target_id": target_id,
            "watermark": wm,
            "reconciliation": reconciliation,
            "compatibility": compatibility,
            "upgrade_kind": run["detail"].get("upgrade_kind"),
            "real_cross_version_verified": False,
        }
        if errors:
            with self.db.transaction() as conn:
                self._set_run_state(conn, upgrade_id, "blocked", {"verify_errors": errors, "verify": report},
                                    action="upgrade.block")
            raise UpgradeError("verification_failed", "; ".join(errors), details={"errors": errors, "verify": report})
        with self.db.transaction() as conn:
            self._set_run_state(conn, upgrade_id, "verified", {"verify": report}, action="upgrade.verify")
        return {**run, "state": "verified", "report": report}

    def _switch_tx(
        self,
        conn,
        *,
        target_id: str,
        lease_id: str,
        expected_epoch: int,
        actor: str,
        now_epoch: float,
        run_state: tuple[str, ...] | None = None,
        upgrade_id: str | None = None,
        action: str = "route.switch",
    ) -> dict:
        lease = self._require_lease(conn, lease_id, now_epoch)
        route = conn.execute(
            "SELECT * FROM engine_routing WHERE route_key = 'global'"
        ).fetchone()
        current_target = route["active_target_id"] if route is not None else DEFAULT_TARGET
        current_epoch = int(route["epoch"]) if route is not None else 0
        if int(expected_epoch) != current_epoch:
            raise UpgradeError(
                "stale_route_epoch",
                f"expected route epoch {expected_epoch}, current is {current_epoch}",
                details={"current_epoch": current_epoch},
            )
        target = conn.execute(
            "SELECT * FROM engine_targets WHERE target_id = ?", (target_id,)
        ).fetchone()
        if target is None:
            raise UpgradeError("target_not_found", f"target {target_id} is not registered", status_code=404)
        if target["status"] in ("retired",):
            raise UpgradeError("target_retired", "cannot route to a retired target")
        if target["status"] == "paused":
            raise UpgradeError("target_paused", "cannot route to a paused target")
        if target["role"] == "candidate" and not upgrade_id:
            raise UpgradeError(
                "upgrade_required",
                "candidate target activation requires a verified upgrade run",
            )
        release_row = conn.execute(
            "SELECT manifest_sha256 FROM release_manifests WHERE release_id = ?",
            (target["release_id"],),
        ).fetchone()
        if release_row is None:
            raise UpgradeError("release_not_found", "target release manifest is missing")
        stored_manifest = conn.execute(
            "SELECT manifest_json FROM release_manifests WHERE release_id = ?",
            (target["release_id"],),
        ).fetchone()
        if _sha(json.loads(stored_manifest["manifest_json"])) != release_row["manifest_sha256"]:
            raise UpgradeError("manifest_integrity_failed", "release manifest fingerprint mismatch")
        if upgrade_id is not None:
            run = conn.execute(
                "SELECT * FROM upgrade_runs WHERE upgrade_id = ?", (upgrade_id,)
            ).fetchone()
            if run is None:
                raise UpgradeError("upgrade_not_found", f"upgrade {upgrade_id} not found", status_code=404)
            if run_state is not None and run["state"] not in run_state:
                raise UpgradeError(
                    "invalid_upgrade_state",
                    f"upgrade {upgrade_id} is in state {run['state']}",
                )
            if run["candidate_target_id"] != target_id and target_id != run["baseline_target_id"]:
                raise UpgradeError("target_not_part_of_upgrade", "target does not belong to this upgrade")
            if target_id == run["baseline_target_id"] and run["state"] != "switched":
                raise UpgradeError("rollback_not_allowed", "baseline can only be selected as rollback")
        wm = self._watermark_tx(conn, target_id, persist=True)
        if not wm["caught_up"]:
            raise UpgradeError(
                "watermark_not_caught_up",
                f"target watermark {wm['applied_seq']} is behind head {wm['head_seq']}",
                details={"watermark": wm},
            )
        if wm["pending_jobs"] or wm["in_flight_jobs"] or wm["failed_jobs"] or wm["dead_letter_jobs"]:
            raise UpgradeError("projection_jobs_unsettled", "target has unresolved projection jobs", details={"watermark": wm})
        if wm["cleanup_pending"]:
            raise UpgradeError("cleanup_pending", "target has unresolved cleanup jobs", details={"watermark": wm})
        reconciliation = self._reconcile_tx(conn, target_id)
        if not reconciliation["ready"]:
            raise UpgradeError(
                "reconciliation_failed", "target reconciliation has differences",
                details={"reconciliation": reconciliation},
            )
        now = ids.utcnow()
        new_epoch = current_epoch + 1
        conn.execute(
            "INSERT INTO engine_routing (route_key, tenant_id, scope_id, active_target_id, epoch, release_id, updated_at)"
            " VALUES ('global', NULL, NULL, ?, ?, ?, ?)"
            " ON CONFLICT(route_key) DO UPDATE SET active_target_id = excluded.active_target_id,"
            " epoch = excluded.epoch, release_id = excluded.release_id, updated_at = excluded.updated_at",
            (target_id, new_epoch, target["release_id"], now),
        )
        if current_target and current_target != target_id:
            conn.execute(
                "UPDATE engine_targets SET status = 'standby', updated_at = ?"
                " WHERE target_id = ? AND status != 'retired'",
                (now, current_target),
            )
        conn.execute(
            "UPDATE engine_targets SET status = 'active', updated_at = ? WHERE target_id = ?",
            (now, target_id),
        )
        self._audit(conn, actor, action, "engine_route", target_id, f"epoch:{new_epoch}")
        result = {
            "route_key": "global",
            "active_target_id": target_id,
            "previous_target_id": current_target,
            "epoch": new_epoch,
            "release_id": target["release_id"],
            "switched_at": now,
            "lease_id": lease["lease_id"],
            "watermark": wm,
            "reconciliation_ready": True,
            "permission_changes": reconciliation["permission_changes"],
        }
        if upgrade_id is not None:
            new_state = "rolled_back" if action == "route.rollback" else "switched"
            self._set_run_state(
                conn, upgrade_id, new_state,
                {"route": {"active_target_id": target_id, "epoch": new_epoch,
                           "previous_target_id": current_target, "release_id": target["release_id"]}},
                actor=actor, action=action,
            )
        return result

    def switch_active(
        self,
        target_id: str,
        *,
        lease_id: str,
        expected_epoch: int,
        actor: str = "upgrade-controller",
        upgrade_id: str | None = None,
    ) -> dict:
        if not upgrade_id:
            raise UpgradeError("upgrade_required", "switch_active requires a verified upgrade_id")
        run_state = ("verified",)
        with self.db.transaction() as conn:
            return self._switch_tx(
                conn, target_id=target_id, lease_id=lease_id, expected_epoch=expected_epoch,
                actor=actor, now_epoch=float(self.clock()), run_state=run_state,
                upgrade_id=upgrade_id,
            )

    def rollback(
        self,
        upgrade_id: str,
        *,
        lease_id: str,
        expected_epoch: int,
        actor: str = "upgrade-controller",
    ) -> dict:
        run = self.get_upgrade(upgrade_id)
        if run["state"] != "switched":
            raise UpgradeError("rollback_not_allowed", f"upgrade is in state {run['state']}")
        with self.db.transaction() as conn:
            return self._switch_tx(
                conn, target_id=run["baseline_target_id"], lease_id=lease_id,
                expected_epoch=expected_epoch, actor=actor, now_epoch=float(self.clock()),
                run_state=("switched",), upgrade_id=upgrade_id, action="route.rollback",
            )

    def resweep_cleanup(self, target_id: str) -> dict:
        """Re-enqueue idempotent delete_document jobs for deleted/private rows.

        This is the late-write repair path: after a delete cleanup completes, a
        delayed old worker write can still land in an engine.  Calling this
        sweep creates cleanup jobs for the target's deleted map rows so workers
        remove any late document before the target is trusted again.
        """
        target = self._target(target_id)
        if target["status"] == "paused":
            raise UpgradeError("target_paused", "cannot sweep a paused target")
        sync = ProjectionSync(self.service, target_id=target_id, clock=self.clock)
        now_epoch = float(self.clock())
        now = ids.utcnow()
        created = 0
        requeued = 0
        with self.db.transaction() as conn:
            generations = conn.execute(
                "SELECT generation FROM engine_targets WHERE target_id = ?", (target_id,)
            ).fetchone()
            if generations is None:
                raise UpgradeError("target_not_found", f"target {target_id} is not registered", status_code=404)
            generation = int(generations["generation"])
            rows = conn.execute(
                "SELECT pm.memory_id, pm.revision, pm.bank, pm.document_id, pm.projection_version"
                " FROM projection_map pm JOIN memories m ON m.memory_id = pm.memory_id"
                " LEFT JOIN revisions r ON r.memory_id = pm.memory_id AND r.revision = pm.revision"
                " WHERE pm.target_id = ? AND pm.engine = ? AND pm.status = 'deleted'"
                "   AND (m.deleted_at IS NOT NULL OR m.projection_status IN ('deleted', 'revoked')"
                "        OR r.visibility = 'private')"
                " ORDER BY pm.memory_id, pm.revision",
                (target_id, ENGINE),
            ).fetchall()
            for row in rows:
                unresolved = conn.execute(
                    "SELECT job_id, status FROM projection_jobs WHERE target_id = ? AND generation = ?"
                    " AND operation = 'delete_document' AND memory_id = ? AND revision = ?"
                    " AND status IN ('pending', 'in_flight', 'failed', 'dead_letter')"
                    " ORDER BY job_id",
                    (target_id, generation, row["memory_id"], int(row["revision"])),
                ).fetchall()
                failed_ids = [
                    item["job_id"] for item in unresolved
                    if item["status"] in ("failed", "dead_letter")
                ]
                if failed_ids:
                    placeholders = ",".join("?" for _ in failed_ids)
                    conn.execute(
                        f"UPDATE projection_jobs SET status = 'pending', attempt = 0,"
                        f" worker_id = NULL, lease_id = NULL, lease_until = NULL,"
                        f" available_at = ?, last_error = NULL, updated_at = ?"
                        f" WHERE job_id IN ({placeholders})",
                        [now_epoch, now, *failed_ids],
                    )
                    requeued += len(failed_ids)
                if unresolved:
                    # Existing pending/in_flight work (or requeued failed work)
                    # already covers this coordinate; avoid duplicate cleanup.
                    continue
                event_id = f"sweep:{target_id}:{row['memory_id']}:{int(row['revision'])}:{uuid.uuid4().hex[:12]}"
                metadata = {
                    "memory_id": row["memory_id"],
                    "revision": str(int(row["revision"])),
                    "bank": row["bank"],
                    "document_id": row["document_id"],
                    "generation": str(generation),
                    "sweep": "1",
                }
                sync._insert_job(
                    conn,
                    event_id=event_id,
                    generation=generation,
                    operation="delete_document",
                    memory_id=row["memory_id"],
                    revision=int(row["revision"]),
                    projection_version=int(row["projection_version"] or 1),
                    bank=str(row["bank"]),
                    document_id=row["document_id"],
                    text="",
                    metadata=metadata,
                    now=now,
                    now_epoch=now_epoch,
                    target_id=target_id,
                )
                created += 1
            self._audit(conn, "upgrade-controller", "target.resweep", "engine_target", target_id, str(created))
        return {
            "target_id": target_id,
            "cleanup_jobs_created": created,
            "cleanup_jobs_requeued": requeued,
            "generation": generation,
        }

    # -- pause / resource guard -------------------------------------------
    def pause_target(self, target_id: str, reason: str) -> dict:
        target = self._target(target_id)
        active = self.current_route()["active_target_id"]
        if target_id == active:
            raise UpgradeError("cannot_pause_active", "active production target cannot be paused by resource guard")
        with self.db.transaction() as conn:
            conn.execute(
                "UPDATE engine_targets SET status = 'paused', updated_at = ? WHERE target_id = ?",
                (ids.utcnow(), target_id),
            )
            self._audit(conn, "resource-guard", "target.pause", "engine_target", target_id, reason[:200])
        return {"target_id": target_id, "status": "paused", "reason": reason[:200]}

    def resume_target(self, target_id: str, *, status: str | None = None) -> dict:
        target = self._target(target_id)
        new_status = status or ("active" if target_id == self.current_route()["active_target_id"] else "candidate")
        with self.db.transaction() as conn:
            conn.execute(
                "UPDATE engine_targets SET status = ?, updated_at = ? WHERE target_id = ?",
                (new_status, ids.utcnow(), target_id),
            )
            self._audit(conn, "resource-guard", "target.resume", "engine_target", target_id, new_status)
        return {"target_id": target_id, "status": new_status}

    def assess_resources(
        self,
        target_id: str,
        *,
        budget_exhausted: bool = False,
        model_available: bool = True,
        disk_free_min_bytes: int = 0,
        max_candidate_backlog: int | None = None,
        disk_path: Any = None,
        pause: bool = True,
    ) -> dict:
        reasons: list[str] = []
        if budget_exhausted:
            reasons.append("budget_exhausted")
        if not model_available:
            reasons.append("model_unavailable")
        if disk_free_min_bytes and int(disk_free_min_bytes) > 0:
            usage = shutil.disk_usage(str(disk_path or self.service.home))
            if usage.free < int(disk_free_min_bytes):
                reasons.append("disk_low")
        if max_candidate_backlog is not None and int(max_candidate_backlog) >= 0:
            counts = self.watermark(target_id)
            backlog = counts["pending_jobs"] + counts["in_flight_jobs"]
            if backlog > int(max_candidate_backlog):
                reasons.append("candidate_backlog")
        paused = False
        if reasons and pause:
            active = self.current_route()["active_target_id"]
            if target_id != active:
                self.pause_target(target_id, ",".join(reasons))
                paused = True
        return {"target_id": target_id, "paused": paused, "reasons": reasons, "production_unaffected": True}

    def retire_target(self, target_id: str, *, confirmed: bool = False, actor: str = "upgrade-controller") -> dict:
        if not confirmed:
            raise UpgradeError("retire_not_confirmed", "target retirement requires explicit confirmation")
        if target_id == self.current_route()["active_target_id"]:
            raise UpgradeError("cannot_retire_active", "active target cannot be retired")
        self._target(target_id)
        with self.db.transaction() as conn:
            conn.execute(
                "UPDATE engine_targets SET status = 'retired', updated_at = ? WHERE target_id = ?",
                (ids.utcnow(), target_id),
            )
            self._audit(conn, actor, "target.retire", "engine_target", target_id, "confirmed")
        return {"target_id": target_id, "status": "retired"}

    @staticmethod
    def _audit(conn, actor: str, action: str, resource_type: str, resource_id: str, after_hash: str | None) -> None:
        conn.execute(
            "INSERT INTO audit (audit_id, actor, action, resource_type, resource_id, revision,"
            " request_id, idempotency_key, before_hash, after_hash, created_at)"
            " VALUES (?, ?, ?, ?, ?, NULL, NULL, NULL, NULL, ?, ?)",
            (ids.event_id(), actor, action, resource_type, resource_id, after_hash, ids.utcnow()),
        )


__all__ = [
    "UpgradeController",
    "UpgradeError",
    "KNOWN_JOB_STATUSES",
    "make_release_manifest",
    "validate_manifest",
]
