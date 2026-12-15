"""Tests for `scripts/lint_docs_cli.py` (including mutation checks against empty-gun passes)."""
from __future__ import annotations

import pathlib
import sys
import tempfile
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import lint_docs_cli as ldc  # noqa: E402


class DocsCliLintTests(unittest.TestCase):
    def test_repo_docs_scenes_and_registry_pass_lint(self) -> None:
        errors = ldc.run_all_checks()
        self.assertEqual(errors, [], "\n".join(errors))

    def test_linter_catches_unknown_subcommand_flag_and_broken_link(self) -> None:
        top_flags, fleet_flags = ldc.extract_cli_schema(ROOT / "bin" / "baton")
        with tempfile.TemporaryDirectory(prefix="baton-lint-neg-") as td:
            bad_doc = pathlib.Path(td) / "BAD.md"
            bad_doc.write_text(
                "```bash\n"
                "baton totally-fake-cmd --foo\n"
                "baton fleet bogus-sub --bar\n"
                "baton fleet ask 'hi' --nonexistent-flag\n"
                "```\n"
                "See [broken](./missing-file.md).\n",
                encoding="utf-8",
            )
            cli_errs = ldc.check_docs_cli([bad_doc], top_flags, fleet_flags)
            joined = "\n".join(cli_errs)
            self.assertIn("totally-fake-cmd", joined)
            self.assertIn("bogus-sub", joined)
            self.assertIn("--nonexistent-flag", joined)

            link_errs = ldc.check_markdown_links([bad_doc])
            self.assertTrue(any("missing-file.md" in e for e in link_errs), link_errs)

    def test_linter_checks_nested_semantic_commands_and_flags(self):
        top_flags, fleet_flags = ldc.extract_cli_schema(ROOT / "bin" / "baton")
        with tempfile.TemporaryDirectory(prefix="baton-lint-semantic-") as td:
            doc = pathlib.Path(td) / "SEMANTIC.md"
            doc.write_text("```bash\nbaton semantic status --json\n"
                           "baton semantic configure --project . --endpoint http://127.0.0.1:18888 --enable\n"
                           "baton semantic sync --project . --json\n```\n")
            self.assertEqual(ldc.check_docs_cli([doc], top_flags, fleet_flags), [])
            doc.write_text("```bash\nbaton semantic bogus --json\n"
                           "baton semantic status --nonexistent\n```\n")
            errors = "\n".join(ldc.check_docs_cli([doc], top_flags, fleet_flags))
            self.assertIn("semantic bogus", errors)
            self.assertIn("--nonexistent", errors)

    def test_linter_handles_quoted_hashes_alternations_env_prefixes_and_pipelines(self):
        top_flags, fleet_flags = ldc.extract_cli_schema(ROOT / "bin" / "baton")
        with tempfile.TemporaryDirectory(prefix="baton-lint-edge-") as td:
            good_doc = pathlib.Path(td) / "GOOD.md"
            good_doc.write_text(
                "```bash\n"
                'USER_APPROVED=1 baton sync-git --all # trailing comment\n'
                'baton commit --summary "fix: keep #123 literal" && baton status\n'
                "baton install <--user | --project>\n"
                "```\n",
                encoding="utf-8",
            )
            self.assertEqual(ldc.check_docs_cli([good_doc], top_flags, fleet_flags), [])

            bad_alt = pathlib.Path(td) / "BAD_ALT.md"
            bad_alt.write_text(
                "```bash\n"
                "baton install <--user | --bogus-opt>\n"
                "baton status | cat; baton fake-after-pipe\n"
                "```\n",
                encoding="utf-8",
            )
            errs = "\n".join(ldc.check_docs_cli([bad_alt], top_flags, fleet_flags))
            self.assertIn("--bogus-opt", errs)
            self.assertIn("fake-after-pipe", errs)


if __name__ == "__main__":
    unittest.main()
