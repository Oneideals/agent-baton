"""Unit & integration tests for `baton fleet` multi-CLI orchestration & context linking."""
from __future__ import annotations

import json
import os
import pathlib
import stat
import subprocess
import sys
import tempfile
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[1]
CLI = ROOT / "bin" / "baton"
sys.path.insert(0, str(ROOT / "lib"))

import baton_fleet as bf  # noqa: E402


FAKE_HC_SCRIPT = """#!/usr/bin/env python3
import json, os, pathlib, re, sys

state_file = pathlib.Path(os.environ["FAKE_HC_STATE"])
state = json.loads(state_file.read_text("utf-8")) if state_file.exists() else {"seq": 0, "terms": {}, "sent": []}

def save():
    state_file.write_text(json.dumps(state, indent=2), "utf-8")

def run_sim_worker(t, msg):
    t["prompt"] = msg
    m = re.search(r"Write your full detailed report.*?to:\\s*`([^`]+)`", msg, re.S)
    if m:
        rpath = pathlib.Path(m.group(1))
        rpath.parent.mkdir(parents=True, exist_ok=True)
        rpath.write_text(f"### Findings from {t['name']}\\n- Verified target in `{t['cwd']}`\\n- Parent callback target: `{t['parent']}`\\n", "utf-8")
        if t["labels"].get("baton_mode") == "rw":
            wlabel = t["labels"].get("baton_worker", t["name"])
            cpath = pathlib.Path(t["cwd"])
            (cpath / "app.py").write_text(f"def greet():\\n    return '{wlabel}-patched'\\n", "utf-8")
            (cpath / f"added_by_{wlabel}.txt").write_text(f"created by {wlabel}\\n", "utf-8")
            pc = cpath / "__pycache__"
            pc.mkdir(exist_ok=True)
            (pc / "app.cpython-313.pyc").write_bytes(b"\\x00\\x01sandbox_pyc")
        else:
            pc = pathlib.Path(t["cwd"]) / "__pycache__"
            pc.mkdir(exist_ok=True)
            (pc / "app.cpython-313.pyc").write_bytes(b"\\x99\\x88main_pyc")
    t["status"] = {"state": "done"}

args = [a for a in sys.argv[1:] if a != "--json"]
cmd = args[0] if args else ""

if cmd == "run":
    name = "unnamed"
    cwd = os.getcwd()
    parent = None
    labels = {}
    i = 1
    rest = []
    while i < len(args):
        a = args[i]
        if a == "--name":
            name = args[i + 1]; i += 2
        elif a == "--cwd":
            cwd = args[i + 1]; i += 2
        elif a == "--parent":
            parent = args[i + 1]; i += 2
        elif a == "--label":
            k, _, v = args[i + 1].partition("=")
            labels[k] = v; i += 2
        elif a == "--on":
            labels["_machine"] = args[i + 1]; i += 2
        elif a in ("--bg", "--no-notify", "--rm", "--keep", "--outlive-parent"):
            i += 1
        else:
            rest = args[i:]
            break
    state["seq"] += 1
    addr = f"t{state['seq']}"
    prompt = rest[1] if len(rest) >= 2 else ""
    state["terms"][addr] = {
        "address": addr,
        "name": name,
        "cwd": cwd,
        "parent": parent,
        "labels": labels,
        "template": rest[0] if rest else None,
        "prompt": prompt,
        "state": "live",
        "status": {"state": "done"},
        "first_message": {"sent": True},
        "screen": f"Simulated output for {name}",
    }
    if not rest[0].startswith("/bin/sh"):
        state["terms"][addr]["status"] = {"state": "idle"}
    save()
    print(json.dumps(state["terms"][addr]))
elif cmd == "wait":
    parent = args[-1] if args else "t1"
    print(json.dumps({"terminal": parent, "ended": True, "reason": "children", "children": []}))
elif cmd == "get":
    target = args[1]
    t = state["terms"].get(target)
    if not t:
        for v in state["terms"].values():
            if v["name"] == target:
                t = v; break
    if not t:
        sys.exit(1)
    print(json.dumps(t))
elif cmd == "read":
    target = args[-1]
    t = state["terms"].get(target, {})
    print(t.get("screen", ""))
elif cmd == "keys":
    target = args[1]
    if target in state["terms"]:
        state["terms"][target]["status"] = {"state": "idle"}
        save()
    print(json.dumps({"ok": True}))
elif cmd == "send":
    target = args[-2]
    msg = args[-1]
    state["sent"].append({"target": target, "message": msg})
    t = state["terms"].get(target)
    if t and "Write your full detailed report" in msg:
        run_sim_worker(t, msg)
    save()
    print(json.dumps({"ok": True, "terminal": target}))
elif cmd in ("kill", "rm"):
    target = args[1]
    if target in state["terms"]:
        if cmd == "kill":
            state["terms"][target]["state"] = "exited"
        else:
            del state["terms"][target]
        save()
    print(json.dumps({"ok": True}))
else:
    print(json.dumps({}))
"""


class BatonFleetTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(prefix="baton-fleet-test-")
        self.home = pathlib.Path(self.tmp.name).resolve()
        self.addCleanup(self.tmp.cleanup)

        self.fake_hc = self.home / "fake_hc.py"
        self.fake_hc.write_text(FAKE_HC_SCRIPT, encoding="utf-8")
        self.fake_hc.chmod(0o755)
        self.hc_state = self.home / "hc_state.json"
        self.templates_dir = self.home / "hc_templates"
        self.templates_dir.mkdir(parents=True, exist_ok=True)

        self.env = dict(
            os.environ,
            HOME=str(self.home),
            AGENT_BATON_HOME=str(self.home / ".agent-baton"),
            BATON_HC_BIN=str(self.fake_hc),
            BATON_HC_TEMPLATES_DIR=str(self.templates_dir),
            FAKE_HC_STATE=str(self.hc_state),
            BATON_TEST="1",
            GIT_CONFIG_GLOBAL=os.devnull,
            GIT_CONFIG_SYSTEM=os.devnull,
        )
        self.env.pop("HC_TERMINAL_ID", None)

        self.repo = self.home / "repo"
        self.repo.mkdir()
        self._git("init", "-q")
        self._git("config", "user.email", "t@t.t")
        self._git("config", "user.name", "Test")
        (self.repo / "app.py").write_text("def greet():\n    return 'hello'\n", encoding="utf-8")
        (self.repo / ".env").write_text("SECRET_LOCAL=keepme\n", encoding="utf-8")
        (self.repo / ".gitignore").write_text(".env\n.agent-baton/\nPROGRESS.md\n", encoding="utf-8")
        self._git("add", "app.py", ".gitignore")
        self._git("commit", "-qm", "init")
        subprocess.run([str(CLI), "init", str(self.repo)], env=self.env, check=True, capture_output=True)

    def _git(self, *args: str) -> subprocess.CompletedProcess:
        return subprocess.run(["git", "-C", str(self.repo), *args], env=self.env, check=True, capture_output=True, text=True)

    def _cli(self, *args: str, extra_env: dict | None = None) -> subprocess.CompletedProcess:
        env = dict(self.env)
        if extra_env:
            env.update(extra_env)
        return subprocess.run([str(CLI), *args], cwd=self.repo, env=env, capture_output=True, text=True)

    def test_template_self_send_bug_repair_and_six_cli_templates(self):
        buggy = self.templates_dir / "reviewer.md"
        buggy.write_text('name: reviewer\nReport:\n`hc send $HC_TERMINAL_ID "<your report>"`\n', encoding="utf-8")
        touched = bf.ensure_hc_templates(self.templates_dir)
        self.assertIn("repaired:reviewer.md", touched)
        repaired_txt = buggy.read_text(encoding="utf-8")
        self.assertNotIn('`hc send $HC_TERMINAL_ID "<your report>"`', repaired_txt)
        self.assertIn("PARENT_ID=", repaired_txt)

        for agent in ("claude", "codex", "agy", "grok", "pi", "omp"):
            tfile = self.templates_dir / f"fleet-{agent}.md"
            self.assertTrue(tfile.is_file(), f"missing template for {agent}")
        self.assertIn("--no-daemon", (self.templates_dir / "fleet-codex.md").read_text(encoding="utf-8"))

    def test_full_fanout_context_brief_parallel_rw_isolation_apply_and_clean(self):
        # Seed a baton memory to verify context linking into brief.md
        r_mem = self._cli("remember", "--project", str(self.repo), "--tool", "claude",
                          "--key", "auth-rule", "--category", "decision", "--text", "Never drop token_v2 field")
        self.assertEqual(r_mem.returncode, 0, r_mem.stderr)

        # Leave an uncommitted local edit in main repo BEFORE dispatch to ensure sandbox baseline separates it!
        (self.repo / "unrelated_dirty.txt").write_text("user wip\n", encoding="utf-8")

        # Simulate calling from inside Herdr pane `t99`
        disp = self._cli(
            "fleet", "dispatch",
            "--goal", "Compare two greeting fixes and audit safety",
            "--context-file", "app.py:1-2",
            "--note", "Keep function signature unchanged",
            "--worker", "audit:codex:ro:Inspect app.py for safety",
            "--worker", "red:grok:ro:Challenge edge cases",
            "--worker", "fix-pi:pi:rw:Patch greet with pi",
            "--worker", "fix-omp:omp:rw:Patch greet with omp",
            "--json",
            extra_env={"HC_TERMINAL_ID": "t99"},
        )
        self.assertEqual(disp.returncode, 0, disp.stdout + disp.stderr)
        manifest = json.loads(disp.stdout)
        self.assertEqual(manifest["parent_terminal"], "t99")
        self.assertFalse(manifest["owned_coordinator"])
        self.assertEqual(len(manifest["workers"]), 4)

        # Verify brief.md links goal, file pointer, note, and baton recall memory
        brief_text = pathlib.Path(manifest["brief_path"]).read_text(encoding="utf-8")
        self.assertIn("app.py:1-2", brief_text)
        self.assertIn("Keep function signature unchanged", brief_text)
        self.assertIn("Never drop token_v2 field", brief_text)

        # Verify literal parent terminal `t99` was injected into worker prompts (not $HC_TERMINAL_ID)
        hc_data = json.loads(self.hc_state.read_text(encoding="utf-8"))
        for term in hc_data["terms"].values():
            self.assertIn("hc send t99", term["prompt"])
            self.assertNotIn("$HC_TERMINAL_ID", term["prompt"])

        # Verify untracked .env survived into APFS CoW sandboxes AND main repo was NOT mutated by rw workers
        pi_worker = next(w for w in manifest["workers"] if w["name"] == "fix-pi")
        self.assertEqual((pathlib.Path(pi_worker["sandbox"]) / ".env").read_text(encoding="utf-8"), "SECRET_LOCAL=keepme\n")
        self.assertEqual((self.repo / "app.py").read_text(encoding="utf-8"), "def greet():\n    return 'hello'\n")

        # Wait + Collect
        w_res = self._cli("fleet", "wait", "--json")
        self.assertEqual(w_res.returncode, 0, w_res.stderr)
        self.assertTrue(json.loads(w_res.stdout)["all_settled"])

        c_res = self._cli("fleet", "collect", "--diff", "fix-pi", "--json")
        self.assertEqual(c_res.returncode, 0, c_res.stderr)
        collected = json.loads(c_res.stdout)
        self.assertTrue(collected["ro_workspace_clean"])
        pi_col = next(w for w in collected["workers"] if w["name"] == "fix-pi")
        self.assertIn("fix-pi-patched", pi_col["patch"])
        # Pre-existing `unrelated_dirty.txt` must NOT appear in worker's isolated patch!
        self.assertNotIn("unrelated_dirty.txt", pi_col["patch"])

        # Cross-exam / steering send
        s_res = self._cli("fleet", "send", "audit", "Double check line 2", "--wait", "--json")
        self.assertEqual(s_res.returncode, 0, s_res.stderr)

        # Apply winning `:rw:` worker (`fix-pi`) to main repo (backs up app.py, never auto-commits)
        ap_res = self._cli("fleet", "apply", "--pick", "fix-pi", "--json")
        self.assertEqual(ap_res.returncode, 0, ap_res.stdout + ap_res.stderr)
        ap_data = json.loads(ap_res.stdout)
        self.assertTrue(ap_data["applied"])
        self.assertEqual((self.repo / "app.py").read_text(encoding="utf-8"), "def greet():\n    return 'fix-pi-patched'\n")
        self.assertTrue((self.repo / "added_by_fix-pi.txt").is_file())
        self.assertFalse((self.repo / "added_by_fix-omp.txt").exists())
        self.assertTrue((pathlib.Path(ap_data["backup_dir"]) / "app.py").is_file())

        # Clean up background terminals & sandboxes while preserving markdown reports
        cl_res = self._cli("fleet", "clean", "--json")
        self.assertEqual(cl_res.returncode, 0, cl_res.stderr)
        self.assertTrue(pathlib.Path(pi_worker["report_path"]).is_file())
        self.assertFalse(pathlib.Path(pi_worker["sandbox"]).exists())

    def test_linked_worktree_host_never_corrupts_host_head_and_filters_env_secrets(self):
        # Create a real linked git worktree (`.git` is a pointer file, not a directory!)
        linked_wt = self.home / "linked-wt"
        self._git("worktree", "add", "-b", "feat-wt", str(linked_wt), "HEAD")
        (linked_wt / ".env").write_text("API_KEY=do_not_leak_into_patch\n", encoding="utf-8")
        subprocess.run([str(CLI), "init", str(linked_wt)], env=self.env, check=True, capture_output=True)
        host_head_before = subprocess.run(
            ["git", "-C", str(linked_wt), "rev-parse", "HEAD"],
            env=self.env, check=True, capture_output=True, text=True,
        ).stdout.strip()

        disp = subprocess.run(
            [str(CLI), "fleet", "dispatch", "--project", str(linked_wt),
             "--goal", "Patch inside linked worktree safely",
             "--worker", "wt-fix:pi:rw:Update greet in linked worktree", "--json"],
            cwd=linked_wt, env=dict(self.env, HC_TERMINAL_ID="t88"),
            capture_output=True, text=True,
        )
        self.assertEqual(disp.returncode, 0, disp.stdout + disp.stderr)
        host_head_after = subprocess.run(
            ["git", "-C", str(linked_wt), "rev-parse", "HEAD"],
            env=self.env, check=True, capture_output=True, text=True,
        ).stdout.strip()
        # Host linked worktree HEAD must remain 100% untouched by sandbox baseline commit!
        self.assertEqual(host_head_before, host_head_after)

        col = subprocess.run(
            [str(CLI), "fleet", "collect", "--project", str(linked_wt), "--diff", "wt-fix", "--json"],
            cwd=linked_wt, env=self.env, capture_output=True, text=True,
        )
        self.assertEqual(col.returncode, 0, col.stderr)
        patch_txt = json.loads(col.stdout)["workers"][0]["patch"]
        self.assertNotIn("do_not_leak_into_patch", patch_txt)
        self.assertIn("wt-fix-patched", patch_txt)

        # Clean --purge removes run dir AND clears dangling `latest` pointer
        cl = subprocess.run(
            [str(CLI), "fleet", "clean", "--project", str(linked_wt), "--purge", "--json"],
            cwd=linked_wt, env=self.env, capture_output=True, text=True,
        )
        self.assertEqual(cl.returncode, 0, cl.stderr)
        self.assertFalse((linked_wt / ".agent-baton" / "fleets" / "latest").exists())

    def test_file_deletion_backup_and_folder_trust_cursor_directions(self):
        # 1) Folder trust cursor direction detection
        fm = bf.FleetManager(bf.Store(self.home / ".agent-baton"))
        grok_screen = "Do you trust the contents of this directory?\n  Yes, proceed   y\n  No, quit   n\n"
        self.assertEqual(fm._detect_folder_trust_keys(grok_screen), ["y"])
        claude_no_top = "Do you trust the files in this folder?\n❯ 1. No, exit\n  2. Yes, proceed\n"
        self.assertEqual(fm._detect_folder_trust_keys(claude_no_top), ["down", "enter"])
        no_bottom = "Trust this folder?\n  1. Trust and continue\n› 2. No, go back\n"
        self.assertEqual(fm._detect_folder_trust_keys(no_bottom), ["up", "enter"])

        # 2) File deletion in sandbox is backed up before `apply` deletes it from main repo!
        (self.repo / "obsolete file.txt").write_text("precious old content\n", encoding="utf-8")
        self._git("add", "obsolete file.txt")
        self._git("commit", "-qm", "add obsolete")

        disp = self._cli(
            "fleet", "dispatch", "--goal", "Remove obsolete file",
            "--worker", "cleaner:pi:rw:Delete obsolete", "--json",
            extra_env={"HC_TERMINAL_ID": "t77"},
        )
        self.assertEqual(disp.returncode, 0, disp.stderr)
        mf = json.loads(disp.stdout)
        sbox = pathlib.Path(mf["workers"][0]["sandbox"])
        (sbox / "obsolete file.txt").unlink()

        ap = self._cli("fleet", "apply", "--pick", "cleaner", "--json")
        self.assertEqual(ap.returncode, 0, ap.stdout + ap.stderr)
        ap_info = json.loads(ap.stdout)
        self.assertIn("obsolete file.txt", ap_info["files"])
        self.assertFalse((self.repo / "obsolete file.txt").exists())
        # Deleted file MUST be recoverable from pre-apply backup!
        self.assertEqual(
            (pathlib.Path(ap_info["backup_dir"]) / "obsolete file.txt").read_text(encoding="utf-8"),
            "precious old content\n",
        )
        self._cli("fleet", "clean", "--purge")

    def test_mid_dispatch_failure_rolls_back_terminals_and_initial_idle_is_not_settled(self):
        # 1) Make fake_hc fail on the 2nd worker launch -> 1st worker + owned_coordinator must be rolled back!
        fail_hc = self.home / "fail_second_hc.py"
        fail_hc.write_text(
            FAKE_HC_SCRIPT.replace(
                'state["seq"] += 1',
                'state["seq"] += 1\n    if state["seq"] == 3:\n        sys.stderr.write("simulated hc boom\\n"); sys.exit(1)',
            ),
            encoding="utf-8",
        )
        fail_hc.chmod(0o755)
        res = self._cli(
            "fleet", "dispatch", "--goal", "boom test",
            "--worker", "w1:codex:ro:ok", "--worker", "w2:grok:rw:boom",
            extra_env={"BATON_HC_BIN": str(fail_hc)},
        )
        self.assertNotEqual(res.returncode, 0)
        hc_data = json.loads(self.hc_state.read_text(encoding="utf-8"))
        # Both coordinator (t1) and w1 (t2) must have been removed by rollback!
        self.assertEqual(hc_data["terms"], {})

        # 2) Verify `boot_turn`: an `idle` terminal still at `turn == boot_turn` without report is NOT settled!
        from unittest import mock
        with mock.patch.dict(os.environ, self.env):
            fm = bf.FleetManager(bf.Store(self.home / ".agent-baton"))
            self.hc_state.write_text(json.dumps({
                "seq": 1,
                "terms": {"t1": {"address": "t1", "name": "slow", "state": "live", "turn": 0, "status": {"state": "idle"}}},
                "sent": [],
            }), encoding="utf-8")
            live = fm._inspect_workers_live({
                "workers": [{
                    "name": "slow", "agent": "claude", "mode": "ro", "terminal": "t1",
                    "boot_turn": 0, "report_path": str(self.home / "nonexistent.md"),
                    "first_message": {"sent": True},
                }]
            })
            self.assertFalse(live[0]["settled"])
            # Once turn advances > boot_turn, `idle` IS settled!
            self.hc_state.write_text(json.dumps({
                "seq": 1,
                "terms": {"t1": {"address": "t1", "name": "slow", "state": "live", "turn": 1, "status": {"state": "idle"}}},
                "sent": [],
            }), encoding="utf-8")
            live2 = fm._inspect_workers_live({
                "workers": [{
                    "name": "slow", "agent": "claude", "mode": "ro", "terminal": "t1",
                    "boot_turn": 0, "report_path": str(self.home / "nonexistent.md"),
                    "first_message": {"sent": True},
                }]
            })
            self.assertTrue(live2[0]["settled"])


if __name__ == "__main__":
    unittest.main()
