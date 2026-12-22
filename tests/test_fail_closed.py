"""No elevated privileges or live network required."""
import contextlib
import copy
import io
import os
import socket
import unittest
from unittest.mock import Mock, patch

from tailnet_bootstrap import cli, fail_closed as guard
from tailnet_bootstrap.network import NetworkError, verify
from test_network import FakeRunner, profile


class GuardTests(unittest.TestCase):
    def setUp(self):
        self.p = profile()
        self.network = FakeRunner()
        self.runner = Mock(run=self.network)
        self.report = verify(self.p, self.network, environ={})
        self.assertEqual(self.report["readiness"], "NETWORK_VERIFIED")

    def check(self):
        guard._check_route(self.p, self.report["evidence"], "9.9.9.9", self.runner)

    def test_primary_probe_device_bound_but_control_stays_independent(self):
        self.p["non_ai_probe_url"] = "https://plain.operator.net/ip"
        self.network.calls.clear()
        self.assertEqual(verify(self.p, self.network, environ={})["readiness"], "NETWORK_VERIFIED")
        primary, control = [call for call in self.network.calls if call[0] == "curl"]
        self.assertEqual(primary[primary.index("--interface") + 1], "if!tailscale0")
        self.assertNotIn("--interface", control)

    def test_pins_require_complete_verified_public_answers(self):
        self.assertEqual(guard._pins(self.p, self.report), {"echo.operator.net": ["9.9.9.9"]})
        for bad in ([], ["::1"], ["127.0.0.1"], ["100.64.1.1"], [123], ["9.9.9.9\nx"],
                    ["9.9.9.9"] * 129):
            with self.subTest(bad=bad), self.assertRaises(NetworkError):
                report = copy.deepcopy(self.report)
                report["evidence"]["dns"]["echo.operator.net"]["ipv4"] = bad
                guard._pins(self.p, report)

    def test_cross_profile_and_incomplete_verification_rejected_before_launch(self):
        for changes in ({"readiness": "NEEDS_HUB_ADMIN"}, {"blockers": ["error"]},
                        {"evidence": {}}, {"evidence": dict(self.report["evidence"], tailnet="other.ts.net")},
                        {"evidence": dict(self.report["evidence"], dns={})}):
            with self.subTest(changes=changes), patch.object(guard.subprocess, "Popen") as start:
                with self.assertRaises(NetworkError):
                    guard.run_guarded(["/bin/true"], self.p, dict(self.report, **changes), self.runner)
                start.assert_not_called()

    def test_new_connections_revalidate_route_even_after_success(self):
        self.check()
        self.network.route_dev["9.9.9.9"] = "eth0"
        with self.assertRaises(NetworkError):
            self.check()

    def test_connector_identity_liveness_and_exact_route_required(self):
        peer = self.network.status["Peer"]["nodekey:hub"]
        for changes in ({"ID": "other"}, {"Tags": []}, {"Online": False}, {"TailscaleIPs": []},
                        {"PrimaryRoutes": []}, {"PrimaryRoutes": ["9.9.9.0/24"]}):
            with self.subTest(changes=changes), patch.dict(peer, changes), self.assertRaises(NetworkError):
                self.check()
        self.network.status["Peer"]["other"] = {"ID": "other", "PrimaryRoutes": ["9.0.0.0/8"]}
        with self.assertRaises(NetworkError):
            self.check()

    def test_node_change_or_exit_node_fails_closed(self):
        for changes in ({"Self": {"ID": "other"}}, {"BackendState": "NeedsLogin"},
                        {"ExitNodeStatus": {"ID": "exit"}}, {"CurrentTailnet": {}}):
            with self.subTest(changes=changes), patch.dict(self.network.status, changes), self.assertRaises(NetworkError):
                self.check()
        for changes in ({"ExitNodeID": "exit"}, {"RouteAll": False}, {"CorpDNS": False}):
            with self.subTest(changes=changes), patch.dict(self.network.prefs, changes), self.assertRaises(NetworkError):
                self.check()

    def test_no_unbound_retry_on_socket_error_or_device_replacement(self):
        for indices, binding, error in (([42, 42], b"eth0\0", None), ([42, 43], b"tailscale0\0", None),
                                        ([42], None, PermissionError("refused"))):
            sock = Mock()
            sock.getsockopt.return_value = binding
            sock.setsockopt.side_effect = error
            with patch.object(socket, "if_nametoindex", side_effect=indices), \
                    patch.object(socket, "socket", return_value=sock) as create:
                with self.assertRaises((NetworkError, PermissionError)):
                    guard._bound_socket(42)
                sock.setsockopt.assert_called_once_with(socket.SOL_SOCKET, socket.SO_BINDTODEVICE, b"tailscale0\0")
                sock.connect.assert_not_called()
                sock.close.assert_called_once()
                create.assert_called_once()

    def test_control_rejects_non_listener_and_closes_received_fds(self):
        with contextlib.ExitStack() as stack:
            a, b = socket.socketpair(socket.AF_UNIX, socket.SOCK_SEQPACKET)
            stack.enter_context(a)
            stack.enter_context(b)
            socket.send_fds(a, [b"ready"], [a.fileno()])
            with self.assertRaises(NetworkError):
                guard._listeners(b, guard._pins(self.p, self.report), stack)

    def test_broken_setup_never_starts_plain_client(self):
        with patch.object(socket, "if_nametoindex", return_value=42), \
                patch.object(guard, "_bound_socket"), patch.object(guard.subprocess, "Popen") as start, \
                patch.object(guard, "_listeners", side_effect=NetworkError("bad handshake")), \
                patch.object(guard.socket.socket, "sendall"), patch.object(guard, "_serve") as serve, \
                patch.object(guard.stat, "S_ISSOCK", return_value=False):
            start.return_value.poll.return_value = None
            with self.assertRaises(NetworkError):
                guard.run_guarded(["/bin/false"], self.p, self.report, self.runner)
            start.assert_called_once()
            self.assertEqual(start.call_args.args[0][:5],
                             ["/usr/bin/unshare", "--net", "--mount", "--propagation", "private"])
            start.return_value.terminate.assert_called_once()
            serve.assert_not_called()


