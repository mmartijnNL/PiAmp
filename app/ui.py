from __future__ import annotations

import argparse
import json
import queue
import re
import shutil
import subprocess
import sys
import threading
from dataclasses import dataclass, replace
from datetime import datetime
from pathlib import Path
from typing import Any, BinaryIO, Callable, Iterable, Sequence

import numpy as np

from .models import SystemConfig, input_channels, input_device

BYTES_PER_SAMPLE = 4  # pw-record --format f32
MIN_LEVEL_DB = -60.0
MAX_LEVEL_DB = 0.0
BAR_WIDTH = 13

# 5-row-tall box-drawing glyphs, so the clock reads from across the room.
GLYPHS: dict[str, tuple[str, str, str, str, str]] = {
   "0": (" ┏━━┓ ", 
         " ┃  ┃ ", 
         " ┃  ┃ ", 
         " ┃  ┃ ", 
         " ┗━━┛ "),
   "1": ("  ━┓  ", 
         "   ┃  ", 
         "   ┃  ", 
         "   ┃  ", 
         "  ━┻━ "),
   "2": (" ┏━━┓ ", 
         "    ┃ ", 
         " ┏━━┛ ", 
         " ┃    ", 
         " ┗━━┛ "),
   "3": (" ┏━━┓ ", 
         "    ┃ ", 
         "   ━┫ ", 
         "    ┃ ", 
         " ┗━━┛ "),
   "4": (" ╻  ╻ ", 
         " ┃  ┃ ", 
         " ┗━━╋ ", 
         "    ┃ ", 
         "    ╹ "),
   "5": (" ┏━━┓ ", 
         " ┃    ", 
         " ┗━━┓ ", 
         "    ┃ ", 
         " ┗━━┛ "),
   "6": (" ┏━━┓ ", 
         " ┃    ", 
         " ┣━━┓ ", 
         " ┃  ┃ ", 
         " ┗━━┛ "),
   "7": (" ┏━━┓ ", 
         "    ┃ ", 
         "    ┃ ", 
         "    ┃ ", 
         "    ╹ "),
   "8": (" ┏━━┓ ", 
         " ┃  ┃ ", 
         " ┣━━┫ ", 
         " ┃  ┃ ", 
         " ┗━━┛ "),
   "9": (" ┏━━┓ ", 
         " ┃  ┃ ", 
         " ┗━━┫ ", 
         "    ┃ ", 
         " ┗━━┛ "),
   ":": ("   ", 
         " • ", 
         "   ", 
         " • ", 
         "   "),
   " ": ("   ", 
         "   ", 
         "   ", 
         "   ", 
         "   "),
}


def render_glyph_lines(text: str) -> list[str]:
    rows: list[str] = ["","","","",""] 
    for char in text:
        glyph = GLYPHS.get(char)
        if glyph is None:
            continue
        for row_index, row in enumerate(rows):
            rows[row_index] = row + glyph[row_index]
    return rows


CPU_TEMP_PATH = Path("/sys/class/thermal/thermal_zone0/temp")


@dataclass(frozen=True)
class StreamSpec:
    name: str
    target: str
    channels: int
    properties: str | None = None
    channel_map: tuple[str, ...] = ()

    def command(self, rate: int, frames: int) -> list[str]:
        command = [
           "pw-record",
           "--target", self.target,
           "--rate", str(rate),
           "--channels", str(self.channels),
           "--format","f32",
           "--raw",
        ]
        if self.channel_map:
            command += ["--channel-map",",".join(self.channel_map)]
        if self.properties:
            command += ["--properties", self.properties]
        command.append("-")
        return command


@dataclass(frozen=True)
class MeterEntry:
    """One configured input or zone, metered at its loudest configured channel."""

    label: str
    side: str  #"input" or"zone"
    stream_name: str
    indices: tuple[int, ...]


def _normalize_device_name(name: str) -> str:
    return re.sub(r"\s+","", name or"").strip().lower()


def _source_channels(input_def: Any) -> list[int]:
    return [int(value) for value in input_channels(input_def)]


