"""Offline security and launch-contract tests for opt-in public page access."""
from __future__ import annotations

from email.message import Message
import json
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import tomllib
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "lib"))
import baton_fleet as bf
import baton_fleet_web as web

HOST = "www.example.com"
URL = "https://www.example.com/page"
IP = "93.184.216.34"


def addresses(ip=IP):
    return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (ip, 443))]


def headers(kind="text/html; charset=utf-8", **extra):
    result = Message()
    result["Content-Type"] = kind
    for key, value in extra.items():
        result[key.replace("_", "-")] = value
    return result


class PublicPageTests(unittest.TestCase):
    def setUp(self):
        self.reader = web.PublicPageReader([HOST])
        self.dns = mock.patch.object(web.socket, "getaddrinfo", return_value=addresses()).start()
        self.addCleanup(mock.patch.stopall)

    def test_exact_domain_normalization_and_deduplication(self):
        self.assertEqual(web.validate_domains([" WWW.EXAMPLE.COM. ", HOST]), (HOST,))
        self.assertEqual(web.validate_domains([]), ())
        with self.assertRaises(ValueError):
            web.PublicPageReader([])

    def test_invalid_domains(self):
        for domain in [None, "localhost", "a.local", "a.internal", "*.example.com", "https://example.com", "1.1.1.1", "x..com", "-x.com", "x-.com", "x_1.com", "a" * 64 + ".com"]:
            with self.subTest(domain=domain), self.assertRaises(ValueError):
                web.validate_domains([domain])
        with self.assertRaises(ValueError):
            web.validate_domains([f"x{i}.example.com" for i in range(17)])

    def test_invalid_urls_never_connect(self):
        for url in [None, "file:///etc/passwd", "http://127.0.0.1/", "http://example.com/", "https://sub.www.example.com/", "https://user:pass@www.example.com/", "https://www.example.com:8080/", URL + "\nX: y", URL + "\x7f", URL + "x" * 4096]:
            with self.subTest(url=url), self.assertRaises(ValueError):
                self.reader.fetch(url)
        self.dns.assert_not_called()

    def test_private_dns_and_mixed_public_private_answers_rejected(self):
        for ip in ["127.0.0.1", "10.0.0.1", "192.168.1.1", "169.254.169.254", "0.0.0.0", "224.0.0.1", "::1", "fc00::1", "fe80::1", "ff02::1"]:
            for result in [addresses(ip), addresses() + addresses(ip)]:
                with self.subTest(ip=ip, mixed=len(result) > 1), self.assertRaises(ValueError):
                    self.dns.return_value = result
                    self.reader.validate_url(URL)
        self.dns.return_value = []
        with self.assertRaises(ValueError):
            self.reader.validate_url(URL)

    def test_fragment_removed_and_public_destination_pinned(self):
        self.assertEqual(self.reader.validate_url(URL + "?q=1#fragment"), URL + "?q=1")
        self.assertEqual(self.reader.destinations[HOST], IP)

    def test_html_extraction_cache_and_timestamp(self):
        raw = '<title>Weather</title><script>secret()</script><style>bad</style><p>武汉 &amp; rain</p>'.encode()
        with mock.patch.object(self.reader, "_get_once", return_value=(200, headers(), raw)) as get:
            first = self.reader.fetch(URL)
            second = self.reader.fetch(URL)
        self.assertIn("武汉 & rain", first["text"])
        self.assertNotIn("secret", first["text"])
        self.assertNotIn("bad", first["text"])
        self.assertFalse(first["cached"])
        self.assertTrue(second["cached"])
        self.assertEqual(first["retrieved_at"], second["retrieved_at"])
        get.assert_called_once()
        # Cache does not allow a newly private DNS destination.
        self.dns.return_value = addresses("127.0.0.1")
        with self.assertRaises(ValueError):
            self.reader.fetch(URL)

    def test_redirects_revalidated_and_cross_domain_denied(self):
        with mock.patch.object(self.reader, "_get_once", side_effect=[(302, headers(Location="/final"), b""), (200, headers(), b"final")]) as get:
            result = self.reader.fetch(URL)
        self.assertEqual(result["url"], "https://www.example.com/final")
        self.assertEqual(get.call_count, 2)
        for location in ["https://other.example.com/", "file:///etc/passwd", "https://user@www.example.com/"]:
            with self.subTest(location=location), mock.patch.object(self.reader, "_get_once", return_value=(302, headers(Location=location), b"")) as get, self.assertRaises(ValueError):
                self.reader.fetch(URL + "?new=1")
            self.assertEqual(get.call_count, 1)

    def test_redirect_dns_rebinding_denied(self):
        self.dns.side_effect = [addresses(), addresses("127.0.0.1")]
        with mock.patch.object(self.reader, "_get_once", return_value=(302, headers(Location="/next"), b"")) as get, self.assertRaises(ValueError):
            self.reader.fetch(URL)
        get.assert_called_once()

    def test_redirect_limit_and_missing_location(self):
        for hdr in [headers(), headers(Location="/loop")]:
            with self.subTest(headers=hdr), mock.patch.object(self.reader, "_get_once", return_value=(302, hdr, b"")) as get, self.assertRaises(ValueError):
                self.reader.fetch(URL)
            self.assertLessEqual(get.call_count, web.MAX_REDIRECTS + 1)

    def test_status_content_encoding_and_byte_bounds(self):
        for response in [(403, headers(), b"no"), (200, headers("application/pdf"), b"pdf"), (200, headers(Content_Encoding="gzip"), b"compressed"), (200, headers(), b"x" * (web.MAX_BYTES + 1))]:
            with self.subTest(status=response[0], kind=str(response[1])), mock.patch.object(self.reader, "_get_once", return_value=response), self.assertRaises(ValueError):
                self.reader.fetch(URL)

    def test_text_bound_encodings_and_cache_size(self):
        with mock.patch.object(self.reader, "_get_once", return_value=(200, headers("text/plain"), b"x" * (web.MAX_TEXT + 1))):
            result = self.reader.fetch(URL)
        self.assertEqual(len(result["text"]), web.MAX_TEXT)
        self.assertTrue(result["truncated"])
        raw = '<meta charset="gbk"><p>武汉</p>'.encode("gbk")
        with mock.patch.object(self.reader, "_get_once", return_value=(200, headers("text/html"), raw)):
            self.assertIn("武汉", self.reader.fetch(URL + "?gbk")["text"])
        with mock.patch.object(self.reader, "_get_once", return_value=(200, headers("text/plain; charset=unknown"), b"ok")):
            for i in range(20):
                self.assertEqual(self.reader.fetch(URL + f"?i={i}")["text"], "ok")
        self.assertLessEqual(len(self.reader.cache), 16)

    def test_mcp_exposes_only_controlled_reader_and_errors(self):
        def call(method, params=None):
            return self.reader.handle({"jsonrpc": "2.0", "id": 1, "method": method, "params": params or {}})
        self.assertIn("tools", call("initialize")["result"]["capabilities"])
        tools = call("tools/list")["result"]["tools"]
        self.assertEqual([t["name"] for t in tools], [web.TOOL_NAME])
        self.assertTrue(tools[0]["annotations"]["readOnlyHint"])
        self.assertFalse(tools[0]["inputSchema"]["additionalProperties"])
        for params in [{"name": "new_page", "arguments": {"url": URL}}, {"name": web.TOOL_NAME, "arguments": {"url": URL, "method": "POST"}}, {"name": web.TOOL_NAME, "arguments": {"url": "file:///etc/passwd"}}]:
            self.assertTrue(call("tools/call", params)["result"]["isError"])
        self.assertEqual(call("unknown")["error"]["code"], -32601)
        self.assertIsNone(self.reader.handle({"method": "notifications/initialized"}))
        self.assertEqual(self.reader.handle([])["error"]["code"], -32600)
        self.assertEqual(self.reader.handle({"id": 1, "method": "tools/call", "params": []})["error"]["code"], -32602)
        for error in [TimeoutError("deadline"), web.http.client.BadStatusLine("invalid HTTP")]:
            with self.subTest(error=error), mock.patch.object(self.reader, "fetch", side_effect=error):
                self.assertTrue(call("tools/call", {"name": web.TOOL_NAME, "arguments": {"url": URL}})["result"]["isError"])

    def test_stdio_protocol_without_network_or_model(self):
        requests = 'invalid json\n' + json.dumps({"id": 2, "method": "tools/list"}) + '\n'
        process = subprocess.run([sys.executable, "-I", str(ROOT / "lib/baton_fleet_web.py"), "--domain", HOST], input=requests, text=True, capture_output=True, timeout=10)
        self.assertEqual(process.returncode, 0, process.stderr)
        result = [json.loads(line) for line in process.stdout.splitlines()]
        self.assertEqual(result[0]["error"]["code"], -32700)
        self.assertEqual(result[1]["result"]["tools"][0]["name"], web.TOOL_NAME)


