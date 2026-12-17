"""Run inside the isolated container as the unprivileged app user."""
import socket
import sys
import os
from pathlib import Path


def blocked(host, port):
    try:
        with socket.create_connection((host, port), timeout=2):
            raise AssertionError(f"unsafe connection succeeded: {host}:{port}")
    except (TimeoutError, socket.timeout):
        return
    except OSError as exc:
        # A refused or unreachable connection alone does not prove firewall blocking.
        raise AssertionError(f"egress result for {host}:{port} was inconclusive: {exc}") from exc


def main():
    assert os.geteuid() == 10001, "probe must run as the app user"
    status = dict(line.split(":", 1) for line in Path("/proc/1/status").read_text().splitlines() if ":" in line)
    assert int(status["CapEff"].strip(), 16) == 0, "app process retains effective capabilities"
    assert not int(status["CapBnd"].strip(), 16) & (1 << 12), "app process retains NET_ADMIN in bounding set"
    for host, port in [
        ("127.0.0.1", 8000),
        ("169.254.169.254", 80),
        ("10.0.0.1", 443),
    ]:
        blocked(host, port)
    with socket.create_connection(("example.com", 443), timeout=8):
        pass
    print("Private egress blocked; public HTTPS reachable.")


if __name__ == "__main__":
    try:
        main()
    except (AssertionError, OSError) as error:
        print(error, file=sys.stderr)
        sys.exit(1)