def plan_streams(
    config: SystemConfig,
    source_devices: Iterable[str] = (),
    sink_devices: Iterable[str] = (),
) -> tuple[list[StreamSpec], list[MeterEntry]]:
    """Build one capture `StreamSpec` per distinct device used by the
    configured inputs/zones (grouping entries that share a device), plus the
    `MeterEntry` list describing how to render each configured input/zone
    from those streams.

    A device is captured via its sink monitor (`stream.capture.sink = true`)
    when it is only known as a sink (e.g. a"Built-in Audio Stereo" output
    being monitored as an input source); zones are always sink monitors,
    since a zone is by definition a playback device.
    """
    sources = {_normalize_device_name(name) for name in source_devices}
    sinks = {_normalize_device_name(name) for name in sink_devices}

    # Keyed by (normalized device name, is_sink_capture); tracks the display
    # name and the highest configured channel index so the stream requests
    # just enough channels to cover every entry sharing that device.
    plans: dict[tuple[str, bool], dict[str, Any]] = {}
    pending: list[tuple[MeterEntry, tuple[str, bool]]] = []

    def register(device_name: str, channels: list[int], is_sink: bool) -> tuple[str, bool]:
        normalized = _normalize_device_name(device_name)
        key = (normalized, is_sink)
        plan = plans.setdefault(key, {"device": device_name,"max_index": -1})
        if channels:
            plan["max_index"] = max(plan["max_index"], max(channels))
        return key

    for input_def in config.inputs:
        device_name = input_device(input_def)
        channels = _source_channels(input_def)
        normalized = _normalize_device_name(device_name)
        is_sink_capture = normalized in sinks and normalized not in sources
        key = register(device_name, channels, is_sink_capture)
        pending.append((MeterEntry(label=input_def.name, side="input", stream_name="", indices=tuple(channels)), key))

    for zone in config.zones:
        device_name = str(zone.device)
        channels = [int(value) for value in zone.channels]
        key = register(device_name, channels, True)
        pending.append((MeterEntry(label=zone.name, side="zone", stream_name="", indices=tuple(channels)), key))

    streams: list[StreamSpec] = []
    stream_names: dict[tuple[str, bool], str] = {}
    for index, (key, plan) in enumerate(plans.items()):
        _normalized, is_sink_capture = key
        stream_name = f"stream{index}"
        stream_names[key] = stream_name
        streams.append(StreamSpec(
            name=stream_name,
            target=plan["device"],
            channels=max(plan["max_index"] + 1, 2),
            properties="{ stream.capture.sink = true }" if is_sink_capture else None,
        ))

    entries = [replace(entry, stream_name=stream_names[key]) for entry, key in pending]
    return streams, entries


def resolve_streams(streams: Sequence[StreamSpec], output: str) -> list[StreamSpec]:
    """Resolve friendly names to exact nodes and capture their native channels."""
    nodes = [
        obj["info"]["props"]
        for obj in json.loads(output)
        if obj.get("type") =="PipeWire:Interface:Node"
        and (obj.get("info") or {}).get("props", {}).get("media.class") in {"Audio/Source","Audio/Sink","Stream/Output/Audio"}
    ]
    resolved: list[StreamSpec] = []
    for spec in streams:
        media_class ="Audio/Sink" if spec.properties else"Audio/Source"
        # Folder inputs are PiAmp's own playback streams, captured like sources.
        allowed_classes = {media_class} | ({"Stream/Output/Audio"} if media_class =="Audio/Source" else set())
        candidates = [
            node for node in nodes
            if node["media.class"] in allowed_classes
            and _normalize_device_name(spec.target) in {
                _normalize_device_name(str(node.get("node.name",""))),
                _normalize_device_name(str(node.get("node.description",""))),
            }
        ]
        if not candidates:
            raise ValueError(f"meter device not found in PipeWire: {spec.target} ({media_class})")
        # Match the routing adapter's first matching node when descriptions repeat.
        node = candidates[0]
        positions = node.get("audio.position", [])
        if isinstance(positions, str):
            positions = [p for p in positions.strip("[]").split(",") if p]
        channel_map = tuple(positions)
        if not channel_map and node["media.class"] =="Stream/Output/Audio":
            channel_map = ("FL","FR")
        if not channel_map or (node["media.class"] !="Stream/Output/Audio" and len(channel_map) != int(node.get("audio.channels", 0))):
            raise ValueError(f"missing native channel map for meter device: {spec.target}")
        if spec.channels > len(channel_map):
            raise ValueError(f"unavailable configured channel for meter device: {spec.target}")
        properties ="{ stream.dont-remix = true"
        if media_class =="Audio/Sink":
            properties +=" stream.capture.sink = true"
        properties +=" }"
        resolved.append(replace(
            spec, target=node["node.name"], channels=len(channel_map),
            channel_map=channel_map, properties=properties,
        ))
    return resolved


