"""Per-launch Linux TCP egress guard. No installed daemon or host firewall rules."""
from __future__ import annotations

import asyncio
import contextlib
import ipaddress
import json
import os
from pathlib import Path
import socket
import stat
import subprocess
import sys

from .network import (NetworkError, _nodes, _prefs, _primary_routes, _public,
                      _route, _status, _tailnet, validate_profile)
from .runner import Runner

DEVICE = "tailscale0"
MAX_PINS = 128
MAX_CONNECTIONS = 64


def _pins(profile: dict, report: dict) -> dict[str, list[str]]:
    """Only take pins from the in-memory verification just performed by the CLI."""
    validate_profile(profile)
    try:
        evidence = report["evidence"]
        hub = evidence["hub"]
        dns = evidence["dns"]
        if (report["readiness"] != "NETWORK_VERIFIED" or report["blockers"] != []
                or evidence["tailnet"] != profile["expected_tailnet"]
                or not evidence["self_id"] or not hub["id"] or hub["id"] == evidence["self_id"]
                or hub["online"] is not True or profile["connector_tag"] not in hub["tags"]
                or set(dns) != set(profile["domains"])):
            raise NetworkError("Network evidence rejected")
        pins = {}
        for domain in profile["domains"]:
            ips = dns[domain]["ipv4"]
            if not isinstance(ips, list) or not ips or len(ips) > MAX_PINS:
                raise NetworkError("Missing or excessive IPv4 answers")
            for ip in ips:
                if not isinstance(ip, str) or not _public(ipaddress.IPv4Address(ip)):
                    raise NetworkError("Public IPv4 pins required")
            pins[domain] = sorted(set(ips))
        if (len({ip for ips in pins.values() for ip in ips}) > MAX_PINS
                or len(json.dumps(pins)) > 65535):
            raise NetworkError("Too many addresses for a guarded session")
        return pins
    except (ValueError, KeyError, TypeError) as exc:
        raise NetworkError("Invalid network evidence") from exc


def _check_route(profile: dict, evidence: dict, address: str, runner: Runner) -> None:
    """Check current identity and ownership before opening each bound connection."""
    status = _status(runner.run)
    prefs = _prefs(runner.run)
    hubs = [n for n in _nodes(status) if profile["hub_ip"] in (n.get("TailscaleIPs") or [])]
    hub_id = evidence["hub"]["id"]
    if (status.get("BackendState") != "Running" or _tailnet(status) != profile["expected_tailnet"]
            or (status.get("Self") or {}).get("ID") != evidence["self_id"]
            or status.get("ExitNodeStatus") or prefs["ExitNodeID"]
            or not prefs["RouteAll"] or not prefs["CorpDNS"]
            or len(hubs) != 1 or hubs[0].get("ID") != hub_id or hubs[0].get("Online") is not True
            or profile["connector_tag"] not in (hubs[0].get("Tags") or [])):
        raise NetworkError("Connector or node state changed")
    target = ipaddress.IPv4Address(address)
    owners = [entry for entry in _primary_routes(status)
              if target in ipaddress.ip_network(entry["prefix"])]
    if not any(r["prefix"] == address + "/32" for r in owners) or any(
            r["node_id"] != hub_id for r in owners):
        raise NetworkError("Connector no longer uniquely owns destination")
    entries, ok = _route(runner.run, address)
    if not ok or not entries or any(r.get("dev") != DEVICE or r.get("type", "unicast") != "unicast"
                                    for r in entries):
        raise NetworkError("Tunnel route missing")


def _bound_socket(ifindex: int) -> socket.socket:
    # Binding in the kernel, not just inspecting 'ip route get', closes the
    # check/connect race. Never attempt an unbound connect, even on ENODEV.
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        if socket.if_nametoindex(DEVICE) != ifindex:
            raise NetworkError("Tunnel device changed")
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_BINDTODEVICE, DEVICE.encode() + b"\0")
        bound = sock.getsockopt(socket.SOL_SOCKET, socket.SO_BINDTODEVICE, 64)
        if bound.rstrip(b"\0") != DEVICE.encode() or socket.if_nametoindex(DEVICE) != ifindex:
            raise NetworkError("Cannot verify socket binding")
        return sock
    except BaseException:
        sock.close()
        raise


async def _copy(reader, writer) -> None:
    while data := await reader.read(65536):
        writer.write(data)
        await writer.drain()
    writer.write_eof()


