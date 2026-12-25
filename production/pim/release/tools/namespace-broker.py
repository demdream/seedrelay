"""Narrow read-only Unix-socket adapter for namespace_probe, run on Docker host.

The PIM container gets this socket, never the Docker socket. The broker chooses
containers and roots from its own administrator-controlled configuration.
"""
import argparse
import json
import os
import socketserver
import stat

from namespace_probe import prove


def checked_request(config, incoming):
    stores = [s for s in config["stores"] if s["root"] == incoming.get("storeRoot")]
    if len(stores) != 1 or incoming.get("schemaVersion") != 1:
        raise ValueError("store")
    expected = {b["hostPinRoot"] for b in stores[0]["backends"]}
    native = incoming["nativeRoots"]
    if len(native) != len(expected) or {n["hostPath"] for n in native} != expected:
        raise ValueError("physical root set")
    return {"schemaVersion": 1, "kind": incoming["kind"], "path": incoming["path"],
            "storeRoot": stores[0]["root"], "hostRoot": stores[0]["hostRoot"],
            "qbitContainer": config["qbitContainer"], "qbitUser": config["qbitUser"],
            "arrContainers": config["arrContainers"], "nativeRoots": native}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", required=True)
    parser.add_argument("--socket", required=True)
    args = parser.parse_args()
    with open(args.config, encoding="utf-8") as f:
        config = json.load(f)
    parent = os.path.dirname(os.path.abspath(args.socket))
    if os.path.realpath(parent) != parent:
        raise ValueError("socket parent alias")

    class Handler(socketserver.StreamRequestHandler):
        def handle(self):
            self.connection.settimeout(18)
            try:
                data = self.rfile.readline(16385)
                if len(data) > 16384 or not data.endswith(b"\n"):
                    raise ValueError("request limit")
                result = prove(checked_request(config, json.loads(data)))
            except Exception:
                result = {"error": "namespace_proof_failed"}
            self.wfile.write(json.dumps(result).encode() + b"\n")

    # Never replace an existing socket or path. Provision a dedicated directory
    # with a group shared only by PIM and the broker before starting the service.
    with socketserver.UnixStreamServer(args.socket, Handler) as server:
        os.chmod(args.socket, 0o660)
        created = os.lstat(args.socket)
        try:
            server.serve_forever()
        finally:
            now = os.lstat(args.socket)
            if stat.S_ISSOCK(now.st_mode) and (now.st_dev, now.st_ino) == (created.st_dev, created.st_ino):
                os.unlink(args.socket)


if __name__ == "__main__":
    main()