def read_cpu_temp_celsius(path: Path = CPU_TEMP_PATH) -> float | None:
    """Read the SoC temperature from sysfs, in degrees Celsius."""
    try:
        return int(path.read_text().strip()) / 1000.0
    except (OSError, ValueError):
        return None


def levels_from_frame(raw: bytes, channels: int) -> np.ndarray:
    """Compute per-channel RMS levels in dBFS from a raw interleaved f32 PCM block."""
    audio = np.frombuffer(raw, dtype="<f4").reshape(-1, channels)
    rms = np.sqrt(np.mean(audio ** 2, axis=0))
    return 20 * np.log10(np.maximum(rms, 1e-8))


def render_bar(level_db: float, width: int = BAR_WIDTH) -> str:
    """Render a text VU bar for a level clamped to [MIN_LEVEL_DB, MAX_LEVEL_DB]."""
    span = MAX_LEVEL_DB - MIN_LEVEL_DB
    filled = int((level_db - MIN_LEVEL_DB) / span * width)
    return"▔" * max(0, min(width, filled))


class StreamReader:
    """Reads fixed-size raw PCM blocks from a pw-record process's stdout and
    publishes per-channel dBFS levels to a single-slot queue, where the
    newest reading always wins over a stale unread one."""

    def __init__(self, spec: StreamSpec, stdout: BinaryIO, frames: int, level_queue:"queue.Queue[np.ndarray]"):
        self.spec = spec
        self.stdout = stdout
        self.frame_bytes = frames * spec.channels * BYTES_PER_SAMPLE
        self.queue = level_queue

    def read_block(self) -> bytes | None:
        data = bytearray()
        while len(data) < self.frame_bytes:
            chunk = self.stdout.read(self.frame_bytes - len(data))
            if not chunk:
                return None
            data.extend(chunk)
        return bytes(data)

    def publish(self, levels: np.ndarray) -> None:
        try:
            self.queue.put_nowait(levels)
        except queue.Full:
            try:
                self.queue.get_nowait()
            except queue.Empty:
                pass
            self.queue.put_nowait(levels)

    def run(self) -> None:
        while True:
            block = self.read_block()
            if block is None:
                return
            self.publish(levels_from_frame(block, self.spec.channels))


