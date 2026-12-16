from __future__ import annotations

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import threading
from typing import Any, Optional

from .router import RouteManager
from .pipewire import PipeWireAdapter


class RouteHandler(BaseHTTPRequestHandler):
    route_manager: RouteManager
    pipewire_adapter: Optional[PipeWireAdapter]

    def _send_json(self, status: int, body: dict[str, Any]) -> None:
        payload = json.dumps(body).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def _read_body(self) -> dict[str, Any]:
        length = int(self.headers.get("Content-Length", 0))
        raw = self.rfile.read(length) if length else b"{}"
        try:
            return json.loads(raw.decode("utf-8"))
        except (json.JSONDecodeError, UnicodeDecodeError):
            return {}

    def _apply(self) -> None:
        adapter = self.pipewire_adapter
        state = self.route_manager.state
        applied: Optional[dict[str, Any]] = None
        if adapter is not None:
            applied = adapter.apply_routes(state)
        self._send_json(200, {"status": "ok", "state": state, "applied": applied})

    def do_GET(self) -> None:
        if self.path in ("/", "/api", "/api/routes", "/api/routes/status"):
            self._send_json(200, {"status": "ok", "state": self.route_manager.state})
        else:
            self._send_json(404, {"error": "not found"})

    def do_POST(self) -> None:
        if self.path == "/api/routes/reset_default":
            payload = self._read_body()
            default_path = str(payload.get("default_path", "config/default_routes.yaml"))
            self.route_manager.apply_default_routes(default_path)
            self._apply()
        elif self.path == "/api/routes/route":
            payload = self._read_body()
            input_name = str(payload["input"])
            zones = payload.get("zones", ["all"])
            gain_db = float(payload.get("gain_db", 0.0))
            self.route_manager.route(input_name, zones, gain_db)
            self._apply()
        elif self.path == "/api/routes/routes":
            payload = self._read_body()
            routes = payload["routes"]
            self.route_manager.route_many(routes)
            self._apply()
        else:
            self._send_json(404, {"error": "not found"})

    def log_message(self, format: str, *args: Any) -> None:  # noqa: ARG002
        pass


class AudioAPI:
    def __init__(
        self,
        route_manager: RouteManager,
        pipewire_adapter: Optional[PipeWireAdapter] = None,
        host: str = "0.0.0.0",
        port: int = 8080,
    ):
        self.route_manager = route_manager
        self.pipewire_adapter = pipewire_adapter
        self.host = host
        self.port = port
        self._server: Optional[ThreadingHTTPServer] = None
        self._thread: Optional[threading.Thread] = None

    def start(self) -> None:
        RouteHandler.route_manager = self.route_manager
        RouteHandler.pipewire_adapter = self.pipewire_adapter
        try:
            server = ThreadingHTTPServer((self.host, self.port), RouteHandler)
        except OSError:
            return
        server.daemon_threads = True
        self._server = server
        self._thread = threading.Thread(target=server.serve_forever, daemon=True)
        self._thread.start()

    def stop(self) -> None:
        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()
            self._server = None
