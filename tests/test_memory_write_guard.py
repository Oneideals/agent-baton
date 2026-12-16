"""M6 decommission guard: long-term memory writes belong to the Memory Service only."""
from __future__ import annotations

import os
import pathlib
import subprocess
import sys
import tempfile
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "lib"))

import baton_core as hc  # noqa: E402


class MemoryWriteGuardTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="baton-memory-write-guard-")
        for k in ("GIT_CONFIG_GLOBAL", "GIT_CONFIG_SYSTEM"):
            os.environ[k] = os.devnull
            self.addCleanup(os.environ.pop, k, None)
        xdg = pathlib.Path(self.tmp.name) / "xdg-empty"
        xdg.mkdir(exist_ok=True)
        os.environ["XDG_CONFIG_HOME"] = str(xdg)
        self.addCleanup(os.environ.pop, "XDG_CONFIG_HOME", None)

        self.home = pathlib.Path(self.tmp.name).resolve()
        self.store = hc.Store(self.home / ".agent-baton")
        self.project = self.home / "repo"
        self.project.mkdir()
        subprocess.run(["git", "init", "-q"], cwd=self.project, check=True)

    def tearDown(self):
        self.tmp.cleanup()

    def test_append_event_rejects_legacy_memory(self):
        with self.assertRaises(ValueError):
            self.store.append_event({"kind": "memory", "tool": "test", "summary": "legacy"})
        self.assertFalse(self.store.workbench_path.exists())

    def test_append_project_event_rejects_legacy_memory(self):
        with self.assertRaises(ValueError):
            self.store.append_project_event(
                self.project, {"kind": "memory", "tool": "test", "summary": "legacy"}
            )
        self.assertFalse((self.project / ".agent-baton" / "events.jsonl").exists())

    def test_business_events_still_append(self):
        event = self.store.append_project_event(
            self.project, {"kind": "resolve", "tool": "test", "summary": "done"}
        )
        self.assertEqual(event["kind"], "resolve")
        self.assertTrue((self.project / ".agent-baton" / "events.jsonl").is_file())


if __name__ == "__main__":
    unittest.main()
