from base64 import b64encode
from hmac import compare_digest
from http.server import ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlsplit
import os
import signal
import threading

import server

def make_server(host, port, username, password, data_dir):
    if not username or ":" in username or not password or any(c in username + password for c in "\r\n"):
        raise ValueError("Set nonempty QC_USERNAME and QC_PASSWORD. The username cannot contain a colon.")
    expected = b"Basic " + b64encode(f"{username}:{password}".encode("utf-8"))
    server.SCRIPT_LIBRARY = Path(data_dir) / "scripts"
    server.SCRIPT_LIBRARY.mkdir(parents=True, exist_ok=True)

    class PrivateHandler(server.Handler):
        def end_headers(self):
            self.send_header("Referrer-Policy", "no-referrer")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("X-Frame-Options", "DENY")
            # Keep picture frames, script metadata and private review results out of shared caches.
            self.send_header("Cache-Control", "no-store")
            super().end_headers()

        def authorize(self):
            supplied = self.headers.get("Authorization", "").encode("utf-8")
            if compare_digest(expected, supplied):
                return True
            self.send_response(401)
            self.send_header("WWW-Authenticate", 'Basic realm="Film QC", charset="UTF-8"')
            self.send_header("Content-Length", "0")
            self.end_headers()
            return False

        def health(self):
            if urlsplit(self.path).path != "/health":
                return False
            self.response(200, b"OK", "text/plain; charset=utf-8")
            return True

        def do_GET(self):
            if self.health():
                return
            if self.authorize():
                super().do_GET()

        def do_HEAD(self):
            if self.health():
                return
            if self.authorize():
                super().do_HEAD()

        def do_POST(self):
            if self.authorize():
                super().do_POST()

    return ThreadingHTTPServer((host, port), PrivateHandler)

def main():
    try:
        http = make_server(
            os.getenv("QC_BIND", "0.0.0.0"),
            int(os.getenv("PORT", "8080")),
            os.getenv("QC_USERNAME", "reviewer"),
            os.getenv("QC_PASSWORD", ""),
            os.getenv("QC_DATA_DIR", "/data"),
        )
    except ValueError as error:
        raise SystemExit(str(error)) from error

    def stop(*_):
        threading.Thread(target=http.shutdown, daemon=True).start()

    signal.signal(signal.SIGTERM, stop)
    with http:
        print(f"Film QC listening on port {http.server_port}", flush=True)
        try:
            http.serve_forever()
        except KeyboardInterrupt:
            pass
        finally:
            server.POOL.shutdown(cancel_futures=True)

if __name__ == "__main__":
    main()
