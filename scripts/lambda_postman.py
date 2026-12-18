"""Optional loopback-only HTTP adapter for manual synthetic Lambda checks."""

from base64 import b64decode
from http.server import BaseHTTPRequestHandler, HTTPServer
from urllib.parse import urlsplit

from verify_lambda import gateway


def serve(worker, make_event, key, port):
    """Forward four routes to one warm emulator. Keep its temporary key off the console."""
    keyfile = worker.scratch.parent / "postman-key"
    keyfile.touch(mode=0o600, exist_ok=False)
    keyfile.write_text(key)

    class LocalGateway(BaseHTTPRequestHandler):
        timeout = 15

        def log_message(self, *args):
            """Do not log local inputs or paths."""

        def dispatch(self):
            """Build an HTTP API v2 event, preserving raw payloads and binary responses."""
            route = urlsplit(self.path)
            post = self.command == "POST"
            allowed = (
                {"/generate-pdf", "/generate-pdf-base64"}
                if post
                else {"/ready", "/health"}
            )
            if route.path not in allowed:
                return self.send_error(404)
            length = self.headers.get("content-length", "0")
            if (
                not length.isascii()
                or not length.isdecimal()
                or len(length) > 8
                or len(self.headers.get_all("content-length", [])) > 1
                or self.headers.get("transfer-encoding")
            ):
                return self.send_error(400)
            if int(length) > 1048576:
                return self.send_error(413)
            event = gateway(route.path, {} if post else None, auth=False)
            event["rawQueryString"] = route.query
            event["headers"] = {
                k.lower(): self.headers[k]
                for k in (
                    "Content-Type",
                    "X-API-Key",
                    "X-Request-Id",
                    "Idempotency-Key",
                )
                if k in self.headers
            }
            if len(self.headers.get_all("x-api-key", [])) > 1:
                return self.send_error(400)
            if post:
                try:
                    event["body"] = self.rfile.read(int(length)).decode("utf-8")
                except UnicodeDecodeError:
                    return self.send_error(400)
            result = worker.send(make_event(event))
            if "statusCode" not in result:
                return self.send_error(502)
            data = (
                b64decode(result["body"], validate=True)
                if result["isBase64Encoded"]
                else result["body"].encode()
            )
            self.send_response(result["statusCode"])
            for header, value in result["headers"].items():
                if header.lower() not in {
                    "content-length",
                    "connection",
                    "transfer-encoding",
                }:
                    self.send_header(header, value)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        do_POST = dispatch
        do_GET = dispatch

    with HTTPServer(("127.0.0.1", port), LocalGateway) as server:
        print(
            f"Listening at http://127.0.0.1:{server.server_port} for synthetic requests only.",
            flush=True,
        )
        print(f"Temporary X-API-Key file {keyfile}", flush=True)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass
