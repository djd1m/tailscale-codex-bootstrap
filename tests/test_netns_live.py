"""Destructive topology test for a disposable, offline Linux VM only.

Boot with tcb.offline_lab=1, no NICs and veth available. Set
TCB_ISOLATED_LAB=1 only in the guest. The addresses below belong to a
local echo peer in a second namespace. No public network is involved.
"""
from __future__ import annotations

import errno
import json
import os
from pathlib import Path
import signal
import socket
import socketserver
import subprocess
import sys
import tempfile
import threading
import unittest


def _offline_vm():
    return (os.environ.get("TCB_ISOLATED_LAB") == "1"
            and sys.platform == "linux" and os.geteuid() == 0
            and "tcb.offline_lab=1" in Path("/proc/cmdline").read_text().split())


TARGET = "9.9.9.9"
DOMAIN = "echo.operator.net"
OTHER = "9.9.9.10"
V6 = "2001:db8::2"
ROUTE = [TARGET + "/32", "via", "192.0.2.2", "dev", "tailscale0"]
BLOCKED = [(TARGET, 8443), (OTHER, 443), (V6, 443)]
CHECK = unittest.TestCase()


def _ip(*args):
    subprocess.run(["/usr/sbin/ip", *args], check=True, timeout=15)


def _peer():
    class Echo(socketserver.BaseRequestHandler):
        def handle(self):
            if isinstance(self.request, tuple):
                data, sock = self.request
                sock.sendto(data, self.client_address)
            else:
                while data := self.request.recv(1024):
                    self.request.sendall(data)

    class TCP6(socketserver.ThreadingTCPServer):
        address_family = socket.AF_INET6

    for address, port in [(TARGET, 443), *BLOCKED]:
        server = (TCP6 if ":" in address else socketserver.ThreadingTCPServer)((address, port), Echo)
        threading.Thread(target=server.serve_forever, daemon=True).start()
    udp = socketserver.UDPServer((TARGET, 443), Echo)
    threading.Thread(target=udp.serve_forever, daemon=True).start()
    print("ready", flush=True)
    signal.pause()


def _ping(stream):
    stream.sendall(b"x")
    CHECK.assertEqual(stream.recv(1), b"x")


def _udp():
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        sock.settimeout(3)
        sock.connect((TARGET, 443))
        _ping(sock)


def _client(fault):
    # This process is the actual argv launched by run_guarded.
    CHECK.assertEqual(socket.if_nameindex(), [(1, "lo")])
    status = dict(line.split(":", 1) for line in Path("/proc/self/status").read_text().splitlines())
    for key in ("CapEff", "CapPrm", "CapBnd", "CapInh", "CapAmb"):
        CHECK.assertEqual(int(status[key], 16), 0, key)
    CHECK.assertEqual(int(status["NoNewPrivs"]), 1)
    CHECK.assertEqual(socket.gethostbyname_ex(DOMAIN)[2], [TARGET])
    with CHECK.assertRaises(socket.gaierror):
        socket.getaddrinfo("unlisted.operator.net", 443)
    for address in BLOCKED:
        with CHECK.assertRaises(OSError) as caught:
            with socket.create_connection(address, timeout=3):
                CHECK.fail(f"unexpected direct connection to {address}")
        CHECK.assertIn(caught.exception.errno, (errno.ENETUNREACH, errno.ECONNREFUSED))
    with CHECK.assertRaises(ConnectionRefusedError):
        _udp()

    for change in ("onlink", "withdraw", "delete"):
        with socket.create_connection((DOMAIN, 443), timeout=20) as active:
            _ping(active)
            # Ask the controller to invalidate a *successful* route check
            # immediately before the next upstream socket is opened.
            fault.write_text(change)
            with socket.create_connection((TARGET, 443), timeout=25) as fresh:
                try:
                    fresh.sendall(b"x")
                    CHECK.assertEqual(fresh.recv(1), b"")
                except ConnectionError:
                    pass
            # Retry a stream that was already carrying bytes before the fault.
            active.settimeout(1)
            try:
                active.sendall(b"x")
                # Even if the original peer stays reachable through
                # tailscale0, the established flow must never use direct0.
                reply = active.recv(1)
                if change != "onlink":
                    CHECK.assertEqual(reply, b"")
            except (TimeoutError, ConnectionError):
                pass
        if change != "delete":
            fault.write_text("restore")


