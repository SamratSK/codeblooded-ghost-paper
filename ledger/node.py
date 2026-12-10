"""Run one witness node as its own process.

    python -m ledger.node --port 9001 --dir run/node1 --trustees run/trustees.json

GET /chain, POST /block (409 if the node refuses it).
"""
import argparse
import json
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

from . import Node


def serve(node, port):
    class Handler(BaseHTTPRequestHandler):
        def reply(self, status, body):
            data = json.dumps(body).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def do_GET(self):
            self.reply(200, node.chain) if self.path == "/chain" else self.reply(404, {})

        def do_POST(self):
            if self.path != "/block" or self.headers.get("Content-Type") != "application/json":
                return self.reply(404, {})
            length = int(self.headers.get("Content-Length", 0))
            if not 0 < length <= 10_000:
                return self.reply(413, {})
            try:
                node.append(json.loads(self.rfile.read(length)))
            except (ValueError, KeyError, TypeError) as error:
                return self.reply(409, {"refused": str(error)})
            self.reply(200, {"height": len(node.chain)})

        def log_message(self, *args):
            pass

    HTTPServer(("127.0.0.1", port), Handler).serve_forever()


if __name__ == "__main__":
    args = argparse.ArgumentParser()
    args.add_argument("--port", type=int, required=True)
    args.add_argument("--dir", required=True)
    args.add_argument("--trustees", required=True, help="JSON list of public keys (hex)")
    args = args.parse_args()
    Path(args.dir).mkdir(parents=True, exist_ok=True)
    keys = json.loads(Path(args.trustees).read_text())
    serve(Node(keys, Path(args.dir) / "chain.jsonl"), args.port)