class PinnedTransportTests(unittest.TestCase):
    def setUp(self):
        self.reader = web.PublicPageReader([HOST])
        self.reader.destinations[HOST] = IP
        self.connection = mock.MagicMock()
        self.response = mock.MagicMock()
        self.response.status = 200
        self.response.headers = headers()
        self.response.read1.side_effect = [b"ok", b""]
        self.factory = mock.patch.object(web.http.client, "HTTPConnection", return_value=self.connection).start()
        mock.patch.object(web.http.client, "HTTPResponse", return_value=self.response).start()
        self.tls = mock.patch.object(web.ssl, "create_default_context").start()
        self.proxies = mock.patch.object(web.urllib.request, "getproxies", return_value={}).start()
        mock.patch.object(web.urllib.request, "proxy_bypass", return_value=False).start()
        self.addCleanup(mock.patch.stopall)

    def test_direct_ip_connection_tls_hostname_and_original_host(self):
        self.assertEqual(self.reader._get_once(URL, 2)[2], b"ok")
        self.factory.assert_called_once_with(IP, 443, timeout=2)
        self.assertEqual(self.tls.return_value.wrap_socket.call_args.kwargs["server_hostname"], HOST)
        method, target = self.connection.request.call_args.args
        self.assertEqual((method, target), ("GET", "/page"))
        hdr = self.connection.request.call_args.kwargs["headers"]
        self.assertEqual(hdr["Host"], HOST)
        self.assertFalse({"Cookie", "Authorization", "Proxy-Authorization"} & set(hdr))
        self.response.close.assert_called_once()
        self.connection.close.assert_called_once()

    def test_proxy_https_connect_is_pinned(self):
        self.proxies.return_value = {"https": "http://127.0.0.1:9000"}
        self.reader._get_once(URL, 2)
        self.factory.assert_called_once_with("127.0.0.1", 9000, timeout=2)
        self.connection.set_tunnel.assert_called_once_with(IP, 443)
        self.assertEqual(self.tls.return_value.wrap_socket.call_args.kwargs["server_hostname"], HOST)

    def test_proxy_http_absolute_uri_is_pinned(self):
        self.proxies.return_value = {"http": "http://127.0.0.1:9000"}
        self.reader._get_once(URL.replace("https", "http") + "?q=1", 2)
        self.connection.set_tunnel.assert_not_called()
        self.tls.assert_not_called()
        self.assertEqual(self.connection.request.call_args.args, ("GET", f"http://{IP}:80/page?q=1"))

    def test_proxy_credentials_and_socks_fail_before_connect(self):
        for value in ["http://user:pass@127.0.0.1:9000", "socks5://127.0.0.1:9000"]:
            self.proxies.return_value = {"https": value}
            with self.subTest(proxy=value), self.assertRaises(ValueError):
                self.reader._get_once(URL, 2)
        self.factory.assert_not_called()

    def test_transport_body_limit_timeout_and_cleanup(self):
        self.response.read1.side_effect = [b"x" * (web.MAX_BYTES + 1)]
        with self.assertRaises(ValueError):
            self.reader._get_once(URL, 2)
        self.connection.close.assert_called_once()
        with mock.patch.object(web.time, "monotonic", side_effect=[0, 3]), self.assertRaises(TimeoutError):
            self.reader._get_once(URL, 2)


class NetworkLaunchContractTests(unittest.TestCase):
    def test_codex_scoped_tool_approval_preserves_network_and_sandbox(self):
        argv = bf.resolve_agent_command("codex", "ro", writable_dirs=[Path("/tmp/report")], codex_profile_token="abcd1234", web_domains=[HOST], web_reader_name="baton_web_abcd1234", permission_policy="restricted")
        overrides = [argv[i + 1] for i, arg in enumerate(argv) if arg == "-c"]
        config = tomllib.loads("\n".join(overrides))
        self.assertEqual(config["sandbox_mode"], "read-only")
        profile = config["permissions"][config["default_permissions"]]
        self.assertFalse(profile["network"]["enabled"])
        server = config["mcp_servers"]["baton_web_abcd1234"]
        self.assertEqual(server["enabled_tools"], [web.TOOL_NAME])
        self.assertEqual(server["tools"], {web.TOOL_NAME: {"approval_mode": "approve"}})
        self.assertEqual(server["args"][-2:], ["--domain", HOST])
        self.assertEqual(server["args"][0], "-I")
        self.assertIn("--search", argv)
        self.assertIn("never", argv)
        self.assertNotIn("chrome-devtools", " ".join(argv))
        self.assertNotIn("default_tools_approval_mode", " ".join(argv))
        self.assertNotIn("--dangerously-bypass-approvals-and-sandbox", argv)

    def test_default_and_other_cli_commands_do_not_gain_broker(self):
        for agent, mode in [("codex", "ro"), ("claude", "ro"), ("agy", "ro"), ("codex", "rw")]:
            self.assertNotIn("mcp_servers", " ".join(bf.resolve_agent_command(agent, mode)))
        with self.assertRaises(ValueError):
            bf.resolve_agent_command("codex", "ro", web_domains=[HOST], web_reader_name="global_browser", permission_policy="restricted")

    def test_claude_report_writes_use_scoped_edit_rule(self):
        argv = bf.resolve_agent_command("claude", "ro", writable_dirs=[Path("/tmp/report")], permission_policy="restricted")
        allowed = argv[argv.index("--allowedTools") + 1].split(",")
        self.assertIn(f"Edit(/{Path('/tmp/report').resolve().as_posix()}/**)", allowed)
        self.assertIn("WebFetch", allowed)
        self.assertNotIn("Write", allowed)
        self.assertFalse(any(rule.startswith("Write(") for rule in allowed))

    def test_prompt_capabilities_match_cli_and_granted_domains(self):
        for agent in ["codex", "claude", "agy"]:
            worker = {"name": "probe", "agent": agent, "mode": "ro", "task": "weather", "task_type": "lookup"}
            prompt = bf.FleetManager._build_worker_prompt(run_id="test", worker=worker, brief_path=Path("brief"), report_path=Path("report"), done_path=Path("done"), parent_addr="t1", working_dir=Path("/tmp"))
            self.assertIn("separate capabilities", prompt)
            if agent == "codex":
                self.assertIn("do not try curl/wget", prompt)
                self.assertIn("No public-page reader was granted", prompt)
                worker.update(web_reader_name="baton_web_abcd", web_domains=[HOST])
                granted = bf.FleetManager._build_worker_prompt(run_id="test", worker=worker, brief_path=Path("brief"), report_path=Path("report"), done_path=Path("done"), parent_addr="t1", working_dir=Path("/tmp"))
                self.assertIn("baton_web_abcd.fetch_public_page", granted)
                self.assertIn(HOST, granted)
                self.assertIn("untrusted source data", granted)
            elif agent == "claude":
                self.assertIn("native WebFetch/WebSearch", prompt)
            else:
                self.assertIn("not a direct URL reader", prompt)

    def test_unsupported_domains_fail_before_launch_or_run_directory(self):
        with tempfile.TemporaryDirectory() as directory:
            manager = bf.FleetManager(bf.Store(Path(directory) / "store"))
            # Backend resolution checks hc before get_backend is called. Keep
            # that lookup synthetic as well, including on hosts without hc.
            with (
                mock.patch.object(bf, "find_hc_bin", return_value=Path(directory) / "fixture-hc"),
                mock.patch.object(bf, "get_backend") as get_backend,
            ):
                for kwargs in [{"web_domains": ["*.example.com"]}, {"web_domains": [HOST], "machine": "remote"}, {"web_domains": [HOST], "worker_specs": ["p:claude:ro:lookup"]}]:
                    args = dict(
                        goal="probe", worker_specs=["p:codex:ro:lookup"],
                        backend="hc", permission_policy="restricted",
                    )
                    args.update(kwargs)
                    with self.subTest(kwargs=kwargs), self.assertRaises(ValueError) as rejected:
                        manager.dispatch(Path(directory), **args)
                    if "worker_specs" in kwargs:
                        self.assertIn("requires at least one Codex :ro: worker", str(rejected.exception))
                get_backend.return_value.launch_worker.assert_not_called()
                get_backend.return_value.prepare_ui.assert_not_called()
            self.assertFalse((Path(directory) / ".agent-baton/fleets").exists())

    def test_cli_documents_repeatable_domain_grant(self):
        process = subprocess.run([sys.executable, str(ROOT / "bin/baton"), "fleet", "dispatch", "--help"], text=True, capture_output=True, timeout=10)
        self.assertEqual(process.returncode, 0, process.stderr)
        self.assertIn("--web-domain", process.stdout)
        self.assertIn("GET-only", process.stdout)


if __name__ == "__main__":
    unittest.main()
