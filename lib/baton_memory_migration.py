"""Explicit, host-bound memory scope aliases. Event history is never rewritten."""
from __future__ import annotations

import contextlib
import errno
import hashlib
import json
import os
import pathlib
import re
import stat
import subprocess
import uuid

NAME = "memory-scopes.json"
MAX_METADATA = 256 * 1024
SCOPE_ID_RE = re.compile(r"proj_[0-9a-f]{24}\Z")


def _git_output(path, args, env):
    try:
        result = subprocess.run(
            ["git", "-C", str(path), *args],
            capture_output=True, text=True, timeout=2, env=env,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    return result.stdout if result.returncode == 0 else None


def _git_path(path, option, env):
    out = _git_output(path, ["rev-parse", "--path-format=absolute", option], env)
    if out is None:
        out = _git_output(path, ["rev-parse", option], env)
    if out is None:
        return None
    value = out.strip()
    if not value:
        return None
    candidate = pathlib.Path(value).expanduser()
    if not candidate.is_absolute():
        candidate = path / candidate
    try:
        return candidate.resolve()
    except (OSError, RuntimeError):
        return None


def _valid_worktree(candidate, env):
    top = _git_output(candidate, ["rev-parse", "--show-toplevel"], env)
    if top is None:
        return None
    try:
        root = pathlib.Path(top.strip()).resolve()
    except (OSError, RuntimeError):
        return None
    return candidate if root == candidate else None


def _main_worktree(path, env):
    out = _git_output(path, ["worktree", "list", "--porcelain"], env)
    if out is None:
        return None
    first = []
    for line in out.splitlines():
        if not line:
            break
        first.append(line)
    if "bare" in first:
        return None
    prefix = "worktree "
    for line in first:
        if not line.startswith(prefix):
            continue
        try:
            candidate = pathlib.Path(line[len(prefix):]).expanduser().resolve()
        except (OSError, RuntimeError):
            return None
        resolved = _valid_worktree(candidate, env) if candidate.is_dir() else None
        if resolved is not None:
            return resolved if resolved != path else None
        # A submodule's main git dir records its working tree as core.worktree.
        config = candidate / "config"
        if config.is_file():
            configured = _git_output(
                candidate, ["config", "--file", str(config), "--get", "core.worktree"], env)
            if configured and configured.strip():
                worktree = pathlib.Path(configured.strip()).expanduser()
                if not worktree.is_absolute():
                    worktree = candidate / worktree
                try:
                    worktree = worktree.resolve()
                except (OSError, RuntimeError):
                    continue
                valid = _valid_worktree(worktree, env) if worktree.is_dir() else None
                if valid is not None:
                    return valid if valid != path else None
        return None
    return None


def repository_root(project):
    """Return the main repository root for memory scope identity.

    Linked worktrees (including herdr/Orca worktrees) have their own working
    tree and a ``.git`` file pointing back to the shared repository.  Their
    git dir differs from their git common dir; the main working tree is the
    first ``git worktree list --porcelain`` entry (or its configured
    ``core.worktree`` for submodules).  Submodules keep their own identity
    because their git dir equals their common dir.  A plain forged ``.git``
    file pointing at another repository also has equal git and common dirs
    and resolves to its own working tree, never to the target repository.
    A ``--separate-git-dir`` main checkout resolves to its working tree, while
    its linked worktrees fall back to themselves because Git does not record
    that main working tree in their metadata; bare-repository worktrees keep
    their own working tree root rather than the bare storage path.
    """
    path = pathlib.Path(project).expanduser().resolve()
    dotgit = path / ".git"
    if dotgit.is_dir() or not dotgit.is_file():
        return path
    env = dict(os.environ)
    for name in ("GIT_DIR", "GIT_WORK_TREE", "GIT_COMMON_DIR"):
        env.pop(name, None)
    git_dir = _git_path(path, "--git-dir", env)
    common = _git_path(path, "--git-common-dir", env)
    if git_dir is None or common is None or git_dir == common:
        return path
    main = _main_worktree(path, env)
    return main if main is not None else path


def _scope(value):
    if (not isinstance(value, str) or not os.path.isabs(value) or value == "/"
            or str(pathlib.PurePath(value)) != value
            or ".." in pathlib.PurePath(value).parts or "\x00" in value):
        raise ValueError("memory scope must be an exact absolute non-root path")
    return value


def _source_conflicts(scope, project):
    # An existing spelling is safe only when it is literally the same root,
    # not a different repository with the same name or remote.
    try:
        return os.path.lexists(scope) and pathlib.Path(scope).resolve() != project
    except (OSError, RuntimeError):
        return True


@contextlib.contextmanager
def _directory(project):
    try:
        fd = os.open(project / ".agent-baton", os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    except OSError as exc:
        if exc.errno in (errno.ELOOP, errno.ENOTDIR):
            raise ValueError("unsafe memory scope directory") from exc
        raise
    try:
        yield fd
    finally:
        os.close(fd)


def _read(fd, name, maximum=None, errors="strict"):
    try:
        file_fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=fd)
    except OSError as exc:
        if exc.errno in (errno.ELOOP, errno.ENOTDIR):
            raise ValueError("unsafe memory scope file") from exc
        raise
    try:
        info = os.fstat(file_fd)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise ValueError("memory scope file must be a regular single-link file")
        if maximum is not None and info.st_size > maximum:
            raise ValueError("memory scope metadata too large")
        with os.fdopen(file_fd, "r", encoding="utf-8", errors=errors) as stream:
            file_fd = None
            text = stream.read() if maximum is None else stream.read(maximum + 1)
        if maximum is not None and len(text.encode("utf-8")) > maximum:
            raise ValueError("memory scope metadata too large")
        return text
    finally:
        if file_fd is not None:
            os.close(file_fd)


def _metadata_data(fd, project):
    try:
        return json.loads(_read(fd, NAME, MAX_METADATA))
    except FileNotFoundError:
        return {"version": 1, "project": str(project), "old_projects": []}


def _validate_metadata(data, host, project):
    if (not isinstance(data, dict) or data.get("version") != 1
            or data.get("project") != str(host)
            or not isinstance(data.get("old_projects"), list)
            or len(data["old_projects"]) > 1024):
        raise ValueError("invalid or wrong-host memory scope metadata")
    scope_id = data.get("scope_id")
    if scope_id is not None and (not isinstance(scope_id, str) or not SCOPE_ID_RE.fullmatch(scope_id)):
        raise ValueError("invalid memory scope id metadata")
    old = data["old_projects"]
    for scope in old:
        _scope(scope)
        if scope == str(host) or _source_conflicts(scope, project):
            raise ValueError("memory scope source exists or equals current project; review required")
    if len(set(old)) != len(old):
        raise ValueError("duplicate memory scope aliases")
    return data


def _metadata(fd, project):
    # Reads remain strictly bound to the literal current host, even after a move.
    return _validate_metadata(_metadata_data(fd, project), project, project)


def _migration_metadata(fd, project):
    """Validate a prior host only for an explicit migration, never for reads."""
    data = _metadata_data(fd, project)
    if not isinstance(data, dict):
        raise ValueError("invalid memory scope metadata")
    host = pathlib.Path(_scope(data.get("project")))
    # Validate every prior alias before discarding any. Existing source spellings
    # must resolve to this root; a self-alias of the recorded host is invalid.
    _validate_metadata(data, host, project)
    if host != project and _source_conflicts(str(host), project):
        raise ValueError("memory scope recorded host still exists elsewhere; refusing rehosting")
    return data


def _events(text):
    result = []
    for number, line in enumerate(text.split("\n"), 1):
        if not line.strip():
            continue
        try:
            event = json.loads(line)
            if isinstance(event, dict):
                result.append(event)
        except json.JSONDecodeError:
            result.append({"_malformed": number})
    return result


def project_events(store, project, *, strict=False):
    """Read aliases and events together. Never retry without a failed alias:
    its newer private/retired revision may be hiding a current-path public one.
    """
    path = project / ".agent-baton" / "events.jsonl"
    if not strict and not os.path.lexists(path.parent / NAME):
        return store.read_jsonl(path)
    try:
        if strict:
            try:
                path.parent.lstat()
            except FileNotFoundError:
                return []  # A new Git project need not have BATON state yet.
        with _directory(project) as fd:
            data = _metadata(fd, project)
            events = store.read_jsonl(path, strict=strict, dir_fd=fd)
        aliases = set(data["old_projects"])
        return [dict(e, original_project=e["project"], project=str(project))
                if e.get("kind") == "memory" and e.get("project") in aliases else e
                for e in events]
    except (OSError, ValueError):
        if strict:
            raise
        return []


def problems(store, project):
    from baton_memory_port import service_mode
    path = project / ".agent-baton" / "events.jsonl"
    if not path.exists() and not os.path.lexists(path.parent / NAME):
        return []
    errors = []
    aliases = set()
    if os.path.lexists(path.parent / NAME):
        try:
            with _directory(project) as fd:
                aliases = set(_metadata(fd, project)["old_projects"])
                if not service_mode():
                    # A service project keeps its memory truth in the service and
                    # need not have a legacy event log; requiring one would report
                    # every healthy project as broken.
                    _read(fd, "events.jsonl", errors="replace")
        except (OSError, ValueError) as exc:
            errors.append(f"invalid memory scope metadata: {project}: {exc}")
    scopes = {e.get("project") for e in store.read_jsonl(path)
              if e.get("kind") == "memory" and isinstance(e.get("project"), str)}
    for scope in sorted(scopes - aliases - {str(project)}):
        errors.append(f"unmapped memory scope: {project}: {scope}; use migrate-memory --from explicitly")
    return errors


def warnings(store, project):
    """Advisory diagnostics that must never make doctor exit non-zero.

    A moved project keeps an alias in ``memory-scopes.json``, but production
    grants are built from the *current* project scope ids, so the alias is
    normally not authorized.  Reads skip it (correctly), which means the old
    scope's memory stops appearing without an error.  That is the steady
    state, not a fault: doctor's non-zero exit is treated as a failure by the
    launchd job, so this is reported as a warning instead.
    """
    path = project / ".agent-baton" / NAME
    if not os.path.lexists(path):
        return []
    notes = []
    try:
        aliases = project_aliases(project)
    except (OSError, ValueError):
        return []  # `problems()` already reports unusable metadata.
    if not aliases:
        return []
    try:
        from baton_memory_port import make_port
        port = make_port(store, context=False)
    except Exception:
        return []  # Service not configured or unreachable; nothing to compare.
    if port.allowed_scope_ids is None:
        return []
    for alias in sorted(aliases):
        scope_id = project_scope_id(pathlib.Path(alias))
        if scope_id not in port.allowed_scope_ids:
            notes.append(f"unauthorized memory scope alias: {project}: {alias} ({scope_id}); "
                         "reads skip it until the identity is granted the scope")
    return notes


def _write(fd, data):
    text = json.dumps(data, ensure_ascii=False, indent=2) + "\n"
    if len(text.encode("utf-8")) > MAX_METADATA:
        raise ValueError("memory scope metadata too large")
    name = ".memory-scopes-" + uuid.uuid4().hex + ".tmp"
    temp_fd = os.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=fd)
    try:
        with os.fdopen(temp_fd, "w", encoding="utf-8") as stream:
            stream.write(text)
            stream.flush()
            os.fsync(stream.fileno())
        try:
            os.replace(name, NAME, src_dir_fd=fd, dst_dir_fd=fd)
            os.fsync(fd)
        except OSError as exc:
            # Publication is the commit point. A later durability error must
            # not claim the now-visible alias was rolled back.
            try:
                published = json.loads(_read(fd, NAME, MAX_METADATA)) == data
            except (OSError, ValueError):
                published = False
            if not published:
                raise exc
            return True
        return False
    finally:
        try:
            os.unlink(name, dir_fd=fd)
        except FileNotFoundError:
            pass


