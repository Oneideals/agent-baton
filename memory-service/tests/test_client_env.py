"""Standalone CLI/MCP clients honor BATON_MEMORY_* exported by client_exec."""
from __future__ import annotations

import argparse
import contextlib
import io
import unittest
from unittest import mock

from clients import cli, mcp_server


class ClientEnvTests(unittest.TestCase):
    def test_cli_prefers_baton_memory_env_and_falls_back_to_legacy(self):
        env = {
            "BATON_MEMORY_URL": "http://baton.invalid:18765",
            "BATON_MEMORY_TOKEN": "baton-token-1234567890",
            "MEMORY_URL": "http://legacy.invalid:8787",
            "MEMORY_TOKEN": "legacy-token-1234567890",
        }
        with mock.patch.dict("os.environ", env, clear=True):
            client = cli._client(argparse.Namespace(url=None, token=None))
        self.assertEqual(client.base_url, "http://baton.invalid:18765")
        self.assertEqual(client.token, "baton-token-1234567890")

        legacy = {k: v for k, v in env.items() if not k.startswith("BATON_MEMORY_")}
        with mock.patch.dict("os.environ", legacy, clear=True):
            client = cli._client(argparse.Namespace(url=None, token=None))
        self.assertEqual(client.base_url, "http://legacy.invalid:8787")
        self.assertEqual(client.token, "legacy-token-1234567890")

        with mock.patch.dict("os.environ", {"BATON_MEMORY_TOKEN": "only-token-1234567890"}, clear=True):
            client = cli._client(argparse.Namespace(url=None, token=None))
        self.assertEqual(client.base_url, "http://127.0.0.1:8787")

        with mock.patch.dict("os.environ", {}, clear=True):
            with self.assertRaises(SystemExit) as ctx:
                cli._client(argparse.Namespace(url=None, token=None))
        self.assertIn("BATON_MEMORY_TOKEN", str(ctx.exception))

    def test_mcp_server_resolves_baton_env_then_legacy_and_errors_clearly(self):
        url, token = mcp_server.resolve_config({
            "BATON_MEMORY_URL": "http://baton.invalid:18765",
            "BATON_MEMORY_TOKEN": "baton-token-1234567890",
            "MEMORY_URL": "http://legacy.invalid:8787",
            "MEMORY_TOKEN": "legacy-token-1234567890",
        })
        self.assertEqual(url, "http://baton.invalid:18765")
        self.assertEqual(token, "baton-token-1234567890")
        url, token = mcp_server.resolve_config({
            "MEMORY_URL": "http://legacy.invalid:8787",
            "MEMORY_TOKEN": "legacy-token-1234567890",
        })
        self.assertEqual(url, "http://legacy.invalid:8787")
        self.assertEqual(token, "legacy-token-1234567890")
        url, token = mcp_server.resolve_config({})
        self.assertEqual(url, "http://127.0.0.1:8787")
        self.assertIsNone(token)

        err = io.StringIO()
        with mock.patch.dict("os.environ", {}, clear=True), contextlib.redirect_stderr(err):
            rc = mcp_server.main()
        self.assertEqual(rc, 2)
        self.assertIn("BATON_MEMORY_TOKEN", err.getvalue())


if __name__ == "__main__":
    unittest.main()
