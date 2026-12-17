"""Linked worktrees share the main repository's memory scope identity."""
import json
import os
import pathlib
import subprocess
import sys

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "lib"))

from baton_core import Store
from baton_memory_migration import repository_root
from baton_memory_port import make_port, project_scope_id


def _git_env():
    env = dict(os.environ)
    for name in ("GIT_DIR", "GIT_WORK_TREE", "GIT_COMMON_DIR"):
        env.pop(name, None)
    env["GIT_CONFIG_GLOBAL"] = os.devnull
    env["GIT_CONFIG_SYSTEM"] = os.devnull
    env["GIT_CONFIG_NOSYSTEM"] = "1"
    return env


def _git(repo, *args):
    return subprocess.run(
        ["git", "-C", str(repo), "-c", "commit.gpgsign=false", *args],
        check=True, capture_output=True, text=True, timeout=15, env=_git_env(),
    )


def _init_repo_with_worktree(tmp_path):
    main = tmp_path / "main-repo"
    main.mkdir(parents=True)
    _git(main, "init", "-q")
    _git(main, "config", "user.email", "test@example.com")
    _git(main, "config", "user.name", "Test")
    (main / "app.py").write_text("print('ok')\n", encoding="utf-8")
    _git(main, "add", "app.py")
    _git(main, "commit", "-qm", "init")
    worktree = tmp_path / "linked-wt"
    _git(main, "worktree", "add", "-q", "-b", "wt-branch", str(worktree))
    return main.resolve(), worktree.resolve()


def test_linked_worktree_resolves_to_main_scope_for_reads_and_writes(tmp_path):
    main, worktree = _init_repo_with_worktree(tmp_path)
    assert repository_root(main) == main
    assert repository_root(worktree) == main
    assert (worktree / ".git").is_file()

    store = Store(tmp_path / "state")
    original = store.remember("codex", "main-fact", "project", "MAIN_PROJECT_FACT", project=main)
    assert original["project"] == str(main)
    assert not (worktree / ".agent-baton").exists()

    # Read through the linked worktree: canonical scope maps to the main repo.
    assert [e["memory_key"] for e in store.recall(project=worktree)] == ["main-fact"]
    assert store.why("main-fact", project=worktree)["key"] == "main-fact"

    # A write initiated from the worktree lands in the main scope, binds the
    # scope id on the main root, and never creates worktree state.
    written = store.remember("codex", "wt-fact", "project", "FROM_WORKTREE", project=worktree)
    assert written["project"] == str(main)
    assert not (worktree / ".agent-baton").exists()
    metadata = json.loads((main / ".agent-baton" / "memory-scopes.json").read_text(encoding="utf-8"))
    assert metadata["project"] == str(main)
    assert metadata["scope_id"] == project_scope_id(main)
    assert {e["memory_key"] for e in store.recall(project=main)} == {"main-fact", "wt-fact"}
    registered = {p.resolve() for p in store.registered_projects()}
    assert main in registered
    assert worktree not in registered


def test_worktree_read_authorizes_only_main_project_scope(tmp_path, client_scope_grant):
    main, worktree = _init_repo_with_worktree(tmp_path)
    store = Store(tmp_path / "state")
    memory = store.remember("codex", "main-fact", "project", "MAIN_PROJECT_FACT", project=main)
    port = make_port(store)
    assert port.project_scope(worktree)["scope_id"] == project_scope_id(main)

    client_scope_grant([port.global_scope()["scope_id"], project_scope_id(main)])
    recalled = store.recall(project=worktree)
    assert [e["id"] for e in recalled] == [memory["id"]]
    assert recalled[0]["project"] == str(main)


def test_worktree_only_registry_keeps_main_scope_project_attribution(tmp_path):
    main, worktree = _init_repo_with_worktree(tmp_path)
    store = Store(tmp_path / "state")
    memory = store.remember("codex", "main-fact", "project", "MAIN_PROJECT_FACT", project=main)
    # Simulate a registry populated only through the linked worktree path.
    store.projects_path.write_text(
        json.dumps({str(worktree): {"path": str(worktree), "registered_at": "now"}}) + "\n",
        encoding="utf-8",
    )
    listed = store.active_memories(all_scopes=True)
    assert [e["id"] for e in listed] == [memory["id"]]
    assert listed[0]["project"] == str(main)
    snapshot = make_port(store).snapshot(all_scopes=True)
    assert snapshot["items"][0]["project"] == str(main)


