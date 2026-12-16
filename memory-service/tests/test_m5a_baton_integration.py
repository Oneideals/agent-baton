"""M5a isolated BATON copy integration tests (synthetic data and loopback only)."""
from __future__ import annotations

import json
import pathlib
import unittest

from tools import m5a_acceptance as m5a

ROOT = pathlib.Path(__file__).resolve().parents[1]
COPY = ROOT / "tests" / "fixtures" / "baton-service-copy"
M0_COPY = ROOT / "tests" / "fixtures" / "baton-dev-copy"


@unittest.skipUnless(
    COPY.is_dir() and M0_COPY.is_dir(),
    "M5a BATON fixture copies are not present (ignored local fixtures)",
)
class M5aIntegrationTest(unittest.TestCase):
    def test_memory_port_contracts(self) -> None:
        result = m5a.sc_memory_port_contracts()
        self.assertTrue(result["ok"], json.dumps(result.get("checks", {}), ensure_ascii=False))

    def test_cli_contracts_and_snapshots(self) -> None:
        result = m5a.sc_cli_contracts_and_snapshots()
        self.assertTrue(result["ok"], json.dumps(result.get("checks", {}), ensure_ascii=False))

    def test_failure_no_writeback_and_isolation(self) -> None:
        result = m5a.sc_failure_no_writeback_and_isolation()
        self.assertTrue(result["ok"], json.dumps(result.get("checks", {}), ensure_ascii=False))

    def test_copy_is_isolated_and_service_only(self) -> None:
        self.assertTrue((COPY / "lib" / "baton_memory_port.py").is_file())
        self.assertFalse((COPY / ".agent-baton").exists())
        proc = m5a.subprocess.run(
            [m5a.sys.executable, "-I", "-B", "-c",
             "import sys; sys.path.insert(0, %r); import baton_memory_port as p; print(p.service_mode())" % str(COPY / "lib")],
            capture_output=True, text=True, timeout=10)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(proc.stdout.strip(), "True")


if __name__ == "__main__":
    unittest.main()
