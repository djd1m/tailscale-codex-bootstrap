"""Internal child of unshare(1). No imports from the workspace or third parties."""
from __future__ import annotations

import contextlib
import ipaddress
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile


def private_files(mapping: dict[str, list[str]]) -> None:
    # Do not let libc ask the host's resolved/nscd for a different answer.
    lines = ["127.0.0.1 localhost", "::1 localhost"]
    lines.extend(f"{ip} {domain}" for domain, ips in mapping.items() for ip in ips)
    nss = Path("/etc/nsswitch.conf").read_text().splitlines()
    nss = [line for line in nss if line.partition(":")[0].strip().lower() != "hosts"]
    nss.append("hosts: files")
    with tempfile.TemporaryDirectory(prefix="tcb-pins-", dir="/run") as tmp:
        for name, entries in (("hosts", lines), ("nsswitch.conf", nss)):
            dst = Path("/etc", name)
            if dst.is_symlink() or not dst.is_file():
                raise RuntimeError("unusable resolver files")
            src = Path(tmp, name)
            content = "\n".join(entries) + "\n"
            src.write_text(content)
            src.chmod(0o644)
            run("/usr/bin/mount", "--bind", str(src), str(dst))
            run("/usr/bin/mount", "-o", "remount,bind,ro", str(dst))
            if dst.read_text() != content:
                raise RuntimeError("resolver bind failed")
        # A local nscd cache can bypass the per-process hosts file.
        for path in ("/run/nscd/socket", "/var/run/nscd/socket"):
            if Path(path).exists():
                raise RuntimeError("unsupported nscd")


def run(*args: str) -> None:
    subprocess.run(args, check=True, timeout=5, stdin=subprocess.DEVNULL,
                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def main() -> None:
    # Refuse to configure anything until both namespace boundaries are proven.
    for ns, original in zip(("net", "mnt"), sys.argv[2:4], strict=True):
        current = Path("/proc/self/ns", ns).stat().st_ino
        if current == int(original) or current == Path("/proc/1/ns", ns).stat().st_ino:
            raise RuntimeError("not isolated")
    with socket.socket(fileno=int(sys.argv[1])) as ctl, contextlib.ExitStack() as stack:
        ctl.settimeout(45)
        mapping = json.loads(ctl.recv(65536))
        addresses = sorted({str(ipaddress.IPv4Address(ip)) for ips in mapping.values() for ip in ips})
        if not addresses or len(addresses) > 128 or socket.if_nameindex() != [(1, "lo")]:
            raise RuntimeError("bad isolated network")
        private_files(mapping)
        run("/usr/sbin/ip", "link", "set", "lo", "up")
        listeners = []
        for address in addresses:
            run("/usr/sbin/ip", "-4", "addr", "add", address + "/32", "dev", "lo")
            sock = stack.enter_context(socket.socket(socket.AF_INET, socket.SOCK_STREAM))
            sock.bind((address, 443))
            sock.listen(32)
            listeners.append(sock.fileno())
        # The host gets listening sockets only. No host socket goes to the client.
        socket.send_fds(ctl, [b"ready"], listeners)
        if ctl.recv(8) != b"start":
            raise RuntimeError("relay not ready")
    # Keep the existing install/account layout. Never give the client CAP_SYS_ADMIN.
    os.execv("/usr/bin/setpriv", ["setpriv", "--no-new-privs", "--bounding-set=-all",
                                  "--inh-caps=-all", "--ambient-caps=-all", "--", *sys.argv[4:]])


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        print(f"Network isolation refused ({type(exc).__name__}).", file=sys.stderr)
        sys.exit(2)
