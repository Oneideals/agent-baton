"""Small deterministic checks for the recovery and single-writer tools."""
from __future__ import annotations

import pathlib
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor

from tools.backup_recovery import (
    RecoveryRejected,
    append_ledger,
    backup_db,
    delete_memory,
    init_db,
    init_ledger,
    read_ledger,
    restore_and_replay,
    scenario_private_purge,
    scenario_restore_after_delete,
    scenario_tamper,
    verify_ledger,
)
from tools.single_writer import InstanceLocked, SingleWriter, verify_revisions


class LedgerTest(unittest.TestCase):
    def test_hash_chain_detects_tampering(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ledger = pathlib.Path(tmp) / "deletions.jsonl"
            append_ledger(ledger, {"memory_id": "m-1", "deleted_at": "t", "reason": "a"})
            append_ledger(ledger, {"memory_id": "m-2", "deleted_at": "t", "reason": "b"})
            self.assertEqual(verify_ledger(ledger), [])
            entries = read_ledger(ledger)
            entries[1]["memory_id"] = "m-tampered"
            ledger.write_text("".join(__import__("json").dumps(entry, sort_keys=True) + "\n" for entry in entries), encoding="utf-8")
            self.assertTrue(verify_ledger(ledger))

    def test_restore_does_not_revive_deleted_rows(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            result = scenario_restore_after_delete(pathlib.Path(tmp))
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["restored"]["revived_deleted"], 0)
        self.assertEqual(result["restored"]["deleted"], 3)

    def test_private_row_is_purged(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            result = scenario_private_purge(pathlib.Path(tmp))
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["target"]["text"], "")
        self.assertEqual(result["target"]["deleted"], 1)

    def test_tamper_scenario_fails_validation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            result = scenario_tamper(pathlib.Path(tmp))
        self.assertTrue(result["ok"])
        self.assertTrue(result["errors"])
        self.assertTrue(result["restore_rejected"])
        self.assertFalse(result["restored_file_created"])

    def _prepared_recovery(self, tmp: pathlib.Path) -> tuple[pathlib.Path, pathlib.Path, pathlib.Path]:
        db = tmp / "governance.sqlite3"
        backup = tmp / "backup.sqlite3"
        ledger = tmp / "deletions.jsonl"
        init_db(db, 100)
        backup_db(db, backup)
        for memory_id in ("m-0010", "m-0020", "m-0030"):
            delete_memory(db, ledger, memory_id, "synthetic erasure")
        return backup, ledger, tmp / "restored.sqlite3"

    def test_missing_ledger_is_rejected_before_restore(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            backup, ledger, restored = self._prepared_recovery(pathlib.Path(tmp))
            ledger.unlink()
            self.assertTrue(verify_ledger(ledger))
            with self.assertRaises(RecoveryRejected):
                restore_and_replay(backup, ledger, restored)
            self.assertFalse(restored.exists())

    def test_empty_ledger_is_rejected_before_restore(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            backup, ledger, restored = self._prepared_recovery(pathlib.Path(tmp))
            ledger.write_text("", encoding="utf-8")
            self.assertTrue(verify_ledger(ledger))
            with self.assertRaises(RecoveryRejected):
                restore_and_replay(backup, ledger, restored)
            self.assertFalse(restored.exists())

    def test_tail_truncated_ledger_is_rejected_before_restore(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            backup, ledger, restored = self._prepared_recovery(pathlib.Path(tmp))
            lines = ledger.read_text(encoding="utf-8").splitlines(keepends=True)
            ledger.write_text("".join(lines[:-1]), encoding="utf-8")
            self.assertTrue(verify_ledger(ledger))
            with self.assertRaises(RecoveryRejected):
                restore_and_replay(backup, ledger, restored)
            self.assertFalse(restored.exists())

    def test_tampered_ledger_is_rejected_before_restore(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            backup, ledger, restored = self._prepared_recovery(pathlib.Path(tmp))
            entries = read_ledger(ledger)
            entries[1]["memory_id"] = "m-tampered"
            ledger.write_text(
                "".join(__import__("json").dumps(entry, sort_keys=True) + "\n" for entry in entries),
                encoding="utf-8",
            )
            self.assertTrue(verify_ledger(ledger))
            with self.assertRaises(RecoveryRejected):
                restore_and_replay(backup, ledger, restored)
            self.assertFalse(restored.exists())

    def test_genesis_ledger_restores_without_deletions(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = pathlib.Path(tmp)
            db = tmp_path / "governance.sqlite3"
            backup = tmp_path / "backup.sqlite3"
            ledger = tmp_path / "deletions.jsonl"
            restored = tmp_path / "restored.sqlite3"
            init_db(db, 100)
            backup_db(db, backup)
            init_ledger(ledger)
            self.assertEqual(verify_ledger(ledger), [])
            restore_and_replay(backup, ledger, restored)
            self.assertTrue(restored.exists())


class SingleWriterTest(unittest.TestCase):
    def test_second_writer_is_rejected_and_revisions_are_contiguous(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db = pathlib.Path(tmp) / "governance.sqlite3"
            lock = pathlib.Path(tmp) / "service.lock"
            writer = SingleWriter(db, lock)
            writer.acquire()
            try:
                second = SingleWriter(db, lock)
                with self.assertRaises(InstanceLocked):
                    second.acquire()
                with ThreadPoolExecutor(max_workers=8) as pool:
                    revisions = list(pool.map(lambda index: writer.append("m-1", f"t{index}"), range(50)))
                self.assertEqual(sorted(revisions), list(range(1, 51)))
            finally:
                writer.release()
            self.assertTrue(verify_revisions(db, "m-1", 50)["contiguous"])


if __name__ == "__main__":
    unittest.main()
