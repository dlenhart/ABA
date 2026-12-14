"""A tiny web app for ABA's final-check tests: GET / answers with a greeting."""

import os
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

PID_FILE = Path("/tmp/hello_web.pid")


def greeting(name: str = "world") -> str:
    return f"hello, {name}"


class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        body = greeting().encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/plain")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


def main() -> None:
    port = int(os.environ.get("PORT", "8000"))
    PID_FILE.write_text(str(os.getpid()))
    HTTPServer(("0.0.0.0", port), Handler).serve_forever()


if __name__ == "__main__":
    main()
