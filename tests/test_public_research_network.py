"""Security policy checks; live Linux namespace checks use the wrapper's --check."""

import ast
import configparser
import importlib.util
import ipaddress
import json
import os
import stat
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock

from sage_vllm_daily.topics.verification import WORKFLOW_SECONDS

SCRIPT = Path(__file__).resolve().parents[1] / "scripts/run_public_research_network.py"
spec = importlib.util.spec_from_file_location("public_network", SCRIPT)
network = importlib.util.module_from_spec(spec)
spec.loader.exec_module(network)


class PublicResearchNetworkTests(unittest.TestCase):
    def test_nested_shutdown_grace_covers_the_query_and_api_deadlines(self):
        root = SCRIPT.parents[1]
        source = ast.parse((root / "scripts/run_research_server.py").read_text())
        graceful = None
        for node in ast.walk(source):
            if not isinstance(node, ast.List):
                continue
            values = [item.value if isinstance(item, ast.Constant) else None for item in node.elts]
            if "--timeout-graceful-shutdown" in values:
                graceful = int(values[values.index("--timeout-graceful-shutdown") + 1])
        self.assertEqual(graceful, 660)
        self.assertGreaterEqual(graceful, WORKFLOW_SECONDS + 60)
        self.assertGreaterEqual(network.API_STOP_SECONDS, graceful + 30)
        for filename, section, expected in (
            ("supervisord.conf", "program:research-api", network.API_STOP_SECONDS),
            (
                "public-inner-supervisord.conf",
                "program:research-public-api",
                network.API_STOP_SECONDS,
            ),
            (
                "public-supervisord.conf",
                "program:research-public-isolated",
                network.OUTER_STOP_SECONDS,
            ),
        ):
            config = configparser.ConfigParser()
            config.read(root / "deploy/research" / filename)
            self.assertEqual(config.getint(section, "stopwaitsecs"), expected)
        self.assertGreaterEqual(network.NAMESPACE_STOP_SECONDS, network.API_STOP_SECONDS + 30)
        self.assertGreaterEqual(
            network.PREVIOUS_NAMESPACE_WAIT_SECONDS, network.NAMESPACE_STOP_SECONDS + 10
        )
        self.assertGreaterEqual(network.OUTER_STOP_SECONDS, network.NAMESPACE_STOP_SECONDS + 30)

    def test_namespace_root_is_a_dedicated_host_account(self):
        accounts = {
            "researchquerysandbox": types.SimpleNamespace(pw_uid=994, pw_gid=990),
            "researchquerypublic": types.SimpleNamespace(pw_uid=998, pw_gid=994),
            "researchquerytunnel": types.SimpleNamespace(pw_uid=997, pw_gid=993),
            "researchquerypublisher": types.SimpleNamespace(pw_uid=996, pw_gid=992),
        }
        modules = {
            "pwd": types.SimpleNamespace(getpwnam=accounts.__getitem__),
            "grp": types.SimpleNamespace(getgrgid=lambda gid: types.SimpleNamespace(gr_gid=gid)),
        }
        with mock.patch.dict(sys.modules, modules):
            users, groups, owner = network.identity_maps()
        self.assertEqual(owner, 994)
        self.assertIn("0 994 1\n", users)
        self.assertIn("0 990 1\n", groups)
        self.assertIn("65535 0 1\n", users)
        self.assertEqual(len(users.splitlines()), 5)
        self.assertNotIn("0 0 ", users)

    def test_process_fingerprint_handles_parentheses_and_zombies(self):
        fields = ["S", *(["0"] * 18), "12345"]
        with mock.patch.object(
            network.Path, "read_text", return_value="7 (name (x)) " + " ".join(fields)
        ):
            self.assertEqual(network.process_starttime(7), "12345")
        fields[0] = "Z"
        with mock.patch.object(
            network.Path, "read_text", return_value="7 (name) " + " ".join(fields)
        ):
            self.assertIsNone(network.process_starttime(7))

    def previous_state(self):
        state = mock.Mock()
        state.exists.return_value = True
        state.lstat.return_value = types.SimpleNamespace(st_mode=stat.S_IFREG | 0o600, st_uid=0)
        state.read_text.return_value = json.dumps(
            {
                "wrapper_pid": 12,
                "wrapper_starttime": "100",
                "supervisor_pid": 13,
                "supervisor_starttime": "101",
            }
        )
        return state

    def test_concurrent_live_wrapper_is_refused_without_sending_signals(self):
        with (
            mock.patch.object(network, "process_starttime", return_value="100"),
            mock.patch.object(network.os, "kill") as kill,
        ):
            with self.assertRaises(RuntimeError):
                network.wait_for_previous_namespace(self.previous_state(), [False])
            kill.assert_not_called()

    def test_reused_supervisor_pid_is_not_waited_for_or_signalled(self):
        with (
            mock.patch.object(network, "process_starttime", side_effect=[None, "999"]),
            mock.patch.object(network.os, "kill") as kill,
        ):
            network.wait_for_previous_namespace(self.previous_state(), [False])
            kill.assert_not_called()

    def test_private_and_reserved_ipv4_are_blocked(self):
        blocked = [ipaddress.ip_network(value) for value in network.BLOCKED_NETWORKS]
        for address in (
            "10.0.2.2",
            "172.16.0.1",
            "192.168.1.1",
            "169.254.169.254",
            "100.64.0.1",
            "127.0.0.1",
            "0.0.0.0",
            "224.1.2.3",
        ):
            self.assertTrue(any(ipaddress.ip_address(address) in item for item in blocked), address)

    def test_real_host_global_addresses_are_blocked_without_overlaps(self):
        rules = network.firewall_rules(["8.8.4.4", "10.0.0.2", "8.8.4.4"])
        self.assertEqual(rules.count("8.8.4.4/32"), 1)
        self.assertNotIn("10.0.0.2/32", rules)

    def test_only_slirp_dns_is_exempted_before_private_blocks(self):
        rules = network.firewall_rules([])
        self.assertLess(
            rules.index("ip daddr 10.0.2.3 udp dport 53 accept"),
            rules.index("ip daddr @blocked_ipv4 reject"),
        )
        self.assertNotIn("udp dport 53 accept\n  tcp", rules)

    def test_ipv6_and_unsolicited_input_fail_closed(self):
        rules = network.firewall_rules([])
        self.assertIn("meta nfproto ipv6 reject", rules)
        self.assertEqual(rules.count("policy drop;"), 3)
        self.assertIn('iifname "lo" accept', rules)
        self.assertIn('oifname "lo" accept', rules)
        self.assertIn("tcp dport { 80, 443, 7844 } accept", rules)

    def test_invalid_host_address_cannot_inject_rules(self):
        with self.assertRaises(ipaddress.AddressValueError):
            network.firewall_rules(["1.1.1.1; accept"])

    def test_configuration_cannot_select_untrusted_file(self):
        with self.assertRaises(ValueError):
            network.protected_config(Path("/tmp/supervisord.conf"))

    @unittest.skipUnless(hasattr(os, "O_NOFOLLOW"), "Linux file protection flag")
    def test_state_file_is_atomic_and_private(self):
        with tempfile.TemporaryDirectory() as directory:
            target = Path(directory) / "network.json"
            network.write_state(target, wrapper_pid=123, isolated=True)
            self.assertEqual(target.read_text().strip(), '{"wrapper_pid": 123, "isolated": true}')
            self.assertFalse(target.with_name("network.json.tmp").exists())


if __name__ == "__main__":
    unittest.main()