class CLIGuardTests(unittest.TestCase):
    def setUp(self):
        stack = contextlib.ExitStack()
        self.addCleanup(stack.close)
        stack.enter_context(patch.dict(os.environ, {}, clear=True))
        stack.enter_context(contextlib.redirect_stdout(io.StringIO()))
        stack.enter_context(patch.object(cli, "confirm", return_value=True))
        stack.enter_context(patch.object(cli.Path, "is_file", return_value=False))
        stack.enter_context(patch.object(cli.shutil, "which", return_value="/usr/bin/codex"))
        self.direct = stack.enter_context(patch.object(cli.subprocess, "call"))
        self.guarded = stack.enter_context(patch.object(cli, "run_guarded", return_value=0))
        self.verified = {"readiness": "NETWORK_VERIFIED", "blockers": []}
        self.check = stack.enter_context(patch.object(cli, "check_network", return_value=self.verified))
        self.profile = {"domains": ["chatgpt.com", "auth.openai.com"]}

    def tearDown(self):
        self.direct.assert_not_called()

    def test_login_and_launch_must_use_guard_and_second_check(self):
        for action, suffix in (("login", ["login", "--device-auth"]), ("launch", [])):
            runner = Mock()
            self.assertEqual(cli.codex_action(action, self.profile, Mock(), runner), 0)
            self.guarded.assert_called_once_with(["/usr/bin/codex", *suffix], self.profile, self.verified, runner)
            self.assertEqual(self.check.call_count, 2)
            self.guarded.reset_mock()
            self.check.reset_mock()

    def test_route_lost_during_prompt(self):
        self.check.side_effect = [self.verified, {"readiness": "NEEDS_HUB_ADMIN"}]
        self.assertEqual(cli.codex_action("login", self.profile, Mock(), Mock()), 2)
        self.guarded.assert_not_called()

    def test_guard_unavailable_never_falls_back(self):
        self.guarded.side_effect = PermissionError("unshare refused")
        with self.assertRaises(PermissionError):
            cli.codex_action("launch", self.profile, Mock(), Mock())
        self.guarded.assert_called_once()


class HandshakeTests(unittest.IsolatedAsyncioTestCase):
    async def test_route_lost_during_connect_no_client_bytes_forwarded(self):
        import asyncio
        from unittest.mock import AsyncMock

        net = FakeRunner()
        p = profile()
        report = verify(p, net, environ={})
        reader, writer, sock = AsyncMock(), Mock(), Mock()

        async def change_route(connected, endpoint):
            self.assertIs(connected, sock)
            self.assertEqual(endpoint, ("9.9.9.9", 443))
            net.route_dev["9.9.9.9"] = "eth0"

        with patch.object(guard, "_bound_socket", return_value=sock), \
                patch.object(asyncio.get_running_loop(), "sock_connect", side_effect=change_route) as connect, \
                patch.object(asyncio, "open_connection") as upstream, contextlib.redirect_stderr(io.StringIO()):
            await guard._relay(reader, writer, "9.9.9.9", 7, p, report["evidence"], Mock(run=net))
        connect.assert_awaited_once()
        upstream.assert_not_called()
        reader.read.assert_not_called()
        writer.close.assert_called_once()
        sock.close.assert_called_once()

    async def test_connector_status_failure_before_connect(self):
        from unittest.mock import AsyncMock

        net = FakeRunner()
        p = profile()
        report = verify(p, net, environ={})
        net.status["Peer"]["nodekey:hub"]["Online"] = False
        reader, writer = AsyncMock(), Mock()
        with patch.object(guard, "_bound_socket") as opening, contextlib.redirect_stderr(io.StringIO()):
            await guard._relay(reader, writer, "9.9.9.9", 7, p, report["evidence"], Mock(run=net))
        opening.assert_not_called()
        reader.read.assert_not_called()
        writer.close.assert_called_once()