def _derived_scope_id(project):
    return "proj_" + hashlib.sha256(str(project).encode("utf-8")).hexdigest()[:24]


def project_scope_id(project):
    """Return the stable project scope id without creating or modifying state.

    Existing metadata must be valid and host-bound.  A project without metadata
    receives a deterministic fallback id; remember() persists it after the first
    successful service write so later moves keep the same identity.
    """
    project = pathlib.Path(project).expanduser().resolve()
    try:
        with _directory(project) as fd:
            data = _metadata(fd, project)
    except FileNotFoundError:
        return _derived_scope_id(project)
    except OSError as exc:
        if exc.errno == errno.ENOENT:
            return _derived_scope_id(project)
        raise ValueError("memory scope metadata is unavailable") from exc
    return data.get("scope_id") or _derived_scope_id(project)


def bind_project_scope_id(project, scope_id=None):
    """Persist the stable scope id for a project after a successful service write."""
    project = pathlib.Path(project).expanduser().resolve()
    scope_id = scope_id or project_scope_id(project)
    if not isinstance(scope_id, str) or not SCOPE_ID_RE.fullmatch(scope_id):
        raise ValueError("invalid memory scope id")
    state_dir = project / ".agent-baton"
    if not state_dir.exists():
        if state_dir.is_symlink():
            raise ValueError("unsafe memory scope directory")
        state_dir.mkdir(mode=0o700)
    with _directory(project) as fd:
        try:
            data = _metadata(fd, project)
        except FileNotFoundError:
            data = {"version": 1, "project": str(project), "old_projects": []}
        existing = data.get("scope_id")
        if existing is not None and existing != scope_id:
            raise ValueError("conflicting memory scope id metadata")
        if existing == scope_id:
            return project / ".agent-baton" / NAME
        data = dict(data, scope_id=scope_id)
        _write(fd, data)
    return project / ".agent-baton" / NAME


def _service_memories(store, scope_id):
    """Memories for one project scope; the service is the memory truth.

    Addressed by scope id so a path that no longer exists (the old host of a
    moved project) can still be inspected without recreating it.  Private
    memories count: the preview reports what identity the scope holds, not what
    an unprivileged read would return.
    """
    from baton_memory_port import make_port
    port = make_port(store)
    scope = {"tenant_id": port.tenant_id, "scope_id": scope_id, "scope_type": "project"}
    port._require_authorized([scope])
    return port._snapshot_raw([scope], include_private=True)


def project_aliases(project):
    """Validated old-scope aliases for a project; raises on unsafe metadata.

    Reads are host-bound: metadata recorded for another host, a reappeared or
    retargeted source, or an unsafe file raises instead of quietly widening the
    project's identity.
    """
    project = pathlib.Path(project).expanduser().resolve()
    try:
        with _directory(project) as fd:
            return list(_metadata(fd, project)["old_projects"])
    except FileNotFoundError:
        return []
    except OSError as exc:
        if exc.errno == errno.ENOENT:
            return []
        raise ValueError("memory scope metadata is unavailable") from exc


def migrate(store, project, old, apply=False):
    from baton_core import atomic_write, fcntl, locked, now_utc
    from baton_memory_port import service_mode
    project = repository_root(store.project_root(project))
    old = _scope(old)
    if old == str(project) or _source_conflicts(old, project):
        raise ValueError("memory scope source still exists or equals target; refusing merge")
    # All explicit migrations serialize; ordinary project writers only take the
    # project lock, never hold it while acquiring this global lock.
    with (locked(store.lock_path) if apply else contextlib.nullcontext(None)) as global_lock, _directory(project) as fd:
        lock_fd = (os.open(".lock", os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK,
                           0o600, dir_fd=fd) if apply else None)
        try:
            if lock_fd is not None:
                info = os.fstat(lock_fd)
                if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                    raise ValueError("unsafe memory scope lock")
                global_info = os.fstat(global_lock.fileno())
                if fcntl is not None and (info.st_dev, info.st_ino) != (global_info.st_dev, global_info.st_ino):
                    fcntl.flock(lock_fd, fcntl.LOCK_EX)
            data = _migration_metadata(fd, project)
            previous_project = data["project"]
            rehosting = previous_project != str(project)
            reset_aliases = sorted(data["old_projects"]) if rehosting else []
            # The stored scope id is the project's memory identity and survives a
            # move: the service memories were written under it and must stay
            # reachable from the new host.
            stable_scope_id = data.get("scope_id") or _derived_scope_id(previous_project)
            if old == previous_project:
                source_scope_id = stable_scope_id
            else:
                source_scope_id = project_scope_id(pathlib.Path(old))
            data = dict(data, scope_id=stable_scope_id)
            if rehosting:
                # This is only an in-memory plan until all checks pass and apply
                # publishes it. Prior aliases confer no identity on the new host.
                data = dict(data, project=str(project), old_projects=[])
            try:
                events = _events(_read(fd, "events.jsonl", errors="replace"))
            except FileNotFoundError:
                if not service_mode():
                    raise
                # Service mode may have no legacy event log at all.
                events = []
            if any("_malformed" in e for e in events):
                raise ValueError("malformed events; refusing memory scope migration")
            memories = [e for e in events if e.get("kind") == "memory"]
            selected = [e for e in memories if e.get("project") == old]
            if service_mode():
                # Service mode keeps memory truth in the service, addressed by
                # scope id. The old host need not (and after a move cannot) have
                # a legacy event log, so the source is the old scope itself.
                selected = _service_memories(store, source_scope_id)
                if not selected:
                    raise ValueError("source memory scope is not present in the memory service")
                # The current host is the same scope whenever the source is the
                # recorded host, so it contributes no *other* identity to compare.
                current = ([] if source_scope_id == stable_scope_id
                           else _service_memories(store, stable_scope_id))
            elif not selected:
                raise ValueError("source memory scope is not present in target event file")
            for other in store.registered_projects():
                if other.resolve() == project:
                    continue
                if not service_mode() and any(
                        e.get("kind") == "memory" and e.get("project") == old
                        for e in store.read_jsonl(other / ".agent-baton" / "events.jsonl")):
                    # Service memories are addressed by scope id, never by
                    # another project's event log, so only legacy logs can
                    # duplicate a scope that way.
                    raise ValueError("ambiguous memory scope also present in another project")
                if os.path.lexists(other / ".agent-baton" / NAME):
                    try:
                        with _directory(other.resolve()) as other_fd:
                            other_data = _metadata(other_fd, other.resolve())
                    except (OSError, ValueError) as exc:
                        raise ValueError("invalid other memory scope metadata; review required") from exc
                    if old in other_data["old_projects"]:
                        raise ValueError("memory scope is already owned by another project")
            source_keys = {e.get("memory_key") for e in selected}
            if service_mode():
                # ``project`` is resolved through the scope map, which cannot
                # know a host path that no longer exists; the two groups above
                # are already the source and the currently accepted identities.
                current_keys = {e.get("memory_key") for e in current}
            else:
                current_keys = {e.get("memory_key") for e in memories
                                if e.get("project") in ({str(project), *data["old_projects"]} - {old})}
            already = old in data["old_projects"]
            report = {"project": str(project), "from": old, "source_events": len(selected),
                      "source_keys": len(source_keys), "shared_keys": len(source_keys & current_keys),
                      "scope_id": stable_scope_id,
                      "applied": bool(apply), "already_mapped": already,
                      "rehosting": rehosting, "previous_project": previous_project,
                      "aliases_reset": reset_aliases,
                      "aliases_after": sorted({*data["old_projects"], old}),
                      "metadata": str(project / ".agent-baton" / NAME),
                      "events_rewritten": False}
            if not already and len(data["old_projects"]) >= 1024:
                raise ValueError("memory scope alias limit reached")
            if apply:
                registry = json.loads(store.projects_path.read_text(encoding="utf-8"))
                if not isinstance(registry, dict):
                    raise ValueError("invalid project registry; refusing migration")
                if str(project) not in registry:
                    registry[str(project)] = {"path": str(project), "registered_at": now_utc()}
                    atomic_write(store.projects_path, json.dumps(registry, ensure_ascii=False, indent=2) + "\n")
                    report["target_registered"] = True
                if not already:
                    data["old_projects"] = sorted([*data["old_projects"], old])
                    data["updated_at"] = now_utc()
                    if _write(fd, data):
                        report["publication_warning"] = True
            return report
        finally:
            if lock_fd is not None:
                os.close(lock_fd)
