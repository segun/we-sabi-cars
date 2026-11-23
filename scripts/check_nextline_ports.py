#!/usr/bin/env python3
"""Check that the requested loopback ports are available before starting services."""

import argparse
import socket
import sys


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--website-port", type=int, default=8000)
    parser.add_argument("--admin-port", type=int, default=8082)
    args = parser.parse_args()
    if args.website_port == args.admin_port:
        parser.error("The website and admin must use different ports")
    unavailable = []
    for name, port in (("website", args.website_port), ("admin", args.admin_port)):
        if not 1 <= port <= 65535:
            parser.error("Ports must be between 1 and 65535")
        try:
            with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as server:
                server.bind(("127.0.0.1", port))
        except OSError:
            unavailable.append((name, port))
        else:
            print(f"{name}: 127.0.0.1:{port} is available")
    for name, port in unavailable:
        print(f"{name}: 127.0.0.1:{port} is unavailable; inspect it before starting the service", file=sys.stderr)
    return int(bool(unavailable))


if __name__ == "__main__":
    raise SystemExit(main())
