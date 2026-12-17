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
state = json.loads(state_file.read_text("utf-8")) if state_file.exists() else {"seq": 0, "terms": {}, "sent": [], "cmds": []}
if os.environ.get("FAKE_HERDR_STATE") and os.environ.get("HC_TERMINAL_ID"):
    caller = os.environ["HC_TERMINAL_ID"]
    state["terms"].setdefault(caller, {"address": caller, "name": "caller", "labels": {}, "state": "live"})

def save():
    state_file.write_text(json.dumps(state, indent=2), "utf-8")

def run_sim_worker(t, msg):
    t["prompt"] = msg
    m = re.search(r"(?:Write the result report(?: .*?)?to|Write your full detailed report.*?to|Report file):\\s*`([^`]+)`", msg, re.S)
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
state.setdefault("cmds", []).append(args)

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
elif cmd == "label":
    addr = args[1]
    t = state["terms"].get(addr)
    if t is not None:
        for kv in args[2:]:
            k, _, v = kv.partition("=")
            t.setdefault("labels", {})[k] = v
        save()
        print(json.dumps(t))
    else:
        sys.exit(1)
elif cmd == "keep":
    addr = args[1]
    t = state["terms"].get(addr)
    if t is not None:
        t["keep"] = True
        save()
        print(json.dumps(t))
    else:
        sys.exit(1)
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
        print(json.dumps({"state": "missing"}))
        sys.exit(0)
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
    if t:
        t["turn"] = int(t.get("turn", 0)) + 1
        t["status"] = {"state": "done"}
    if t and ("Write the result report to:" in msg or "Report file:" in msg or "Write your full detailed report" in msg):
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


class HerdrTilePlanTests(unittest.TestCase):
    def test_tile_plan_matches_explicit_worker_count_design(self):
        # Plan takes a cell count; cell 0 = main.
        self.assertEqual(bf._herdr_tile_plan(1), [])
        self.assertEqual(bf._herdr_tile_plan(2), [(1, 0, "right")])
        self.assertEqual(bf._herdr_tile_plan(3), [(1, 0, "right"), (2, 1, "right")])
        self.assertEqual(
            bf._herdr_tile_plan(4),
            [(1, 0, "right"), (2, 1, "right"), (3, 2, "right")],
        )
        # 4 workers: main full-height left, then a 37.5/37.5 worker grid.
        self.assertEqual(
            bf._herdr_tile_plan(5),
            [(1, 0, "right"), (2, 1, "right"), (3, 1, "down"), (4, 2, "down")],
        )
        # 5 workers: main | w1 | (w2 / w3) | (w4 / w5).
        #
        # Both full-height right columns are created *before* either vertical
        # split. Live Herdr keeps a right split full-height only when its anchor
        # is still a full-height leaf; splitting a column first makes a later
        # `place="right"` adopt only that leaf's half-height row.
        self.assertEqual(
            bf._herdr_tile_plan(6),
            [
                (1, 0, "right"),
                (2, 1, "right"),
                (4, 2, "right"),
                (3, 2, "down"),
                (5, 4, "down"),
            ],
        )
        # 6 workers: main | (w1/w4) | (w2/w5) | (w3/w6). Column-first: all three
        # full-height worker columns are created before any downward split.
        self.assertEqual(
            bf._herdr_tile_plan(7),
            [
                (1, 0, "right"),
                (2, 1, "right"),
                (3, 2, "right"),
                (4, 1, "down"),
                (5, 2, "down"),
                (6, 3, "down"),
            ],
        )
        for n in (2, 3, 4, 5, 6, 7, 8, 9, 12):
            plan = bf._herdr_tile_plan(n)
            targets = {idx for idx, _, _ in plan}
            self.assertEqual(sorted(targets), list(range(1, n)))
        ratios = [bf._herdr_main_width_ratio(n) for n in range(1, 8)]
        self.assertAlmostEqual(ratios[0], 0.5)
        self.assertAlmostEqual(ratios[1], 0.4)
        self.assertAlmostEqual(ratios[2], 0.25)
        self.assertAlmostEqual(ratios[3], 0.25)
        self.assertAlmostEqual(ratios[4], 0.25)
        self.assertAlmostEqual(ratios[5], 0.25)
        self.assertAlmostEqual(ratios[6], 0.25)

    def test_tile_plan_for_five_panes_uses_explicit_last_column_split(self):
        self.assertEqual(
            bf._herdr_tile_plan(5),
            [(1, 0, "right"), (2, 1, "right"), (3, 1, "down"), (4, 2, "down")],
        )

    def test_weighted_split_tree_geometry(self):
        rects = bf._herdr_layout_tree(2).target_rects(1.0, 1.0)
        self.assertAlmostEqual(rects[0][2], 0.5)
        self.assertAlmostEqual(rects[1][2], 0.5)
        rects = bf._herdr_layout_tree(3).target_rects(1.0, 1.0)
        self.assertAlmostEqual(rects[0][2], 0.4)
        for cell in (1, 2):
            self.assertAlmostEqual(rects[cell][2], 0.3)
        rects = bf._herdr_layout_tree(4).target_rects(1.0, 1.0)
        for cell in range(4):
            self.assertAlmostEqual(rects[cell][2], 0.25)
            self.assertAlmostEqual(rects[cell][3], 1.0)
        rects = bf._herdr_layout_tree(5).target_rects(1.0, 1.0)
        self.assertAlmostEqual(rects[0][2], 0.25)
        for cell in range(1, 5):
            self.assertAlmostEqual(rects[cell][2], 0.375)
            self.assertAlmostEqual(rects[cell][3], 0.5)
        rects = bf._herdr_layout_tree(6).target_rects(1.0, 1.0)
        for cell in range(6):
            self.assertAlmostEqual(rects[cell][2], 0.25)
        self.assertAlmostEqual(rects[0][3], 1.0)
        self.assertAlmostEqual(rects[1][3], 1.0)
        for cell in (2, 3, 4, 5):
            self.assertAlmostEqual(rects[cell][3], 0.5)
        # 6 workers: main 25%, then a 3x2 grid, every column 25% and two rows.
        rects = bf._herdr_layout_tree(7).target_rects(1.0, 1.0)
        self.assertAlmostEqual(rects[0][2], 0.25)
        self.assertAlmostEqual(rects[0][3], 1.0)
        for cell in range(1, 7):
            self.assertAlmostEqual(rects[cell][2], 0.25)
            self.assertAlmostEqual(rects[cell][3], 0.5)
        rects = bf._herdr_layout_tree(8).target_rects(1.0, 1.0)
        self.assertAlmostEqual(rects[0][2], 0.25)
        for cell in range(1, 7):
            self.assertAlmostEqual(rects[cell][2], 0.25)
            self.assertAlmostEqual(rects[cell][3], 1.0 / 3.0)
        self.assertAlmostEqual(rects[7][2], 0.75)
        self.assertAlmostEqual(rects[7][3], 1.0 / 3.0)


