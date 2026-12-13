#!/usr/bin/env python3
"""Управление питанием модема через работающий gsmgw-watchdog."""

import argparse
import socket
import sys

parser = argparse.ArgumentParser(description=__doc__)
parser.add_argument("modem", choices=("modem1", "modem2"))
parser.add_argument("state", choices=("on", "off"))
args = parser.parse_args()

try:
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
        client.settimeout(3)
        client.connect("/run/gsmgw/modem.sock")
        client.sendall(f"{args.modem} {args.state}\n".encode("ascii"))
        response = client.recv(1024).decode("utf-8", errors="replace").strip()
    if response != "ok":
        raise RuntimeError(response or "пустой ответ демона")
except (OSError, RuntimeError) as exc:
    print(f"Ошибка управления питанием: {exc}", file=sys.stderr)
    sys.exit(1)
print(f"{args.modem}: {args.state}")