async def _relay(reader, writer, address, ifindex, profile, evidence, runner) -> None:
    upstream = None
    tasks = []
    try:
        await asyncio.to_thread(_check_route, profile, evidence, address, runner)
        sock = _bound_socket(ifindex)
        try:
            sock.setblocking(False)
            await asyncio.wait_for(asyncio.get_running_loop().sock_connect(sock, (address, 443)), 10)
            # Nothing from the client (not even the TLS ClientHello) has been
            # read into this upstream socket yet. Recheck after the TCP handshake.
            await asyncio.to_thread(_check_route, profile, evidence, address, runner)
            if socket.if_nametoindex(DEVICE) != ifindex:
                raise NetworkError("Tunnel device changed during connect")
            remote, upstream = await asyncio.open_connection(sock=sock)
        except BaseException:
            sock.close()
            raise
        tasks = [asyncio.create_task(_copy(reader, upstream)), asyncio.create_task(_copy(remote, writer))]
        await asyncio.gather(*tasks)
    except (OSError, RuntimeError, ValueError, TypeError, KeyError, asyncio.TimeoutError):
        # No packet content, target, request metadata or exception text in logs.
        print("Закрыто соединение защищённого запуска. Проверьте маршрут и доступность узла.",
              file=sys.stderr)
    finally:
        for task in tasks:
            task.cancel()
        writer.close()
        if upstream is not None:
            upstream.close()


async def _serve(ctl, proc, listeners, ifindex, profile, evidence, runner) -> int:
    active = {}
    stopping = False

    def accept(reader, writer):
        endpoint = writer.get_extra_info("sockname")
        address = endpoint[0] if endpoint else None
        if stopping or len(active) >= MAX_CONNECTIONS or address not in listeners:
            writer.close()
            return
        task = asyncio.create_task(_relay(reader, writer, address, ifindex, profile, evidence, runner))
        active[task] = writer
        task.add_done_callback(active.pop)

    async with contextlib.AsyncExitStack() as stack:
        for listener in listeners.values():
            server = await asyncio.start_server(accept, sock=listener)
            await stack.enter_async_context(server)
        try:
            ctl.sendall(b"start")
            while proc.poll() is None:
                await asyncio.sleep(0.1)
            return proc.returncode
        finally:
            # Close streams before Server.wait_closed, which can wait for
            # connected clients on newer Python versions.
            stopping = True
            for task, writer in list(active.items()):
                writer.close()
                task.cancel()
            await asyncio.gather(*active, return_exceptions=True)


def _listeners(ctl, pins, stack):
    message, fds, flags, _ = socket.recv_fds(ctl, 16, MAX_PINS)
    pending = set(fds)
    sockets = {}
    try:
        expected = {ip for ips in pins.values() for ip in ips}
        if (message != b"ready" or flags & (socket.MSG_TRUNC | socket.MSG_CTRUNC)
                or len(fds) != len(expected)):
            raise NetworkError("Network isolation handshake failed")
        for fd in fds:
            listener = stack.enter_context(socket.socket(fileno=fd))
            pending.remove(fd)
            listener.set_inheritable(False)
            if (listener.family != socket.AF_INET or listener.type != socket.SOCK_STREAM
                    or not listener.getsockopt(socket.SOL_SOCKET, socket.SO_ACCEPTCONN)):
                raise NetworkError("Invalid isolated listener")
            ip, port = listener.getsockname()
            if ip not in expected or port != 443 or ip in sockets:
                raise NetworkError("Unexpected isolated endpoint")
            sockets[ip] = listener
        return sockets
    finally:
        for fd in pending:
            os.close(fd)


def run_guarded(argv: list[str], profile: dict, report: dict, runner: Runner) -> int:
    """Start only inside new mount + network namespaces. No legacy fallback."""
    pins = _pins(profile, report)
    if not argv or not os.path.isabs(argv[0]) or any(stat.S_ISSOCK(os.fstat(n).st_mode) for n in (0, 1, 2)):
        raise NetworkError("Guard requires an absolute client path and non-socket stdio")
    ifindex = socket.if_nametoindex(DEVICE)
    _bound_socket(ifindex).close()  # Abort before exec if the kernel refuses the restriction.
    ns_ids = [str(Path("/proc/self/ns", ns).stat().st_ino) for ns in ("net", "mnt")]
    helper = Path(__file__).resolve().with_name("_netns_child.py")
    parent, child = socket.socketpair(socket.AF_UNIX, socket.SOCK_SEQPACKET)
    with parent, child, contextlib.ExitStack() as stack:
        parent.settimeout(45)
        command = ["/usr/bin/unshare", "--net", "--mount", "--propagation", "private", "--",
                   "/usr/bin/python3", "-I", "-S", str(helper), str(child.fileno()), *ns_ids, *argv]
        proc = subprocess.Popen(command, pass_fds=(child.fileno(),))
        try:
            child.close()
            parent.sendall(json.dumps(pins).encode("ascii"))
            listeners = _listeners(parent, pins, stack)
            return asyncio.run(_serve(parent, proc, listeners, ifindex, profile, report["evidence"], runner))
        finally:
            if proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait()
