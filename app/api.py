from __future__ import annotations

from typing import Any

from .pipewire import PipeWireAdapter
from .router import RouteManager


class AudioAPI:
    def __init__(self, route_manager: RouteManager, pipewire_adapter: PipeWireAdapter | None = None):
        self.route_manager = route_manager
        self.pipewire_adapter = pipewire_adapter

    def play(self, input_name: str, zones: list[str] | str = "all", gain_db: float = 0.0) -> dict[str, Any]:
        return self.handle_command({
            "action": "play",
            "input": input_name,
            "zones": zones,
            "gain_db": gain_db,
        })

    def handle_command(self, payload: dict[str, Any]) -> dict[str, Any]:
        action = str(payload.get("action", "route")).lower()

        if action in {"route", "play"}:
            if "routes" in payload:
                routes = payload["routes"]
                self.route_manager.route_many(routes)
                result = {"status": "ok", "state": self.route_manager.state}
                if self.pipewire_adapter is not None:
                    result["applied"] = self.pipewire_adapter.apply_routes(self.route_manager.state)
                return result

            input_name = str(payload["input"])
            zones = payload.get("zones", ["all"])
            gain_db = float(payload.get("gain_db", 0.0))
            self.route_manager.route(input_name, zones, gain_db)
            result = {"status": "ok", "state": self.route_manager.state}
            if self.pipewire_adapter is not None:
                result["applied"] = self.pipewire_adapter.apply_routes(self.route_manager.state)
            return result

        if action == "reset_default":
            default_path = payload.get("default_path", "config/default_routes.yaml")
            self.route_manager.apply_default_routes(default_path)
            result = {"status": "ok", "state": self.route_manager.state}
            if self.pipewire_adapter is not None:
                result["applied"] = self.pipewire_adapter.apply_routes(self.route_manager.state)
            return result

        if action == "status":
            return {"status": "ok", "state": self.route_manager.state}

        raise ValueError(f"unsupported action: {action}")