class TerminalUI:
    """Live per-input/per-zone level meter rendered to the terminal.

    Configured inputs are shown in a left column and configured zones in a
    right column, each as a device name and peak dB value followed by one
    combined bar. A status block follows with the local time, CPU temperature,
    and whatever `footer` reports."""

    def __init__(
        self,
        config: SystemConfig | None = None,
        *,
        source_devices: Iterable[str] = (),
        sink_devices: Iterable[str] = (),
        streams: Sequence[StreamSpec] | None = None,
        entries: Sequence[MeterEntry] | None = None,
        rate: int = 48000,
        frames: int = 4800,
        refresh: float = 0.1,
        popen: Callable[..., subprocess.Popen] = subprocess.Popen,
        footer: Callable[[], Sequence[str]] | None = None,
        cpu_temp_path: Path = CPU_TEMP_PATH,
    ):
        if streams is None and entries is None:
            streams, entries = plan_streams(config or SystemConfig(), source_devices, sink_devices)
        self.config = config
        self.footer = footer
        self.streams = list(streams or [])
        self.entries = list(entries or [])
        self.rate = rate
        self.frames = frames
        self.refresh = refresh
        self.popen = popen
        self.cpu_temp_path = cpu_temp_path
        self.processes: list[subprocess.Popen] = []
        self.queues: dict[str,"queue.Queue[np.ndarray]"] = {}
        self.levels: dict[str, np.ndarray | None] = {spec.name: None for spec in self.streams}

    def start(self) -> None:
        if self.config is not None and self.streams:
            from .pipewire import PipeWireAdapter

            self.streams = resolve_streams(self.streams, PipeWireAdapter._default_runner(["pw-dump"]))
        for spec in self.streams:
            proc = self.popen(spec.command(self.rate, self.frames), stdout=subprocess.PIPE, bufsize=0)
            self.processes.append(proc)
            level_queue:"queue.Queue[np.ndarray]" = queue.Queue(maxsize=1)
            self.queues[spec.name] = level_queue
            reader = StreamReader(spec, proc.stdout, self.frames, level_queue)
            threading.Thread(target=reader.run, daemon=True).start()

    def _collect_levels(self) -> None:
        for name, level_queue in self.queues.items():
            try:
                self.levels[name] = level_queue.get_nowait()
            except queue.Empty:
                pass

    def _render_entry_column(self, side: str, bar_width: int) -> list[str]:
        column: list[str] = []
        for entry in self.entries:
            if entry.side != side:
                continue
            if not entry.indices:
                column.extend([f"  --  {entry.label}","(no channels configured)"])
                continue
            values = self.levels.get(entry.stream_name)
            if values is None:
                column.extend([f"  --  {entry.label}","Waiting for audio..."])
                continue
            if any(channel_index >= len(values) for channel_index in entry.indices):
                column.extend([f"  --  {entry.label}","" * bar_width])
                continue
            level = max(float(values[channel_index]) for channel_index in entry.indices)
            column.extend([
                f"{level:4.0f}  {entry.label}",
                render_bar(level, bar_width).ljust(bar_width),
            ])
        return column

    def render_lines(self, bar_width: int = BAR_WIDTH) -> list[str]:
        lines = []
        lines.append("")

        cpu_temp = read_cpu_temp_celsius(self.cpu_temp_path)
        time_seperator =":"
        if datetime.now().second % 2 == 0:
            time_seperator =" "
        time_text = f"{datetime.now():%H{time_seperator}%M}"
        rows = render_glyph_lines(f" {time_text}")
        if cpu_temp is not None:
            rows[2] = f"{rows[2]}   {cpu_temp:.0f}\u00b0C"
        
        for row_index, row in enumerate(rows):
            lines.append(f"{rows[row_index]}")

        if self.footer is not None:
            lines.extend(self.footer())
            
        lines.append("")
        
        columns = [self._render_entry_column("input", bar_width), self._render_entry_column("zone", bar_width)]

        widths = [max((len(line) for line in column), default=0) for column in columns]
        height = max((len(column) for column in columns), default=0)
        for row in range(height):
            cells = [(column[row] if row < len(column) else"").ljust(width) for column, width in zip(columns, widths)]
            lines.append("  ".join(cells).rstrip())

        return lines


    def render(self) -> str:
        """Return a frame that overwrites the previous one in place."""
        size = shutil.get_terminal_size((80, 24))
        lines = [line[: size.columns - 1] for line in self.render_lines()][: size.lines]
        return"\033[H" +"".join(f"{line}\033[K\n" for line in lines).rstrip("\n") +"\033[J"

    def run(
        self, stop_event: threading.Event | None = None,
        on_ready: Callable[[], None] | None = None,
    ) -> None:
        stop_event = stop_event or threading.Event()
        self.start()
        if on_ready is not None:
            on_ready()
        # Alternate screen + hidden cursor: the display stays put and the
        # user's scrollback is restored on exit.
        sys.stdout.write("\033[?1049h\033[?25l")
        try:
            while not stop_event.is_set():
                self._collect_levels()
                sys.stdout.write(self.render())
                sys.stdout.flush()
                stop_event.wait(self.refresh)
        finally:
            sys.stdout.write("\033[?25h\033[?1049l")
            sys.stdout.flush()
            self.stop()

    def stop(self) -> None:
        for proc in self.processes:
            proc.terminate()
        for proc in self.processes:
            proc.wait()


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="PiAmp terminal UI")
    parser.add_argument("--config", default="config/config.yaml", help="Path to YAML config")
    parser.add_argument("--rate", type=int, default=48000, help="Sample rate to request from pw-record")
    parser.add_argument("--frames", type=int, default=4800, help="Frames per analysis block")
    parser.add_argument("--refresh", type=float, default=0.1, help="Screen refresh interval in seconds")
    return parser


def main() -> None:
    args = build_parser().parse_args()

    from .config import load_config
    from .pipewire import PipeWireAdapter

    config = load_config(args.config)
    devices = PipeWireAdapter(config=config).discover_devices()
    ui = TerminalUI(
        config=config,
        source_devices=devices.get("source_devices", []),
        sink_devices=devices.get("output_devices", []),
        rate=args.rate,
        frames=args.frames,
        refresh=args.refresh,
    )
    try:
        ui.run()
    except KeyboardInterrupt:
        print("PiAmp UI stopped.", flush=True)


if __name__ =="__main__":
    main()