@unittest.skipUnless(_offline_vm(), "requires an explicitly marked disposable offline VM")
class OfflineEgressTest(unittest.TestCase):
    def test_guard_during_route_withdrawal_and_link_deletion(self):
        from tailnet_bootstrap.fail_closed import run_guarded
        from tailnet_bootstrap.network import verify
        from tailnet_bootstrap.runner import Runner
        from test_network import FakeRunner, profile

        self.assertEqual(socket.if_nameindex(), [(1, "lo")])
        _ip("netns", "add", "peer")
        self.addCleanup(_ip, "netns", "del", "peer")
        _ip("-n", "peer", "link", "set", "lo", "up")
        for dev, subnet in (("tailscale0", "192.0.2"), ("direct0", "198.51.100")):
            other = "p-" + dev
            _ip("link", "add", dev, "type", "veth", "peer", "name", other, "netns", "peer")
            _ip("addr", "add", subnet + ".1/30", "dev", dev)
            _ip("link", "set", dev, "up")
            _ip("-n", "peer", "addr", "add", subnet + ".2/30", "dev", other)
            _ip("-n", "peer", "link", "set", other, "up")
        for addr in (TARGET, OTHER):
            _ip("-n", "peer", "addr", "add", addr + "/32", "dev", "lo")
        _ip("addr", "add", "2001:db8::1/64", "dev", "direct0", "nodad")
        _ip("-n", "peer", "addr", "add", V6 + "/64", "dev", "p-direct0", "nodad")
        _ip("route", "add", "default", "via", "198.51.100.2")
        _ip("route", "add", *ROUTE)
        peer = subprocess.Popen(["/usr/sbin/ip", "netns", "exec", "peer",
                                 sys.executable, "-I", "-S", __file__, "peer"],
                                text=True, stdout=subprocess.PIPE)
        self.addCleanup(peer.stdout.close)
        self.addCleanup(peer.wait, timeout=5)
        self.addCleanup(peer.terminate)
        self.assertEqual(peer.stdout.readline(), "ready\n")

        # Every forbidden endpoint really is reachable outside the guard.
        for endpoint in BLOCKED:
            with socket.create_connection(endpoint, timeout=5) as control:
                _ping(control)
        _udp()
        fake = FakeRunner()
        report = verify(profile(), fake, environ={})
        routes = []
        controls = set()
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        fault = Path(tmp.name, "fault")
        original = Path("/etc/hosts").read_bytes()
        self.assertNotIn(DOMAIN.encode(), original)

        class LabRunner(Runner):
            def run(self, args, check=False, timeout=30):
                if args[0] == "tailscale":
                    return fake(args, check, timeout)
                CHECK.assertEqual(args, ["ip", "-j", "route", "get", TARGET])
                CHECK.assertEqual(Path("/etc/hosts").read_bytes(), original)
                change = fault.read_text() if fault.exists() else None
                if change:
                    fault.unlink()
                if change == "restore":
                    # The first withdrawal deliberately leaves the peer
                    # reachable via on-link ARP. Disable it for the next one.
                    _ip("netns", "exec", "peer", "/bin/sh", "-c",
                        "echo 1 > /proc/sys/net/ipv4/conf/all/arp_ignore")
                    _ip("neigh", "flush", "dev", "tailscale0")
                    _ip("route", "add", *ROUTE)
                result = super().run(args, check, timeout)
                routes.append((change, json.loads(result.stdout)[0]["dev"]))
                if change in ("onlink", "withdraw", "delete"):
                    if change != "delete":
                        _ip("route", "del", *ROUTE)
                    else:
                        _ip("link", "del", "tailscale0")
                    # An ordinary socket to exactly the same endpoint now works
                    # via the backup. Keep its flow ID for the packet assertion.
                    with socket.create_connection((TARGET, 443), timeout=5) as ordinary:
                        CHECK.assertEqual(ordinary.getsockname()[0], "198.51.100.1")
                        controls.add(ordinary.getsockname())
                        _ping(ordinary)
                return result

        # Inspect the outgoing backup path, including stray SYNs and packets
        # from already established flows that might never receive a response.
        with socket.socket(socket.AF_PACKET, socket.SOCK_DGRAM, socket.htons(3)) as tap:
            tap.bind(("direct0", 3))  # ETH_P_ALL, cooked frames
            command = [sys.executable, "-I", "-S", __file__, "client", str(fault)]
            self.assertEqual(run_guarded(command, profile(), report, LabRunner()), 0)
            self.assertEqual([row for row in routes if row[0]], [
                ("onlink", "tailscale0"), ("restore", "tailscale0"),
                ("withdraw", "tailscale0"), ("restore", "tailscale0"),
                ("delete", "tailscale0"),
            ])
            # A device-bound TCP handshake still worked after the first
            # withdrawal. Prove the second lookup actually saw the fallback.
            onlink = routes.index(("onlink", "tailscale0"))
            self.assertEqual(routes[onlink + 1], (None, "direct0"), routes)
            self.assertEqual(Path("/etc/hosts").read_bytes(), original)
            tap.setblocking(False)
            seen = set()
            while True:
                try:
                    data, (_, protocol, direction, *_) = tap.recvfrom(128)
                except BlockingIOError:
                    break
                if direction != socket.PACKET_OUTGOING:
                    continue
                if protocol == 0x86DD:
                    self.assertNotEqual(data[24:40], socket.inet_pton(socket.AF_INET6, V6))
                elif protocol == 0x0800:
                    self.assertEqual(data[9], socket.IPPROTO_TCP)
                    self.assertEqual(socket.inet_ntoa(data[16:20]), TARGET)
                    offset = (data[0] & 15) * 4
                    self.assertEqual(int.from_bytes(data[offset + 2:offset + 4], "big"), 443)
                    seen.add((socket.inet_ntoa(data[12:16]), int.from_bytes(data[offset:offset + 2], "big")))
            self.assertEqual(seen, controls)
            self.assertEqual(len(seen), 3)


if __name__ == "__main__" and _offline_vm():
    if sys.argv[1:] == ["peer"]:
        _peer()
    elif sys.argv[1:2] == ["client"]:
        _client(Path(sys.argv[2]))