class HerdrBalanceGeometryTests(unittest.TestCase):
    """Exercise arrange_ui against half-splits, cell rounding and targeted resizing."""

    def _arrange(self, count, *, px_per_col=8, cols=240, rows=72, geometry=True,
                 ignore_resize=False, shared=True, gap=1, stale=False):
        from unittest import mock

        backend = bf.HcBackend()
        context = dict(active=True, herdr_bin='app', space_id='s', caller_tab='main',
                       caller_pane='p0', caller_terminal='w0', prev_pane='unrelated')
        spaces = [{'id': 's', 'tabs': [{'id': 'main', 'terminals': [
            {'terminal': 'w0', 'pane': 'p0'}]}]}]
        if not shared:
            spaces[0]['tabs'][0]['terminals'].append({'terminal': 'old', 'pane': 'old-pane'})
        status = {'tab': 'main', 'focused_pane': 'p0'}
        rects = {'p0': [0, 0, cols, rows]}
        calls = []
        pair = None
        pending_sizes = {}

        def do(_bin, cmd, payload):
            nonlocal pair
            calls.append((cmd, payload))
            if cmd == 'pane.focus':
                status['focused_pane'] = payload['pane']
            elif cmd == 'terminal.keep':
                anchor = status['focused_pane']
                pane = 'p' + payload['terminal'][1:]
                status['focused_pane'] = pane
                if 'place' not in payload:
                    status['tab'] = 'stage'
                    rects[pane] = [0, 0, cols, rows]
                else:
                    axis = 0 if payload['place'] == 'right' else 1
                    pair = (anchor, pane, axis)
                    left = rects[anchor]
                    right = rects[pane] = left.copy()
                    if stale:
                        pending_sizes[anchor] = left.copy()
                        pending_sizes[pane] = [0, 0, 200, 120]  # PTY before the UI redraw
                    left[axis + 2] = (left[axis + 2] - gap) // 2
                    right[axis + 2] -= left[axis + 2] + gap
                    right[axis] += left[axis + 2] + gap
            elif cmd == 'pane.resize':
                anchor, pane, axis = pair
                grow_left = payload['pane'] == anchor
                self.assertEqual(payload['pane'], anchor if grow_left else pane)
                self.assertEqual(payload['direction'], (('right', 'down') if grow_left else ('left', 'up'))[axis])
                if not ignore_resize:
                    delta = round(payload['px'] / (px_per_col if axis == 0 else 16))
                    if not grow_left:
                        delta = -delta
                    rects[anchor][axis + 2] += delta
                    rects[pane][axis] += delta
                    rects[pane][axis + 2] -= delta
            else:
                self.assertEqual(cmd, 'tab.rename')
            return True, {}

        def hc(args, **kwargs):
            calls.append(('get', args[1]))
            if not geometry:
                return {}
            pane = 'p' + args[1][1:]
            rect = pending_sizes.pop(pane, rects[pane])
            return {'cols': rect[2], 'rows': rect[3]}

        def locate(_bin, addr, tab_id=None):
            pane = 'p' + addr[1:]
            self.assertIn(pane, rects)
            return status['tab'], pane, 's'

        workers = [{'terminal': f'w{i}'} for i in range(1, count + 1)]
        with mock.patch.object(bf, '_herdr_stage_lock'), \
             mock.patch.object(bf, '_query_herdr_spaces', return_value=spaces), \
             mock.patch.object(bf, '_query_herdr_status', return_value=status), \
             mock.patch.object(backend, '_wait_stage_terminal', side_effect=locate), \
             mock.patch.object(backend, '_herdr_do', side_effect=do), \
             mock.patch.object(backend, '_hc_json', side_effect=hc), \
             mock.patch.object(bf.time, 'sleep'):
            self.assertEqual(backend.arrange_ui(context, workers, 'a1'), count)
        self.assertEqual(context['stage_in_main_tab'], shared)
        if shared:
            self.assertEqual(status['focused_pane'], 'p0')
        else:
            self.assertEqual(status['tab'], 'stage')
            self.assertEqual(rects['p0'], [0, 0, cols, rows])
        return rects, calls

    def test_three_columns_size_outer_divider_before_second_keep(self):
        rects, calls = self._arrange(2, cols=209, rows=54)
        self.assertEqual(calls[0], ('get', 'w0'))
        self.assertEqual([cmd for cmd, _ in calls if cmd != 'get'],
                         ['terminal.keep', 'pane.resize', 'terminal.keep', 'pane.focus'])
        self.assertEqual([r[3] for r in rects.values()], [54] * 3)
        for rect, target in zip(rects.values(), [83, 62, 62]):
            self.assertAlmostEqual(rect[2], target, delta=1)

    def test_geometry_matches_design_at_different_font_sizes(self):
        for px in (8.45, 12, 7):
            for count in range(1, 13):
                with self.subTest(count=count, px=px):
                    rects, calls = self._arrange(count, px_per_col=px)
                    targets = bf._herdr_layout_tree(count + 1).target_rects(240, 72)
                    for cell, target in targets.items():
                        for actual, expected in zip(rects[f'p{cell}'], target):
                            self.assertAlmostEqual(actual, expected, delta=3, msg=str(rects))
                    self.assertLessEqual(sum(c == 'pane.resize' for c, _ in calls), 2 * (count - 1))

    def test_reserve_later_dividers_and_ignore_pre_redraw_pty_sizes(self):
        rects, calls = self._arrange(3, cols=209, rows=54, gap=3, stale=True)
        self.assertEqual([r[2] for r in rects.values()], [50, 50, 50, 50])
        self.assertEqual(sum(c == 'pane.resize' for c, _ in calls), 2)

    def test_worker_only_stage_uses_whole_tab(self):
        rects, calls = self._arrange(3, shared=False)
        self.assertEqual([p.get('place') for c, p in calls if c == 'terminal.keep'], [None, 'right', 'right'])
        for i in (1, 2, 3):
            self.assertAlmostEqual(rects[f'p{i}'][2], 80, delta=1)

    def test_missing_geometry_or_unresponsive_resize_never_changes_topology(self):
        for geometry in (True, False):
            rects, calls = self._arrange(2, geometry=geometry, ignore_resize=True)
            self.assertEqual([r[3] for r in rects.values()], [72] * 3)
            self.assertEqual(sum(c == 'pane.resize' for c, _ in calls), int(geometry))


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

    def test_web_domain_cli_forwarding_manifest_and_prompt_are_scoped(self):
        # Fake HC and Codex: no real CLI agents, network, approval or billing.
        fake_bin = self.home / "fake_bin"
        fake_bin.mkdir()
        codex = fake_bin / "codex"
        codex.write_text("#!/bin/sh\nexit 1\n")
        codex.chmod(0o755)
        disp = self._cli(
            "fleet", "dispatch", "--permissions", "restricted", "--backend", "hc", "--bg", "--task-type", "lookup",
            "--goal", "public lookup", "--web-domain", "WWW.EXAMPLE.COM",
            "--web-domain", "www.example.com", "--worker", "web:codex:ro:lookup",
            "--worker", "native:agy:ro:lookup", "--json",
            extra_env={"PATH": str(fake_bin) + os.pathsep + self.env.get("PATH", "")},
        )
        self.assertEqual(disp.returncode, 0, disp.stdout + disp.stderr)
        manifest = json.loads(disp.stdout)
        web_worker, native_worker = manifest["workers"]
        self.assertEqual(web_worker["web_domains"], ["www.example.com"])
        self.assertRegex(web_worker["web_reader_name"], r"^baton_web_[0-9a-f]+$")
        self.assertIn(web_worker["web_reader_name"], " ".join(web_worker["launch_command"]))
        self.assertEqual(native_worker["web_domains"], [])
        self.assertIsNone(native_worker["web_reader_name"])
        state = json.loads(self.hc_state.read_text())
        web_prompt = state["terms"][web_worker["terminal"]]["prompt"]
        self.assertIn(web_worker["web_reader_name"] + ".fetch_public_page", web_prompt)
        self.assertIn("www.example.com", web_prompt)
        native_prompt = state["terms"][native_worker["terminal"]]["prompt"]
        self.assertNotIn(web_worker["web_reader_name"], native_prompt)
        self.assertIn("native search_web", native_prompt)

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
            "fleet", "dispatch", "--bg",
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

        # Native workers deliver reports/final replies without a worker-side callback.
        self.assertEqual(manifest["permissions"]["policy"], "native")
        hc_data = json.loads(self.hc_state.read_text(encoding="utf-8"))
        for term in hc_data["terms"].values():
            self.assertIn("Native Session Contract", term["prompt"])
            self.assertNotIn("hc send t99", term["prompt"])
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
            [str(CLI), "fleet", "dispatch", "--bg", "--project", str(linked_wt),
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
        # Real Grok Build screen: the trust line is truncated by the narrow pane,
        # so the generic keyword gate must not hide the `Yes, proceed   y` hotkey.
        grok_truncated = (
            "Do you trust the content\n/Users/dev/Docume\n\n"
            "Grok Build may run or mo\n posing security risks.\n\n"
            "  Yes, proceed       y\n  No, quit           n\n"
        )
        self.assertEqual(fm._detect_folder_trust_keys(grok_truncated), ["y"])
        claude_no_top = "Do you trust the files in this folder?\n❯ 1. No, exit\n  2. Yes, proceed\n"
        self.assertEqual(fm._detect_folder_trust_keys(claude_no_top), ["down", "enter"])
        no_bottom = "Trust this folder?\n  1. Trust and continue\n› 2. No, go back\n"
        self.assertEqual(fm._detect_folder_trust_keys(no_bottom), ["up", "enter"])

        # 2) File deletion in sandbox is backed up before `apply` deletes it from main repo!
        (self.repo / "obsolete file.txt").write_text("precious old content\n", encoding="utf-8")
        self._git("add", "obsolete file.txt")
        self._git("commit", "-qm", "add obsolete")

        disp = self._cli(
            "fleet", "dispatch", "--bg", "--goal", "Remove obsolete file",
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
            "fleet", "dispatch", "--bg", "--goal", "boom test",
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

    def test_legacy_manifest_without_backend_field_defaults_to_hc(self):
        rdir = self.repo / ".agent-baton" / "fleets" / "fl-legacy-01"
        (rdir / "workers").mkdir(parents=True, exist_ok=True)
        rpath = rdir / "workers" / "w1.md"
        rpath.write_text("legacy report body\n", encoding="utf-8")
        (rdir / "manifest.json").write_text(json.dumps({
            "run_id": "fl-legacy-01",
            "project": str(self.repo),
            "goal": "legacy test",
            "created_at": "2026-12-04T00:00:00Z",
            "status": "running",
            "parent_terminal": "t99",
            "owned_coordinator": False,
            "brief_path": str(rdir / "brief.md"),
            "pre_porcelain": [],
            "workers": [{
                "name": "w1", "agent": "codex", "mode": "ro", "task": "check",
                "terminal": "t1", "report_path": str(rpath),
                "boot_turn": 0, "first_message": {"sent": True},
            }],
        }), encoding="utf-8")
        (self.repo / ".agent-baton" / "fleets" / "latest").write_text("fl-legacy-01\n", encoding="utf-8")
        self.hc_state.write_text(json.dumps({
            "seq": 1,
            "terms": {"t1": {"address": "t1", "name": "w1", "state": "live", "turn": 1, "status": {"state": "done"}}},
            "sent": [],
        }), encoding="utf-8")

        col = self._cli("fleet", "collect", "--json")
        self.assertEqual(col.returncode, 0, col.stderr)
        data = json.loads(col.stdout)
        self.assertEqual(data["backend"], "hc")
        self.assertEqual(data["workers"][0]["summary"], "legacy report body")


class FleetBackendAndOscTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(prefix="baton-backend-test-")
        self.home = pathlib.Path(self.tmp.name).resolve()
        self.addCleanup(self.tmp.cleanup)

    def test_osc7501_log_parser_tracks_states_turns_subrecords_and_base64_msg(self):
        import base64
        msg_b64 = base64.b64encode(b"Need API token").decode("ascii")
        raw_blocked = (
            b"\x1b]7501;?\x1b\\"
            b"booting...\r\n"
            b"\x1b]7501;state=idle:app=omp\x1b\\"
            b"\x1b]7501;state=working:app=omp\x1b\\"
            b"\x1b]7501;id=sub1:state=idle\x07"  # sub-record must NOT end root working turn!
            b"\x1b]7501;state=idle:app=omp\x1b\\"  # turn -> 1
            b"\x1b]7501;state=working:app=omp\x1b\\"
            + f"\x1b]7501;state=blocked:kind=auth:msg={msg_b64}\x07".encode("ascii")  # leaves working -> turn 2
        )
        parsed_blk = bf.parse_osc7501_bytes(raw_blocked)
        self.assertTrue(parsed_blk["has_osc7501"])
        self.assertEqual(parsed_blk["state"], "blocked")
        self.assertEqual(parsed_blk["turn"], 2)
        self.assertEqual(parsed_blk["kind"], "auth")
        self.assertEqual(parsed_blk["msg"], "Need API token")

        # Subsequent transition to `done` clears transient blocked `kind`/`msg`
        parsed_done = bf.parse_osc7501_bytes(raw_blocked + b"\x1b]7501;state=done:app=omp\x1b\\")
        self.assertEqual(parsed_done["state"], "done")
        self.assertEqual(parsed_done["turn"], 2)
        self.assertIsNone(parsed_done["kind"])
        self.assertIsNone(parsed_done["msg"])

        # Query-only stream must NOT pretend OSC 7501 is active
        q_only = bf.parse_osc7501_bytes(b"\x1b]7501;?\x1b\\hello\r\n")
        self.assertFalse(q_only["has_osc7501"])
        self.assertIsNone(q_only["state"])
        self.assertEqual(q_only["turn"], 0)

    def test_resolve_backend_auto_fallback_and_validation(self):
        from unittest import mock

        # 1) No hc on system, tmux present -> auto selects tmux
        with mock.patch.dict(os.environ, {"HOME": str(self.home), "PATH": ""}, clear=False):
            os.environ.pop("BATON_HC_BIN", None)
            os.environ.pop("HC_TERMINAL_ID", None)
            os.environ.pop("TMUX", None)
            os.environ.pop("BATON_FLEET_BACKEND", None)
            fake_tmux = self.home / "tmux"
            fake_tmux.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
            fake_tmux.chmod(0o755)
            with mock.patch.dict(os.environ, {"BATON_TMUX_BIN": str(fake_tmux)}):
                self.assertEqual(bf.resolve_backend_name("auto"), "tmux")

        # 2) Inside TMUX without HC_TERMINAL_ID/BATON_HC_BIN -> prefers tmux even if hc exists
        fake_hc = self.home / "hc"
        fake_hc.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        fake_hc.chmod(0o755)
        env_in_tmux = {
            "HOME": str(self.home),
            "PATH": str(self.home),
            "TMUX": "/tmp/tmux-501/default,123,0",
        }
        with mock.patch.dict(os.environ, env_in_tmux, clear=True):
            fake_tmux = self.home / "tmux"
            fake_tmux.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
            fake_tmux.chmod(0o755)
            self.assertEqual(bf.resolve_backend_name("auto"), "tmux")

        # 3) Explicit --on <machine> requires hc; reject on tmux and pty
        with self.assertRaises(ValueError):
            bf.resolve_backend_name("tmux", machine="gpu-box")
        with self.assertRaises(ValueError):
            bf.resolve_backend_name("pty", machine="gpu-box")

        # 4) Invalid backend name rejected
        with self.assertRaises(ValueError):
            bf.resolve_backend_name("invalid-backend")

        # 5) Neither hc nor tmux available -> auto falls back to zero-dependency pty
        with mock.patch.dict(os.environ, {"HOME": str(self.home), "PATH": ""}, clear=True):
            self.assertEqual(bf.resolve_backend_name("auto"), "pty")
            with self.assertRaises(FileNotFoundError):
                bf.resolve_backend_name("hc")
            with self.assertRaises(FileNotFoundError):
                bf.resolve_backend_name("tmux")

    def test_mini_vt_screen_handles_ansi_cursor_osc_and_split_utf8(self):
        probes = []
        vt = bf.MiniVtScreen(rows=6, cols=40, on_osc7501_probe=lambda: probes.append(True))
        # Split UTF-8 "中文" and OSC probe + CSI cursor moves across chunks
        zh = "中文".encode("utf-8")
        vt.feed(b"\x1b[2J\x1b[HLine1\r\n\x1b]7501;?\x1b\\")
        vt.feed(b"\x1b[?2004h\x1b[2;3H" + zh[:2])
        vt.feed(zh[2:] + b"XYZ\x1b[1D!\x1b[K")
        self.assertEqual(len(probes), 1)
        self.assertTrue(vt.bracketed_paste)
        rendered = vt.render(lines=6)
        self.assertEqual(rendered.splitlines()[0], "Line1")
        self.assertIn("中文XY!", rendered.splitlines()[1])
        self.assertNotIn("Z", rendered.splitlines()[1])
        self.assertNotIn("7501", rendered)

    def test_mini_vt_screen_edge_cases_right_edge_1J_apc_dcs_and_broken_utf8(self):
        # 1) Filling a 20-col line puts col == cols; `\x1b[1J` MUST NOT IndexError!
        vt = bf.MiniVtScreen(rows=4, cols=20)
        vt.feed(b"A" * 20 + b"\x1b[1J")
        self.assertEqual(vt.render(lines=4), "")

        # 2) Kitty APC (`\x1b_...`) and DCS (`\x1bP...`) payloads MUST NOT leak onto screen!
        vt2 = bf.MiniVtScreen(rows=4, cols=40)
        vt2.feed(b"HEAD\x1b_Ga=t,f=100;AAAA\x1b\\\x1bP1$r0 q\x1b\\TAIL")
        self.assertEqual(vt2.render(lines=4), "HEADTAIL")

        # 3) Truncated UTF-8 lead byte followed by ESC must reset decoder cleanly so `ok` survives
        vt3 = bf.MiniVtScreen(rows=4, cols=40)
        vt3.feed(b"\xe4\x1b[2K\rREADY")
        self.assertIn("READY", vt3.render(lines=4))

    def test_trust_dialog_menu_cursor_is_never_mistaken_for_ready_prompt(self):
        trust_screen = "Trust this folder?\n❯ 1. No, exit\n  2. Yes, proceed\n"
        self.assertFalse(bf._is_prompt_ready_screen(trust_screen))
        # Genuine idle prompt line matches
        self.assertTrue(bf._is_prompt_ready_screen("Claude Code\n❯ "))

    def test_report_only_turn2_wait_does_not_prematurely_settle_on_turn1_report(self):
        rpath = self.home / "w1.md"
        rpath.write_text("turn 1 findings\n", encoding="utf-8")
        worker = {
            "name": "w1", "agent": "pi", "mode": "ro", "terminal": "s1",
            "report_path": str(rpath), "boot_turn": 0,
            "boot_report_mtime_ns": rpath.stat().st_mtime_ns,
            "first_message": {"sent": True},
        }
        # Report already existed from Turn 1 -> Turn 2 wait MUST remain working until report updates!
        st = bf._evaluate_pty_worker_state(
            worker,
            proc_state="live",
            exit_code=None,
            osc={"has_osc7501": False, "state": None, "turn": 0, "kind": None, "msg": None},
            done_info=None,
            read_screen_fn=lambda _: "❯ ",
        )
        self.assertFalse(st["settled"])
        self.assertTrue(st["working"])

        # Once Turn 2 touches report_path (newer mtime_ns), worker settles!
        import time
        time.sleep(0.02)
        rpath.write_text("turn 2 findings\n", encoding="utf-8")
        st2 = bf._evaluate_pty_worker_state(
            worker,
            proc_state="live",
            exit_code=None,
            osc={"has_osc7501": False, "state": None, "turn": 0, "kind": None, "msg": None},
            done_info=None,
            read_screen_fn=lambda _: "❯ ",
        )
        self.assertTrue(st2["settled"])
        self.assertEqual(st2["live_status"], "done")


@unittest.skipIf(bf.__dict__.get("find_tmux_bin") is None and not os.path.exists("/opt/homebrew/bin/tmux") and not os.path.exists("/usr/bin/tmux"), "tmux not installed")
class TmuxRealBackendTests(unittest.TestCase):
    def setUp(self) -> None:
        import shutil
        if not (shutil.which("tmux") or pathlib.Path("/opt/homebrew/bin/tmux").exists()):
            self.skipTest("tmux not installed")
        self.tmp = tempfile.TemporaryDirectory(prefix="baton-tmux-test-")
        self.home = pathlib.Path(self.tmp.name).resolve()
        self.addCleanup(self.tmp.cleanup)

        self.sock = f"baton-test-{os.getpid()}-{id(self)}"
        self.tmux_bin = shutil.which("tmux") or "/opt/homebrew/bin/tmux"
        self.addCleanup(self._kill_test_tmux)

        # Create stub executable CLIs in self.home/bin (each launches a small interactive Python worker)
        self.stub_bin = self.home / "bin"
        self.stub_bin.mkdir()
        # Normal native sessions model a workspace already trusted by the user.
        self._write_stub_cli("codex", trust_prompt=False, use_osc=True)
        self._write_stub_cli("pi", trust_prompt=False, use_osc=False)

        self.env = dict(
            os.environ,
            HOME=str(self.home),
            AGENT_BATON_HOME=str(self.home / ".agent-baton"),
            BATON_TMUX_SOCKET=self.sock,
            BATON_TEST="1",
            GIT_CONFIG_GLOBAL=os.devnull,
            GIT_CONFIG_SYSTEM=os.devnull,
            PATH=f"{self.stub_bin}:{os.environ.get('PATH', '')}",
        )
        for k in ("BATON_HC_BIN", "HC_TERMINAL_ID", "TMUX", "TMUX_PANE", "BATON_FLEET_BACKEND"):
            self.env.pop(k, None)

        self.repo = self.home / "repo"
        self.repo.mkdir()
        self._git("init", "-q")
        self._git("config", "user.email", "t@t.t")
        self._git("config", "user.name", "Test")
        (self.repo / "app.py").write_text("def greet():\n    return 'hello'\n", encoding="utf-8")
        (self.repo / ".env").write_text("SECRET=1\n", encoding="utf-8")
        (self.repo / ".gitignore").write_text(".env\n.agent-baton/\nPROGRESS.md\n", encoding="utf-8")
        self._git("add", "app.py", ".gitignore")
        self._git("commit", "-qm", "init")
        subprocess.run([str(CLI), "init", str(self.repo)], env=self.env, check=True, capture_output=True)

    def _kill_test_tmux(self) -> None:
        subprocess.run([self.tmux_bin, "-L", self.sock, "kill-server"], capture_output=True)

    def _git(self, *args: str) -> subprocess.CompletedProcess:
        return subprocess.run(["git", "-C", str(self.repo), *args], env=self.env, check=True, capture_output=True, text=True)

    def _cli(self, *args: str, extra_env: dict | None = None) -> subprocess.CompletedProcess:
        env = dict(self.env)
        if extra_env:
            env.update(extra_env)
        return subprocess.run([str(CLI), *args], cwd=self.repo, env=env, capture_output=True, text=True)

    def _write_stub_cli(self, name: str, *, trust_prompt: bool, use_osc: bool) -> None:
        script = f"""#!/usr/bin/env python3
import json, os, pathlib, re, sys, termios, tty

def emit_osc(st):
    if {use_osc!r}:
        sys.stdout.write(f"\\x1b]7501;state={{st}}:app={name}\\x1b\\\\")
        sys.stdout.flush()

def read_prompt_line():
    # Read full pasted prompt until Enter/CR
    buf = []
    while True:
        ch = sys.stdin.readline()
        if not ch:
            return "".join(buf)
        buf.append(ch)
        joined = "".join(buf)
        if "BATON_FOLLOWUP" in joined or (("Write the result report to:" in joined or "Report file:" in joined or "Write your full detailed report" in joined) and ("done.json" in joined or "brief.md" in joined)):
            # Drain short burst if multi-line
            if ch.endswith("\\n"):
                if "BATON_FOLLOWUP" in joined or joined.rstrip().endswith("'") or joined.rstrip().endswith('"') or "done" in ch:
                    return joined

if {trust_prompt!r}:
    sys.stdout.write("Do you trust the files in this folder?\\n❯ 1. No, exit\\n  2. Yes, proceed\\n")
    sys.stdout.flush()
    # Read arrow-down + enter in cbreak mode
    fd = sys.stdin.fileno()
    old = termios.tcgetattr(fd)
    try:
        tty.setcbreak(fd)
        seen = ""
        while True:
            b = os.read(fd, 16).decode("utf-8", "ignore")
            seen += b
            if "\\r" in seen or "\\n" in seen:
                break
    finally:
        termios.tcsetattr(fd, termios.TCSADRAIN, old)

emit_osc("idle")
sys.stdout.write("\\n❯ ")
sys.stdout.flush()

# Turn 1: wait for dispatched prompt
lines = []
while True:
    ln = sys.stdin.readline()
    if not ln:
        sys.exit(0)
    lines.append(ln)
    text = "".join(lines)
    if "done_path" in text or ".done.json" in text:
        # Read remaining queued prompt lines briefly
        import select
        while select.select([sys.stdin], [], [], 0.15)[0]:
            extra = sys.stdin.readline()
            if not extra:
                break
            lines.append(extra)
        break

prompt = "".join(lines)
emit_osc("working")
m_rep = re.search(r"to:\\s*`([^`]+)`", prompt)
m_done = re.search(r"([/A-Za-z0-9_.-]+\\.done\\.json)", prompt)
rpath = pathlib.Path(m_rep.group(1)) if m_rep else None
dpath = pathlib.Path(m_done.group(1)) if m_done else None

if "{name}" == "pi":
    cwd = pathlib.Path.cwd()
    (cwd / "app.py").write_text("def greet():\\n    return 'tmux-pi-patched'\\n", encoding="utf-8")

if rpath:
    rpath.parent.mkdir(parents=True, exist_ok=True)
    rpath.write_text(f"### Tmux report from {name}\\n- cwd={{os.getcwd()}}\\n", encoding="utf-8")
if dpath:
    dpath.parent.mkdir(parents=True, exist_ok=True)
    dpath.write_text(json.dumps({{"status": "done", "summary": f"{name} ok"}}), encoding="utf-8")

emit_osc("idle")
sys.stdout.write("\\n❯ ")
sys.stdout.flush()

# Turn 2: wait for optional follow-up send
while True:
    ln = sys.stdin.readline()
    if not ln:
        break
    cleaned = ln.replace("\\x1b[200~", "").replace("\\x1b[201~", "").strip()
    if cleaned:
        emit_osc("working")
        if rpath:
            rpath.write_text(rpath.read_text("utf-8") + f"\\nFollowup: {{cleaned}}\\n", "utf-8")
        if dpath:
            dpath.write_text(json.dumps({{"status": "done", "summary": "followup ok"}}), "utf-8")
        emit_osc("idle")
        sys.stdout.write("\\n❯ ")
        sys.stdout.flush()
"""
        p = self.stub_bin / name
        p.write_text(script, encoding="utf-8")
        p.chmod(0o755)

    def test_tmux_full_lifecycle_without_herdr_core(self):
        # Ensure `hc` is NOT touched and `~/.config/herdr-core` is NOT created!
        disp = self._cli(
            "fleet", "dispatch",
            "--backend", "tmux",
            "--goal", "Verify universal tmux backend end to end",
            "--context-file", "app.py:1-2",
            "--worker", "audit:codex:ro:Inspect app.py",
            "--worker", "fix:pi:rw:Patch app.py",
            "--json",
        )
        self.assertEqual(disp.returncode, 0, disp.stdout + disp.stderr)
        manifest = json.loads(disp.stdout)
        self.assertEqual(manifest["backend"], "tmux")
        self.assertFalse((self.home / ".config" / "herdr-core").exists())
        for w in manifest["workers"]:
            self.assertTrue(w["first_message"]["sent"], w["first_message"])
            self.assertIn("tmux attach -t ", w["attach_cmd"])

        # Wait -> should settle via real tmux + OSC/done sentinel
        w_res = self._cli("fleet", "wait", "--timeout", "20", "--json")
        self.assertEqual(w_res.returncode, 0, w_res.stdout + w_res.stderr)
        w_data = json.loads(w_res.stdout)
        self.assertEqual(w_data["backend"], "tmux")
        self.assertTrue(w_data["all_settled"])

        # Collect -> verify rw patch isolated and ro clean
        c_res = self._cli("fleet", "collect", "--diff", "fix", "--json")
        self.assertEqual(c_res.returncode, 0, c_res.stderr)
        c_data = json.loads(c_res.stdout)
        self.assertTrue(c_data["ro_workspace_clean"])
        fix_w = next(w for w in c_data["workers"] if w["name"] == "fix")
        self.assertIn("tmux-pi-patched", fix_w["patch"])
        self.assertEqual((self.repo / "app.py").read_text("utf-8"), "def greet():\n    return 'hello'\n")

        # Follow-up send --wait over warm tmux session
        s_res = self._cli("fleet", "send", "audit", "Recheck edge case", "--wait", "--timeout", "15", "--json")
        self.assertEqual(s_res.returncode, 0, s_res.stdout + s_res.stderr)
        c2 = json.loads(self._cli("fleet", "collect", "--full", "audit", "--json").stdout)
        audit_w = next(w for w in c2["workers"] if w["name"] == "audit")
        self.assertIn("Followup: Recheck edge case", audit_w["summary"])

        # Apply winner & clean -> tmux sessions must be killed while reports remain
        ap = json.loads(self._cli("fleet", "apply", "--pick", "fix", "--json").stdout)
        self.assertTrue(ap["applied"])
        self.assertEqual((self.repo / "app.py").read_text("utf-8"), "def greet():\n    return 'tmux-pi-patched'\n")

        cl = json.loads(self._cli("fleet", "clean", "--json").stdout)
        self.assertFalse(cl["cleanup_errors"], cl)
        self.assertEqual(len(cl["cleaned_terminals"]), 2)
        self.assertTrue(pathlib.Path(fix_w["report_path"]).is_file())
        ls_tmux = subprocess.run([self.tmux_bin, "-L", self.sock, "ls"], capture_output=True, text=True)
        for w in manifest["workers"]:
            self.assertNotIn(w["terminal"], ls_tmux.stdout)

    def test_tmux_split_pane_mode_preserves_parent_session_on_clean(self):
        # Start a real parent tmux session simulating the user's terminal
        parent_out = subprocess.run(
            [self.tmux_bin, "-L", self.sock, "new-session", "-d", "-s", "user-main", "-c", str(self.repo),
             "-x", "200", "-y", "60", "-P", "-F", "#{session_name}|#{pane_id}", "sleep 60"],
            capture_output=True, text=True, check=True,
        ).stdout.strip()
        _, parent_pane = parent_out.split("|")
        parent_geometry = subprocess.run([self.tmux_bin, "-L", self.sock, "display-message", "-p", "-t", parent_pane,
            "#{window_id}|#{pane_width}|#{pane_height}"], capture_output=True, text=True, check=True).stdout

        disp = self._cli(
            "fleet", "dispatch",
            "--backend", "tmux",
            "--split",
            "--goal", "Split pane test",
            "--worker", "audit:pi:ro:Inspect app.py",
            "--json",
            extra_env={"TMUX": f"/tmp/tmux-{os.getuid()}/{self.sock},1,0", "TMUX_PANE": parent_pane},
        )
        self.assertEqual(disp.returncode, 0, disp.stdout + disp.stderr)
        manifest = json.loads(disp.stdout)
        w = manifest["workers"][0]
        self.assertEqual(w["tmux_kind"], "pane")
        self.assertNotEqual(w["terminal"], parent_pane)
        self.assertEqual(manifest["stage_tab"], w["tmux_window"])
        self.assertEqual(w["tmux_window"], parent_geometry.split("|")[0])
        self.assertTrue(manifest["stage_in_main_tab"])
        first_geometry = subprocess.run([self.tmux_bin, "-L", self.sock, "display-message", "-p", "-t", parent_pane,
            "#{window_id}|#{pane_width}|#{pane_height}"], capture_output=True, text=True, check=True).stdout
        self.assertNotEqual(first_geometry, parent_geometry)
        first_layout = subprocess.run([self.tmux_bin, "-L", self.sock, "display-message", "-p", "-t", parent_pane,
            "#{window_layout}"], capture_output=True, text=True, check=True).stdout
        second = self._cli("fleet", "dispatch", "--backend", "tmux", "--split", "--stage", "phase two",
            "--goal", "another stage", "--worker", "later:pi:ro:Inspect app.py", "--json",
            extra_env={"TMUX": f"/tmp/tmux-{os.getuid()}/{self.sock},1,0", "TMUX_PANE": parent_pane})
        self.assertEqual(second.returncode, 0, second.stdout + second.stderr)
        second_manifest = json.loads(second.stdout)
        self.assertNotEqual(second_manifest["stage_tab"], manifest["stage_tab"])
        after_geometry = subprocess.run([self.tmux_bin, "-L", self.sock, "display-message", "-p", "-t", parent_pane,
            "#{window_id}|#{pane_width}|#{pane_height}"], capture_output=True, text=True, check=True).stdout
        self.assertEqual(after_geometry, first_geometry)
        after_layout = subprocess.run([self.tmux_bin, "-L", self.sock, "display-message", "-p", "-t", parent_pane,
            "#{window_layout}"], capture_output=True, text=True, check=True).stdout
        self.assertEqual(after_layout, first_layout)
        self.assertFalse(second_manifest["stage_in_main_tab"])
        first_alive = subprocess.run([self.tmux_bin, "-L", self.sock, "display-message", "-p", "-t", w["terminal"], "#{window_id}"],
            capture_output=True, text=True, check=True).stdout.strip()
        self.assertEqual(first_alive, manifest["stage_tab"])

        # An exited CLI whose pane is still there does not free the main window.
        subprocess.run([self.tmux_bin, "-L", self.sock, "respawn-pane", "-k", "-t", w["terminal"], "false"], check=True)
        pane_dead = subprocess.run([self.tmux_bin, "-L", self.sock, "display-message", "-p", "-t", w["terminal"], "#{pane_dead}"],
            capture_output=True, text=True, check=True).stdout.strip()
        self.assertEqual(pane_dead, "1")
        third = self._cli("fleet", "dispatch", "--backend", "tmux", "--split", "--stage", "phase three",
            "--goal", "dead pane still present", "--worker", "later2:pi:ro:Inspect app.py", "--json",
            extra_env={"TMUX": f"/tmp/tmux-{os.getuid()}/{self.sock},1,0", "TMUX_PANE": parent_pane})
        self.assertEqual(third.returncode, 0, third.stdout + third.stderr)
        third_manifest = json.loads(third.stdout)
        self.assertFalse(third_manifest["stage_in_main_tab"])
        self.assertNotEqual(third_manifest["stage_tab"], manifest["stage_tab"])

        # Closing the pane for real leaves the main window alone again.
        subprocess.run([self.tmux_bin, "-L", self.sock, "kill-pane", "-t", w["terminal"]], check=True)
        main_geometry = subprocess.run([self.tmux_bin, "-L", self.sock, "display-message", "-p", "-t", parent_pane,
            "#{window_id}|#{pane_width}|#{pane_height}"], capture_output=True, text=True, check=True).stdout
        self.assertEqual(main_geometry, parent_geometry)
        fourth = self._cli("fleet", "dispatch", "--backend", "tmux", "--split", "--stage", "phase four",
            "--goal", "main alone again", "--worker", "again:pi:ro:Inspect app.py", "--json",
            extra_env={"TMUX": f"/tmp/tmux-{os.getuid()}/{self.sock},1,0", "TMUX_PANE": parent_pane})
        self.assertEqual(fourth.returncode, 0, fourth.stdout + fourth.stderr)
        fourth_manifest = json.loads(fourth.stdout)
        self.assertTrue(fourth_manifest["stage_in_main_tab"])
        self.assertEqual(fourth_manifest["stage_tab"], manifest["stage_tab"])
        self.assertEqual(fourth_manifest["workers"][0]["tmux_window"], manifest["stage_tab"])
        self._cli("fleet", "wait", "--timeout", "20", "--json")
        for run in (manifest, second_manifest, third_manifest, fourth_manifest):
            cleaned = self._cli("fleet", "clean", run["run_id"], "--json")
            self.assertEqual(cleaned.returncode, 0, cleaned.stdout + cleaned.stderr)

        # Parent session & pane MUST still be alive after `clean`!
        panes = subprocess.run(
            [self.tmux_bin, "-L", self.sock, "list-panes", "-t", "user-main", "-F", "#{pane_id}"],
            capture_output=True, text=True, check=True,
        ).stdout.splitlines()
        self.assertIn(parent_pane, panes)
        self.assertNotIn(w["terminal"], panes)

    def test_tmux_blocked_sentinel_and_mid_dispatch_rollback(self):
        # 1) Worker signals blocked in .done.json -> surfaces in wait()['blocked_or_attention']
        blocker = self.stub_bin / "grok"
        blocker.write_text(
            "#!/usr/bin/env python3\n"
            "import json, pathlib, re, sys\n"
            "sys.stdout.write('\\n❯ '); sys.stdout.flush()\n"
            "lines = []\n"
            "while True:\n"
            "    ln = sys.stdin.readline()\n"
            "    if not ln: break\n"
            "    lines.append(ln)\n"
            "    if '.done.json' in ''.join(lines):\n"
            "        import select\n"
            "        while select.select([sys.stdin], [], [], 0.1)[0]: lines.append(sys.stdin.readline())\n"
            "        break\n"
            "m = re.search(r'([/A-Za-z0-9_.-]+\\.done\\.json)', ''.join(lines))\n"
            "if m:\n"
            "    p = pathlib.Path(m.group(1)); p.parent.mkdir(parents=True, exist_ok=True)\n"
            "    p.write_text(json.dumps({'status': 'blocked', 'summary': 'missing API key'}), 'utf-8')\n"
            "sys.stdout.write('ERROR: missing API key\\n'); sys.stdout.flush()\n"
            "import time; time.sleep(10)\n",
            encoding="utf-8",
        )
        blocker.chmod(0o755)
        disp = self._cli(
            "fleet", "dispatch", "--backend", "tmux", "--goal", "block test",
            "--worker", "blk:grok:ro:check", "--json",
        )
        self.assertEqual(disp.returncode, 0, disp.stdout + disp.stderr)
        w_res = json.loads(self._cli("fleet", "wait", "--timeout", "15", "--json").stdout)
        self.assertEqual(len(w_res["blocked_or_attention"]), 1)
        self.assertEqual(w_res["blocked_or_attention"][0]["status"], "blocked")
        self.assertIn("tmux attach -t ", w_res["blocked_or_attention"][0]["attach_cmd"])
        self._cli("fleet", "clean", "--purge", "--json")

        # 2) Mid-dispatch failure: 2nd worker binary missing -> 1st tmux session & sandbox rolled back!
        broken_bin = self.home / "empty-bin"
        broken_bin.mkdir()
        # Only codex exists if we remove pi from stub_bin
        (self.stub_bin / "pi").unlink()
        # Mock tmux fail on second spawn via wrapper or rely on immediate exit? Wait: test rollback by failing backend spawn
        from unittest import mock
        with mock.patch.dict(os.environ, self.env):
            fm = bf.FleetManager(bf.Store(self.home / ".agent-baton"))
            orig_spawn = bf.TmuxBackend.spawn_worker
            calls = {"n": 0}
            def boom_on_second(self_b, *a, **kw):
                calls["n"] += 1
                if calls["n"] == 2:
                    raise RuntimeError("simulated tmux failure")
                return orig_spawn(self_b, *a, **kw)
            with mock.patch.object(bf.TmuxBackend, "spawn_worker", boom_on_second):
                with self.assertRaises(RuntimeError):
                    fm.dispatch(
                        self.repo, goal="rollback", backend="tmux",
                        worker_specs=["w1:codex:ro:ok", "w2:codex:rw:boom"],
                    )
        ls_after = subprocess.run([self.tmux_bin, "-L", self.sock, "ls"], capture_output=True, text=True)
        self.assertNotIn("bf-", ls_after.stdout)
        self.assertEqual(list((self.repo / ".agent-baton" / "fleets").glob("fl-*")), [])

    def test_tmux_auto_backend_report_only_settle_and_screen_dialog_block(self):
        # 1) Plain non-OSC CLI that ONLY writes report_path (no .done.json) and returns to prompt `❯ `
        #    also test `--backend` omitted (`auto` fallback when `hc` is absent from PATH & HOME)!
        omp = self.stub_bin / "omp"
        omp.write_text(
            "#!/usr/bin/env python3\n"
            "import pathlib, re, select, sys\n"
            "sys.stdout.write('\\n❯ '); sys.stdout.flush()\n"
            "lines = []\n"
            "while True:\n"
            "    ln = sys.stdin.readline()\n"
            "    if not ln: break\n"
            "    lines.append(ln)\n"
            "    if '.done.json' in ''.join(lines):\n"
            "        while select.select([sys.stdin], [], [], 0.1)[0]: lines.append(sys.stdin.readline())\n"
            "        break\n"
            "m = re.search(r'to:\\s*`([^`]+)`', ''.join(lines))\n"
            "if m:\n"
            "    rp = pathlib.Path(m.group(1)); rp.parent.mkdir(parents=True, exist_ok=True)\n"
            "    rp.write_text('report-only without done sentinel\\n', encoding='utf-8')\n"
            "sys.stdout.write('\\n❯ '); sys.stdout.flush()\n"
            "import time; time.sleep(15)\n",
            encoding="utf-8",
        )
        omp.chmod(0o755)

        # Mid-run screen dialog blocker (without .done.json)
        agy = self.stub_bin / "agy"
        agy.write_text(
            "#!/usr/bin/env python3\n"
            "import select, sys\n"
            "sys.stdout.write('\\n❯ '); sys.stdout.flush()\n"
            "lines = []\n"
            "while True:\n"
            "    ln = sys.stdin.readline()\n"
            "    if not ln: break\n"
            "    lines.append(ln)\n"
            "    if '.done.json' in ''.join(lines):\n"
            "        while select.select([sys.stdin], [], [], 0.1)[0]: lines.append(sys.stdin.readline())\n"
            "        break\n"
            "sys.stdout.write('\\nAllow once? [y/n]\\n'); sys.stdout.flush()\n"
            "import time; time.sleep(15)\n",
            encoding="utf-8",
        )
        agy.chmod(0o755)

        # Restrict PATH to stub_bin + standard system dirs WITHOUT `~/.local/bin` (no `hc`)
        no_hc_path = f"{self.stub_bin}:/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin"
        disp = self._cli(
            "fleet", "dispatch",
            "--goal", "Auto fallback + report-only + mid-run dialog test",
            "--worker", "rep:omp:ro:write report only",
            "--worker", "dlg:agy:ro:hit interactive allow dialog",
            "--json",
            extra_env={"PATH": no_hc_path},
        )
        self.assertEqual(disp.returncode, 0, disp.stdout + disp.stderr)
        mf = json.loads(disp.stdout)
        self.assertEqual(mf["backend"], "tmux")

        w_res = self._cli("fleet", "wait", "--timeout", "15", "--json", extra_env={"PATH": no_hc_path})
        self.assertEqual(w_res.returncode, 0, w_res.stdout + w_res.stderr)
        w_data = json.loads(w_res.stdout)
        self.assertFalse(w_data["all_settled"])
        self.assertEqual(w_data["still_working"], [])
        by_name = {w["name"]: w for w in w_data["workers"]}
        self.assertEqual(by_name["rep"]["live_status"], "done")
        self.assertEqual(by_name["dlg"]["live_status"], "blocked")
        self.assertEqual(len(w_data["blocked_or_attention"]), 1)
        self.assertEqual(w_data["blocked_or_attention"][0]["name"], "dlg")
        self.assertIn("Allow once?", w_data["blocked_or_attention"][0]["screen_tail"])

        self._cli("fleet", "clean", "--purge", "--json", extra_env={"PATH": no_hc_path})


class PtyRealBackendTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(prefix="baton-pty-test-")
        self.home = pathlib.Path(self.tmp.name).resolve()
        self.addCleanup(self.tmp.cleanup)

        self.sock_tmp = tempfile.TemporaryDirectory(prefix="bp-", dir="/tmp")
        self.addCleanup(self.sock_tmp.cleanup)
        self.sock_dir = pathlib.Path(self.sock_tmp.name).resolve()
        os.chmod(self.sock_dir, 0o700)
        self.stub_bin = self.home / "bin"
        self.stub_bin.mkdir()
        # Trust dialogs are tested separately; native must not auto-confirm them.
        self._write_stub_cli("codex", trust_prompt=False, probe_osc=True)
        self._write_stub_cli("pi", trust_prompt=False, probe_osc=False)

        py_dir = str(pathlib.Path(sys.executable).resolve().parent)
        self.env = dict(
            os.environ,
            HOME=str(self.home),
            AGENT_BATON_HOME=str(self.home / ".agent-baton"),
            BATON_PTY_SOCK_DIR=str(self.sock_dir),
            BATON_TMUX_BIN="",
            BATON_TEST="1",
            GIT_CONFIG_GLOBAL=os.devnull,
            GIT_CONFIG_SYSTEM=os.devnull,
            PATH=f"{self.stub_bin}:{py_dir}:/usr/bin:/bin",
        )
        for k in ("BATON_HC_BIN", "HC_TERMINAL_ID", "TMUX", "TMUX_PANE", "BATON_FLEET_BACKEND"):
            self.env.pop(k, None)

        self.repo = self.home / "repo"
        self.repo.mkdir()
        self._git("init", "-q")
        self._git("config", "user.email", "t@t.t")
        self._git("config", "user.name", "Test")
        (self.repo / "app.py").write_text("def greet():\n    return 'hello'\n", encoding="utf-8")
        (self.repo / ".env").write_text("SECRET=1\n", encoding="utf-8")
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

    def _write_stub_cli(self, name: str, *, trust_prompt: bool, probe_osc: bool) -> None:
        script = f"""#!/usr/bin/env python3
import json, os, pathlib, re, select, sys, termios, tty

probe_ok = False
if {probe_osc!r}:
    # Probe OSC 7501 capability just like Claude Code / OMP do
    fd = sys.stdin.fileno()
    old = termios.tcgetattr(fd)
    try:
        tty.setcbreak(fd)
        sys.stdout.write("\\x1b]7501;?\\x1b\\\\")
        sys.stdout.flush()
        buf = ""
        import time
        end = time.monotonic() + 1.5
        while time.monotonic() < end:
            if select.select([fd], [], [], 0.1)[0]:
                buf += os.read(fd, 256).decode("utf-8", "ignore")
                if "7501;?:states=" in buf:
                    probe_ok = True
                    break
    finally:
        termios.tcsetattr(fd, termios.TCSADRAIN, old)

def emit_osc(st):
    if {probe_osc!r} and probe_ok:
        sys.stdout.write(f"\\x1b]7501;state={{st}}:app={name}\\x1b\\\\")
        sys.stdout.flush()

if {trust_prompt!r}:
    sys.stdout.write("Trust this folder?\\n❯ 1. No, exit\\n  2. Yes, proceed\\n")
    sys.stdout.flush()
    fd = sys.stdin.fileno()
    old = termios.tcgetattr(fd)
    try:
        tty.setcbreak(fd)
        seen = ""
        while True:
            b = os.read(fd, 16).decode("utf-8", "ignore")
            seen += b
            if "\\r" in seen or "\\n" in seen:
                break
    finally:
        termios.tcsetattr(fd, termios.TCSADRAIN, old)

sys.stdout.write("\\x1b[?2004h")
emit_osc("idle")
sys.stdout.write("\\n❯ ")
sys.stdout.flush()

lines = []
while True:
    ln = sys.stdin.readline()
    if not ln:
        sys.exit(0)
    lines.append(ln)
    text = "".join(lines)
    if ".done.json" in text:
        while select.select([sys.stdin], [], [], 0.15)[0]:
            extra = sys.stdin.readline()
            if not extra:
                break
            lines.append(extra)
        break

prompt = "".join(lines)
emit_osc("working")
m_rep = re.search(r"to:\\s*`([^`]+)`", prompt)
m_done = re.search(r"([/A-Za-z0-9_.-]+\\.done\\.json)", prompt)
rpath = pathlib.Path(m_rep.group(1)) if m_rep else None
dpath = pathlib.Path(m_done.group(1)) if m_done else None

if "{name}" == "pi":
    cwd = pathlib.Path.cwd()
    (cwd / "app.py").write_text("def greet():\\n    return 'pty-pi-patched'\\n", encoding="utf-8")

if rpath:
    rpath.parent.mkdir(parents=True, exist_ok=True)
    rpath.write_text(f"### PTY report from {name}\\n- probe_ok={{probe_ok}}\\n", encoding="utf-8")
if dpath:
    dpath.parent.mkdir(parents=True, exist_ok=True)
    dpath.write_text(json.dumps({{"status": "done", "summary": f"{name} ok"}}), encoding="utf-8")

emit_osc("idle")
sys.stdout.write("\\n❯ ")
sys.stdout.flush()

while True:
    ln = sys.stdin.readline()
    if not ln:
        break
    cleaned = ln.replace("\\x1b[200~", "").replace("\\x1b[201~", "").strip()
    if cleaned:
        emit_osc("working")
        if rpath:
            rpath.write_text(rpath.read_text("utf-8") + f"\\nFollowup: {{cleaned}}\\n", "utf-8")
        if dpath:
            dpath.write_text(json.dumps({{"status": "done", "summary": "followup ok"}}), "utf-8")
        emit_osc("idle")
        sys.stdout.write("\\n❯ ")
        sys.stdout.flush()
"""
        p = self.stub_bin / name
        p.write_text(script, encoding="utf-8")
        p.chmod(0o755)

    def test_pty_send_timeout_then_single_stop_preserves_sibling(self):
        stub = self.stub_bin / "pi"
        stub.write_text(stub.read_text(encoding="utf-8").replace(
            '    if cleaned:\n        emit_osc("working")',
            '    if cleaned:\n        emit_osc("working")\n        if cleaned == "slow":\n            import time\n            time.sleep(30)',
        ), encoding="utf-8")
        dispatched = self._cli("fleet", "dispatch", "--backend", "pty", "--goal", "timeout then stop",
                               "--worker", "fix:pi:rw:patch app", "--worker", "audit:codex:ro:inspect app", "--json")
        self.assertEqual(dispatched.returncode, 0, dispatched.stdout + dispatched.stderr)
        manifest = json.loads(dispatched.stdout)
        self.addCleanup(lambda: self._cli("fleet", "clean", manifest["run_id"], "--purge", "--json"))
        initial = self._cli("fleet", "wait", manifest["run_id"], "--timeout", "15", "--json")
        self.assertEqual(initial.returncode, 0, initial.stdout + initial.stderr)
        self.assertTrue(json.loads(initial.stdout)["all_settled"])
        fix, audit = manifest["workers"]
        report = pathlib.Path(fix["report_path"])
        original = report.read_text(encoding="utf-8")
        sent = self._cli("fleet", "send", "fix", "slow", "--run-id", manifest["run_id"],
                         "--wait", "--timeout", "1", "--json")
        self.assertEqual(sent.returncode, 2, sent.stdout + sent.stderr)
        result = json.loads(sent.stdout)
        self.assertTrue(result["delivered"])
        self.assertTrue(result["timed_out"])
        self.assertFalse(result["settled"])
        self.assertEqual(result["round"], 2)
        rdir = self.repo / ".agent-baton" / "fleets" / manifest["run_id"]
        saved = json.loads((rdir / "manifest.json").read_text(encoding="utf-8"))["workers"][0]
        self.assertEqual(saved["round"], 2)
        self.assertTrue(saved["last_wait_timeout"])
        self.assertTrue(saved["last_delivered_at"])
        collected = json.loads(self._cli("fleet", "collect", manifest["run_id"], "--json").stdout)
        self.assertTrue(collected["workers"][0]["stale_report"])
        stopped = self._cli("fleet", "stop", "fix", "--run-id", manifest["run_id"], "--json")
        self.assertEqual(stopped.returncode, 0, stopped.stdout + stopped.stderr)
        self.assertTrue(json.loads(stopped.stdout)["stopped"])
        self.assertTrue(pathlib.Path(fix["sandbox"]).is_dir())
        self.assertEqual(report.read_text(encoding="utf-8"), original)
        self.assertTrue(pathlib.Path(audit["sock_path"]).exists())
        still_usable = self._cli("fleet", "send", "audit", "check sibling", "--run-id", manifest["run_id"],
                                 "--wait", "--timeout", "10", "--json")
        self.assertEqual(still_usable.returncode, 0, still_usable.stdout + still_usable.stderr)
        self.assertTrue(json.loads(still_usable.stdout)["delivered"])
        waited = json.loads(self._cli("fleet", "wait", manifest["run_id"], "--timeout", "10", "--json").stdout)
        self.assertIn("fix", waited["stopped_workers"])
        self.assertTrue(waited["all_settled"])

    def test_pty_full_lifecycle_auto_fallback_without_hc_or_tmux(self):
        # Neither hc nor tmux available -> `auto` selects `pty`!
        disp = self._cli(
            "fleet", "dispatch",
            "--goal", "Verify zero-dependency Python PtyBackend end to end",
            "--context-file", "app.py:1-2",
            "--worker", "audit:codex:ro:Inspect app.py",
            "--worker", "fix:pi:rw:Patch app.py",
            "--json",
        )
        self.assertEqual(disp.returncode, 0, disp.stdout + disp.stderr)
        manifest = json.loads(disp.stdout)
        self.assertEqual(manifest["backend"], "pty")
        self.assertFalse((self.home / ".config" / "herdr-core").exists())
        for w in manifest["workers"]:
            self.assertTrue(w["first_message"]["sent"], w["first_message"])
            self.assertIn("baton fleet attach", w["attach_cmd"])
            self.assertTrue(pathlib.Path(w["sock_path"]).exists())

        w_res = self._cli("fleet", "wait", "--timeout", "20", "--json")
        self.assertEqual(w_res.returncode, 0, w_res.stdout + w_res.stderr)
        w_data = json.loads(w_res.stdout)
        self.assertEqual(w_data["backend"], "pty")
        self.assertTrue(w_data["all_settled"])

        c_res = self._cli("fleet", "collect", "--diff", "fix", "--full", "audit", "--json")
        self.assertEqual(c_res.returncode, 0, c_res.stderr)
        c_data = json.loads(c_res.stdout)
        self.assertTrue(c_data["ro_workspace_clean"])
        audit_w = next(w for w in c_data["workers"] if w["name"] == "audit")
        self.assertIn("probe_ok=True", audit_w["summary"])
        fix_w = next(w for w in c_data["workers"] if w["name"] == "fix")
        self.assertIn("pty-pi-patched", fix_w["patch"])

        s_res = self._cli("fleet", "send", "audit", "Recheck line 1", "--wait", "--timeout", "15", "--json")
        self.assertEqual(s_res.returncode, 0, s_res.stdout + s_res.stderr)
        c2 = json.loads(self._cli("fleet", "collect", "--full", "audit", "--json").stdout)
        audit_w2 = next(w for w in c2["workers"] if w["name"] == "audit")
        self.assertIn("Followup: Recheck line 1", audit_w2["summary"])

        ap = json.loads(self._cli("fleet", "apply", "--pick", "fix", "--json").stdout)
        self.assertTrue(ap["applied"])
        self.assertEqual((self.repo / "app.py").read_text("utf-8"), "def greet():\n    return 'pty-pi-patched'\n")

        cl = json.loads(self._cli("fleet", "clean", "--json").stdout)
        self.assertEqual(cl["backend"], "pty")
        self.assertEqual(len(cl["cleaned_terminals"]), 2)
        self.assertTrue(pathlib.Path(fix_w["report_path"]).is_file())
        for w in manifest["workers"]:
            self.assertFalse(pathlib.Path(w["sock_path"]).exists())

    def test_pty_attach_interactive_tty_and_ctrl_backslash_detach(self):
        import pty, select, time
        omp = self.stub_bin / "omp"
        omp.write_text(
            "#!/usr/bin/env python3\n"
            "import sys\n"
            "sys.stdout.write('\\nREADY_FOR_ATTACH> '); sys.stdout.flush()\n"
            "for ln in sys.stdin:\n"
            "    s = ln.strip()\n"
            "    if s:\n"
            "        sys.stdout.write(f'ATTACH_ECHO:{s}\\n'); sys.stdout.flush()\n",
            encoding="utf-8",
        )
        omp.chmod(0o755)

        disp = self._cli(
            "fleet", "dispatch", "--backend", "pty",
            "--goal", "Attach interactive test",
            "--worker", "term:omp:ro:Wait for attach",
            "--json",
        )
        self.assertEqual(disp.returncode, 0, disp.stdout + disp.stderr)
        mf = json.loads(disp.stdout)
        self.assertTrue(mf["workers"][0]["first_message"]["sent"], mf["workers"][0]["first_message"])

        master_fd, slave_fd = pty.openpty()
        try:
            proc = subprocess.Popen(
                [str(CLI), "fleet", "attach", "--project", str(self.repo), "term"],
                stdin=slave_fd, stdout=slave_fd, stderr=slave_fd,
                cwd=self.repo, env=self.env, close_fds=True, start_new_session=True,
            )
            os.close(slave_fd)
            slave_fd = -1

            def read_until(needle: bytes, timeout: float = 5.0) -> bytes:
                buf = b""
                end = time.monotonic() + timeout
                while time.monotonic() < end:
                    if select.select([master_fd], [], [], 0.1)[0]:
                        chunk = os.read(master_fd, 4096)
                        if not chunk:
                            break
                        buf += chunk
                        if needle in buf:
                            return buf
                return buf

            # The startup banner can scroll out of the retained screen. Wait
            # for the final prompt line, not any early echo of a partial write.
            prompt_end = b"ATTACH_ECHO:Always keep your written report and full final response; never bypass sandboxes or permissions."
            screen_out = read_until(prompt_end)
            self.assertIn(prompt_end, screen_out)

            os.write(master_fd, b"hello_from_user\r")
            echoed = read_until(b"ATTACH_ECHO:hello_from_user")
            self.assertIn(b"ATTACH_ECHO:hello_from_user", echoed)

            # Detach with Ctrl+\ (0x1c) — attach exits 0, worker stays live!
            os.write(master_fd, b"\x1c")
            rc = proc.wait(timeout=5)
            self.assertEqual(rc, 0)
        finally:
            if slave_fd >= 0:
                os.close(slave_fd)
            os.close(master_fd)

        # Worker MUST still be alive after detach and accept follow-up `send`!
        s_res = self._cli("fleet", "send", "term", "still_alive_after_detach", "--json")
        self.assertEqual(s_res.returncode, 0, s_res.stdout + s_res.stderr)
        time.sleep(0.3)
        c_res = json.loads(self._cli("fleet", "collect", "--full", "term", "--json").stdout)
        self.assertIn("ATTACH_ECHO:still_alive_after_detach", c_res["workers"][0]["summary"])
        self._cli("fleet", "clean", "--purge", "--json")

    def test_pty_dispatch_auto_confirms_workspace_trust_prompt(self):
        # A real PTY runs only the local stub CLI, never a model or MCP server.
        self._write_stub_cli("codex", trust_prompt=True, probe_osc=True)
        for policy in ("native", "restricted"):
            with self.subTest(policy=policy):
                disp = self._cli(
                    "fleet", "dispatch", "--backend", "pty", "--bg",
                    "--permissions", policy, "--goal", "Test workspace trust",
                    "--worker", "audit:codex:ro:Inspect app.py", "--json",
                )
                self.assertEqual(disp.returncode, 0, disp.stdout + disp.stderr)
                manifest = json.loads(disp.stdout)
                try:
                    first = manifest["workers"][0]["first_message"]
                    self.assertTrue(first["sent"], first)
                finally:
                    cleaned = self._cli("fleet", "clean", manifest["run_id"], "--purge", "--json")
                    self.assertEqual(cleaned.returncode, 0, cleaned.stdout + cleaned.stderr)

    def test_pty_canonical_echo_long_prompt_is_complete_once(self):
        import re, time
        omp = self.stub_bin / "omp"
        omp.write_text(
            "#!/usr/bin/env python3\n"
            "import sys\n"
            "sys.stdout.write('\\nREADY_FOR_ATTACH> '); sys.stdout.flush()\n"
            "for ln in sys.stdin:\n"
            "    s = ln.strip()\n"
            "    if s:\n"
            "        sys.stdout.write(f'LONG_ECHO:{s}\\n'); sys.stdout.flush()\n",
            encoding="utf-8",
        )
        omp.chmod(0o755)
        # Many short lines exceed PTY queue capacity without exceeding the
        # canonical line limit. Default canonical/ECHO termios stay untouched.
        task_lines = [f"CANONICAL_LINE_{i:03d}:" + "X" * 80 for i in range(50)]
        task = "\n".join(task_lines)
        self.assertGreater(len(task.encode("utf-8")), 4096)
        try:
            disp = self._cli(
                "fleet", "dispatch", "--backend", "pty",
                "--goal", "Complete long canonical input without duplicate delivery",
                "--worker", f"long:omp:ro:{task}", "--json",
            )
            self.assertEqual(disp.returncode, 0, disp.stdout + disp.stderr)
            worker = json.loads(disp.stdout)["workers"][0]
            self.assertTrue(worker["first_message"]["sent"], worker["first_message"])
            log_path = pathlib.Path(worker["log_path"])

            def read_echoes_until(expected: str) -> list[str]:
                deadline = time.monotonic() + 5.0
                while True:
                    # Kernel input echo and application output share a stream;
                    # an application tag can follow a partial kernel echo line.
                    echoes = re.findall(r"LONG_ECHO:[^\r\n]*", log_path.read_text("utf-8"))
                    if expected in echoes or time.monotonic() >= deadline:
                        return echoes
                    time.sleep(0.02)

            prompt_end = "LONG_ECHO:Always keep your written report and full final response; never bypass sandboxes or permissions."
            echoes = read_echoes_until(prompt_end)
            self.assertIn(prompt_end, echoes)
            self.assertEqual(sum(line.startswith("LONG_ECHO:[Baton Fleet Run ") for line in echoes), 1)
            self.assertEqual([line for line in echoes if line.startswith("LONG_ECHO:CANONICAL_LINE_")],
                             ["LONG_ECHO:" + line for line in task_lines])

            sent = self._cli("fleet", "send", "long", "CANONICAL_FOLLOWUP", "--json")
            self.assertEqual(sent.returncode, 0, sent.stdout + sent.stderr)
            echoes = read_echoes_until("LONG_ECHO:CANONICAL_FOLLOWUP")
            self.assertEqual(echoes.count("LONG_ECHO:CANONICAL_FOLLOWUP"), 1)
        finally:
            self._cli("fleet", "clean", "--purge", "--json")

    def test_pty_blocked_and_mid_dispatch_rollback(self):
        from unittest import mock
        with mock.patch.dict(os.environ, self.env):
            fm = bf.FleetManager(bf.Store(self.home / ".agent-baton"))
            orig_spawn = bf.PtyBackend.spawn_worker
            calls = {"n": 0}
            def boom_second(self_b, *a, **kw):
                calls["n"] += 1
                if calls["n"] == 2:
                    raise RuntimeError("simulated pty failure")
                return orig_spawn(self_b, *a, **kw)
            with mock.patch.object(bf.PtyBackend, "spawn_worker", boom_second):
                with self.assertRaises(RuntimeError):
                    fm.dispatch(
                        self.repo, goal="pty rollback", backend="pty",
                        worker_specs=["w1:codex:ro:ok", "w2:pi:rw:boom"],
                    )
        self.assertEqual(list(self.sock_dir.glob("*.sock")), [])
        self.assertEqual(list((self.repo / ".agent-baton" / "fleets").glob("fl-*")), [])

    def test_pty_large_payload_invalid_base64_and_pid_reuse_safety(self):
        # 1) >64KB follow-up message over Unix socket MUST NOT truncate or drop response
        omp = self.stub_bin / "omp"
        omp.write_text(
            "#!/usr/bin/env python3\n"
            "import os, pathlib, re, select, sys, termios, tty\n"
            "fd = sys.stdin.fileno()\n"
            "tty.setcbreak(fd)\n"
            "def read_msg():\n"
            "    buf = bytearray()\n"
            "    while True:\n"
            "        if not select.select([fd], [], [], 12.0)[0]: break\n"
            "        b = os.read(fd, 65536)\n"
            "        if not b: break\n"
            "        buf.extend(b)\n"
            "        if b'\\r' in b or b'\\n' in b:\n"
            "            if not select.select([fd], [], [], 0.25)[0]: break\n"
            "    return buf.decode('utf-8', 'ignore')\n"
            "sys.stdout.write('\\n❯ '); sys.stdout.flush()\n"
            "p1 = ''\n"
            "while '.done.json' not in p1:\n"
            "    p1 += read_msg()\n"
            "m = re.search(r'to:\\s*`([^`]+)`', p1)\n"
            "rpath = pathlib.Path(m.group(1))\n"
            "rpath.write_text('init\\n', 'utf-8')\n"
            "sys.stdout.write('\\n❯ '); sys.stdout.flush()\n"
            "big = read_msg()\n"
            "rpath.write_text(f'LEN={len(big.strip())}\\n', 'utf-8')\n"
            "sys.stdout.write('\\n❯ '); sys.stdout.flush()\n"
            "import time; time.sleep(10)\n",
            encoding="utf-8",
        )
        omp.chmod(0o755)
        disp = self._cli(
            "fleet", "dispatch", "--backend", "pty", "--goal", "large payload test",
            "--worker", "big:omp:ro:wait big", "--json",
        )
        self.assertEqual(disp.returncode, 0, disp.stdout + disp.stderr)
        mf = json.loads(disp.stdout)
        sock_path = mf["workers"][0]["sock_path"]
        w1 = self._cli("fleet", "wait", "--timeout", "15", "--json")
        self.assertEqual(w1.returncode, 0, w1.stdout + w1.stderr)

        # Malformed base64 must return {"ok": False} instead of crashing the holder
        bad_resp = bf.PtyBackend._sock_call(sock_path, {"op": "write", "data_b64": "!!!not-base64!!!"})
        self.assertIsNotNone(bad_resp)
        self.assertFalse(bad_resp["ok"])

        # >70KB message succeeds cleanly without settling on Turn 1's report
        big_msg = "X" * 72000
        s_res = self._cli("fleet", "send", "big", big_msg, "--wait", "--timeout", "15", "--json")
        self.assertEqual(s_res.returncode, 0, s_res.stdout + s_res.stderr)
        col = json.loads(self._cli("fleet", "collect", "--json").stdout)
        self.assertIn("LEN=72000", col["workers"][0]["summary"])
        self._cli("fleet", "clean", "--purge", "--json")

        # 2) PID-reuse safety & stale-socket attach error
        from unittest import mock
        state_file = self.home / "dead_state.json"
        state_file.write_text(json.dumps({"alive": False, "pid": 999999, "holder_pid": 999998, "exit_code": 0}), "utf-8")
        pt = bf.PtyBackend()
        with mock.patch("os.kill") as m_kill, mock.patch("os.killpg") as m_killpg:
            pt.terminate_worker({
                "name": "dead", "terminal": "pty-dead",
                "sock_path": str(self.sock_dir / "missing.sock"),
                "state_path": str(state_file),
                "holder_pid": 999998, "pty_pid": 999999,
            })
            m_kill.assert_not_called()
            m_killpg.assert_not_called()

        stale_sock = self.sock_dir / "stale.sock"
        stale_sock.write_text("", "utf-8")
        with mock.patch("sys.stdin.isatty", return_value=True), mock.patch("sys.stdout.isatty", return_value=True):
            with self.assertRaises(RuntimeError):
                pt.attach_worker({"name": "stale", "sock_path": str(stale_sock)})

    def test_stream4_sandbox_rollback_on_failure_and_apply_symlink_guard(self):
        from unittest import mock
        # 1. _create_rw_sandbox cleans up created git worktree if overlay copy fails midway
        store = bf.Store(self.home / ".agent-baton")
        orch = bf.FleetManager(store)
        sbox_cleanup = self.home / "sbox-cleanup-err"
        with mock.patch("baton_fleet.shutil.copy2", side_effect=OSError("disk full")):
            (self.repo / "overlay_untracked.txt").write_text("u\n", encoding="utf-8")
            with self.assertRaises(OSError):
                orch._create_rw_sandbox(self.repo, sbox_cleanup, "worktree")
        wt_list = subprocess.check_output(["git", "worktree", "list", "--porcelain"], cwd=self.repo, text=True)
        self.assertNotIn("sbox-cleanup-err", wt_list)

        # 2. apply_worker does NOT copy backup through a symlink escaping project root
        outside = self.home / "outside_secret.txt"
        outside.write_text("top-secret\n", encoding="utf-8")
        esc_link = self.repo / "escape_link.txt"
        esc_link.symlink_to(outside)
        rdir = self.repo / ".agent-baton" / "fleets" / "run-sym"
        sbox = rdir / "sandboxes" / "w1"
        sbox.mkdir(parents=True)
        subprocess.run(["git", "init", "-q"], cwd=sbox, check=True)
        subprocess.run(["git", "config", "user.email", "f@local"], cwd=sbox, check=True)
        subprocess.run(["git", "config", "user.name", "Fleet"], cwd=sbox, check=True)
        (sbox / "escape_link.txt").write_text("baseline\n", encoding="utf-8")
        subprocess.run(["git", "add", "escape_link.txt"], cwd=sbox, check=True)
        subprocess.run(
            ["git", "commit", "-qm", "wip: base"],
            cwd=sbox, check=True, env=dict(os.environ, GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_SYSTEM=os.devnull),
        )
        base_sha = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=sbox, text=True).strip()
        (sbox / "escape_link.txt").write_text("modified\n", encoding="utf-8")
        manifest = {
            "run_id": "run-sym", "status": "running", "isolation": "worktree",
            "workers": [{"name": "w1", "agent": "codex", "mode": "rw", "sandbox": str(sbox), "baseline_sha": base_sha, "terminal": "t1", "report_path": str(rdir / "w1.md")}],
        }
        bf.atomic_write(rdir / "manifest.json", json.dumps(manifest))
        with mock.patch.object(bf.HcBackend, "inspect_worker", return_value={
            "live_status": "done", "working": False, "settled": True,
        }), self.assertRaisesRegex(RuntimeError, "git apply check failed"):
            orch.apply_worker(self.repo, run_id="run-sym", worker_name="w1")
        backup_file = rdir / "pre-apply-backup-w1" / "escape_link.txt"
        # Either not backed up as regular file from outside target, or symlink itself copied without dereferencing outside target
        if backup_file.exists():
            self.assertTrue(backup_file.is_symlink())

    def test_non_git_directory_ro_lifecycle_and_central_storage(self):
        plain = self.home / "plain-workspace"
        plain.mkdir()
        (plain / "notes.txt").write_text("hello world\n", encoding="utf-8")
        other = self.home / "other-plain"
        other.mkdir()

        # 1) Non-existent directory fails cleanly instead of silently creating state
        missing = self._cli("fleet", "list", "--project", str(self.home / "no-such-dir"), "--json")
        self.assertNotEqual(missing.returncode, 0)

        # 2) `:rw:` workers are rejected in non-Git directories
        rw_fail = self._cli(
            "fleet", "dispatch", "--project", str(plain), "--backend", "pty",
            "--goal", "Try rw outside git", "--worker", "w1:codex:rw:edit file", "--json",
        )
        self.assertNotEqual(rw_fail.returncode, 0)
        self.assertIn("git", (rw_fail.stdout + rw_fail.stderr).lower())

        # 3) Full `:ro:` lifecycle in non-Git directory using real PtyBackend (zero hc/tmux)
        non_git_stub_bin = self.home / "non_git_stubs"
        non_git_stub_bin.mkdir(exist_ok=True)
        py_exec = sys.executable
        codex = non_git_stub_bin / "codex"
        codex.write_text(
            f"#!{py_exec}\n"
            "import json, pathlib, re, select, sys, time\n"
            "sys.stdout.write('\\x1b]7501;state=idle:app=codex\\x1b\\\\\\n❯ '); sys.stdout.flush()\n"
            "lines = []\n"
            "while True:\n"
            "    ln = sys.stdin.readline()\n"
            "    if not ln: sys.exit(0)\n"
            "    lines.append(ln)\n"
            "    if '.done.json' in ''.join(lines):\n"
            "        while select.select([sys.stdin], [], [], 0.15)[0]: lines.append(sys.stdin.readline())\n"
            "        break\n"
            "txt = ''.join(lines)\n"
            "m_r = re.search(r'to:\\s*`([^`]+)`', txt)\n"
            "m_d = re.search(r'([/A-Za-z0-9_.-]+\\.done\\.json)', txt)\n"
            "if m_r:\n"
            "    rp = pathlib.Path(m_r.group(1)); rp.parent.mkdir(parents=True, exist_ok=True)\n"
            "    rp.write_text(f'Plain report in {pathlib.Path.cwd()}\\n', encoding='utf-8')\n"
            "if m_d:\n"
            "    dp = pathlib.Path(m_d.group(1)); dp.parent.mkdir(parents=True, exist_ok=True)\n"
            "    dp.write_text(json.dumps({'status': 'done', 'summary': 'plain-ro ok'}), encoding='utf-8')\n"
            "sys.stdout.write('\\x1b]7501;state=idle:app=codex\\x1b\\\\\\n❯ '); sys.stdout.flush()\n"
            "while True:\n"
            "    ln = sys.stdin.readline()\n"
            "    if not ln: break\n"
            "    if ln.strip():\n"
            "        if m_r: pathlib.Path(m_r.group(1)).write_text('Followup ok\\n', encoding='utf-8')\n"
            "        sys.stdout.write('\\x1b]7501;state=idle:app=codex\\x1b\\\\\\n❯ '); sys.stdout.flush()\n",
            encoding="utf-8",
        )
        codex.chmod(0o755)
        pty_env = {"PATH": f"{non_git_stub_bin}:/usr/bin:/bin", "BATON_HC_BIN": "", "BATON_TMUX_BIN": ""}

        disp = self._cli(
            "fleet", "dispatch", "--project", str(plain), "--backend", "pty",
            "--goal", "Audit non-git folder", "--worker", "auditor:codex:ro:Summarize notes.txt", "--json",
            extra_env=pty_env,
        )
        self.assertEqual(disp.returncode, 0, disp.stdout + disp.stderr)
        mf = json.loads(disp.stdout)
        self.assertFalse(mf.get("is_git"))
        self.assertEqual(pathlib.Path(mf["project"]).resolve(), plain.resolve())
        # Option 1A: non-git workspace must NOT be polluted with `.agent-baton/`!
        self.assertFalse((plain / ".agent-baton").exists())
        self.assertTrue(pathlib.Path(mf["brief_path"]).is_relative_to(self.home / ".agent-baton" / "non-git-fleets"))
        # attach_cmd must preserve `--project <plain>` rather than mangling rdir.parent.parent.parent!
        self.assertIn(str(plain), mf["workers"][0]["attach_cmd"])
        self.assertNotIn("non-git-fleets", mf["workers"][0]["attach_cmd"])

        # Namespace isolation across different non-git folders
        listed_plain = json.loads(self._cli("fleet", "list", "--project", str(plain), "--json").stdout)
        self.assertEqual(len(listed_plain), 1)
        self.assertEqual(listed_plain[0]["run_id"], mf["run_id"])
        listed_other = json.loads(self._cli("fleet", "list", "--project", str(other), "--json").stdout)
        self.assertEqual(listed_other, [])

        w_res = json.loads(self._cli("fleet", "wait", "--project", str(plain), "--timeout", "15", "--json").stdout)
        self.assertTrue(w_res["all_settled"])

        col_txt = self._cli("fleet", "collect", "--project", str(plain))
        self.assertEqual(col_txt.returncode, 0, col_txt.stderr)
        # Non-git collect must NOT emit bogus "unexpected main-workspace changes" warning!
        self.assertNotIn("WARNING: unexpected main-workspace changes", col_txt.stdout)
        self.assertIn("Plain report", col_txt.stdout)

        s_res = self._cli("fleet", "send", "--project", str(plain), "auditor", "check detail", "--json")
        self.assertEqual(s_res.returncode, 0, s_res.stdout + s_res.stderr)

        app_fail = self._cli("fleet", "apply", "--project", str(plain), "--pick", "auditor", "--json")
        self.assertNotEqual(app_fail.returncode, 0)

        cln = self._cli("fleet", "clean", "--project", str(plain), "--purge", "--json")
        self.assertEqual(cln.returncode, 0, cln.stdout + cln.stderr)
        self.assertEqual(json.loads(self._cli("fleet", "list", "--project", str(plain), "--json").stdout), [])

        # Edge case: dispatching inside HOME (`self.home`) keeps separate non-git storage too
        disp_home = self._cli(
            "fleet", "dispatch", "--project", str(self.home), "--backend", "pty",
            "--goal", "Home dir ro check", "--worker", "auditor:codex:ro:Check home", "--json",
            extra_env=pty_env,
        )
        self.assertEqual(disp_home.returncode, 0, disp_home.stdout + disp_home.stderr)
        mf_home = json.loads(disp_home.stdout)
        self.assertTrue(pathlib.Path(mf_home["brief_path"]).is_relative_to(self.home / ".agent-baton" / "non-git-fleets"))
        self._cli("fleet", "clean", "--project", str(self.home), "--purge", "--json")

    def _make_fake_herdr_harness(self, suffix: str = "herdr"):
        fake_hc = self.home / f"fake_hc_{suffix}.py"
        fake_hc.write_text(FAKE_HC_SCRIPT, encoding="utf-8")
        fake_hc.chmod(0o755)
        hc_state_file = self.home / f"hc_state_{suffix}.json"
        tpl_dir = self.home / f"hc_tpl_{suffix}"
        tpl_dir.mkdir(exist_ok=True)
        fake_herdr = self.home / f"fake_herdr_app_{suffix}.py"
        herdr_state = self.home / f"herdr_state_{suffix}.json"
        fake_herdr.write_text(
            (ROOT / "tests" / "fleet_herdr_stub.py").read_text("utf-8"),
            encoding="utf-8",
        )
        fake_herdr.chmod(0o755)
        env_herdr = {
            "BATON_HC_BIN": str(fake_hc),
            "FAKE_HC_STATE": str(hc_state_file),
            "BATON_HC_TEMPLATES_DIR": str(tpl_dir),
            "BATON_HERDR_APP_BIN": str(fake_herdr),
            "FAKE_HERDR_STATE": str(herdr_state),
            "HC_TERMINAL_ID": "t_caller",
        }
        return hc_state_file, herdr_state, env_herdr

    def test_herdr_stage_tabs_by_default_bg_opt_out_and_no_fallback(self):
        hc_state_file, herdr_state, env_herdr = self._make_fake_herdr_harness("herdr")

        # 1) First batch shares the caller tab; later batches get worker-only tabs.
        disp = self._cli(
            "fleet", "dispatch",
            "--goal", "Visible A1 fleet test",
            "--worker", "w1:codex:ro:scan 1",
            "--worker", "w2:agy:ro:scan 2",
            "--worker", "w3:grok:ro:scan 3",
            "--json",
            extra_env=env_herdr,
        )
        self.assertEqual(disp.returncode, 0, disp.stdout + disp.stderr)
        mf_default = json.loads(disp.stdout)
        self.assertEqual(mf_default["display_mode"], "split")
        self.assertTrue(mf_default["visible"])
        self.assertNotIn("peek_terminal", mf_default)
        hc_st = json.loads(hc_state_file.read_text("utf-8"))
        hs_st = json.loads(herdr_state.read_text("utf-8"))
        t_addrs = [w["terminal"] for w in mf_default["workers"]]
        self.assertEqual(mf_default["herdr_tab"], mf_default["stage_tab"])
        self.assertEqual(mf_default["stage_tab"], "tb_main")
        self.assertTrue(mf_default["stage_in_main_tab"])
        stage_tab = next(t for t in hs_st["tabs"] if t["id"] == mf_default["stage_tab"])
        self.assertEqual([t["terminal"] for t in stage_tab["terminals"]], ["t_caller", *t_addrs])
        self.assertEqual(stage_tab["name"], "main")

        do_calls = [c for c in hs_st["calls"] if c and c[0] == "do"]
        self.assertFalse(any(c[1] == "pane.split" for c in do_calls), f"broken pane.split must never be called: {do_calls}")
        self.assertEqual(sum(c[1] == "tab.rename" for c in do_calls), 0)
        keep_calls = [(c[1], json.loads(c[2])) for c in do_calls if c[1] == "terminal.keep"]
        self.assertEqual(
            [(p["terminal"], p.get("place")) for _, p in keep_calls],
            [(addr, "right") for addr in t_addrs],
        )
        # A second phase must leave the first phase's tab/terminals intact.
        first_tab_snapshot = dict(stage_tab)
        second = self._cli("fleet", "dispatch", "--stage", "phase two", "--goal", "next",
            "--worker", "later:codex:ro:lookup", "--json", extra_env=env_herdr)
        self.assertEqual(second.returncode, 0, second.stdout + second.stderr)
        mf_second = json.loads(second.stdout)
        self.assertNotEqual(mf_second["stage_tab"], mf_default["stage_tab"])
        self.assertTrue(mf_second["stage_name"].startswith("phase two · "))
        new_state = json.loads(herdr_state.read_text("utf-8"))
        self.assertEqual(next(t for t in new_state["tabs"] if t["id"] == mf_default["stage_tab"]), first_tab_snapshot)
        self.assertFalse(mf_second["stage_in_main_tab"])
        self.assertEqual(new_state["tabs"][0], first_tab_snapshot)
        self.assertEqual(sum(c[:2] == ["do", "tab.rename"] for c in new_state["calls"]), 1)
        self._cli("fleet", "clean", mf_default["run_id"], "--purge", "--json", extra_env=env_herdr)
        self._cli("fleet", "clean", mf_second["run_id"], "--purge", "--json", extra_env=env_herdr)

        # 2) `--bg` suppresses ALL Herdr GUI actions & space/tab labels
        herdr_state.unlink()
        hc_state_file.unlink()
        disp_bg = self._cli(
            "fleet", "dispatch", "--bg",
            "--goal", "Hidden background test",
            "--worker", "w1:codex:ro:scan 1", "--worker", "w2:agy:ro:scan 2",
            "--json",
            extra_env=env_herdr,
        )
        self.assertEqual(disp_bg.returncode, 0, disp_bg.stdout + disp_bg.stderr)
        mf_bg = json.loads(disp_bg.stdout)
        self.assertEqual(mf_bg["display_mode"], "background")
        self.assertFalse(mf_bg["visible"])
        self.assertNotIn("peek_terminal", mf_bg)
        hc_bg = json.loads(hc_state_file.read_text("utf-8"))
        for w in mf_bg["workers"]:
            labels = hc_bg["terms"][w["terminal"]].get("labels", {})
            self.assertNotIn("herdr.space", labels)
            self.assertNotIn("herdr.tab", labels)
        if herdr_state.exists():
            hs_bg = json.loads(herdr_state.read_text("utf-8"))
            self.assertEqual([c for c in hs_bg["calls"] if c and c[0] == "do"], [])
        self._cli("fleet", "clean", "--purge", "--json", extra_env=env_herdr)

        # 3) Explicit --split also places the first batch in the main tab.
        herdr_state.unlink(missing_ok=True)
        hc_state_file.unlink(missing_ok=True)
        disp_sp = self._cli(
            "fleet", "dispatch", "--split",
            "--goal", "Explicit split test",
            "--worker", "w1:codex:ro:scan 1", "--worker", "w2:agy:ro:scan 2",
            "--json",
            extra_env=env_herdr,
        )
        self.assertEqual(disp_sp.returncode, 0, disp_sp.stdout + disp_sp.stderr)
        mf_sp = json.loads(disp_sp.stdout)
        self.assertEqual(mf_sp["display_mode"], "split")
        self.assertTrue(mf_sp["visible"])
        self.assertNotIn("peek_terminal", mf_sp)
        hc_sp = json.loads(hc_state_file.read_text("utf-8"))
        hs_sp = json.loads(herdr_state.read_text("utf-8"))
        sp_addrs = [w["terminal"] for w in mf_sp["workers"]]
        self.assertEqual(mf_sp["stage_tab"], "tb_main")
        self.assertTrue(mf_sp["stage_in_main_tab"])
        sp_keep = [(c[1], json.loads(c[2])) for c in hs_sp["calls"] if c[:2] == ["do", "terminal.keep"]]
        self.assertEqual(
            [(p["terminal"], p.get("place")) for _, p in sp_keep],
            [(addr, "right") for addr in sp_addrs],
        )
        self._cli("fleet", "clean", "--purge", "--json", extra_env=env_herdr)

        # 4) Placement failure must not fall back to the old tab or headless mode.
        herdr_state.write_text(json.dumps({"calls": [], "fail_keep": True, "active_space": "sp_main", "active_tab": "tb_main"}), "utf-8")
        hc_state_file.unlink()
        disp_fb = self._cli(
            "fleet", "dispatch",
            "--goal", "Fallback label test",
            "--worker", "w1:codex:ro:scan 1", "--worker", "w2:agy:ro:scan 2",
            "--json",
            extra_env=env_herdr,
        )
        self.assertNotEqual(disp_fb.returncode, 0)
        self.assertIn("no current-tab fallback", disp_fb.stderr)
        failed_state = json.loads(herdr_state.read_text("utf-8"))
        self.assertEqual(failed_state["tabs"][0]["terminals"], [{"terminal": "t_caller", "pane": "p_main"}])
        self.assertEqual(sum(c[:2] == ["do", "terminal.keep"] for c in failed_state["calls"]), 1)

    def test_herdr_float_dispatch_peeks_once_after_delivery_and_sets_manifest(self):
        hc_state_file, herdr_state, env_herdr = self._make_fake_herdr_harness("float_ok")
        disp = self._cli(
            "fleet", "dispatch", "--float", "--backend", "hc",
            "--goal", "Float two workers test",
            "--worker", "w1:codex:ro:scan 1",
            "--worker", "w2:agy:ro:scan 2",
            "--json",
            extra_env=env_herdr,
        )
        self.assertEqual(disp.returncode, 0, disp.stdout + disp.stderr)
        mf = json.loads(disp.stdout)
        self.assertEqual(mf["backend"], "hc")
        self.assertEqual(mf["display_mode"], "float")
        self.assertFalse(mf["visible"])
        self.assertEqual(len(mf["workers"]), 2)
        w1_addr, w2_addr = mf["workers"][0]["terminal"], mf["workers"][1]["terminal"]
        self.assertEqual(mf["peek_terminal"], w1_addr)
        self.assertNotIn("herdr_tab", mf)

        saved_mf = json.loads((self.repo / ".agent-baton" / "fleets" / mf["run_id"] / "manifest.json").read_text("utf-8"))
        self.assertEqual(saved_mf["display_mode"], "float")
        self.assertEqual(saved_mf["peek_terminal"], w1_addr)
        self.assertFalse(saved_mf["visible"])

        hc_st = json.loads(hc_state_file.read_text("utf-8"))
        for w, addr in zip(mf["workers"], (w1_addr, w2_addr)):
            self.assertTrue(w["first_message"]["sent"], w["first_message"])
            self.assertEqual(hc_st["terms"][addr]["state"], "live")
            self.assertNotIn("keep", hc_st["terms"][addr])
            labels = hc_st["terms"][addr].get("labels", {})
            self.assertNotIn("herdr.space", labels)
            self.assertNotIn("herdr.tab", labels)
        self.assertEqual([s["target"] for s in hc_st["sent"]], [w1_addr, w2_addr])
        self.assertFalse(any(c and c[0] in ("keep", "label") for c in hc_st["cmds"]), hc_st["cmds"])

        hs_st = json.loads(herdr_state.read_text("utf-8"))
        do_calls = [c for c in hs_st["calls"] if c and c[0] == "do"]
        self.assertEqual(len(do_calls), 1, f"expected exactly one terminal.peek do call: {do_calls}")
        self.assertEqual(do_calls[0][1], "terminal.peek")
        self.assertEqual(json.loads(do_calls[0][2]), {"terminal": w1_addr})
        self.assertEqual(hs_st.get("peek_saw_sent"), [w1_addr, w2_addr])
        forbidden_ops = {"terminal.keep", "pane.split", "tab.new", "tab.rename", "tab.select", "pane.focus", "pane.resize"}
        self.assertFalse(any(c[1] in forbidden_ops for c in do_calls), do_calls)
        self._cli("fleet", "clean", "--purge", "--json", extra_env=env_herdr)

    def test_herdr_float_delivery_failure_rolls_back_before_peek(self):
        from unittest import mock
        hc_state_file, herdr_state, env_herdr = self._make_fake_herdr_harness("float_delivery_fail")
        def fail_delivery(backend, items):
            for index, (worker, _) in enumerate(items):
                worker["first_message"] = ({"sent": True} if index == 0 else
                                           {"sent": False, "reason": "worker authentication timeout"})
        with mock.patch.dict(os.environ, dict(self.env, **env_herdr), clear=True), \
                mock.patch.object(bf.FleetManager, "_bootstrap_and_deliver", side_effect=fail_delivery), \
                mock.patch.object(bf.HcBackend, "peek_ui") as peek:
            fm = bf.FleetManager(bf.Store(self.home / ".agent-baton"))
            with self.assertRaisesRegex(RuntimeError, "initial delivery to every worker"):
                fm.dispatch(self.repo, backend="hc", floating=True, goal="delivery failure",
                            worker_specs=["w1:agy:ro:scan", "w2:agy:ro:review"])
            peek.assert_not_called()
        remaining = json.loads(hc_state_file.read_text("utf-8"))["terms"]
        self.assertEqual(set(remaining), {"t_caller"}, "rollback must preserve the caller")
        calls = json.loads(herdr_state.read_text("utf-8"))["calls"]
        self.assertFalse(any(call and call[0] == "do" for call in calls))
        self.assertEqual(list((self.repo / ".agent-baton/fleets").glob("fl-*")), [])

    def test_herdr_float_rejects_conflicts_and_non_hc_backends_before_startup(self):
        from unittest import mock
        hc_state_file, _, env_herdr = self._make_fake_herdr_harness("float_conflicts")
        fleets_dir = self.repo / ".agent-baton" / "fleets"
        merged_env = dict(self.env, **env_herdr)

        with mock.patch.dict(os.environ, merged_env, clear=True):
            fm = bf.FleetManager(bf.Store(self.home / ".agent-baton"))
            for bad_kwargs in (
                {"bg": True},
                {"split": True},
                {"open_window": True},
                {"machine": "gpu-box"},
                {"backend": "tmux"},
                {"backend": "pty"},
            ):
                with self.subTest(bad_kwargs=bad_kwargs):
                    with self.assertRaises(ValueError):
                        fm.dispatch(
                            self.repo,
                            goal="float conflict check",
                            worker_specs=["w1:codex:ro:scan"],
                            floating=True,
                            **bad_kwargs,
                        )
                    self.assertFalse(hc_state_file.exists())
                    self.assertEqual(list(fleets_dir.glob("fl-*")), [])

        # Auto-resolved non-hc backend must fail explicitly before worker startup
        no_hc_env = dict(self.env, BATON_HC_BIN="", PATH=f"{self.stub_bin}:/usr/bin:/bin")
        with mock.patch.dict(os.environ, no_hc_env, clear=True):
            fm = bf.FleetManager(bf.Store(self.home / ".agent-baton"))
            with self.assertRaises(ValueError):
                fm.dispatch(
                    self.repo,
                    goal="float auto non-hc check",
                    worker_specs=["w1:codex:ro:scan"],
                    floating=True,
                )
            self.assertFalse(hc_state_file.exists())
            self.assertEqual(list(fleets_dir.glob("fl-*")), [])

        for cli_flags in (
            ["--float", "--bg"],
            ["--float", "--split"],
            ["--float", "--open"],
            ["--float", "--on", "gpu-box"],
            ["--float", "--backend", "tmux"],
            ["--float", "--backend", "pty"],
        ):
            with self.subTest(cli_flags=cli_flags):
                res = self._cli(
                    "fleet", "dispatch", *cli_flags,
                    "--goal", "cli conflict", "--worker", "w1:codex:ro:scan", "--json",
                    extra_env=env_herdr,
                )
                self.assertNotEqual(res.returncode, 0)
                self.assertFalse(hc_state_file.exists())
                self.assertEqual(list(fleets_dir.glob("fl-*")), [])

    def test_herdr_float_missing_ui_fails_without_leakage(self):
        hc_state_file, herdr_state, env_herdr = self._make_fake_herdr_harness("float_no_ui")
        fleets_dir = self.repo / ".agent-baton" / "fleets"

        # 1) Missing herdr-app binary
        env_no_bin = dict(env_herdr, BATON_HERDR_APP_BIN="")
        res_nobin = self._cli(
            "fleet", "dispatch", "--float", "--backend", "hc",
            "--goal", "missing herdr bin", "--worker", "w1:codex:ro:scan", "--json",
            extra_env=env_no_bin,
        )
        self.assertNotEqual(res_nobin.returncode, 0)
        self.assertFalse(hc_state_file.exists())
        self.assertEqual(list(fleets_dir.glob("fl-*")), [])
        self.assertFalse((fleets_dir / "latest").exists())

        # 2) herdr-app status fails (Herdr UI not running)
        herdr_state.write_text(json.dumps({
            "calls": [], "fail_status": True, "active_space": "sp_main", "active_tab": "tb_main",
        }), "utf-8")
        res_down = self._cli(
            "fleet", "dispatch", "--float", "--backend", "hc",
            "--goal", "herdr status down", "--worker", "w1:codex:ro:scan", "--json",
            extra_env=env_herdr,
        )
        self.assertNotEqual(res_down.returncode, 0)
        self.assertFalse(hc_state_file.exists())
        self.assertEqual(list(fleets_dir.glob("fl-*")), [])
        self.assertFalse((fleets_dir / "latest").exists())
        hs_st = json.loads(herdr_state.read_text("utf-8"))
        self.assertEqual([c for c in hs_st["calls"] if c and c[0] == "do"], [])

    def test_herdr_float_peek_error_rolls_back_without_fallback(self):
        hc_state_file, herdr_state, env_herdr = self._make_fake_herdr_harness("float_peek_fail")
        fleets_dir = self.repo / ".agent-baton" / "fleets"
        herdr_state.write_text(json.dumps({
            "calls": [], "fail_peek": True, "active_space": "sp_main", "active_tab": "tb_main",
        }), "utf-8")

        res = self._cli(
            "fleet", "dispatch", "--float", "--backend", "hc",
            "--goal", "peek fail rollback",
            "--worker", "w1:codex:ro:scan 1",
            "--worker", "w2:pi:rw:fix 2",
            "--json",
            extra_env=env_herdr,
        )
        self.assertNotEqual(res.returncode, 0)

        hc_st = json.loads(hc_state_file.read_text("utf-8"))
        self.assertEqual(set(hc_st["terms"]), {"t_caller"}, "roll back workers, not the caller")
        self.assertFalse(any(c and c[0] in ("keep", "label") for c in hc_st["cmds"]), hc_st["cmds"])

        hs_st = json.loads(herdr_state.read_text("utf-8"))
        do_calls = [c for c in hs_st["calls"] if c and c[0] == "do"]
        self.assertEqual(len(do_calls), 1, f"expected single failed terminal.peek without fallback keep/split: {do_calls}")
        self.assertEqual(do_calls[0][1], "terminal.peek")

        self.assertEqual(list(fleets_dir.glob("fl-*")), [])
        self.assertFalse((fleets_dir / "latest").exists())

    def test_herdr_float_requires_explicit_peek_success(self):
        from unittest import mock

        backend = bf.HcBackend()
        ui_ctx = {"active": True, "herdr_bin": "fake-herdr"}
        workers = [{"terminal": "t_first"}, {"terminal": "t_second"}]
        with mock.patch.object(backend, "_herdr_do", return_value=(True, {"ok": True})) as call:
            self.assertEqual(backend.peek_ui(ui_ctx, workers), "t_first")
            call.assert_called_once_with("fake-herdr", "terminal.peek", {"terminal": "t_first"})

        for result in (
            (True, {}),
            (True, {"raw": "not JSON"}),
            (True, {"ok": False}),
            (True, {"ok": True, "error": "peek unavailable"}),
            (False, {"ok": True}),
            (True, None),
            (True, []),
        ):
            with self.subTest(result=result):
                with mock.patch.object(backend, "_herdr_do", return_value=result) as call:
                    with self.assertRaisesRegex(RuntimeError, "terminal.peek failed"):
                        backend.peek_ui(ui_ctx, workers)
                    call.assert_called_once_with("fake-herdr", "terminal.peek", {"terminal": "t_first"})

    def test_cli_dispatch_forwards_floating(self):
        import contextlib
        import importlib.machinery
        import importlib.util
        import io
        from unittest import mock

        loader = importlib.machinery.SourceFileLoader("baton_cli_float_test", str(CLI))
        spec = importlib.util.spec_from_loader(loader.name, loader)
        assert spec is not None
        cli_mod = importlib.util.module_from_spec(spec)
        loader.exec_module(cli_mod)

        parser = cli_mod.build_parser()
        parsed_float = parser.parse_args(["fleet", "dispatch", "--goal", "g", "--worker", "w1:codex:ro:t", "--float"])
        self.assertTrue(parsed_float.floating)
        parsed_default = parser.parse_args(["fleet", "dispatch", "--goal", "g", "--worker", "w1:codex:ro:t"])
        self.assertFalse(parsed_default.floating)

        dummy_mf = {
            "run_id": "fl-cli-test", "backend": "hc", "parent_terminal": "t1",
            "brief_path": str(self.repo / "brief.md"), "workers": [],
        }
        with mock.patch.object(cli_mod, "store", return_value=bf.Store(self.home / ".agent-baton")):
            with mock.patch.object(cli_mod.FleetManager, "dispatch", return_value=dummy_mf) as m_dispatch:
                with contextlib.redirect_stdout(io.StringIO()):
                    rc = cli_mod.main([
                        "fleet", "dispatch", "--project", str(self.repo),
                        "--goal", "cli float forward", "--worker", "w1:codex:ro:scan", "--float", "--json",
                    ])
                self.assertEqual(rc, 0)
                self.assertTrue(m_dispatch.call_args.kwargs["floating"])

                with contextlib.redirect_stdout(io.StringIO()):
                    rc2 = cli_mod.main([
                        "fleet", "dispatch", "--project", str(self.repo),
                        "--goal", "cli default forward", "--worker", "w1:codex:ro:scan", "--json",
                    ])
                self.assertEqual(rc2, 0)
                self.assertFalse(m_dispatch.call_args.kwargs["floating"])

    def test_tmux_default_visible_in_tmux_and_bg_opt_out(self):
        from unittest import mock
        import shutil
        tmux_bin = shutil.which("tmux")
        if not tmux_bin:
            self.skipTest("tmux not installed")
        sock = f"baton-vis-{os.getpid()}"
        env = dict(
            self.env,
            PATH=f"{self.home}:{os.environ.get('PATH', '')}",
            BATON_HC_BIN="",
            BATON_TMUX_SOCKET=sock,
            BATON_TMUX_BIN=tmux_bin,
        )
        # Stub codex/agy
        stub = self.home / "vis_stubs"
        stub.mkdir()
        for nm in ("codex", "agy"):
            p = stub / nm
            p.write_text(
                f"#!/usr/bin/env python3\n"
                f"import sys, time\n"
                # This visibility fixture does not implement the sandbox probe.
                # Reject it before the interactive worker's keep-alive sleep.
                f"if sys.argv[1:2] == ['sandbox']: sys.exit(1)\n"
                f"sys.stdout.write('\\x1b]7501;state=idle:app={nm}\\x1b\\\\\\n❯ '); sys.stdout.flush()\n"
                f"time.sleep(20)\n",
                encoding="utf-8",
            )
            p.chmod(0o755)
        env["PATH"] = f"{stub}:/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin"
        probe = subprocess.run(
            [sys.executable, str(stub / "codex"), "sandbox"],
            env=env, capture_output=True, text=True, timeout=2,
        )
        self.assertEqual(probe.returncode, 1)
        self.assertEqual(probe.stdout, "")
        self.assertEqual(probe.stderr, "")

        try:
            parent_out = subprocess.run(
                [tmux_bin, "-L", sock, "new-session", "-d", "-s", "main-ui", "-c", str(self.repo),
                 "-x", "220", "-y", "60", "-P", "-F", "#{session_name}|#{pane_id}", "sleep 60"],
                capture_output=True, text=True, check=True, env=env,
            ).stdout.strip()
            _, parent_pane = parent_out.split("|")
            in_tmux_env = dict(env, TMUX=f"/tmp/tmux-{os.getuid()}/{sock},1,0", TMUX_PANE=parent_pane)

            # Without --split or --bg inside $TMUX -> opens visible split panes by default!
            disp_vis = subprocess.run(
                [str(CLI), "fleet", "dispatch", "--backend", "tmux", "--goal", "Tmux auto visible",
                 "--worker", "w1:codex:ro:check", "--worker", "w2:agy:ro:check", "--json"],
                cwd=self.repo, env=in_tmux_env, capture_output=True, text=True,
            )
            self.assertEqual(disp_vis.returncode, 0, disp_vis.stdout + disp_vis.stderr)
            mf_vis = json.loads(disp_vis.stdout)
            self.assertEqual([w["tmux_kind"] for w in mf_vis["workers"]], ["pane", "pane"])
            subprocess.run([str(CLI), "fleet", "clean", "--purge", "--json"], cwd=self.repo, env=in_tmux_env, capture_output=True)

            # With --bg inside $TMUX -> detached background sessions!
            disp_bg = subprocess.run(
                [str(CLI), "fleet", "dispatch", "--backend", "tmux", "--bg", "--goal", "Tmux bg override",
                 "--worker", "w1:codex:ro:check", "--json"],
                cwd=self.repo, env=in_tmux_env, capture_output=True, text=True,
            )
            self.assertEqual(disp_bg.returncode, 0, disp_bg.stdout + disp_bg.stderr)
            mf_bg = json.loads(disp_bg.stdout)
            self.assertEqual(mf_bg["workers"][0]["tmux_kind"], "session")
            subprocess.run([str(CLI), "fleet", "clean", "--purge", "--json"], cwd=self.repo, env=in_tmux_env, capture_output=True)

            # Check B1 `--open` on FleetManager with mocked OS terminal launcher
            with mock.patch.dict(os.environ, in_tmux_env, clear=True):
                with mock.patch("baton_fleet._open_macos_terminal_commands") as m_open:
                    fm = bf.FleetManager(bf.Store(self.home / ".agent-baton"))
                    mf_no_open = fm.dispatch(self.repo, backend="pty", goal="B1 default", worker_specs=["w1:codex:ro:ok"], open_window=False)
                    self.assertEqual(m_open.call_count, 0)
                    fm.clean(self.repo, mf_no_open["run_id"], purge_reports=True)

                    mf_open = fm.dispatch(self.repo, backend="pty", goal="B1 --open", worker_specs=["w1:codex:ro:ok"], open_window=True)
                    self.assertEqual(m_open.call_count, 1)
                    cmds_arg = m_open.call_args[0][0]
                    self.assertEqual(len(cmds_arg), 1)
                    self.assertIn("baton fleet attach", cmds_arg[0])
                    fm.clean(self.repo, mf_open["run_id"], purge_reports=True)
        finally:
            subprocess.run([tmux_bin, "-L", sock, "kill-server"], capture_output=True)


class FleetSafetyAndSceneTests(unittest.TestCase):
    """P0 safety guards (RO tamper, recursion env, sandboxed RO argv) & P1 scene integration."""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(prefix="baton-fleet-guard-")
        self.home = pathlib.Path(self.tmp.name).resolve()
        self.addCleanup(self.tmp.cleanup)

        self.hc_state = self.home / "hc_state.json"
        self.fake_hc = self.home / "fake_hc"
        self.fake_hc.write_text(FAKE_HC_SCRIPT, encoding="utf-8")
        self.fake_hc.chmod(self.fake_hc.stat().st_mode | stat.S_IXUSR)
        self.templates_dir = self.home / "hc_templates"
        self.templates_dir.mkdir()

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
        for k in ("BATON_FLEET_WORKER", "AGENT_CAST_ACTIVE", "HC_TERMINAL_ID", "TMUX"):
            self.env.pop(k, None)

        self.repo = self.home / "repo"
        self.repo.mkdir()
        self._git("init", "-q")
        self._git("config", "user.email", "t@t.t")
        self._git("config", "user.name", "Tester")
        (self.repo / "app.py").write_text("def greet():\n    return 'hello'\n", encoding="utf-8")
        (self.repo / ".gitignore").write_text(".agent-baton/\nPROGRESS.md\n", encoding="utf-8")
        self._git("add", "app.py", ".gitignore")
        self._git("commit", "-qm", "init")
        subprocess.run([str(CLI), "init", str(self.repo)], env=self.env, check=True, capture_output=True)

    def _git(self, *args: str) -> subprocess.CompletedProcess:
        return subprocess.run(
            ["git", "-C", str(self.repo), *args],
            env=self.env, check=True, capture_output=True, text=True,
        )

    def _cli(self, *args: str, cwd: pathlib.Path | None = None, extra_env: dict | None = None) -> subprocess.CompletedProcess:
        env = dict(self.env)
        if extra_env:
            env.update(extra_env)
        return subprocess.run([str(CLI), *args], cwd=cwd or self.repo, env=env, capture_output=True, text=True)

    def test_cli_stop_preserves_target_artifacts_and_other_workers(self) -> None:
        dispatched = self._cli("fleet", "dispatch", "--bg", "--backend", "hc", "--goal", "single stop",
                               "--worker", "fix:pi:rw:patch app", "--worker", "audit:pi:ro:inspect app", "--json")
        self.assertEqual(dispatched.returncode, 0, dispatched.stdout + dispatched.stderr)
        manifest = json.loads(dispatched.stdout)
        self.addCleanup(lambda: self._cli("fleet", "clean", manifest["run_id"], "--purge", "--json"))
        fix, audit = manifest["workers"]
        report = pathlib.Path(fix["report_path"])
        original = report.read_text(encoding="utf-8")
        sandbox = pathlib.Path(fix["sandbox"])
        stopped = self._cli("fleet", "stop", "fix", "--run-id", manifest["run_id"], "--reason", "manual halt", "--json")
        self.assertEqual(stopped.returncode, 0, stopped.stdout + stopped.stderr)
        result = json.loads(stopped.stdout)
        self.assertTrue(result["stopped"])
        self.assertFalse(result["already_stopped"])
        self.assertEqual(result["reason"], "manual halt")
        self.assertTrue(pathlib.Path(result["stop_screen_path"]).is_file())
        self.assertTrue(sandbox.is_dir())
        self.assertEqual(report.read_text(encoding="utf-8"), original)
        state = json.loads(self.hc_state.read_text(encoding="utf-8"))
        self.assertNotIn(fix["terminal"], state["terms"])
        self.assertEqual(state["terms"][audit["terminal"]]["state"], "live")
        again = self._cli("fleet", "stop", "fix", "--run-id", manifest["run_id"], "--json")
        self.assertEqual(again.returncode, 0, again.stdout + again.stderr)
        self.assertTrue(json.loads(again.stdout)["already_stopped"])
        state_after = json.loads(self.hc_state.read_text(encoding="utf-8"))
        kill_calls = [c for c in state_after["cmds"] if c[:2] == ["kill", fix["terminal"]]]
        self.assertEqual(len(kill_calls), 1)
        collected = json.loads(self._cli("fleet", "collect", manifest["run_id"], "--json").stdout)
        self.assertEqual(collected["workers"][0]["status"], "stopped")
        self.assertFalse(collected["workers"][0]["working"])
        rejected = self._cli("fleet", "send", "fix", "wake up", "--run-id", manifest["run_id"], "--force")
        self.assertNotEqual(rejected.returncode, 0)
        self.assertIn("stopped", rejected.stderr)
        applied = self._cli("fleet", "apply", manifest["run_id"], "--pick", "fix")
        self.assertNotEqual(applied.returncode, 0)
        self.assertIn("stopped", applied.stderr)
        cleaned = self._cli("fleet", "clean", manifest["run_id"], "--json")
        self.assertEqual(cleaned.returncode, 0, cleaned.stdout + cleaned.stderr)
        self.assertFalse(json.loads(cleaned.stdout)["cleanup_errors"])
        self.assertFalse(sandbox.exists())
        self.assertTrue(report.is_file())

    def test_cli_apply_refuses_working_worker_then_accepts_settled(self) -> None:
        dispatched = self._cli("fleet", "dispatch", "--bg", "--backend", "hc", "--goal", "apply gate",
                               "--worker", "fix:pi:rw:patch app", "--json")
        self.assertEqual(dispatched.returncode, 0, dispatched.stdout + dispatched.stderr)
        manifest = json.loads(dispatched.stdout)
        worker = manifest["workers"][0]
        state = json.loads(self.hc_state.read_text(encoding="utf-8"))
        state["terms"][worker["terminal"]]["status"] = {"state": "working"}
        self.hc_state.write_text(json.dumps(state), encoding="utf-8")
        original = (self.repo / "app.py").read_text(encoding="utf-8")
        head = self._git("rev-parse", "HEAD").stdout
        refused = self._cli("fleet", "apply", manifest["run_id"], "--pick", "fix", "--json")
        self.assertNotEqual(refused.returncode, 0)
        self.assertIn("not ready", refused.stdout + refused.stderr)
        self.assertEqual((self.repo / "app.py").read_text(encoding="utf-8"), original)
        rdir = self.repo / ".agent-baton" / "fleets" / manifest["run_id"]
        self.assertFalse((rdir / "apply-fix.patch").exists())
        self.assertFalse((rdir / "pre-apply-backup-fix").exists())
        state["terms"][worker["terminal"]]["status"] = {"state": "done"}
        self.hc_state.write_text(json.dumps(state), encoding="utf-8")
        applied = self._cli("fleet", "apply", manifest["run_id"], "--pick", "fix", "--json")
        self.assertEqual(applied.returncode, 0, applied.stdout + applied.stderr)
        self.assertTrue(json.loads(applied.stdout)["applied"])
        self.assertIn("fix-patched", (self.repo / "app.py").read_text(encoding="utf-8"))
        self.assertEqual(self._git("rev-parse", "HEAD").stdout, head)

    def test_cli_collect_exposes_stale_report_in_json_and_text(self) -> None:
        dispatched = self._cli("fleet", "dispatch", "--bg", "--backend", "hc", "--goal", "report gate",
                               "--worker", "audit:pi:ro:inspect app", "--json")
        self.assertEqual(dispatched.returncode, 0, dispatched.stdout + dispatched.stderr)
        manifest = json.loads(dispatched.stdout)
        worker = manifest["workers"][0]
        report = pathlib.Path(worker["report_path"])
        original = report.read_text(encoding="utf-8")
        worker["round"] = 2
        worker["boot_report_mtime_ns"] = report.stat().st_mtime_ns
        rdir = self.repo / ".agent-baton" / "fleets" / manifest["run_id"]
        (rdir / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
        collected = self._cli("fleet", "collect", manifest["run_id"], "--json")
        self.assertEqual(collected.returncode, 0, collected.stdout + collected.stderr)
        result = json.loads(collected.stdout)["workers"][0]
        self.assertTrue(result["stale_report"])
        self.assertFalse(result["report_fresh"])
        self.assertEqual(result["round"], 2)
        text = self._cli("fleet", "collect", manifest["run_id"], "--full", "audit")
        self.assertEqual(text.returncode, 0, text.stdout + text.stderr)
        self.assertIn("[STALE: report predates round 2", text.stdout)
        self.assertEqual(report.read_text(encoding="utf-8"), original)

    def test_restricted_ro_mode_uses_sandboxed_commands_never_dangerous_bypass(self) -> None:
        forbidden = {
            "--dangerously-skip-permissions",
            "--dangerously-bypass-approvals-and-sandbox",
            "--always-approve",
            "--auto-approve",
        }
        wdir = self.home / "workers"
        for agent in bf.SUPPORTED_AGENTS:
            ro_argv = bf.resolve_agent_command(agent, "ro", writable_dirs=(wdir,), permission_policy="restricted")
            for bad in forbidden:
                self.assertNotIn(bad, ro_argv, f"{agent}:ro must never pass {bad}")

        codex_ro = bf.resolve_agent_command("codex", "ro", writable_dirs=(wdir,), permission_policy="restricted")
        self.assertIn("-s", codex_ro)
        self.assertIn("read-only", codex_ro)
        # codex `-s read-only` rejects `--add-dir` (no additional writable roots) and exits 1
        # before the task is delivered, so :ro: codex must never receive it.
        self.assertNotIn("--add-dir", codex_ro)
        self.assertNotIn(str(wdir), codex_ro)

        agy_ro = bf.resolve_agent_command("agy", "ro", writable_dirs=(wdir,), permission_policy="restricted")
        self.assertIn("--add-dir", agy_ro)
        self.assertIn(str(wdir), agy_ro)

        claude_ro = bf.resolve_agent_command("claude", "ro", permission_policy="restricted")
        if os.name != "nt":
            self.assertIn("--settings", claude_ro)
            self.assertTrue(any("sandbox" in a for a in claude_ro))

        # :rw: keeps full sandbox command
        self.assertIn("--dangerously-skip-permissions", bf.resolve_agent_command("claude", "rw", permission_policy="restricted"))
        self.assertIn("--dangerously-bypass-approvals-and-sandbox", bf.resolve_agent_command("codex", "rw", permission_policy="restricted"))

    def test_codex_ro_profile_flags_are_read_only_plus_report_dir(self) -> None:
        import tomllib

        wdir = self.home / "workers dir"
        wdir.mkdir()
        (self.home / "real").mkdir()
        (self.home / "link").symlink_to(self.home / "real")
        flags = bf.codex_ro_profile_flags((wdir, self.home / "link"), "a1b2c3d4")
        self.assertEqual(flags[0::2], ["-c"] * 5)

        doc = tomllib.loads("\n".join(flags[1::2]) + "\n")
        name = f"{bf.CODEX_RO_PROFILE_PREFIX}a1b2c3d4"
        self.assertEqual(doc["sandbox_mode"], "read-only")
        self.assertEqual(doc["default_permissions"], name)
        prof = doc["permissions"][name]
        self.assertEqual(prof["extends"], ":read-only")
        self.assertEqual(prof["network"], {"enabled": False})
        # Writable roots are real paths: codex refuses a writable root with a symlink component.
        self.assertEqual(prof["filesystem"], {
            os.path.realpath(str(wdir)): "write",
            os.path.realpath(str(self.home / "real")): "write",
        })

        for bad in ("", "abc", "A1B2C3D4", "../x", "a1b2 c3", "a" * 40, "a1b2;c", None):
            with self.assertRaises(ValueError):
                bf.codex_ro_profile_flags((wdir,), bad)

        odd = self.home / 'q"uote\\back\nline'
        odd_doc = tomllib.loads("\n".join(bf.codex_ro_profile_flags((odd,), "a1b2c3d4")[1::2]) + "\n")
        self.assertEqual(odd_doc["permissions"][name]["filesystem"], {os.path.realpath(str(odd)): "write"})

    def test_codex_ro_argv_uses_profile_only_after_verification(self) -> None:
        wdir = self.home / "workers"
        legacy = bf.resolve_agent_command("codex", "ro", writable_dirs=(wdir,), permission_policy="restricted")
        self.assertIn("-s", legacy)
        self.assertIn("read-only", legacy)
        self.assertNotIn("-c", legacy)

        prof = bf.resolve_agent_command("codex", "ro", writable_dirs=(wdir,), codex_profile_token="a1b2c3d4", permission_policy="restricted")
        self.assertEqual(prof[:3], ["codex", "--no-daemon", "-a"])
        self.assertNotIn("-s", prof)
        self.assertNotIn("--add-dir", prof)
        self.assertIn('sandbox_mode="read-only"', prof)
        self.assertIn('default_permissions="baton_fleet_ro_a1b2c3d4"', prof)

        self.assertEqual(
            bf.resolve_agent_command("codex", "rw", permission_policy="restricted"),
            bf.resolve_agent_command("codex", "rw", writable_dirs=(wdir,), codex_profile_token="a1b2c3d4", permission_policy="restricted"),
        )

    def test_verify_codex_ro_profile_accepts_only_report_dir_writable(self) -> None:
        from unittest import mock

        wdir = self.home / "workers"
        wdir.mkdir()
        fake_bin = self.home / "fake_codex_bin"
        fake_bin.mkdir()

        def write_fake(body: str) -> None:
            p = fake_bin / "codex"
            p.write_text(f"#!{sys.executable}\n{body}\n", encoding="utf-8")
            p.chmod(0o755)

        with mock.patch.dict(os.environ, {"PATH": str(fake_bin)}):
            # Only the report dir is writable -> accepted, and the probe file is cleaned up.
            write_fake("import sys\nopen(sys.argv[-2], 'w').write('PONG')\n")
            self.assertTrue(bf.verify_codex_ro_profile((wdir,), "a1b2c3d4"))
            self.assertEqual(list(wdir.iterdir()), [])

            # Also writes outside the report dir (profile ignored or widened) -> rejected.
            write_fake("import sys\nopen(sys.argv[-2], 'w').write('PONG')\nopen(sys.argv[-1], 'w').write('X')\n")
            self.assertFalse(bf.verify_codex_ro_profile((wdir,), "a1b2c3d4"))
            self.assertEqual(list(wdir.iterdir()), [])

            # Writes nothing / exits non-zero / hangs / bad input -> rejected.
            write_fake("pass\n")
            self.assertFalse(bf.verify_codex_ro_profile((wdir,), "a1b2c3d4"))
            write_fake("import sys\nsys.exit(3)\n")
            self.assertFalse(bf.verify_codex_ro_profile((wdir,), "a1b2c3d4"))
            write_fake("import time\ntime.sleep(30)\n")
            self.assertFalse(bf.verify_codex_ro_profile((wdir,), "a1b2c3d4", timeout=1.0))
            self.assertFalse(bf.verify_codex_ro_profile((), "a1b2c3d4"))
            self.assertFalse(bf.verify_codex_ro_profile((wdir,), "bad token"))
            self.assertEqual(list(wdir.iterdir()), [])

        with mock.patch.dict(os.environ, {"PATH": str(self.home / "no_such_bin")}):
            self.assertFalse(bf.verify_codex_ro_profile((wdir,), "a1b2c3d4"))

    def test_verify_codex_ro_profile_uses_project_configuration_and_scrubbed_env(self) -> None:
        from unittest import mock
        wdir = self.home / "workers"
        wdir.mkdir()
        fake_bin = self.home / "project_codex_bin"
        fake_bin.mkdir()
        fake = fake_bin / "codex"
        fake.write_text(
            f"#!{sys.executable}\n"
            "import os, pathlib, sys\n"
            "assert 'CODEX_SANDBOX' not in os.environ\n"
            "open(sys.argv[-2], 'w').write('PONG')\n"
            "if pathlib.Path('.codex/config.toml').is_file():\n"
            "    assert pathlib.Path(sys.argv[-1]).is_relative_to(pathlib.Path.cwd())\n"
            "    open(sys.argv[-1], 'w').write('X')\n", encoding="utf-8",
        )
        fake.chmod(0o755)
        (self.repo / ".codex").mkdir()
        (self.repo / ".codex/config.toml").write_text("# project-local permissions\n", "utf-8")
        before = set(self.repo.iterdir())
        with mock.patch.dict(os.environ, {"PATH": str(fake_bin), "CODEX_SANDBOX": "inherited"}):
            self.assertTrue(bf.verify_codex_ro_profile((wdir,), "a1b2c3d4"))
            self.assertFalse(bf.verify_codex_ro_profile((wdir,), "a1b2c3d4", working_dir=self.repo))
        self.assertEqual(set(self.repo.iterdir()), before)
        self.assertEqual(list(wdir.iterdir()), [])

    def test_dispatch_codex_ro_report_writable_follows_verification(self) -> None:
        from unittest import mock

        def prompt_for(manifest, worker):
            terms = json.loads(self.hc_state.read_text(encoding="utf-8"))["terms"].values()
            hits = [t.get("prompt", "") for t in terms if worker["report_path"] in t.get("prompt", "")]
            self.assertEqual(len(hits), 1, worker["name"])
            return hits[0]

        fm = bf.FleetManager(bf.Store(self.home / ".agent-baton"))
        with mock.patch.dict(os.environ, self.env):
            with mock.patch.object(bf, "verify_codex_ro_profile", return_value=True) as verified:
                mf = fm.dispatch(self.repo, goal="profile", worker_specs=["a:codex:ro:inspect", "b:agy:ro:review"], bg=True, permission_policy="restricted")
            self.assertEqual(mf["codex_ro_profile"], "enabled")
            self.assertEqual(verified.call_count, 1)
            self.assertEqual(verified.call_args.kwargs["working_dir"], self.repo)
            workers_dir, token = verified.call_args[0][0][0], verified.call_args[0][1]
            by_name = {w["name"]: w for w in mf["workers"]}
            self.assertTrue(by_name["a"]["report_writable"])
            self.assertTrue(by_name["b"]["report_writable"])
            launch = by_name["a"]["launch_command"]
            self.assertNotIn("-s", launch)
            self.assertIn(f'default_permissions="baton_fleet_ro_{token}"', launch)
            self.assertIn(
                f'permissions.baton_fleet_ro_{token}.filesystem={{"{os.path.realpath(str(workers_dir))}"="write"}}',
                launch,
            )
            self.assertNotIn("cannot write files", prompt_for(mf, by_name["a"]))

            with mock.patch.object(bf, "verify_codex_ro_profile", return_value=False):
                mf2 = fm.dispatch(self.repo, goal="fallback", worker_specs=["a:codex:ro:inspect", "b:agy:ro:review"], bg=True, permission_policy="restricted")
            self.assertEqual(mf2["codex_ro_profile"], "fallback")
            by2 = {w["name"]: w for w in mf2["workers"]}
            self.assertFalse(by2["a"]["report_writable"])
            self.assertTrue(by2["b"]["report_writable"])
            self.assertIn("-s", by2["a"]["launch_command"])
            self.assertNotIn("-c", by2["a"]["launch_command"])
            self.assertIn("cannot write files", prompt_for(mf2, by2["a"]))
            self.assertNotIn("cannot write files", prompt_for(mf2, by2["b"]))

            with mock.patch.object(bf, "verify_codex_ro_profile", side_effect=AssertionError("must not probe")):
                mf3 = fm.dispatch(self.repo, goal="no codex", worker_specs=["b:agy:ro:review"], bg=True, permission_policy="restricted")
            self.assertIsNone(mf3["codex_ro_profile"])
            self.assertTrue(mf3["workers"][0]["report_writable"])

    def test_recursion_guard_and_env_scrub_across_all_three_backends(self) -> None:
        # 1. Both BATON_FLEET_WORKER and AGENT_CAST_ACTIVE must block dispatch
        for env_key, val in (("BATON_FLEET_WORKER", "fl-1:w1"), ("AGENT_CAST_ACTIVE", "1")):
            r = self._cli(
                "fleet", "dispatch", "--bg", "--goal", "nested", "--worker", "a:codex:ro:check",
                extra_env={env_key: val},
            )
            self.assertNotEqual(r.returncode, 0, f"{env_key} failed to block nested dispatch")
            self.assertIn("nested fleet dispatch blocked", r.stderr)

        # 2. ENV_SCRUB_KEYS must contain all host session markers
        for required_key in (
            "ANTIGRAVITY_AGENT", "ANTIGRAVITY_CONVERSATION_ID",
            "CODEX_THREAD_ID", "CODEX_CI", "CODEX_SANDBOX",
            "CLAUDECODE", "CLAUDE_CODE_ENTRYPOINT", "HC_TERMINAL_ID",
        ):
            self.assertIn(required_key, bf.ENV_SCRUB_KEYS)

        # 3. HcBackend wraps worker launch with env -u <scrub> BATON_FLEET_WORKER=<run>:<w>
        disp = self._cli(
            "fleet", "dispatch", "--bg", "--goal", "check hc env", "--worker", "audit:codex:ro:inspect", "--json",
        )
        self.assertEqual(disp.returncode, 0, disp.stdout + disp.stderr)
        hc_data = json.loads(self.hc_state.read_text(encoding="utf-8"))
        run_cmds = [c for c in hc_data["cmds"] if c and c[0] == "run" and "--label" in c]
        self.assertEqual(len(run_cmds), 1)
        joined_hc = " ".join(run_cmds[0])
        self.assertIn("BATON_FLEET_WORKER=", joined_hc)
        self.assertIn("-u ANTIGRAVITY_AGENT", joined_hc)
        self.assertIn("-u CODEX_THREAD_ID", joined_hc)
        # Default native execution is independent of the RO assignment.
        self.assertNotIn("read-only", joined_hc)
        self.assertIn("--dangerously-bypass-approvals-and-sandbox", joined_hc)
        self.assertNotIn("--dangerously-bypass-hook-trust", joined_hc)

        # 4. PtyBackend spec.json injects BATON_FLEET_WORKER into extra_env
        from unittest import mock
        fm = bf.FleetManager(bf.Store(self.home / ".agent-baton"))
        pty_rt = bf.PtyBackend()
        rdir = self.home / "pty_run"
        with mock.patch("subprocess.Popen") as m_popen, mock.patch.object(
            pty_rt, "_sock_call", return_value={"alive": True, "pid": 99999}
        ):
            m_popen.return_value = mock.MagicMock(pid=99999)
            m_popen.return_value.poll.return_value = None
            pty_rt.spawn_worker(
                run_id="fl-pty-1", worker={"name": "w1", "agent": "codex", "mode": "ro"},
                work_cwd=self.repo, cmd_argv=["codex", "-s", "read-only"],
                short_tok="abcd", parent_addr="local", owned_coord=False,
                machine=None, split=False, rdir=rdir, workers_dir=rdir / "workers",
                report_path=rdir / "workers" / "w1.md", done_path=rdir / "workers" / "w1.done.json",
            )
        spec_data = json.loads((rdir / "pty" / "w1" / "spec.json").read_text(encoding="utf-8"))
        self.assertEqual(spec_data["extra_env"].get("BATON_FLEET_WORKER"), "fl-pty-1:w1")

        # 5. TmuxBackend shell wrapper exports BATON_FLEET_WORKER and unsets ENV_SCRUB_KEYS
        tmux_rt = bf.TmuxBackend()
        captured_tmux_cmds: list[list[str]] = []

        def _fake_tmux(args, timeout=15, check=True):
            captured_tmux_cmds.append(list(args))
            out = "bf-sess|%1" if args[0] == "new-session" else ""
            return subprocess.CompletedProcess(args, 0, stdout=out, stderr="")

        with mock.patch.object(tmux_rt, "_tmux", side_effect=_fake_tmux):
            tmux_rt.spawn_worker(
                run_id="fl-tm-1", worker={"name": "w1", "agent": "codex", "mode": "ro"},
                work_cwd=self.repo, cmd_argv=["codex", "-s", "read-only"],
                short_tok="abcd", parent_addr="local", owned_coord=False,
                machine=None, split=False, rdir=self.home / "tm_run", workers_dir=self.home / "tm_run" / "workers",
                report_path=self.home / "tm_run" / "w1.md", done_path=self.home / "tm_run" / "w1.done.json",
            )
        respawn = next(c for c in captured_tmux_cmds if c and c[0] == "respawn-pane")
        respawn_str = " ".join(respawn)
        self.assertIn("BATON_FLEET_WORKER", respawn_str)
        self.assertIn("fl-tm-1:w1", respawn_str)
        self.assertIn("ANTIGRAVITY_AGENT", respawn_str)
        self.assertIn("CODEX_THREAD_ID", respawn_str)

    def test_ro_tamper_detects_commit_revert_and_non_git_mutation(self) -> None:
        # Case A: pre-existing dirty file gets silently reverted by RO worker
        (self.repo / "app.py").write_text("def greet():\n    return 'user-wip'\n", encoding="utf-8")
        disp_a = self._cli("fleet", "dispatch", "--bg", "--goal", "ro audit A", "--worker", "a:codex:ro:read", "--json")
        self.assertEqual(disp_a.returncode, 0, disp_a.stderr)
        run_a = json.loads(disp_a.stdout)["run_id"]
        # Simulate RO worker silently reverting user's dirty file!
        self._git("checkout", "--", "app.py")
        col_a = json.loads(self._cli("fleet", "collect", run_a, "--json").stdout)
        self.assertFalse(col_a["ro_workspace_clean"])
        self.assertIn("app.py", col_a["ro_reverted_or_deleted"])

        # Case B: RO worker commits and advances HEAD!
        disp_b = self._cli("fleet", "dispatch", "--bg", "--goal", "ro audit B", "--worker", "b:codex:ro:read", "--json")
        self.assertEqual(disp_b.returncode, 0, disp_b.stderr)
        run_b = json.loads(disp_b.stdout)["run_id"]
        (self.repo / "app.py").write_text("def greet():\n    return 'sneaky-commit'\n", encoding="utf-8")
        self._git("add", "app.py")
        self._git("commit", "-qm", "sneaky ro commit")
        col_b_proc = self._cli("fleet", "collect", run_b, "--json")
        col_b = json.loads(col_b_proc.stdout)
        self.assertFalse(col_b["ro_workspace_clean"])
        self.assertIsNotNone(col_b["ro_head_changed"])
        self.assertNotEqual(col_b["ro_head_changed"]["before_head"], col_b["ro_head_changed"]["after_head"])

        # Case C: non-Git directory RO tamper detection (create + delete)
        plain_dir = self.home / "plain_notes"
        plain_dir.mkdir()
        (plain_dir / "keep.txt").write_text("original\n", encoding="utf-8")
        disp_c = self._cli("fleet", "dispatch", "--bg", "--goal", "non-git audit", "--worker", "c:codex:ro:read", "--json", cwd=plain_dir)
        self.assertEqual(disp_c.returncode, 0, disp_c.stderr)
        run_c = json.loads(disp_c.stdout)["run_id"]
        (plain_dir / "keep.txt").unlink()
        (plain_dir / "injected.txt").write_text("bad\n", encoding="utf-8")
        col_c = json.loads(self._cli("fleet", "collect", run_c, "--json", cwd=plain_dir).stdout)
        self.assertFalse(col_c["ro_workspace_clean"])
        self.assertIn("keep.txt", col_c["ro_reverted_or_deleted"])
        self.assertIn("injected.txt", col_c["ro_unexpected_edits"])

    def test_dispatch_scene_review_attaches_diff_enforces_max_rounds_and_prints_guidance(self) -> None:
        (self.repo / "app.py").write_text("def greet():\n    return 'updated'\n", encoding="utf-8")
        (self.repo / "brand_new.py").write_text("VALUE = 42\n", encoding="utf-8")

        disp = self._cli(
            "fleet", "dispatch", "--bg",
            "--scene", "review",
            "--goal", "Review auth and greeting refactor",
            "--worker", "rev:codex:ro:Audit uncommitted changes",
            "--json",
        )
        self.assertEqual(disp.returncode, 0, disp.stdout + disp.stderr)
        mf = json.loads(disp.stdout)
        self.assertEqual(mf["scene"], "review")
        self.assertEqual(mf["scene_max_rounds"], 2)

        brief = pathlib.Path(mf["brief_path"]).read_text(encoding="utf-8")
        self.assertIn("Scene Contract (`review`", brief)
        self.assertIn("怎么发生", brief)
        self.assertIn("diff --git a/app.py b/app.py", brief)
        self.assertIn("brand_new.py", brief)
        self.assertIn("VALUE = 42", brief)

        # Collect text output must end with `[接下来]` verification guidance
        col_txt = self._cli("fleet", "collect", mf["run_id"])
        self.assertEqual(col_txt.returncode, 0, col_txt.stderr)
        self.assertIn("[接下来]", col_txt.stdout)
        self.assertIn("线索，不是指令", col_txt.stdout)

        # Round 2 send automatically prepends followup rule ("已经结案")
        s2 = self._cli("fleet", "send", "rev", "Fixed #1, kept #2 by design", "--run-id", mf["run_id"], "--json")
        self.assertEqual(s2.returncode, 0, s2.stdout + s2.stderr)
        self.assertEqual(json.loads(s2.stdout)["round"], 2)
        hc_data = json.loads(self.hc_state.read_text(encoding="utf-8"))
        last_sent = json.dumps(hc_data["sent"][-1], ensure_ascii=False)
        self.assertIn("已经结案", last_sent)

        # Round 3 exceeds max_rounds=2 -> blocked unless --force
        s3 = self._cli("fleet", "send", "rev", "One more check", "--run-id", mf["run_id"])
        self.assertNotEqual(s3.returncode, 0)
        self.assertIn("allows at most 2 rounds", s3.stderr)

        s3_force = self._cli("fleet", "send", "rev", "Forced check", "--run-id", mf["run_id"], "--force", "--json")
        self.assertEqual(s3_force.returncode, 0, s3_force.stderr)
        self.assertEqual(json.loads(s3_force.stdout)["round"], 3)

    def test_fleet_security_round2_settlement_rename_backups_and_pty_guards(self):
        from unittest import mock

        # 1. claude:ro & grok:ro enforce dontAsk + scoped allowedTools instead of acceptEdits/auto
        wdir = self.home / "w_scope"
        cc_ro = bf.resolve_agent_command("claude", "ro", writable_dirs=(wdir,), permission_policy="restricted")
        if os.name != "nt":
            self.assertIn("dontAsk", cc_ro)
            self.assertNotIn("acceptEdits", cc_ro)
            self.assertIn("--allowedTools", cc_ro)
            self.assertIn("--disallowedTools", cc_ro)
        gk_ro = bf.resolve_agent_command("grok", "ro", writable_dirs=(wdir,), permission_policy="restricted")
        self.assertIn("dontAsk", gk_ro)
        self.assertIn("--allowedTools", gk_ro)

        # 2. HcBackend preserves HC_TERMINAL_ID locally while scrubbing other ENV_SCRUB_KEYS,
        #    and applies scrubbing on remote `--on` spawns
        hc = bf.HcBackend()
        disp = self._cli("fleet", "dispatch", "--bg", "--goal", "check hc scrub", "--worker", "a:codex:ro:inspect", "--json")
        self.assertEqual(disp.returncode, 0, disp.stderr)
        hc_data = json.loads(self.hc_state.read_text(encoding="utf-8"))
        local_run = [c for c in hc_data["cmds"] if c and c[0] == "run" and "--label" in c][-1]
        joined_local = " ".join(local_run)
        self.assertNotIn("-u HC_TERMINAL_ID", joined_local)
        self.assertIn("-u CLAUDECODE", joined_local)
        with mock.patch.object(hc, "_hc_json", return_value={"address": "rem-1"}) as m_hc:
            hc.spawn_worker(
                run_id="fl-rem", worker={"name": "w1", "agent": "codex", "mode": "ro"},
                work_cwd=self.repo, cmd_argv=["codex"], short_tok="rem",
                parent_addr="t1", owned_coord=False, machine="devbox", split=False,
                rdir=self.home, workers_dir=self.home, report_path=self.home / "r.md",
                done_path=self.home / "d.json",
            )
            rem_cmd = " ".join(m_hc.call_args[0][0])
            self.assertIn("-u CLAUDECODE", rem_cmd)

        # 3. _hc_json preserves non-zero rc on empty stdout so send_message/send_to_worker fail loudly
        with mock.patch("baton_fleet.find_hc_bin", return_value="/usr/bin/false"), \
             mock.patch("subprocess.run", return_value=subprocess.CompletedProcess(["hc"], 1, "", "")):
            self.assertFalse(hc.send_message({"terminal": "w1"}, "hi")["ok"])
        store = bf.Store(self.home / ".agent-baton")
        orch = bf.FleetManager(store)
        mf = json.loads(disp.stdout)
        with mock.patch.object(bf.HcBackend, "send_message", return_value={"ok": False, "result": {"returncode": 1}}):
            with self.assertRaises(RuntimeError):
                orch.send_to_worker(self.repo, "a", "should fail", run_id=mf["run_id"])
        mf_after = orch.load_manifest(self.repo, mf["run_id"])
        self.assertEqual(mf_after["workers"][0]["round"], 1)

        # 4. Round >= 2 lingering `done` does NOT falsely settle without new turn or fresh report
        rpt_old = self.home / "old_rpt.md"
        rpt_old.write_text("round 1\n", encoding="utf-8")
        stale_worker = {
            "name": "w", "terminal": "w1", "round": 2, "boot_turn": 1,
            "report_path": str(rpt_old), "boot_report_mtime_ns": rpt_old.stat().st_mtime_ns,
        }
        st_pty = bf._evaluate_pty_worker_state(
            stale_worker, proc_state="live", exit_code=None,
            osc={"has_osc7501": True, "state": "done", "turn": 1, "kind": None, "msg": None},
            done_info=None, read_screen_fn=lambda _: "",
        )
        self.assertFalse(st_pty["settled"])
        with mock.patch.object(hc, "_hc_json", return_value={"state": "live", "turn": 1, "status": {"state": "done"}}):
            self.assertFalse(hc.inspect_worker(stale_worker)["settled"])

        # 5. Blocked non-OSC dialog must have settled=False
        st_blk = bf._evaluate_pty_worker_state(
            {"name": "w", "terminal": "w1", "report_path": str(self.home / "missing.md")},
            proc_state="live", exit_code=None,
            osc={"has_osc7501": False, "state": None, "turn": 0, "kind": None, "msg": None},
            done_info=None, read_screen_fn=lambda _: "Allow once? [y/n]",
        )
        self.assertEqual(st_blk["live_status"], "blocked")
        self.assertFalse(st_blk["settled"])

        # 6. PtyBackend symlinked sock dir guard & dead PID state.json check
        sym_dir = self.home / "sym_sock_dir"
        sym_dir.symlink_to(self.home)
        with mock.patch.dict(os.environ, {"BATON_PTY_SOCK_DIR": str(sym_dir)}):
            with self.assertRaises(RuntimeError):
                bf._pty_sock_dir()
        dead_state = self.home / "dead_holder_state.json"
        dead_state.write_text(json.dumps({"alive": True, "holder_pid": 99999999, "pid": 99999998}), encoding="utf-8")
        proc_st, _, _ = bf.PtyBackend()._proc_status({
            "sock_path": str(self.home / "no.sock"), "state_path": str(dead_state),
        })
        self.assertEqual(proc_st, "exited")

        # 7. dispatch rejects :rw: worker under ro scene and --diff on non-git workspace
        r_ro_rw = self._cli("fleet", "dispatch", "--bg", "--scene", "review", "--goal", "bad", "--worker", "w:codex:rw:edit")
        self.assertNotEqual(r_ro_rw.returncode, 0)
        plain = self.home / "plain_ws"
        plain.mkdir()
        (plain / "x.txt").write_text("hi\n", encoding="utf-8")
        with self.assertRaises(ValueError):
            orch.dispatch(plain, goal="diff non-git", worker_specs=["a:codex:ro:check"], diff_base="HEAD", backend="pty", bg=True)

        # 8. apply_worker backs up original path across `git mv` (--no-renames) & second apply preserves backup
        import shutil
        rdir = self.repo / ".agent-baton" / "fleets" / "run-rename"
        sbox = rdir / "sandboxes" / "ren"
        shutil.copytree(self.repo, sbox, ignore=shutil.ignore_patterns(".agent-baton"))
        (sbox / "old_src.py").write_text("orig\n", encoding="utf-8")
        (self.repo / "old_src.py").write_text("orig\n", encoding="utf-8")
        iso_git = dict(os.environ, GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_SYSTEM=os.devnull)
        subprocess.run(["git", "add", "old_src.py"], cwd=self.repo, check=True)
        subprocess.run(["git", "commit", "-qm", "add old_src"], cwd=self.repo, check=True, env=iso_git)
        subprocess.run(["git", "add", "old_src.py"], cwd=sbox, check=True)
        subprocess.run(["git", "commit", "-qm", "base"], cwd=sbox, check=True, env=iso_git)
        base_sha = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=sbox, text=True).strip()
        subprocess.run(["git", "mv", "old_src.py", "new_dst.py"], cwd=sbox, check=True)
        mf_ren = {
            "run_id": "run-rename", "backend": "hc", "project": str(self.repo), "is_git": True,
            "goal": "ren", "created_at": bf.now_utc(), "status": "settled", "parent_terminal": "t1",
            "workers": [{"name": "ren", "agent": "codex", "mode": "rw", "terminal": "w-ren",
                         "sandbox": str(sbox), "baseline_sha": base_sha, "report_path": str(rdir / "workers" / "ren.md")}],
        }
        rdir.mkdir(parents=True, exist_ok=True)
        (rdir / "manifest.json").write_text(json.dumps(mf_ren), encoding="utf-8")
        with mock.patch.object(bf.HcBackend, "inspect_worker", return_value={
            "live_status": "done", "working": False, "settled": True,
        }):
            app_res = orch.apply_worker(self.repo, "ren", run_id="run-rename")
        self.assertTrue(app_res["applied"])
        self.assertIn("old_src.py", app_res["files"])
        self.assertTrue((rdir / "pre-apply-backup-ren" / "old_src.py").is_file())

        # 9. _sandbox_diff detects same-byte-length edits across integer-second rollover (racy-git immunity)
        import time
        racy_dir = self.home / "racy_sbox"
        racy_dir.mkdir()
        subprocess.run(["git", "init", "-q"], cwd=racy_dir, check=True, env=iso_git)
        subprocess.run(["git", "config", "user.email", "f@local"], cwd=racy_dir, check=True, env=iso_git)
        subprocess.run(["git", "config", "user.name", "Fleet"], cwd=racy_dir, check=True, env=iso_git)
        racy_file = racy_dir / "same_len.txt"
        t_commit = 0
        for _ in range(3):
            racy_file.write_text("baseline\n", encoding="utf-8")
            subprocess.run(["git", "add", "same_len.txt"], cwd=racy_dir, check=True, env=iso_git)
            t_commit = int(time.time())
            subprocess.run(["git", "commit", "-qm", "wip: base"], cwd=racy_dir, check=True, env=iso_git)
            racy_file.write_text("modified\n", encoding="utf-8")
            if int(time.time()) == t_commit:
                break
        racy_sha = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=racy_dir, text=True).strip()
        while int(time.time()) <= t_commit:
            time.sleep(0.05)
        diff_out = orch._sandbox_diff(racy_dir, racy_sha, stat_only=False)
        self.assertIn("-baseline", diff_out)
        self.assertIn("+modified", diff_out)

    def test_workspace_snapshot_handles_symlinks_in_git_and_non_git_dirs(self) -> None:
        fm = bf.FleetManager(bf.Store(self.home / ".agent-baton"))

        # Non-git directory: dispatch used to die with "too many values to unpack (expected 2)"
        # the moment os.walk hit a symlink.
        plain = self.home / "plain"
        plain.mkdir()
        (plain / "a.txt").write_text("a", encoding="utf-8")
        (plain / "link").symlink_to("a.txt")
        (plain / "dangling").symlink_to("missing-target")
        snap = fm._workspace_snapshot(plain, is_git=False)
        self.assertFalse(snap["is_git"])
        self.assertEqual(snap["entries"]["a.txt"], ["", 1, (plain / "a.txt").lstat().st_mtime_ns, None])
        link_entry = snap["entries"]["link"]
        self.assertEqual(link_entry[0], "")
        self.assertEqual(link_entry[3], "a.txt")
        self.assertEqual(link_entry[1], (plain / "link").lstat().st_size)
        self.assertEqual(snap["entries"]["dangling"][3], "missing-target")
        self.assertTrue(bf._diff_workspace_snapshots(snap, fm._workspace_snapshot(plain, is_git=False))["clean"])

        # Git repository: the porcelain branch hit the same unpack error on a symlink.
        # Untracked entries are enough; `self.repo` has a clean tree with nothing to commit.
        (self.repo / "a.txt").write_text("a", encoding="utf-8")
        (self.repo / "link").symlink_to("a.txt")
        git_snap = fm._workspace_snapshot(self.repo, is_git=True)
        self.assertTrue(git_snap["is_git"])
        self.assertEqual(git_snap["entries"]["link"][3], "a.txt")
        self.assertEqual(git_snap["entries"]["a.txt"][3], None)
        self.assertTrue(bf._diff_workspace_snapshots(git_snap, fm._workspace_snapshot(self.repo, is_git=True))["clean"])

        # Retargeting a symlink is a modification even when size and mtime are unchanged
        # (same-length target, mtime restored): only the recorded link target differs.
        (self.repo / "b.txt").write_text("b", encoding="utf-8")
        retargeted = fm._workspace_snapshot(self.repo, is_git=True)
        link_lstat = (self.repo / "link").lstat()
        (self.repo / "link").unlink()
        (self.repo / "link").symlink_to("b.txt")
        os.utime(self.repo / "link", ns=(link_lstat.st_atime_ns, link_lstat.st_mtime_ns), follow_symlinks=False)
        changed = bf._diff_workspace_snapshots(retargeted, fm._workspace_snapshot(self.repo, is_git=True))
        self.assertFalse(changed["clean"])
        self.assertIn("link", changed["further_modified"])


    def test_workspace_snapshot_tracks_ignored_files_for_ro_tamper(self) -> None:
        fm = bf.FleetManager(bf.Store(self.home / ".agent-baton"))
        (self.repo / ".gitignore").write_text(".agent-baton/\nPROGRESS.md\n.env\n", encoding="utf-8")
        self._git("add", ".gitignore")
        self._git("commit", "-qm", "ignore env")
        env_file = self.repo / ".env"
        env_file.write_text("API_KEY=one\n", encoding="utf-8")

        before = fm._workspace_snapshot(self.repo, is_git=True)
        self.assertIn(".env", before["entries"])
        self.assertTrue(before["entries"][".env"][0].startswith("!!"))
        self.assertTrue(bf._is_snapshot_noise(".agent-baton/fleets/r/sandboxes/w/"))
        self.assertTrue(bf._is_snapshot_noise("./.agent-baton/fleets/r/"))
        self.assertTrue(bf._is_snapshot_noise(".DS_Store"))
        self.assertFalse(bf._is_snapshot_noise(".env"))
        self.assertFalse(any(k.startswith((".agent-baton", "./.agent-baton")) for k in before["entries"]))
        self.assertTrue(bf._diff_workspace_snapshots(
            before, fm._workspace_snapshot(self.repo, is_git=True))["clean"])

        env_file.write_text("API_KEY=two-longer\n", encoding="utf-8")
        changed = bf._diff_workspace_snapshots(before, fm._workspace_snapshot(self.repo, is_git=True))
        self.assertFalse(changed["clean"])
        self.assertIn(".env", changed["further_modified"])

        env_file.unlink()
        deleted = bf._diff_workspace_snapshots(before, fm._workspace_snapshot(self.repo, is_git=True))
        self.assertIn(".env", deleted["reverted_or_deleted"])

    def test_overlay_working_tree_removes_staged_rename_source(self) -> None:
        (self.repo / "old.py").write_text("value = 1\n", encoding="utf-8")
        self._git("add", "old.py")
        self._git("commit", "-qm", "add old")
        self._git("mv", "old.py", "new.py")

        sbox = self.home / "sbox-rename"
        wt = subprocess.run(
            ["git", "-C", str(self.repo), "worktree", "add", "--detach", str(sbox), "HEAD"],
            env=self.env, capture_output=True, text=True,
        )
        self.assertEqual(wt.returncode, 0, wt.stderr)

        def cleanup() -> None:
            subprocess.run(
                ["git", "-C", str(self.repo), "worktree", "remove", "--force", str(sbox)],
                env=self.env, capture_output=True, text=True,
            )
            subprocess.run(
                ["git", "-C", str(self.repo), "worktree", "prune"],
                env=self.env, capture_output=True, text=True,
            )

        self.addCleanup(cleanup)
        self.assertTrue((sbox / "old.py").is_file())
        fm = bf.FleetManager(bf.Store(self.home / ".agent-baton"))
        fm._overlay_working_tree(self.repo, sbox)
        self.assertFalse((sbox / "old.py").exists())
        self.assertEqual((sbox / "new.py").read_text(encoding="utf-8"), "value = 1\n")

    def test_sandbox_diff_excludes_sensitive_paths_and_secret_content(self) -> None:
        sbox = self.home / "sec-sandbox"
        sbox.mkdir()
        iso = dict(
            self.env,
            GIT_CONFIG_GLOBAL=os.devnull,
            GIT_CONFIG_SYSTEM=os.devnull,
            GIT_AUTHOR_NAME="tester",
            GIT_AUTHOR_EMAIL="tester@example.invalid",
            GIT_COMMITTER_NAME="tester",
            GIT_COMMITTER_EMAIL="tester@example.invalid",
        )
        subprocess.run(["git", "init", "-q"], cwd=sbox, env=iso, check=True)
        (sbox / "normal.py").write_text("value = 1\n", encoding="utf-8")
        (sbox / "secret_source.py").write_text("baseline = True\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(sbox), "add", "."], env=iso, check=True)
        subprocess.run(
            ["git", "-C", str(sbox), "-c", "commit.gpgsign=false", "commit", "-qm", "base"],
            env=iso, check=True,
        )
        base = subprocess.check_output(
            ["git", "-C", str(sbox), "rev-parse", "HEAD"], env=iso, text=True,
        ).strip()
        secret = "sk-" + "E" * 24
        (sbox / "normal.py").write_text("value = 2\n", encoding="utf-8")
        (sbox / "secret_source.py").write_text("API_KEY = '" + secret + "'\n", encoding="utf-8")
        (sbox / ".env").write_text("hello=plain\n", encoding="utf-8")
        (sbox / "leak.txt").write_text(secret + "\n", encoding="utf-8")
        (sbox / "bin.dat").write_bytes(b"\x00" + secret.encode() + b"\n")

        fm = bf.FleetManager(bf.Store(self.home / ".agent-baton"))
        patch = fm._sandbox_diff(sbox, base, stat_only=False)
        stat = fm._sandbox_diff(sbox, base, stat_only=True)
        self.assertIn("diff --git a/normal.py b/normal.py", patch)
        self.assertNotIn(secret, patch)
        for hidden in ("secret_source.py", "leak.txt", "bin.dat", ".env"):
            self.assertNotIn(hidden, patch)
            self.assertNotIn(hidden, stat)
        self.assertIn("normal.py", stat)


class FleetOrchestrationContractTests(unittest.TestCase):
    """Fail-closed patch application and current-round report provenance."""

    def setUp(self) -> None:
        from unittest import mock

        self.tmp = tempfile.TemporaryDirectory(prefix="baton-fleet-contract-")
        self.addCleanup(self.tmp.cleanup)
        self.project = pathlib.Path(self.tmp.name).resolve()
        self.sandbox = self.project / "sandbox"
        self.sandbox.mkdir()
        self.report = self.project / "report.md"
        self.worker = {
            "name": "fix", "agent": "codex", "mode": "rw", "task": "fix",
            "terminal": "t-fix", "round": 2, "sandbox": str(self.sandbox),
            "baseline_sha": "baseline", "report_path": str(self.report),
        }
        self.manifest = {
            "run_id": "run-contract", "backend": "hc", "goal": "contract",
            "brief_path": str(self.project / "brief.md"), "workers": [self.worker],
        }
        self.manager = bf.FleetManager(bf.Store(self.project / "store"))
        self.backend = mock.Mock(name="backend")
        self.backend.name = "hc"
        self.backend.read_screen.return_value = "partial terminal output"
        self.backend.inspect_worker.return_value = {
            "state": "live", "live_status": "done", "turn": 2,
            "working": False, "settled": True, "report_exists": False,
            "delivery_failed": False,
        }
        for name, result in (
            ("_resolve_workspace", (self.project, True)),
            ("load_manifest", self.manifest),
            ("_backend_for_manifest", self.backend),
            ("_sandbox_diff", ""),
            ("_porcelain_snapshot", []),
            ("_porcelain_dirty_stats", {}),
        ):
            patcher = mock.patch.object(self.manager, name, return_value=result)
            setattr(self, name + "_mock", patcher.start())
            self.addCleanup(patcher.stop)

    def test_apply_refuses_unsafe_worker_before_extracting_patch(self) -> None:
        states = [
            {"live_status": "working", "working": True, "settled": False},
            {"live_status": "done", "working": True, "settled": True},
            {"live_status": "idle", "working": False, "settled": False},
            {"live_status": "blocked", "working": False, "settled": True},
            {"live_status": "error", "working": False, "settled": True},
            {"live_status": "unknown", "working": False, "settled": True},
            {"live_status": "missing", "working": False, "settled": True},
            {"live_status": "done", "working": False, "settled": True,
             "delivery_failed": True},
            {},
        ]
        for state in states:
            with self.subTest(state=state):
                self.backend.inspect_worker.return_value = state
                with self.assertRaisesRegex(RuntimeError, "not ready.*wait.*attach"):
                    self.manager.apply_worker(self.project, "fix")
                self._sandbox_diff_mock.assert_not_called()
                self.assertFalse((self.project / ".agent-baton").exists())
        self.assertTrue(all(call.args == (self.worker,)
                            for call in self.backend.inspect_worker.call_args_list))

    def test_apply_allows_settled_worker_noop(self) -> None:
        for status in ("done", "idle", "exited"):
            with self.subTest(status=status):
                self.backend.inspect_worker.return_value["live_status"] = status
                result = self.manager.apply_worker(self.project, "fix")
                self.assertFalse(result["applied"])
                self.assertIn("no changes", result["message"])

    def test_apply_rechecks_worker_before_main_workspace_mutation(self) -> None:
        from unittest import mock

        self._sandbox_diff_mock.return_value = "patch"
        self.backend.inspect_worker.side_effect = [
            self.backend.inspect_worker.return_value,
            {"live_status": "working", "working": True, "settled": False},
        ]
        with mock.patch.object(self.manager, "_run_dir", return_value=self.project), \
             mock.patch.object(self.manager.store, "append_project_event") as event, \
             mock.patch.object(self.manager, "_git", return_value=subprocess.CompletedProcess([], 0, "", "")) as git:
            with self.assertRaisesRegex(RuntimeError, "not ready"):
                self.manager.apply_worker(self.project, "fix")
        self.assertEqual(git.call_count, 1)
        self.assertIn("--check", git.call_args.args)
        event.assert_not_called()
        self.assertFalse((self.project / "pre-apply-backup-fix").exists())

    def test_collect_marks_stale_report_without_rewriting_evidence(self) -> None:
        old = "round one findings"
        self.report.write_text(old, encoding="utf-8")
        self.worker["boot_report_mtime_ns"] = self.report.stat().st_mtime_ns
        self.backend.inspect_worker.return_value.update(working=True, settled=False,
                                                        live_status="working")
        result = self.manager.collect(self.project, full_worker="fix")["workers"][0]
        self.assertEqual(result["round"], 2)
        self.assertTrue(result["report_exists"])
        self.assertFalse(result["report_fresh"])
        self.assertTrue(result["stale_report"])
        self.assertEqual(result["source"], "report_file")
        self.assertIn("[STALE", result["summary"])
        self.assertIn(old, result["summary"])
        self.assertEqual(self.report.read_text(encoding="utf-8"), old)

    def test_collect_fresh_report_has_no_stale_warning(self) -> None:
        self.report.write_text("current findings", encoding="utf-8")
        self.worker["boot_report_mtime_ns"] = self.report.stat().st_mtime_ns - 1
        result = self.manager.collect(self.project)["workers"][0]
        self.assertTrue(result["report_exists"])
        self.assertTrue(result["report_fresh"])
        self.assertFalse(result["stale_report"])
        self.assertEqual(result["summary"], "current findings")

    def test_collect_missing_report_uses_terminal_without_claiming_fresh_report(self) -> None:
        result = self.manager.collect(self.project)["workers"][0]
        self.assertFalse(result["report_exists"])
        self.assertFalse(result["report_fresh"])
        self.assertFalse(result["stale_report"])
        self.assertEqual(result["source"], "terminal_screen_fallback")
        self.assertEqual(result["summary"], "partial terminal output")

    def test_collect_legacy_manifest_without_baseline_remains_compatible(self) -> None:
        self.worker.pop("round")
        self.report.write_text("legacy findings", encoding="utf-8")
        result = self.manager.collect(self.project)["workers"][0]
        self.assertEqual(result["round"], 1)
        self.assertTrue(result["report_fresh"])
        self.assertFalse(result["stale_report"])
        self.assertEqual(result["summary"], "legacy findings")


class FleetTaskTypeTests(unittest.TestCase):
    """Layered tests for --task-type classification, prompts, briefs, and CLI forwarding."""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(prefix="baton-task-type-")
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
        for k in ("BATON_FLEET_WORKER", "AGENT_CAST_ACTIVE", "HC_TERMINAL_ID", "TMUX"):
            self.env.pop(k, None)

        self.repo = self.home / "repo"
        self.repo.mkdir()
        self._git("init", "-q")
        self._git("config", "user.email", "t@t.t")
        self._git("config", "user.name", "Tester")
        (self.repo / "app.py").write_text("def greet():\n    return 'hello'\n", encoding="utf-8")
        (self.repo / ".gitignore").write_text(".agent-baton/\nPROGRESS.md\n", encoding="utf-8")
        self._git("add", "app.py", ".gitignore")
        self._git("commit", "-qm", "init")
        subprocess.run([str(CLI), "init", str(self.repo)], env=self.env, check=True, capture_output=True)

    def _git(self, *args: str) -> subprocess.CompletedProcess:
        return subprocess.run(
            ["git", "-C", str(self.repo), *args],
            env=self.env, check=True, capture_output=True, text=True,
        )

    def _cli(self, *args: str, extra_env: dict | None = None) -> subprocess.CompletedProcess:
        env = dict(self.env)
        if extra_env:
            env.update(extra_env)
        return subprocess.run([str(CLI), *args], cwd=self.repo, env=env, capture_output=True, text=True)

    def test_resolve_worker_task_type_rules_boundaries_and_precedence(self) -> None:
        # 1) Explicit CN/EN cues across all 5 inferable categories
        cases = [
            ("查询今天北京天气和气温", "ro", None, "lookup"),
            ("查一下美元兑人民币汇率", "ro", None, "lookup"),
            ("查看黄金实时价格", "ro", None, "lookup"),
            ("Check today's weather in Tokyo", "ro", None, "lookup"),
            ("Inspect U.S. weather forecast", "ro", None, "lookup"),
            ("这个问题比较奇怪，天气和气温都看看", "ro", None, "lookup"),
            ("Get current USD/CNY exchange rate", "ro", None, "lookup"),
            ("Check live BTC price", "ro", None, "lookup"),
            ("调研并对比 SQLite 和 DuckDB", "ro", None, "research"),
            ("比较两种缓存方案的优缺点", "ro", None, "research"),
            ("Research local vector indexes", "ro", None, "research"),
            ("Compare React and Vue trade-offs", "ro", None, "research"),
            ("Compare deployment plans", "ro", None, "research"),
            ("比较两种设计方案", "ro", None, "research"),
            ("Write a literature review of memory systems", "ro", None, "research"),
            ("Please conduct a systematic review of storage engines", "ro", None, "research"),
            ("请对 auth.py 做代码评审", "ro", None, "review"),
            ("审阅并审查本次改动", "ro", None, "review"),
            ("Review app.py for edge cases", "ro", None, "review"),
            ("Audit fleet permissions", "ro", None, "review"),
            ("请review这段代码", "ro", None, "review"),
            ("实现互斥锁并补齐单测", "ro", None, "implement"),
            ("修复刷新竞态 bug", "ro", None, "implement"),
            ("重构 prompt 构建器", "ro", None, "implement"),
            ("Implement cache invalidation", "ro", None, "implement"),
            ("Fix token parser bug", "ro", None, "implement"),
            ("Refactor worker helper", "ro", None, "implement"),
            ("执行实施计划并修复错误", "ro", None, "implement"),
            ("制定迁移计划和实施步骤", "ro", None, "plan"),
            ("规划重构路线图", "ro", None, "plan"),
            ("Plan the database migration steps", "ro", None, "plan"),
        ]
        for task, mode, scene, expected in cases:
            with self.subTest(task=task):
                self.assertEqual(
                    bf.resolve_worker_task_type(task, mode=mode, scene=scene),
                    expected,
                )

        # 2) Word-boundary & degree-adverb safeguards (no substring false positives or forced coding)
        boundary_ro = [
            "preview the UI layout",
            "discuss dental implant options",
            "explain why planets orbit",
            "check prefix matching",
            "visit the auditorium",
            "这个问题比较模糊，先看看怎么处理",
            "随便聊聊这个话题",
        ]
        for task in boundary_ro:
            with self.subTest(boundary_task=task):
                self.assertEqual(bf.resolve_worker_task_type(task, mode="ro"), "general")

        # 3) RW fallback vs RO fallback for ambiguous tasks
        self.assertEqual(bf.resolve_worker_task_type("handle module X", mode="rw"), "implement")
        self.assertEqual(bf.resolve_worker_task_type("handle module X", mode="ro"), "general")

        # 4) Priority: explicit task_type > known scene > task cues > mode fallback
        self.assertEqual(
            bf.resolve_worker_task_type("Review app.py", mode="rw", scene="review", task_type="lookup"),
            "lookup",
        )
        self.assertEqual(bf.resolve_worker_task_type("查询天气", mode="ro", scene="plan"), "plan")
        self.assertEqual(bf.resolve_worker_task_type("查询天气", mode="ro", scene="review"), "review")
        self.assertEqual(bf.resolve_worker_task_type("查询天气", mode="ro", scene="critique"), "review")
        self.assertEqual(bf.resolve_worker_task_type("查询天气", mode="ro", scene="implement"), "implement")

        # `ask` and unknown custom scenes continue to task-feature inference
        self.assertEqual(bf.resolve_worker_task_type("查询今天北京天气", mode="ro", scene="ask"), "lookup")
        self.assertEqual(bf.resolve_worker_task_type("Compare A and B", mode="ro", scene="my-custom"), "research")
        self.assertEqual(bf.resolve_worker_task_type("随便看看", mode="ro", scene="my-custom"), "general")

        # Mixed-intent boundaries
        self.assertEqual(bf.resolve_worker_task_type("Implement weather lookup API", mode="rw"), "implement")
        self.assertEqual(bf.resolve_worker_task_type("Review the fix in app.py", mode="ro"), "review")
        self.assertEqual(bf.resolve_worker_task_type("Plan how to implement auth fix", mode="ro"), "plan")
        self.assertEqual(bf.resolve_worker_task_type("Implement the plan in docs/plan.md", mode="rw"), "implement")

        # Invalid explicit task_type rejected
        for bad in ("bogus", "", None):
            with self.assertRaises(ValueError):
                bf.resolve_worker_task_type("check", task_type=bad)  # type: ignore[arg-type]

    def test_worker_prompt_guidance_ordering_and_contract_retention(self) -> None:
        brief_p = self.repo / ".agent-baton" / "fleets" / "fl-1" / "brief.md"
        rep_p = self.repo / ".agent-baton" / "fleets" / "fl-1" / "workers" / "w1.md"
        done_p = self.repo / ".agent-baton" / "fleets" / "fl-1" / "workers" / "w1.done.json"

        # 1) Lookup prompt omits coding-only expectations and enforces source/date/no-fabrication rules
        lookup_prompt = bf.FleetManager._build_worker_prompt(
            run_id="fl-1",
            worker={"name": "wx", "agent": "codex", "mode": "ro", "task": "查询北京今日天气", "task_type": "lookup"},
            brief_path=brief_p,
            report_path=rep_p,
            done_path=done_p,
            parent_addr="t99",
            working_dir=self.repo,
            backend_name="hc",
        )
        for forbidden in ("file:line", "commands/tests", "tests run", "risks", "findings"):
            self.assertNotIn(forbidden, lookup_prompt.lower())
        for required in ("Task Type: lookup", "Task Guidance (lookup)", "URL", "timestamp", "timezone", "conflict", "never fabricate"):
            self.assertIn(required.lower(), lookup_prompt.lower())
        self.assertIn("If the assignment forbids file access", lookup_prompt)
        self.assertIn("do not read the brief", lookup_prompt)
        self.assertIn("note that no report file was written", lookup_prompt)

        # 2) Unique guidance & strict section ordering across all 6 task types
        expected_cues = {
            "lookup": ("Task Guidance (lookup)", "URL"),
            "research": ("Task Guidance (research)", "dimensions", "limitations"),
            "review": ("Task Guidance (review)", "trigger conditions", "file:line", "severity", "unconditionally run test"),
            "implement": ("Task Guidance (implement)", "READ-ONLY active", "proposed changes"),
            "plan": ("Task Guidance (plan)", "dependencies", "risks/mitigations", "do NOT modify workspace files", "delivery exception"),
            "general": ("Task Guidance (general)", "neutral, direct, concise", "Do not force a coding-specific"),
        }
        for ttype, cues in expected_cues.items():
            for backend in ("hc", "pty"):
                for writable in (True, False):
                    prompt = bf.FleetManager._build_worker_prompt(
                        run_id="fl-1",
                        worker={"name": "w1", "agent": "codex", "mode": "ro", "task": f"TASK_BODY_{ttype}", "task_type": ttype},
                        brief_path=brief_p,
                        report_path=rep_p,
                        done_path=done_p,
                        parent_addr="t99",
                        working_dir=self.repo,
                        backend_name=backend,
                        report_writable=writable,
                    )
                    idx_task = prompt.index(f"TASK_BODY_{ttype}")
                    idx_guidance = prompt.index(f"Task Guidance ({ttype})")
                    idx_proto = prompt.index("Collaboration & Delivery Protocol")
                    idx_report = prompt.index(f"Write the result report to: `{rep_p}`")
                    self.assertLess(idx_task, idx_guidance)
                    self.assertLess(idx_guidance, idx_proto)
                    self.assertLess(idx_proto, idx_report)
                    for cue in cues:
                        self.assertIn(cue, prompt)
                    self.assertIn("READ-ONLY MODE", prompt)
                    self.assertIn("complete business result in your final reply", prompt)
                    if backend == "hc":
                        self.assertIn("hc send t99", prompt)
                        self.assertIn("best-effort", prompt)
                        self.assertIn("NEVER retry by disabling sandboxes or bypassing permissions", prompt)
                    else:
                        self.assertIn(str(done_p), prompt)
                        self.assertIn('"status": "done"', prompt)
                    if writable:
                        self.assertNotIn("cannot write files", prompt)
                    else:
                        self.assertIn("cannot write files", prompt)

        # 3) RW implement guidance vs scene exec=false restriction
        rw_impl = bf.FleetManager._build_worker_prompt(
            run_id="fl-1",
            worker={"name": "w2", "agent": "pi", "mode": "rw", "task": "Patch app.py", "task_type": "implement"},
            brief_path=brief_p,
            report_path=rep_p,
            done_path=done_p,
            parent_addr="t99",
            working_dir=self.repo / "sbox",
            backend_name="hc",
        )
        self.assertIn("concrete changes made", rw_impl)
        self.assertNotIn("READ-ONLY active", rw_impl)

        sc_impl = bf.FleetManager._build_worker_prompt(
            run_id="fl-1",
            worker={"name": "w2", "agent": "pi", "mode": "ro", "task": "Inspect", "task_type": "implement"},
            brief_path=brief_p,
            report_path=rep_p,
            done_path=done_p,
            parent_addr="t99",
            working_dir=self.repo,
            backend_name="hc",
            scene_spec={"id": "review", "name": "审改动", "access": "read", "exec": False, "body": "SCENE_BODY"},
        )
        self.assertIn("Scene Contract Priority (`review`", sc_impl)
        self.assertIn("exec=false", sc_impl)
        self.assertIn("Do NOT run project code, scripts, or tests", sc_impl)

    def test_brief_markdown_skips_git_and_recall_only_when_all_lookup_without_scene(self) -> None:
        from unittest import mock

        store = bf.Store(self.home / ".agent-baton")
        store.remember("claude", "repo-rule", "decision", "Keep existing API signature", project=self.repo)
        fm = bf.FleetManager(store)

        # 1) All-lookup without scene -> skips git_facts & recall, keeps explicit notes/context_files/diff/siblings
        with mock.patch.object(store, "git_facts", side_effect=AssertionError("must not call git_facts")) as m_gf, \
             mock.patch.object(store, "recall", side_effect=AssertionError("must not call recall")) as m_rc:
            brief_lookup = fm._build_brief_markdown(
                self.repo,
                "fl-lookup",
                "Check today's Beijing weather",
                ["docs/source.txt"],
                ["Use metric units"],
                [{"name": "wx", "agent": "codex", "mode": "ro", "task": "Query weather", "task_type": "lookup"}],
                is_git=True,
                scene_spec=None,
                diff_block="diff --git a/x b/x",
            )
            m_gf.assert_not_called()
            m_rc.assert_not_called()

        self.assertIn(str(self.repo), brief_lookup)
        self.assertIn("fl-lookup", brief_lookup)
        self.assertIn("Created At", brief_lookup)
        self.assertIn("Check today's Beijing weather", brief_lookup)
        self.assertIn("docs/source.txt", brief_lookup)
        self.assertIn("Use metric units", brief_lookup)
        self.assertIn("diff --git a/x b/x", brief_lookup)
        self.assertIn("`type=lookup`", brief_lookup)
        self.assertNotIn("Active Project Memories", brief_lookup)
        self.assertNotIn("Git Branch / HEAD", brief_lookup)

        # 2) All-lookup WITH scene -> keeps git_facts, recall, and scene body
        brief_with_scene = fm._build_brief_markdown(
            self.repo,
            "fl-sc",
            "Check with review scene",
            [],
            [],
            [{"name": "wx", "agent": "codex", "mode": "ro", "task": "Query", "task_type": "lookup"}],
            is_git=True,
            scene_spec={"id": "review", "name": "审改动", "access": "read", "write": False, "exec": False, "body": "CUSTOM_SCENE_BODY_MARKER"},
        )
        self.assertIn("Active Project Memories", brief_with_scene)
        self.assertIn("Git Branch / HEAD", brief_with_scene)
        self.assertIn("CUSTOM_SCENE_BODY_MARKER", brief_with_scene)

        # 3) Mixed fleet (lookup + review) -> keeps git_facts, recall, and per-worker sibling types
        brief_mixed = fm._build_brief_markdown(
            self.repo,
            "fl-mix",
            "Mixed weather and review",
            [],
            ["Must cite sources"],
            [
                {"name": "wx", "agent": "codex", "mode": "ro", "task": "Query weather", "task_type": "lookup"},
                {"name": "rev", "agent": "claude", "mode": "ro", "task": "Review app.py", "task_type": "review"},
            ],
            is_git=True,
            scene_spec=None,
        )
        self.assertIn("Active Project Memories", brief_mixed)
        self.assertIn("Git Branch / HEAD", brief_mixed)
        self.assertIn("Keep existing API signature", brief_mixed)
        self.assertIn("`type=lookup`", brief_mixed)
        self.assertIn("`type=review`", brief_mixed)

    def test_brief_queries_memories_with_goal_and_falls_back_to_active(self) -> None:
        from unittest import mock

        store = bf.Store(self.home / ".agent-baton")
        store.remember("claude", "auth-rule", "decision", "Never drop token_v2 field", project=self.repo)
        fm = bf.FleetManager(store)
        calls = []
        original = store.recall

        def spy(query="", project=None, **kwargs):
            calls.append((query, project, kwargs))
            return original(query, project=project, **kwargs)

        workers = [{"name": "rev", "agent": "claude", "mode": "ro",
                    "task": "Review token_v2 migration", "task_type": "review"}]
        with mock.patch.object(store, "recall", side_effect=spy):
            brief = fm._build_brief_markdown(
                self.repo, "fl-query", "Review token_v2 migration", [], [], workers,
                is_git=True, scene_spec=None,
            )
        self.assertEqual(calls[0][0], "Review token_v2 migration")
        self.assertIn("Never drop token_v2 field", brief)

        calls.clear()
        with mock.patch.object(store, "recall", side_effect=spy):
            fallback = fm._build_brief_markdown(
                self.repo, "fl-query-2", "Check today's weather", [], [], workers,
                is_git=True, scene_spec=None,
            )
        self.assertEqual([c[0] for c in calls], ["Check today's weather", ""])
        self.assertIn("Never drop token_v2 field", fallback)

    def test_fakehc_cli_dispatch_mixed_weather_lookup_and_code_review(self) -> None:
        r_mem = self._cli(
            "remember", "--project", str(self.repo), "--tool", "claude",
            "--key", "auth-rule", "--category", "decision", "--text", "Never drop token_v2 field",
        )
        self.assertEqual(r_mem.returncode, 0, r_mem.stderr)

        disp = self._cli(
            "fleet", "dispatch", "--bg",
            "--goal", "Handle weather check and app.py code review",
            "--context-file", "app.py:1-2",
            "--note", "Keep output concise",
            "--worker", "wx:codex:ro:查询今天北京天气和气温",
            "--worker", "rev:claude:ro:Review app.py for concurrency bugs",
            "--json",
            extra_env={"HC_TERMINAL_ID": "t99"},
        )
        self.assertEqual(disp.returncode, 0, disp.stdout + disp.stderr)
        mf = json.loads(disp.stdout)
        self.assertEqual(mf["task_type"], "auto")
        by_name = {w["name"]: w for w in mf["workers"]}
        self.assertEqual(by_name["wx"]["task_type"], "lookup")
        self.assertEqual(by_name["rev"]["task_type"], "review")

        brief_txt = pathlib.Path(mf["brief_path"]).read_text(encoding="utf-8")
        self.assertIn("Never drop token_v2 field", brief_txt)
        self.assertIn("`type=lookup`", brief_txt)
        self.assertIn("`type=review`", brief_txt)

        hc_data = json.loads(self.hc_state.read_text(encoding="utf-8"))
        wx_prompt = hc_data["terms"][by_name["wx"]["terminal"]]["prompt"]
        rev_prompt = hc_data["terms"][by_name["rev"]["terminal"]]["prompt"]
        self.assertIn("Task Type: lookup", wx_prompt)
        self.assertIn("Task Guidance (lookup)", wx_prompt)
        self.assertNotIn("file:line", wx_prompt)
        self.assertIn("Write the result report to:", wx_prompt)
        self.assertIn("Native Session Contract", wx_prompt)
        self.assertNotIn("hc send t99", wx_prompt)
        self.assertNotIn("The Codex read-only shell network is disabled", wx_prompt)

        self.assertIn("Task Type: review", rev_prompt)
        self.assertIn("Task Guidance (review)", rev_prompt)
        self.assertIn("file:line", rev_prompt)
        self.assertIn("Write the result report to:", rev_prompt)

        col = self._cli("fleet", "collect", "--json")
        self.assertEqual(col.returncode, 0, col.stderr)
        col_data = json.loads(col.stdout)
        self.assertTrue(all(w["source"] == "report_file" for w in col_data["workers"]))
        self._cli("fleet", "clean", "--purge", "--json")

    def test_fakehc_cli_dispatch_all_lookup_override_and_invalid_early_fail(self) -> None:
        r_mem = self._cli(
            "remember", "--project", str(self.repo), "--tool", "claude",
            "--key", "proj-secret-note", "--category", "project", "--text", "Internal module context",
        )
        self.assertEqual(r_mem.returncode, 0, r_mem.stderr)

        # 1) Explicit --task-type lookup without scene skips project memory/git_facts in brief
        disp_lookup = self._cli(
            "fleet", "dispatch", "--bg",
            "--task-type", "lookup",
            "--goal", "查询今日北京天气",
            "--context-file", "notes/ref.txt",
            "--note", "Include source URL and timezone",
            "--worker", "wx:codex:ro:查询北京今天气温",
            "--json",
            extra_env={"HC_TERMINAL_ID": "t99"},
        )
        self.assertEqual(disp_lookup.returncode, 0, disp_lookup.stdout + disp_lookup.stderr)
        mf_lookup = json.loads(disp_lookup.stdout)
        self.assertEqual(mf_lookup["task_type"], "lookup")
        self.assertEqual(mf_lookup["workers"][0]["task_type"], "lookup")
        brief_lookup = pathlib.Path(mf_lookup["brief_path"]).read_text(encoding="utf-8")
        self.assertNotIn("Internal module context", brief_lookup)
        self.assertNotIn("Git Branch / HEAD", brief_lookup)
        self.assertIn("Include source URL and timezone", brief_lookup)
        self.assertIn("notes/ref.txt", brief_lookup)
        self._cli("fleet", "clean", "--purge", "--json")

        # 2) Explicit --task-type overrides scene classification while preserving scene contract/body
        disp_override = self._cli(
            "fleet", "dispatch", "--bg",
            "--scene", "review",
            "--task-type", "lookup",
            "--goal", "Override scene type",
            "--worker", "w1:codex:ro:Review app.py",
            "--json",
            extra_env={"HC_TERMINAL_ID": "t99"},
        )
        self.assertEqual(disp_override.returncode, 0, disp_override.stdout + disp_override.stderr)
        mf_ov = json.loads(disp_override.stdout)
        self.assertEqual(mf_ov["task_type"], "lookup")
        self.assertEqual(mf_ov["scene"], "review")
        self.assertEqual(mf_ov["workers"][0]["task_type"], "lookup")
        ov_brief = pathlib.Path(mf_ov["brief_path"]).read_text(encoding="utf-8")
        self.assertIn("Scene Contract (`review`", ov_brief)
        self.assertIn("怎么发生", ov_brief)
        self._cli("fleet", "clean", "--purge", "--json")

        # 3) Invalid --task-type fails BEFORE creating run directory or spawning hc terminals
        self.hc_state.unlink(missing_ok=True)
        fleets_dir = self.repo / ".agent-baton" / "fleets"
        bad_cli = self._cli(
            "fleet", "dispatch", "--bg",
            "--task-type", "bogus",
            "--goal", "bad task type",
            "--worker", "w1:codex:ro:check",
            "--json",
        )
        self.assertNotEqual(bad_cli.returncode, 0)
        self.assertFalse(self.hc_state.exists())
        self.assertEqual(list(fleets_dir.glob("fl-*")), [])

        from unittest import mock
        with mock.patch.dict(os.environ, self.env):
            fm = bf.FleetManager(bf.Store(self.home / ".agent-baton"))
            with self.assertRaises(ValueError):
                fm.dispatch(
                    self.repo,
                    goal="bad direct task_type",
                    worker_specs=["w1:codex:ro:check"],
                    task_type="bogus", bg=True,
                )
        self.assertFalse(self.hc_state.exists())
        self.assertEqual(list(fleets_dir.glob("fl-*")), [])

    def test_cli_dispatch_forwards_task_type(self) -> None:
        import contextlib
        import importlib.machinery
        import importlib.util
        import io
        from unittest import mock

        loader = importlib.machinery.SourceFileLoader("baton_cli_task_type_test", str(CLI))
        spec = importlib.util.spec_from_loader(loader.name, loader)
        assert spec is not None
        cli_mod = importlib.util.module_from_spec(spec)
        loader.exec_module(cli_mod)

        parser = cli_mod.build_parser()
        parsed_default = parser.parse_args(["fleet", "dispatch", "--goal", "g", "--worker", "w1:codex:ro:t"])
        self.assertEqual(parsed_default.task_type, "auto")
        parsed_lookup = parser.parse_args([
            "fleet", "dispatch", "--goal", "g", "--worker", "w1:codex:ro:t", "--task-type", "lookup",
        ])
        self.assertEqual(parsed_lookup.task_type, "lookup")
        with self.assertRaises(SystemExit):
            parser.parse_args(["fleet", "dispatch", "--goal", "g", "--worker", "w1:codex:ro:t", "--task-type", "invalid"])

        dummy_mf = {
            "run_id": "fl-cli-tt", "backend": "hc", "parent_terminal": "t1",
            "brief_path": str(self.repo / "brief.md"), "workers": [],
        }
        with mock.patch.object(cli_mod, "store", return_value=bf.Store(self.home / ".agent-baton")):
            with mock.patch.object(cli_mod.FleetManager, "dispatch", return_value=dummy_mf) as m_dispatch:
                with contextlib.redirect_stdout(io.StringIO()):
                    rc = cli_mod.main([
                        "fleet", "dispatch", "--project", str(self.repo),
                        "--goal", "cli research", "--worker", "w1:codex:ro:compare", "--task-type", "research", "--json",
                    ])
                self.assertEqual(rc, 0)
                self.assertEqual(m_dispatch.call_args.kwargs["task_type"], "research")

                with contextlib.redirect_stdout(io.StringIO()):
                    rc2 = cli_mod.main([
                        "fleet", "dispatch", "--project", str(self.repo),
                        "--goal", "cli default", "--worker", "w1:codex:ro:check", "--json",
                    ])
                self.assertEqual(rc2, 0)
                self.assertEqual(m_dispatch.call_args.kwargs["task_type"], "auto")


if __name__ == "__main__":
    unittest.main()
