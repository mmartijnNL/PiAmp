from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import yaml

from .logic import parse_route_state


class RouteHandler(BaseHTTPRequestHandler):
    # Bound per-server by start_server(); see _bind_paths below.
    routes_path: Path = Path("config/routes.yaml")
    default_routes_path: Path = Path("config/default_routes.yaml")
    server_version = "PiAmp/1.0"

    def log_message(self, format: str, *args: Any) -> None:
        pass

    # -- helpers ---------------------------------------------------------

    def _send_json(self, status: int, payload: dict[str, Any]) -> None:
        body = json.dumps(payload).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _read_body(self) -> bytes:
        length = int(self.headers.get("Content-Length", 0) or 0)
        return self.rfile.read(length) if length else b""

    def _load_routes_file(self) -> dict[str, Any]:
        if not self.routes_path.exists():
            return {}
        raw = yaml.safe_load(self.routes_path.read_text(encoding="utf-8"))
        return raw if isinstance(raw, dict) else {}

    # -- endpoints -------------------------------------------------------

    def do_GET(self) -> None:
        if self.path.rstrip("/") == "/api/routes":
            self._send_current_routes(200)
        else:
            self._send_json(404, {"error": "not found"})

    def _send_current_routes(self, status: int, extra: dict[str, Any] | None = None) -> None:
        """Load the routes file and send it, optionally merged with extra fields (e.g. status)."""
        try:
            routes = self._load_routes_file()
        except yaml.YAMLError as exc:
            self._send_json(409, {"error": f"routes file is not valid YAML: {exc}"})
            return
        except OSError as exc:
            self._send_json(500, {"error": str(exc)})
            return
        self._send_json(status, {**(extra or {}), "routes": routes})

    def do_POST(self) -> None:
        path = self.path.rstrip("/")
        if path == "/api/routes":
            self._set_routes()
        elif path == "/api/routes/reset":
            self._reset_default()
        else:
            self._send_json(404, {"error": "not found"})

    def _set_routes(self) -> None:
        """Overwrite the zones named in the YAML payload; other zones stay intact."""
        try:
            payload = yaml.safe_load(self._read_body().decode("utf-8"))
        except UnicodeDecodeError:
            self._send_json(400, {"error": "payload must be UTF-8 encoded YAML"})
            return
        except yaml.YAMLError as exc:
            self._send_json(400, {"error": f"invalid YAML payload: {exc}"})
            return

        try:
            parse_route_state(payload)  # raises ValueError on bad structure
        except ValueError as exc:
            self._send_json(400, {"error": str(exc)})
            return

        try:
            current = self._load_routes_file()
            current.update(payload if isinstance(payload, dict) else {})
            self.routes_path.write_text(
                yaml.safe_dump(current, sort_keys=False), encoding="utf-8"
            )
        except yaml.YAMLError as exc:
            self._send_json(409, {"error": f"routes file is not valid YAML: {exc}"})
            return
        except OSError as exc:
            self._send_json(500, {"error": str(exc)})
            return
        self._send_current_routes(200, {"status": "ok"})

    def _reset_default(self) -> None:
        """Copy the default routes file over the live routes file."""
        if not self.default_routes_path.exists():
            self._send_json(404, {"error": f"default routes file not found: {self.default_routes_path}"})
            return
        try:
            content = self.default_routes_path.read_text(encoding="utf-8")
            # Validate before replacing so a broken default file can't corrupt routes.yaml.
            parse_route_state(yaml.safe_load(content))
            self.routes_path.write_text(content, encoding="utf-8")
        except yaml.YAMLError as exc:
            self._send_json(500, {"error": f"default routes file is not valid YAML: {exc}"})
            return
        except ValueError as exc:
            self._send_json(500, {"error": f"default routes file is invalid: {exc}"})
            return
        except OSError as exc:
            self._send_json(500, {"error": str(exc)})
            return
        self._send_current_routes(200, {"status": "ok"})


def start_server(
    host: str = "0.0.0.0",
    port: int = 8080,
    routes_path: str | Path = "config/routes.yaml",
    default_routes_path: str | Path | None = None,
) -> ThreadingHTTPServer:
    """Start the web API on a daemon thread and return the running server.

    The routes file is watched by PiAmpService.check_for_changes(), so writes
    made through the API are applied automatically without extra plumbing.
    """
    routes = Path(routes_path)
    defaults = Path(default_routes_path) if default_routes_path is not None else routes.with_name("default_routes.yaml")
    handler = type(
        "BoundRouteHandler",
        (RouteHandler,),
        {"routes_path": routes, "default_routes_path": defaults},
    )
    server = ThreadingHTTPServer((host, port), handler)
    threading.Thread(target=server.serve_forever, daemon=True, name="piamp-webapi").start()
    return server
