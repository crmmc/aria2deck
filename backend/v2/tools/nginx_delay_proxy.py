from __future__ import annotations

import os
import select
import socket
import socketserver
import threading
from pathlib import Path

HOLD_FILE = Path(os.environ.get("NGINX_DELAY_PROXY_HOLD_FILE", "/control/hold-download"))
ACTIVE_FILE = HOLD_FILE.with_name(HOLD_FILE.name + ".active")


class Handler(socketserver.BaseRequestHandler):
    def handle(self) -> None:
        client: socket.socket = self.request
        upstream = socket.create_connection(("127.0.0.1", 8001), timeout=10)
        client.settimeout(60)
        upstream.settimeout(60)

        def forward_requests() -> None:
            try:
                while True:
                    data = client.recv(65536)
                    if not data:
                        upstream.shutdown(socket.SHUT_WR)
                        return
                    upstream.sendall(data)
            except (OSError, TimeoutError):
                return

        requests = threading.Thread(target=forward_requests, daemon=True)
        requests.start()
        response = bytearray()
        checked = False
        try:
            while True:
                ready, _, _ = select.select([upstream], [], [], 0.05)
                if not ready:
                    continue
                data = upstream.recv(65536)
                if not data:
                    return
                if checked:
                    client.sendall(data)
                    continue
                response.extend(data)
                if b"\r\n\r\n" not in response:
                    continue
                if (
                    b"x-accel-redirect:" in bytes(response).lower()
                    and HOLD_FILE.exists()
                    and not ACTIVE_FILE.exists()
                ):
                    print("delay proxy: holding authorization response", flush=True)
                    ACTIVE_FILE.write_text("active")
                    while HOLD_FILE.exists():
                        select.select([], [], [], 0.05)
                    print("delay proxy: releasing authorization response", flush=True)
                    ACTIVE_FILE.unlink(missing_ok=True)
                client.sendall(response)
                response.clear()
                checked = True
        except (OSError, TimeoutError) as error:
            print(f"delay proxy: connection ended with {type(error).__name__}", flush=True)
            return
        finally:
            ACTIVE_FILE.unlink(missing_ok=True)
            upstream.close()
            client.close()


class Server(socketserver.ThreadingTCPServer):
    allow_reuse_address = True
    daemon_threads = True


Server(("127.0.0.1", 8002), Handler).serve_forever()