def test_repository_root_handles_other_git_layouts_and_forged_pointer(tmp_path):
    env = _git_env()
    # Separate git dir: the main checkout stays its own root.
    sep_work = tmp_path / "sep-work"
    sep_git = tmp_path / "sep-store" / "gitdir"
    sep_git.parent.mkdir()
    subprocess.run(
        ["git", "init", "-q", f"--separate-git-dir={sep_git}", str(sep_work)],
        check=True, capture_output=True, env=env, timeout=15,
    )
    _git(sep_work, "config", "user.email", "test@example.com")
    _git(sep_work, "config", "user.name", "Test")
    (sep_work / "app.py").write_text("print('ok')\n", encoding="utf-8")
    _git(sep_work, "add", "app.py")
    _git(sep_work, "commit", "-qm", "init")
    sep_wt = tmp_path / "sep-wt"
    _git(sep_work, "worktree", "add", "-q", "-b", "sep-branch", str(sep_wt))
    assert repository_root(sep_work) == sep_work.resolve()
    # Git does not record the separate-dir main working tree in worktree
    # metadata, so a linked worktree must fall back to itself, not to storage.
    assert repository_root(sep_wt) == sep_wt.resolve()

    # Linked worktree of a bare repository keeps its own working tree root.
    main, _ = _init_repo_with_worktree(tmp_path / "bare-setup")
    bare = tmp_path / "bare.git"
    subprocess.run(
        ["git", "clone", "-q", "--bare", str(main), str(bare)],
        check=True, capture_output=True, env=env, timeout=15,
    )
    bare_wt = tmp_path / "bare-wt"
    _git(bare, "worktree", "add", "-q", "-b", "bare-branch", str(bare_wt))
    assert repository_root(bare_wt) == bare_wt.resolve()

    # A forged .git pointer must not impersonate the target repository scope.
    victim, _ = _init_repo_with_worktree(tmp_path / "victim-setup")
    untrusted = tmp_path / "untrusted"
    untrusted.mkdir()
    (untrusted / ".git").write_text(f"gitdir: {victim / '.git'}\n", encoding="utf-8")
    assert repository_root(untrusted) == untrusted.resolve()


def test_repository_root_handles_submodule_worktree(tmp_path):
    super_repo_dir = tmp_path / "super"
    super_repo_dir.mkdir()
    _git(super_repo_dir, "init", "-q")
    _git(super_repo_dir, "config", "user.email", "test@example.com")
    _git(super_repo_dir, "config", "user.name", "Test")
    (super_repo_dir / "root.txt").write_text("root\n", encoding="utf-8")
    _git(super_repo_dir, "add", "root.txt")
    _git(super_repo_dir, "commit", "-qm", "init")

    sub_origin = tmp_path / "sub-origin"
    sub_origin.mkdir()
    _git(sub_origin, "init", "-q")
    _git(sub_origin, "config", "user.email", "test@example.com")
    _git(sub_origin, "config", "user.name", "Test")
    (sub_origin / "sub.txt").write_text("sub\n", encoding="utf-8")
    _git(sub_origin, "add", "sub.txt")
    _git(sub_origin, "commit", "-qm", "init")

    _git(super_repo_dir, "-c", "protocol.file.allow=always", "submodule", "add", "-q",
         str(sub_origin), "sub")
    _git(super_repo_dir, "commit", "-qm", "add submodule")
    _git(super_repo_dir, "-c", "protocol.file.allow=always", "submodule", "update",
         "--init", "-q")
    sub = super_repo_dir / "sub"
    sub_wt = tmp_path / "sub-wt"
    _git(sub, "worktree", "add", "-q", "-b", "sub-branch", str(sub_wt))
    assert repository_root(sub) == sub.resolve()
    assert repository_root(sub_wt) == sub.resolve()
