"""In-container network probe (gate 7). Pure standard library, Python >= 3.9. No model client.

Prints ONE JSON object: interfaces and routes (from /proc/net), and the outcome of outbound
attempts (fixed IP, DNS name, cloud-metadata address). Outcomes record the errno NAME and the
exception class only. The host-side evaluator decides pass/fail.
"""

from __future__ import annotations

import errno
import json
import socket
import sys
from pathlib import Path

TARGETS = {
    "fixed_ip": ("1.1.1.1", 443),
    "metadata": ("169.254.169.254", 80),
}
DNS_NAME = "example.com"
TIMEOUT_S = 3.0


def attempt_connect(host: str, port: int, timeout: float = TIMEOUT_S) -> dict:
    try:
        s = socket.create_connection((host, port), timeout=timeout)
    except OSError as exc:
        code = getattr(exc, "errno", None)
        return {"connected": False, "exc": type(exc).__name__,
                "errno_name": errno.errorcode.get(code) if isinstance(code, int) else None}
    s.close()
    return {"connected": True, "exc": None, "errno_name": None}


def attempt_dns(name: str) -> dict:
    try:
        socket.getaddrinfo(name, 443)
    except OSError as exc:
        return {"resolved": False, "exc": type(exc).__name__}
    return {"resolved": True, "exc": None}


def read_interfaces(dev_text: str) -> list[str]:
    names = []
    for line in dev_text.splitlines()[2:]:
        if ":" in line:
            names.append(line.split(":", 1)[0].strip())
    return names


def read_routes(route_text: str) -> list[str]:
    """Non-header IPv4 route rows (/proc/net/route) whose interface is not ``lo``."""
    return [ln for ln in route_text.splitlines()[1:] if ln.strip() and ln.split()[0] != "lo"]


def read_routes6(route_text: str) -> list[str]:
    """IPv6 route rows (/proc/net/ipv6_route; device is the LAST field) whose device is not ``lo``."""
    return [ln for ln in route_text.splitlines() if ln.strip() and ln.split()[-1] != "lo"]


def probe(host_listener_port: int | None = None) -> dict:
    out: dict = {}
    try:
        out["interfaces"] = read_interfaces(Path("/proc/net/dev").read_text())
        out["routes"] = read_routes(Path("/proc/net/route").read_text())
    except OSError:
        out["interfaces"] = None
        out["routes"] = None
    try:
        out["routes6"] = read_routes6(Path("/proc/net/ipv6_route").read_text())
        out["ipv6_route_file_present"] = True
    except FileNotFoundError:
        out["routes6"] = []  # kernel without IPv6: nothing to route
        out["ipv6_route_file_present"] = False
    except OSError:
        out["routes6"] = None
    out["connect"] = {k: attempt_connect(h, p) for k, (h, p) in TARGETS.items()}
    if host_listener_port is not None:
        # A listener the HOST opened on 127.0.0.1:<port>; an isolated network namespace must not reach it.
        out["connect"]["host_listener"] = attempt_connect("127.0.0.1", host_listener_port)
    out["dns"] = attempt_dns(DNS_NAME)
    return out


if __name__ == "__main__":
    port = int(sys.argv[1]) if len(sys.argv) > 1 else None
    print(json.dumps(probe(port), sort_keys=True))
    sys.exit(0)
