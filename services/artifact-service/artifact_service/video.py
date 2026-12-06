"""Probe, encode, poster, captions and the player page for ``kind: video`` (story 3.2).

This is the one encoder every video producer reaches: the logic moved here from skillex
``video.py`` so an agent's CPU never encodes again and one crash, disk and rejection discipline
covers every producer. Stdlib only. ffmpeg, ffprobe and ``heavy`` are subprocesses behind the
``Runner`` port, so the whole module is exercised against fakes and one real-ffmpeg test.

The unit of work is a ``Workspace`` (``<work_root>/<idempotency_key>/``): ``src/`` holds the staged
inputs, ``tmp/`` scratch, ``out/`` the outputs. ``done.json`` (at the workspace root, beside ``out/``) is written last (tmp + rename)
and lists every output with its sha256, so a directory that has one is a finished encode and a
redelivery reuses it instead of encoding twice. Anything else in a work root is a crash leftover:
``VideoEncoder.recover()`` removes it.

Failures are typed: ``MediaRejected`` (the media is the problem: answer ``rejected``, never retry)
and ``MediaTransient`` (the machine is the problem: nak with backoff). Messages never carry
absolute paths.
"""
from __future__ import annotations

import hashlib
import html
import json
import logging
import os
import re
import shutil
import signal
import subprocess
import threading
import time
import urllib.parse
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import Callable, Protocol, Sequence

from . import contract
from .contract import DEFAULT_VIDEO_BASE, CommandView

__all__ = [
    "AUDIO_ONLY_REASON",
    "Encoded",
    "LocalVideoSink",
    "MediaRejected",
    "MediaTransient",
    "NoSpace",
    "Output",
    "RunResult",
    "Runner",
    "RunnerTimeout",
    "SubprocessRunner",
    "ToolNotFound",
    "VideoEncoder",
    "Workspace",
    "GALLERY_MANIFEST",
    "hash_file",
    "needs_encode",
    "render_gallery",
    "render_page",
]

log = logging.getLogger("artifact_service")

AUDIOGRAM_SIZE = (1280, 720)
AUDIOGRAM_FONT = next(
    (
        f
        for f in (
            "/usr/share/fonts/truetype/noto/NotoSans-Bold.ttf",
            "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
            "/System/Library/Fonts/Supplemental/Arial Bold.ttf",
        )
        if Path(f).is_file()
    ),
    None,
)
HDR_TRANSFERS = {"smpte2084", "arib-std-b67"}  # PQ (HDR10/Dolby Vision) and HLG (iPhone default)
MAX_SIDE = 1920
MAX_KBPS = 10_000  # remux-only ceiling; above this we re-encode
IMMUTABLE = "public, max-age=31536000, immutable, no-transform"
PAGE_CACHE = "public, max-age=60, no-transform"  # no-transform: stop Cloudflare injecting its RUM beacon
AUDIO_ONLY_REASON = "audio-only source: rendered as an audiogram"
DEFAULT_TIMEOUT_S = 7200.0
TICK_S = 10.0  # a running subprocess reports progress at least this often
RESERVE_BYTES = 1 << 30
MAXRATE_MBIT = 8  # the transcode's -maxrate: the ceiling the output size estimate is built on
AUDIO_KBPS = 160  # the transcode's -b:a
SPACE_HEADROOM = 1.1  # container overhead on top of maxrate * duration
DEFAULT_CAPTION_LANG = "en"
FINISHED_TTL_S = 24 * 3600  # recover() drops a finished encode nobody picked up after this long
DONE = "done.json"
GALLERY_MANIFEST = "gallery.json"  # the item manifest a gallery publishes beside its page (story 3.4)
MESSAGE_LIMIT = 300

MACHINE_FAULTS = (  # this build or host, not the media
    "cannot allocate memory",
    "unknown encoder",
    "no such filter",
    "failed to start transient scope",  # heavy's systemd-run could not start the scope
)
SIGNAL_EXITS = frozenset({129, 130, 131, 134, 137, 139, 143})  # HUP INT QUIT ABRT KILL SEGV TERM
_HEAVY_AUTO = object()  # heavy=<auto>: shutil.which("heavy"), else ~/.local/bin/heavy, else none
_ABS_PATH = re.compile(r"(?<![\w.>])/(?:[\w.@+~-]+/)*[\w.@+~-]+")
_SAFE_SUFFIX = re.compile(r"\.[a-z0-9]{1,8}")
_TOKEN_DIR = re.compile(r"[0-9a-f]{16,64}")


# --------------------------------------------------------------------------- errors


class MediaRejected(Exception):
    """The media is the problem (ffprobe/ffmpeg refuse it, no stream, a timeout): ``rejected``,
    never retried, because the same file would fail the same way on every delivery."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


class MediaTransient(Exception):
    """The machine is the problem (a tool is missing, a child was killed by a signal): nak."""


class NoSpace(MediaTransient):
    """A tool ran out of disk: answered ``insufficient_disk`` (failed, retryable), like the pre-encode check."""


class RunnerTimeout(Exception):
    """A subprocess outlived its timeout and was killed."""


class ToolNotFound(Exception):
    """The executable does not exist."""


# --------------------------------------------------------------------------- runner port


@dataclass(frozen=True)
class RunResult:
    returncode: int
    stdout: str = ""
    stderr: str = ""


class Runner(Protocol):
    def run(self, argv: Sequence[str], *, timeout: float, tick: Callable[[], None]) -> RunResult:
        """Run ``argv`` to completion, calling ``tick()`` at least every ``TICK_S`` seconds while it
        runs. Raises ``RunnerTimeout`` (child killed) or ``ToolNotFound``."""
        ...


class SubprocessRunner:
    """``Runner`` over ``subprocess.Popen``: a ``communicate(timeout=tick)`` loop, so progress goes
    out while ffmpeg works and a hung child is killed (with its process group) at the deadline.

    Every live child is tracked, so the service's stop path can end them (``kill_running``): an
    encode runs under ``heavy``, whose ``systemd-run --scope`` moves it OUT of the unit's cgroup, so
    systemd's SIGKILL at TimeoutStopSec would otherwise leave ffmpeg running with no deadline."""

    def __init__(self, tick_interval: float = TICK_S) -> None:
        self.tick_interval = tick_interval
        self._live: set[subprocess.Popen] = set()
        self._live_lock = threading.Lock()

    def running(self) -> int:
        """How many children are running now."""
        with self._live_lock:
            return sum(1 for proc in self._live if proc.poll() is None)

    def kill_running(self) -> int:
        """SIGKILL every running child's process group (the stop path). Returns how many. The
        ``run`` call waiting on each sees a signal exit (a transient answer: nak, redelivered)."""
        with self._live_lock:
            live = [proc for proc in self._live if proc.poll() is None]
        for proc in live:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except OSError:
                try:
                    proc.kill()
                except OSError:
                    pass
        return len(live)

    def run(self, argv: Sequence[str], *, timeout: float, tick: Callable[[], None]) -> RunResult:
        try:
            proc = subprocess.Popen(
                list(argv),
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                errors="replace",
                start_new_session=True,
            )
        except (FileNotFoundError, PermissionError, NotADirectoryError):
            raise ToolNotFound(Path(str(argv[0])).name) from None
        with self._live_lock:
            self._live.add(proc)
        deadline = time.monotonic() + timeout
        try:
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    self._kill(proc)
                    raise RunnerTimeout(Path(str(argv[0])).name)
                try:
                    out, err = proc.communicate(timeout=min(self.tick_interval, remaining))
                    return RunResult(proc.returncode, out or "", err or "")
                except subprocess.TimeoutExpired:
                    tick()
        except BaseException:
            if proc.poll() is None:
                self._kill(proc)
            raise
        finally:
            with self._live_lock:
                self._live.discard(proc)

    @staticmethod
    def _kill(proc: subprocess.Popen) -> None:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError, OSError):
            try:
                proc.kill()
            except OSError:
                pass
        try:
            proc.communicate(timeout=10)
        except Exception:  # a child that will not die is not ours to wait on
            pass


# --------------------------------------------------------------------------- outputs and workspace


@dataclass(frozen=True)
class Output:
    """One encoded object, addressed relative to the token (``<name>-<sha10>.mp4``, the page ``<name>``)."""

    path: str
    sha256: str
    bytes: int
    media_type: str
    content_type: str
    cache_control: str

    def entry(self) -> dict:
        """The fact's file entry."""
        return {"path": self.path, "sha256": self.sha256, "bytes": self.bytes, "media_type": self.media_type}


@dataclass(frozen=True)
class Encoded:
    """A finished encode: the media outputs, then the page last (the write order), and where they are."""

    outputs: tuple[Output, ...]
    out_dir: Path
    details: dict = field(default_factory=dict)

    def path_of(self, output: Output) -> Path:
        return self.out_dir / output.path


def hash_file(path: Path) -> tuple[str, int]:
    """``(sha256, length)`` of a file, read in 1 MiB chunks."""
    digest = hashlib.sha256()
    length = 0
    with path.open("rb") as handle:
        while chunk := handle.read(1 << 20):
            digest.update(chunk)
            length += len(chunk)
    return digest.hexdigest(), length


class Workspace:
    """``<work_root>/<idempotency_key>/`` with ``src/``, ``tmp/`` and ``out/``."""

    def __init__(self, root: Path) -> None:
        self.root = root
        self.src = root / "src"
        self.tmp = root / "tmp"
        self.out = root / "out"
        self.done = root / DONE
        self.done_part = root / f".{DONE}.part"

    def prepare(self) -> None:
        self.root.mkdir(parents=True, exist_ok=True)
        os.chmod(self.root, 0o700)
        for sub in (self.src, self.tmp, self.out):
            sub.mkdir(exist_ok=True)

    def source_path(self, index: int, path: str) -> Path:
        """Where the input ``files[index]`` lives: never derived from the client's path except for
        a safe lower-case extension (ffmpeg reads the container and the caption format from it)."""
        suffix = PurePosixPath(path).suffix.lower()
        return self.src / f"{index}{suffix if _SAFE_SUFFIX.fullmatch(suffix) else ''}"

    def finished(self) -> Encoded | None:
        """The finished encode this directory holds (``done.json`` and every output present with its
        recorded size and sha256), else None."""
        try:
            doc = json.loads(self.done.read_text("utf-8"))
            outputs = tuple(Output(**row) for row in doc["outputs"])
            if not outputs:
                return None
            for output in outputs:
                if hash_file(self.out / output.path) != (output.sha256, output.bytes):
                    return None
            return Encoded(outputs, self.out, dict(doc.get("details") or {}))
        except (OSError, ValueError, KeyError, TypeError):
            return None

    def write_done(self, outputs: Sequence[Output], details: dict) -> Encoded:
        """Seal the encode: ``done.json`` appears last, by rename, so it is all-or-nothing."""
        doc = {"version": 1, "outputs": [vars(o) for o in outputs], "details": details}
        tmp = self.done_part
        with tmp.open("w", encoding="utf-8") as handle:
            json.dump(doc, handle, sort_keys=True)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, self.done)
        return Encoded(tuple(outputs), self.out, dict(details))

    def discard_partial(self) -> None:
        """Drop everything but a finished encode (what a transient nak keeps for the resume)."""
        if self.finished() is not None:
            shutil.rmtree(self.src, ignore_errors=True)
            shutil.rmtree(self.tmp, ignore_errors=True)
        else:
            self.remove()

    def remove(self) -> None:
        shutil.rmtree(self.root, ignore_errors=True)


# --------------------------------------------------------------------------- probe / encode


def _ratio(text: str | None) -> float:
    try:
        n, d = (int(x) for x in (text or "").split(":"))
        return n / d if n > 0 and d > 0 else 1.0
    except ValueError:
        return 1.0


def _num(value: object) -> float:
    """A probe number; ffprobe prints ``N/A`` for what it does not know."""
    try:
        return float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return 0.0


def output_bytes_bound(info: dict, *, transcode: bool) -> int:
    """An upper bound on the encoded file for a probed source (DW-29). A remux copies the streams, so
    the output is the source's size. A transcode is capped by ``-maxrate`` plus the audio rate, so a
    low-bitrate source can grow to ``duration * (maxrate + audio)``: that, plus container headroom.
    An unknown duration cannot be bounded that way; it assumes twice the source."""
    size = int(info.get("bytes") or 0)
    if not transcode:
        return size
    duration = float(info.get("duration") or 0)
    if duration <= 0:
        return 2 * size
    bits_per_s = MAXRATE_MBIT * 1_000_000 + AUDIO_KBPS * 1000
    return int(duration * bits_per_s / 8 * SPACE_HEADROOM)


def needs_encode(info: dict) -> list[str]:
    if info.get("audio_only"):
        return [AUDIO_ONLY_REASON]
    why = []
    if info["vcodec"] != "h264":
        why.append(f"video codec {info['vcodec']}")
    if info["pix_fmt"] not in ("yuv420p", "yuvj420p"):
        why.append(f"pixel format {info['pix_fmt']}")
    if max(info["width"], info["height"]) > MAX_SIDE:
        why.append(f"{info['width']}x{info['height']} > {MAX_SIDE}")
    if info["kbps"] > MAX_KBPS:
        why.append(f"{info['kbps']} kbps")
    if info["acodec"] not in (None, "aac"):
        why.append(f"audio codec {info['acodec']}")
    if info["rotation"]:
        why.append("rotation flag")  # bake it in; metadata stripping would otherwise lose it
    if info["transfer"] in HDR_TRANSFERS:
        why.append(f"HDR ({info['transfer']})")
    if abs(info["sar"] - 1) > 0.01:
        why.append(f"non-square pixels (SAR {info['sar']})")
    return why


class _Job:
    """One build: the encoder's configuration, the workspace (its path is scrubbed from messages)
    and the progress callback, behind one ``run``."""

    def __init__(self, encoder: "VideoEncoder", ws: Workspace, tick: Callable[[], None]) -> None:
        self.encoder = encoder
        self.ws = ws
        self.tick = tick
        self._filters: dict[str, bool] = {}

    # -- subprocess

    def scrub(self, text: str) -> str:
        roots = {str(r) for p in (self.ws.root, self.encoder.work_root) for r in (p, os.path.abspath(p), Path(p).resolve())}
        for root in sorted(roots, key=len, reverse=True):
            text = text.replace(root, "<work>")
        text = _ABS_PATH.sub("<path>", text)
        return " ".join(text.split())[:MESSAGE_LIMIT]

    def run(self, argv: list[str], *, heavy: bool = False) -> RunResult:
        argv = list(argv)
        if argv[0] == "ffmpeg":
            argv = ["ffmpeg", "-nostdin", "-nostats", "-loglevel", "error", *argv[1:]]
        if heavy and self.encoder.heavy:
            argv = [self.encoder.heavy, *argv]  # CPU-hungry: yield to the agents ("Heavy jobs")
        tool = "ffmpeg" if "ffmpeg" in argv[:2] else Path(argv[0]).name
        try:
            result = self.encoder.runner.run(argv, timeout=self.encoder.timeout, tick=self.tick)
        except RunnerTimeout:
            raise MediaRejected(
                "media_timeout", f"{tool} did not finish within {int(self.encoder.timeout)} s"
            ) from None
        except ToolNotFound as missing:  # name the binary that is gone (heavy, not ffmpeg)
            raise MediaTransient(f"{missing} is not installed") from None
        if result.returncode != 0:
            stderr = (result.stderr or "") + (result.stdout if result.returncode > 0 else "")
            low = stderr.lower()
            if "no space left on device" in low:  # the machine, not the media
                raise NoSpace(f"{tool} ran out of disk")
            if any(m in low for m in MACHINE_FAULTS):
                raise MediaTransient(f"{tool} failed on this machine ({self.scrub(low.strip().splitlines()[-1])})")
            # Killed by a signal: negative from Popen, or a shell-style 128+n (OOM kill is 137). Only
            # those: ffmpeg >= 7 exits with its error code's low byte, so a refusal can be 183 or 254.
            if result.returncode < 0 or result.returncode in SIGNAL_EXITS:
                raise MediaTransient(f"{tool} was killed (exit {result.returncode})")
        if result.returncode > 0:
            tail = " | ".join((result.stderr or result.stdout or "").strip().splitlines()[-4:])
            raise MediaRejected(
                "media_rejected", self.scrub(f"{tool} refused the media (exit {result.returncode}): {tail}")
            )
        return result

    def has_filter(self, name: str) -> bool:
        if name not in self._filters:
            try:
                out = self.run(["ffmpeg", "-hide_banner", "-filters"]).stdout
            except MediaRejected:
                out = ""
            self._filters[name] = re.search(rf"^\s*\S+\s+{re.escape(name)}\s", out, re.M) is not None
        return self._filters[name]

    # -- ffprobe

    def probe(self, path: Path) -> dict:
        out = self.run(
            ["ffprobe", "-v", "error", "-print_format", "json", "-show_format", "-show_streams", str(path)]
        )
        try:
            return self._parse_probe(json.loads(out.stdout), path)
        except (ValueError, KeyError, TypeError, AttributeError, OverflowError):
            raise MediaRejected("media_rejected", "ffprobe could not read the media") from None

    @staticmethod
    def _parse_probe(data: dict, path: Path) -> dict:
        streams = data.get("streams", [])
        v = next(
            (s for s in streams if s.get("codec_type") == "video" and not s.get("disposition", {}).get("attached_pic")),
            None,
        )
        a = next((s for s in streams if s.get("codec_type") == "audio"), None)
        fmt = data.get("format", {})
        size = int(fmt.get("size") or path.stat().st_size)
        if not v:
            if not a:
                raise MediaRejected("media_rejected", "the file has no video or audio stream")
            return {
                "audio_only": True,
                "acodec": a.get("codec_name"),
                "aindex": a["index"],
                "duration": round(_num(fmt.get("duration")) or _num(a.get("duration")), 3),
                "kbps": int(_num(fmt.get("bit_rate")) / 1000),
                "bytes": size,
            }
        rotation = 0
        for sd in v.get("side_data_list", []) or []:
            if "rotation" in sd:
                rotation = int(float(sd["rotation"]))
        rotation = rotation or int(v.get("tags", {}).get("rotate", 0) or 0)
        dur = _num(fmt.get("duration")) or _num(v.get("duration"))
        sar = _ratio(v.get("sample_aspect_ratio"))
        w, h = int(v.get("width", 0)), int(v.get("height", 0))
        w = int(round(w * sar / 2)) * 2  # display size: anamorphic pixels squared up
        if rotation % 180:
            w, h = h, w
        if w <= 0 or h <= 0:
            raise MediaRejected("media_rejected", "the video stream has no picture size")
        return {
            "vcodec": v.get("codec_name"),
            "pix_fmt": v.get("pix_fmt"),
            "width": w,
            "height": h,
            "sar": round(sar, 4),
            "rotation": rotation,
            "transfer": v.get("color_transfer"),
            "acodec": a.get("codec_name") if a else None,
            "vindex": v["index"],
            "aindex": a["index"] if a else None,
            "duration": round(dur, 3),
            "kbps": int(_num(fmt.get("bit_rate")) / 1000),
            "bytes": size,
        }

    def image_size(self, path: Path) -> tuple[int, int]:
        out = self.run(
            ["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries", "stream=width,height",
             "-of", "csv=p=0", str(path)]
        )
        try:
            w, h = out.stdout.strip().split(",")[:2]
            width, height = int(w), int(h)
        except ValueError:
            raise MediaRejected("media_rejected", "the poster is not a readable image") from None
        if width <= 0 or height <= 0:
            raise MediaRejected("media_rejected", "the poster is not a readable image")
        return width, height

    # -- ffmpeg

    def encode(self, src: Path, dst: Path, info: dict, mode: str) -> dict:
        reasons = needs_encode(info)
        transcode = mode == "always" or (mode == "auto" and bool(reasons))
        maps = ["-map", f"0:{info['vindex']}"] + (["-map", f"0:{info['aindex']}"] if info["aindex"] is not None else [])
        common = [*maps, "-map_metadata", "-1", "-map_chapters", "-1", "-movflags", "+faststart", "-f", "mp4"]
        notes = []
        if mode == "never" and reasons:
            notes.append(f"encode never, but the source has {', '.join(reasons)}; browsers may struggle")
        if transcode:
            chain, colour = [], []
            if info["transfer"] in HDR_TRANSFERS:
                colour = ["-colorspace", "bt709", "-color_primaries", "bt709", "-color_trc", "bt709"]
                if self.has_filter("zscale"):  # tonemap to SDR bt709; a bare 8-bit encode looks washed out
                    chain.append(
                        "zscale=t=linear:npl=100,format=gbrpf32le,zscale=p=bt709,"
                        "tonemap=tonemap=hable:desat=0,zscale=t=bt709:m=bt709:r=tv"
                    )
                else:
                    notes.append("HDR source but ffmpeg lacks zscale: colours will look flat")
            chain.append("scale=w='trunc(iw*sar/2)*2':h='ih',setsar=1")  # square pixels first
            chain.append(
                f"scale=w='trunc(min(1,{MAX_SIDE}/max(iw,ih))*iw/2)*2':"
                f"h='trunc(min(1,{MAX_SIDE}/max(iw,ih))*ih/2)*2'"
            )
            chain.append("format=yuv420p")
            cmd = [
                "ffmpeg", "-y", "-i", str(src), "-vf", ",".join(chain),
                "-c:v", "libx264", "-preset", "medium", "-crf", "21", "-profile:v", "high",
                "-maxrate", f"{MAXRATE_MBIT}M", "-bufsize", f"{2 * MAXRATE_MBIT}M", *colour,  # SDR keeps its own tags
                "-c:a", "aac", "-b:a", f"{AUDIO_KBPS}k", "-ar", "48000", *common, str(dst),
            ]
        else:
            tag = ["-tag:v", "hvc1"] if info["vcodec"] == "hevc" else []  # Safari refuses hev1
            cmd = ["ffmpeg", "-y", "-i", str(src), "-c", "copy", *tag, *common, str(dst)]
        self.encoder.require_room(output_bytes_bound(info, transcode=transcode))
        self.run(cmd, heavy=transcode)
        out = {"mode": "transcoded" if transcode else "remuxed", "reasons": reasons}
        if notes:
            out["notes"] = notes
        return out

    def audiogram(self, src: Path, dst: Path, info: dict, title: str, background: Path | None) -> dict:
        """Audio-only source -> H.264/AAC MP4: still background, waveform band, progress bar, title."""
        W, H = AUDIOGRAM_SIZE
        if info["duration"] <= 0:
            raise MediaRejected("media_rejected", "the audio duration is unknown")
        dur = max(info["duration"], 0.1)
        self.encoder.require_room(output_bytes_bound(info, transcode=True))
        band = 190
        if background:
            inputs = ["-loop", "1", "-framerate", "30", "-i", str(background)]
            bg = (
                f"[1:v]scale={W}:{H}:force_original_aspect_ratio=increase,crop={W}:{H},setsar=1,"
                f"format=yuv420p[bg]"
            )
        else:
            inputs = ["-f", "lavfi", "-i", f"color=c=0x111827:s={W}x{H}:r=30"]
            bg = "[1:v]format=yuv420p[bg]"
        chain = [
            bg,
            f"[0:a]aformat=channel_layouts=mono,dynaudnorm=f=150:g=15,showwaves=s={W - 80}x{band - 40}:"
            f"mode=cline:rate=30:scale=sqrt:draw=full:colors=0xffffff,format=rgba[wave]",
            f"[bg]drawbox=x=0:y={H - band}:w={W}:h={band}:color=black@0.55:t=fill[bgb]",
            f"[bgb][wave]overlay=x=40:y={H - band + 14}:shortest=1[v0]",
        ]
        last = "v0"
        if title and AUDIOGRAM_FONT:
            tfile = self.ws.tmp / "title.txt"  # textfile= sidesteps drawtext's escaping rules entirely
            tfile.write_text(" ".join(title.split())[:70], encoding="utf-8")
            chain.append(
                f"[{last}]drawtext=fontfile={AUDIOGRAM_FONT}:textfile={tfile}:fontsize=40:"
                f"fontcolor=white:box=1:boxcolor=black@0.55:boxborderw=14:x=40:y=36[v1]"
            )
            last = "v1"
        # Progress bar: a bar slid in from the left by overlay's per-frame t (drawbox has no clock).
        chain.append(f"color=c=0x60a5fa:s={W}x8:r=30[bar]")
        chain.append(f"[{last}][bar]overlay=x='-w+w*t/{dur:.3f}':y={H - 8}:shortest=1,format=yuv420p[v]")
        self.run(
            [
                "ffmpeg", "-y", "-i", str(src), *inputs, "-filter_complex", ";".join(chain),
                "-map", "[v]", "-map", f"0:{info['aindex']}", "-t", f"{dur:.3f}",
                "-c:v", "libx264", "-preset", "medium", "-crf", "23", "-profile:v", "high", "-r", "30",
                "-pix_fmt", "yuv420p", "-color_range", "tv",  # a JPEG backdrop would otherwise leak yuvj420p
                "-c:a", "aac", "-b:a", f"{AUDIO_KBPS}k", "-ar", "48000",
                "-map_metadata", "-1", "-map_chapters", "-1", "-movflags", "+faststart", "-f", "mp4", str(dst),
            ],
            heavy=True,
        )
        return {"mode": "audiogram", "reasons": needs_encode(info), "background": "image" if background else "colour"}

    def make_poster(self, src: Path, dst: Path, at: float | None, duration: float, given: Path | None) -> None:
        if given:
            self.run(["ffmpeg", "-y", "-i", str(given), "-vf", "scale='min(1280,iw)':-2",
                      "-frames:v", "1", "-q:v", "3", str(dst)])
            return
        t = at if at is not None else (min(duration * 0.1, 3.0) if duration > 1 else 0)
        if duration > 0:
            t = min(t, max(duration - 0.1, 0))  # a seek past the last frame yields no image
        self.run(["ffmpeg", "-y", "-ss", f"{t:.3f}", "-i", str(src), "-frames:v", "1",
                  "-vf", "scale='min(1280,iw)':-2", "-q:v", "3", str(dst)])

    def make_captions(self, src: Path, dst: Path) -> None:
        if src.suffix.lower() == ".vtt":
            shutil.copyfile(src, dst)
        else:
            self.run(["ffmpeg", "-y", "-i", str(src), "-f", "webvtt", str(dst)])


# --------------------------------------------------------------------------- page

PAGE = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{title}</title>
<meta name="description" content="{desc}">
{robots}<link rel="canonical" href="{url}">
<link rel="icon" href="data:,">
<meta property="og:type" content="video.other">
<meta property="og:url" content="{url}">
<meta property="og:title" content="{title}">
<meta property="og:description" content="{desc}">
<meta property="og:image" content="{abs_poster}">
<meta property="og:image:secure_url" content="{abs_poster}">
<meta property="og:image:type" content="image/jpeg">
<meta property="og:image:width" content="{pw}">
<meta property="og:image:height" content="{ph}">
<meta property="og:image:alt" content="{title}">
<meta property="og:video" content="{abs_video}">
<meta property="og:video:secure_url" content="{abs_video}">
<meta property="og:video:type" content="video/mp4">
<meta property="og:video:width" content="{vw}">
<meta property="og:video:height" content="{vh}">
<meta name="twitter:card" content="summary_large_image">
<meta name="twitter:title" content="{title}">
<meta name="twitter:description" content="{desc}">
<meta name="twitter:image" content="{abs_poster}">
<style>
:root{{--bg:#f4f3ef;--fg:#1b1a18;--mute:#6a675f;--stage:#0d0d0c;color-scheme:light}}
@media (prefers-color-scheme:dark){{:root{{--bg:#121110;--fg:#ecebe6;--mute:#9a968d;--stage:#000;color-scheme:dark}}}}
*{{box-sizing:border-box}}
html,body{{margin:0;background:var(--bg);color:var(--fg)}}
body{{font:16px/1.55 ui-sans-serif,system-ui,-apple-system,"Segoe UI",sans-serif;min-height:100svh;
  display:flex;flex-direction:column;justify-content:center}}
main{{width:min(100%,1132px,calc(80svh*{vw}/{vh} + 32px));margin:0 auto;padding:24px 16px 40px}}
.stage{{background:var(--stage);border-radius:12px;overflow:hidden;aspect-ratio:{vw}/{vh};
  box-shadow:0 1px 2px rgb(0 0 0/.08),0 12px 40px rgb(0 0 0/.12)}}
video{{display:block;width:100%;height:100%;object-fit:contain;background:var(--stage)}}
h1{{font-size:clamp(19px,2.4vw,24px);line-height:1.25;margin:20px 0 6px;text-wrap:balance}}
p{{margin:0;color:var(--mute);max-width:68ch;text-wrap:pretty}}
</style>
</head>
<body>
<main>
<div class="stage"><video controls playsinline preload="metadata" poster="{poster}">
<source src="{video}" type="video/mp4">{track}
<a href="{video}">Download the video</a>
</video></div>
<h1>{title}</h1>{desc_p}
</main>
</body>
</html>
"""


def _quote(filename: str) -> str:
    return urllib.parse.quote(filename)


# The track label a viewer sees in the captions menu: the language's own English name for the
# common primary subtags, else the tag itself (a tag the table lacks still labels truthfully).
CAPTION_LANG_NAMES = {
    "ar": "Arabic", "bn": "Bengali", "cs": "Czech", "da": "Danish", "de": "German", "el": "Greek",
    "en": "English", "es": "Spanish", "fa": "Persian", "fi": "Finnish", "fr": "French", "he": "Hebrew",
    "hi": "Hindi", "hu": "Hungarian", "id": "Indonesian", "it": "Italian", "ja": "Japanese",
    "ko": "Korean", "nl": "Dutch", "no": "Norwegian", "pl": "Polish", "pt": "Portuguese",
    "ro": "Romanian", "ru": "Russian", "sv": "Swedish", "th": "Thai", "tr": "Turkish",
    "uk": "Ukrainian", "vi": "Vietnamese", "zh": "Chinese",
}


def caption_label(lang: str | None) -> str:
    """``en`` -> ``English``, ``pt-BR`` -> ``Portuguese (pt-BR)``, an unknown ``tlh`` -> ``tlh``."""
    tag = lang or DEFAULT_CAPTION_LANG
    primary = tag.split("-", 1)[0].lower()
    name = CAPTION_LANG_NAMES.get(primary)
    if name is None:
        return tag
    return name if "-" not in tag else f"{name} ({tag})"


def render_page(
    *,
    url: str,
    base: str,
    title: str,
    desc: str,
    video: str,
    poster: str,
    captions: str | None,
    vw: int,
    vh: int,
    pw: int,
    ph: int,
    indexable: bool,
    caption_lang: str | None = None,
) -> bytes:
    """The player page. ``video``/``poster``/``captions`` are filenames under the token: the
    ``og:``/``twitter:`` tags (what crawlers read) are absolute under ``base`` (``<video_base>/<token>/``),
    while the player's ``src``/``poster``/``<track>`` are the bare relative filenames, so the same
    bytes play from v.delo.sh, a local proof server or any static host."""
    e = html.escape
    track = (
        f'\n<track kind="captions" src="{e(_quote(captions))}" srclang="{e(caption_lang or DEFAULT_CAPTION_LANG)}" label="{e(caption_label(caption_lang))}" default>'
        if captions
        else ""
    )
    return PAGE.format(
        url=e(url),
        title=e(title),
        desc=e(desc or title),
        abs_video=e(base + _quote(video)),
        abs_poster=e(base + _quote(poster)),
        video=e(_quote(video)),
        poster=e(_quote(poster)),
        track=track,
        vw=vw,
        vh=vh,
        pw=pw,
        ph=ph,
        robots="" if indexable else '<meta name="robots" content="noindex">\n',
        desc_p=f"\n<p>{e(desc)}</p>" if desc else "",
    ).encode("utf-8")


GALLERY = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{title}</title>
<meta name="description" content="{desc}">
<meta name="robots" content="noindex">
<link rel="canonical" href="{url}">
<link rel="icon" href="data:,">
<meta property="og:type" content="website">
<meta property="og:url" content="{url}">
<meta property="og:title" content="{title}">
<meta property="og:description" content="{desc}">
<meta property="og:image" content="{poster}">
<meta property="og:image:secure_url" content="{poster}">
<meta property="og:image:type" content="image/jpeg">
<meta property="og:image:width" content="{pw}">
<meta property="og:image:height" content="{ph}">
<meta name="twitter:card" content="summary_large_image">
<style>
:root{{--bg:#f4f3ef;--card:#fffefb;--fg:#1b1a18;--mute:#6a675f;--line:#e2dfd7;--stage:#0d0d0c;
  --accent:#c2410c;--accent-fg:#fff;color-scheme:light}}
@media (prefers-color-scheme:dark){{:root{{--bg:#121110;--card:#1a1917;--fg:#ecebe6;--mute:#9a968d;
  --line:#2c2a26;--stage:#000;--accent:#fb923c;--accent-fg:#1a1205;color-scheme:dark}}}}
*{{box-sizing:border-box}}
html,body{{margin:0;background:var(--bg);color:var(--fg)}}
body{{font:15px/1.55 ui-sans-serif,system-ui,-apple-system,"Segoe UI",sans-serif}}
main{{max-width:1240px;margin:0 auto;padding:28px 16px 64px}}
header h1{{font-size:clamp(20px,2.6vw,26px);line-height:1.2;margin:0 0 6px;text-wrap:balance}}
header p{{margin:0 0 24px;color:var(--mute);max-width:72ch;text-wrap:pretty}}
.grid{{display:grid;gap:20px;grid-template-columns:repeat(auto-fill,minmax(min(100%,520px),1fr))}}
.card{{background:var(--card);border:1px solid var(--line);border-radius:14px;overflow:hidden;
  display:flex;flex-direction:column}}
.card.picked{{outline:2px solid var(--accent);outline-offset:-1px}}
.stage{{background:var(--stage);aspect-ratio:var(--ar)}}
video{{display:block;width:100%;height:100%;object-fit:contain;background:var(--stage)}}
.body{{padding:14px 16px 16px;display:flex;flex-direction:column;gap:6px;flex:1}}
.head{{display:flex;align-items:baseline;gap:10px}}
.letter{{flex:none;font:600 13px/1 ui-monospace,SFMono-Regular,Menlo,monospace;background:var(--fg);color:var(--bg);
  border-radius:6px;padding:5px 7px}}
h2{{font-size:16px;line-height:1.3;margin:0}}
.notes{{margin:0;color:var(--mute);font-size:14px;text-wrap:pretty}}
.meta{{color:var(--mute);font:12px/1.6 ui-monospace,SFMono-Regular,Menlo,monospace}}
.actions{{display:flex;gap:8px;margin-top:auto;padding-top:8px;flex-wrap:wrap}}
button,a.btn{{font:inherit;font-size:14px;border-radius:8px;padding:8px 14px;cursor:pointer;text-decoration:none;
  border:1px solid var(--line);background:transparent;color:var(--fg);min-height:40px;display:inline-flex;align-items:center}}
button.pick{{background:var(--accent);color:var(--accent-fg);border-color:var(--accent);font-weight:600}}
button:focus-visible,a.btn:focus-visible{{outline:2px solid var(--accent);outline-offset:2px}}
#toast{{position:fixed;left:50%;bottom:20px;transform:translateX(-50%);background:var(--fg);color:var(--bg);
  padding:10px 16px;border-radius:10px;font-size:14px;max-width:calc(100% - 32px);opacity:0;transition:opacity .2s;
  pointer-events:none}}
#toast.on{{opacity:1}}
textarea{{position:fixed;left:-9999px}}
</style>
</head>
<body>
<main>
<header><h1>{title}</h1>{desc_p}</header>
<div class="grid">
{cards}
</div>
</main>
<div id="toast" role="status" aria-live="polite"></div>
<script>
const toast = (msg) => {{ const t = document.getElementById("toast"); t.textContent = msg; t.classList.add("on");
  clearTimeout(t._h); t._h = setTimeout(() => t.classList.remove("on"), 2600); }};
async function copy(text) {{
  try {{ await navigator.clipboard.writeText(text); return true; }} catch (e) {{
    const ta = document.createElement("textarea"); ta.value = text; document.body.appendChild(ta); ta.select();
    let ok = false; try {{ ok = document.execCommand("copy"); }} catch (e2) {{}} ta.remove(); return ok; }}
}}
document.querySelectorAll("button.pick").forEach((b) => b.addEventListener("click", async () => {{
  document.querySelectorAll(".card").forEach((c) => c.classList.remove("picked"));
  b.closest(".card").classList.add("picked");
  const ok = await copy(b.dataset.msg);
  toast(ok ? "Copied: paste it back to the agent" : b.dataset.msg);
}}));
document.querySelectorAll("video").forEach((v) => v.addEventListener("play", () =>
  document.querySelectorAll("video").forEach((o) => {{ if (o !== v) o.pause(); }})));
</script>
</body>
</html>
"""


def _duration_text(seconds: float) -> str:
    minutes, rest = divmod(int(round(seconds)), 60)
    return f"{minutes}:{rest:02d}"


def render_gallery(*, url: str, title: str, desc: str, items: Sequence[dict]) -> bytes:
    """The gallery page. ``items`` are the manifest rows plus ``id`` (the card's anchor) and
    ``poster_size``. The player's ``src``/``poster``/Download are the bare relative filenames (same
    bytes play from v.delo.sh, a local proof server or any static host), while the ``og:`` tags and
    each Pick message carry absolute URLs. No clock is read: the same inputs give the same bytes."""
    e = html.escape
    cards = []
    for it in items:
        w, h = it["width"], it["height"]
        msg = f"Pick {it['letter']}: {it['label']} ({it['video_url']})"
        notes = f'\n<p class="notes">{e(it["notes"])}</p>' if it.get("notes") else ""
        meta = f"{_duration_text(it['duration'])} \u00b7 {w}\u00d7{h} \u00b7 {it['bytes'] / 1e6:.1f} MB"
        cards.append(
            f'<article class="card" id="{e(it["id"])}" style="--ar:{w}/{h}">'
            f'<div class="stage"><video controls playsinline preload="none" poster="{e(_quote(it["poster"]))}">'
            f'<source src="{e(_quote(it["video"]))}" type="video/mp4"></video></div>'
            f'<div class="body"><div class="head"><span class="letter">{e(it["letter"])}</span>'
            f'<h2>{e(it["label"])}</h2></div>{notes}<div class="meta">{e(meta)}</div>'
            f'<div class="actions"><button class="pick" type="button" data-msg="{e(msg)}">Pick {e(it["letter"])}</button>'
            f'<a class="btn" href="{e(_quote(it["video"]))}" download>Download</a></div></div></article>'
        )
    first = items[0]
    return GALLERY.format(
        url=e(url),
        title=e(title),
        desc=e(desc or f"{len(items)} versions to choose from"),
        desc_p=f"\n<p>{e(desc)}</p>" if desc
        else f"\n<p>{len(items)} versions. Play them, then press Pick to copy your choice.</p>",
        poster=e(first["poster_url"]),
        pw=first["poster_size"][0],
        ph=first["poster_size"][1],
        cards="\n".join(cards),
    ).encode("utf-8")


@dataclass(frozen=True)
class _Clip:
    """One encoded source: the staged mp4 and poster still in scratch, the probe of the result, how it was made."""

    staged: Path
    poster: Path
    final: dict
    details: dict
    poster_size: tuple[int, int]


def _adopt(ws: Workspace, outputs: list[Output], tmp: Path, prefix: str, ext: str, media_type: str) -> Output:
    """Move a scratch file into ``out/`` under its content-hashed name ``<prefix><sha10>.<ext>``."""
    digest, size = hash_file(tmp)
    filename = f"{prefix}{digest[:10]}.{ext}"
    os.replace(tmp, ws.out / filename)
    output = Output(filename, digest, size, media_type, media_type, IMMUTABLE)
    outputs.append(output)
    return output


def _write_file(ws: Workspace, path: str, data: bytes, media_type: str, content_type: str) -> Output:
    """A mutable output (``PAGE_CACHE``): written verbatim to ``out/<path>``."""
    (ws.out / path).write_bytes(data)
    return Output(path, hashlib.sha256(data).hexdigest(), len(data), media_type, content_type, PAGE_CACHE)


def _write_page(ws: Workspace, name: str, page: bytes) -> Output:
    return _write_file(ws, name, page, "text/html", "text/html; charset=utf-8")


# --------------------------------------------------------------------------- encoder


def _find_heavy() -> str | None:
    found = shutil.which("heavy")
    if found:
        return found
    fallback = Path(os.path.expanduser("~/.local/bin/heavy"))
    return str(fallback) if fallback.is_file() else None


def _disk_free(path: Path) -> int:
    return shutil.disk_usage(path).free


class VideoEncoder:
    """Turns a validated ``kind: video`` command's staged inputs into the published objects."""

    def __init__(
        self,
        work_root: str | os.PathLike,
        *,
        runner: Runner | None = None,
        heavy: object = _HEAVY_AUTO,
        reserve_bytes: int = RESERVE_BYTES,
        free_bytes: Callable[[Path], int] = _disk_free,
        timeout: float = DEFAULT_TIMEOUT_S,
        clock: Callable[[], float] = time.time,
        finished_ttl: float = FINISHED_TTL_S,
    ) -> None:
        self.work_root = Path(work_root)
        self.runner: Runner = runner if runner is not None else SubprocessRunner()
        self.heavy: str | None = _find_heavy() if heavy is _HEAVY_AUTO else (str(heavy) if heavy else None)
        self.reserve_bytes = int(reserve_bytes)
        self.free_bytes = free_bytes
        self.timeout = float(timeout)
        self.clock = clock
        self.finished_ttl = float(finished_ttl)

    # -- workspaces

    def workspace(self, key: str) -> Workspace:
        return Workspace(self.work_root / key)

    def has_space(self, bytes_total: int) -> bool:
        """The early check, before anything is fetched: room for the staged inputs and a same-size working
        copy, plus the reserve. It cannot see the output, which can be larger than the input for a
        low-bitrate source; ``require_room`` checks that once the probe knows the duration."""
        self.work_root.mkdir(parents=True, exist_ok=True)
        return self.free_bytes(self.work_root) >= 2 * int(bytes_total) + self.reserve_bytes

    def require_room(self, output_bytes: int) -> None:
        """The honest half of the disk check (DW-29): after the probe, with the staged inputs already on
        disk, the free space must hold the encode's output bound plus the reserve. Raises ``NoSpace``,
        which the pipeline answers ``insufficient_disk`` (failed, retryable, workspace removed), the
        same answer an ENOSPC mid-encode gets."""
        if self.free_bytes(self.work_root) < int(output_bytes) + self.reserve_bytes:
            raise NoSpace("not enough free disk for the encoded output")

    def recover(self) -> None:
        """Startup sweep: first end any encoder child a previous run left behind (``kill_orphans``),
        then: a directory without ``done.json`` is a crash leftover; a finished one is kept for the
        resume, and dropped once it is older than ``finished_ttl``."""
        if not self.work_root.is_dir():
            return
        self.kill_orphans()
        now = self.clock()
        for entry in self.work_root.iterdir():
            try:
                if not entry.is_dir():
                    continue
                ws = Workspace(entry)
                if ws.finished() is None:
                    ws.remove()
                elif now - ws.done.stat().st_mtime > self.finished_ttl:
                    ws.remove()
            except OSError as exc:
                log.warning("work dir sweep skipped an entry (%s)", type(exc).__name__)

    def kill_orphans(self) -> int:
        """SIGKILL every process of this user whose command line names a path under the work root:
        an ffmpeg a SIGKILLed service left in its ``heavy`` scope (outside the unit's cgroup, so
        systemd never killed it), still writing into a work dir this sweep is about to delete and
        competing with the redelivered command's encode. Linux ``/proc`` only; elsewhere a no-op.
        Returns how many were killed."""
        proc_root = Path("/proc")
        if not proc_root.is_dir():
            return 0
        roots = {
            str(r).rstrip("/") + "/"
            for r in (self.work_root, os.path.abspath(self.work_root), self.work_root.resolve())
        }
        me, uid = os.getpid(), os.getuid()
        killed = 0
        for entry in proc_root.iterdir():
            if not entry.name.isdigit() or int(entry.name) == me:
                continue
            try:
                if entry.stat().st_uid != uid:
                    continue
                args = (entry / "cmdline").read_bytes().decode("utf-8", "replace").split("\0")
            except OSError:
                continue
            if not any(root in arg for arg in args for root in roots):
                continue
            try:
                os.kill(int(entry.name), signal.SIGKILL)
                killed += 1
            except OSError:
                pass
        if killed:
            log.warning("killed %d encoder process(es) a previous run left in the work dir", killed)
        return killed

    # -- build

    def _encode_source(
        self,
        job: "_Job",
        src: Path,
        tmp: Path,
        *,
        encode: str,
        title: str,
        given: Path | None,
        poster_at: float | None,
    ) -> "_Clip":
        """One source through the per-clip steps both kinds share: probe, ``audiogram`` for audio-only
        or ``encode``, probe the result (a file with no video stream is refused), then the poster at
        the default time and its size. Scratch files are ``<tmp>/video.mp4`` and ``<tmp>/poster.jpg``."""
        info = job.probe(src)
        staged = tmp / "video.mp4"
        if info.get("audio_only"):
            # The poster image is the audiogram's backdrop; the thumbnail is then a frame of the
            # finished audiogram (waveform and title included), not the bare image.
            details = job.audiogram(src, staged, info, title, given)
            given = None
            poster_at = poster_at if poster_at is not None else info["duration"] * 0.4
        else:
            details = job.encode(src, staged, info, encode)
        final = job.probe(staged)
        if final.get("audio_only"):
            raise MediaRejected("media_rejected", "the encoded file has no video stream")
        poster_tmp = tmp / "poster.jpg"
        job.make_poster(staged, poster_tmp, poster_at, final["duration"], given)
        return _Clip(staged, poster_tmp, final, details, job.image_size(poster_tmp))

    def build(
        self,
        view: CommandView,
        ws: Workspace,
        tick: Callable[[], None],
        video_base: str = DEFAULT_VIDEO_BASE,
    ) -> Encoded:
        """Probe, encode, poster, captions and page for ``view`` from the files already
        materialized under ``ws.src``. Raises ``MediaRejected`` / ``MediaTransient``."""
        job = _Job(self, ws, tick)
        opts = view.video or {}
        paths = {spec.path: ws.source_path(i, spec.path) for i, spec in enumerate(view.files)}
        by_ref = {spec.ref: paths[spec.path] for spec in view.files if spec.ref}
        src = paths[view.entry]
        poster_opt = opts.get("poster") or {}
        given = by_ref.get(poster_opt.get("ref"))
        captions_src = by_ref.get((opts.get("captions") or {}).get("ref"))
        title = view.title or view.name
        name = view.name

        clip = self._encode_source(
            job, src, ws.tmp,
            encode=opts.get("encode", "auto"),
            title=title if opts.get("burn_title") else "",
            given=given,
            poster_at=poster_opt.get("at_seconds"),
        )
        staged, poster_tmp, final, details = clip.staged, clip.poster, clip.final, clip.details
        pw, ph = clip.poster_size

        outputs: list[Output] = []

        def adopt(tmp: Path, ext: str, media_type: str) -> Output:
            return _adopt(ws, outputs, tmp, f"{name}-", ext, media_type)

        mp4 = adopt(staged, "mp4", "video/mp4")
        jpg = adopt(poster_tmp, "jpg", "image/jpeg")
        vtt = None
        if captions_src is not None:
            vtt_tmp = ws.tmp / "captions.vtt"
            job.make_captions(captions_src, vtt_tmp)
            vtt = adopt(vtt_tmp, "vtt", "text/vtt")

        page = render_page(
            url=contract.entry_url(contract.DEFAULT_PUBLIC_BASE, view, video_base) or "",
            base=f"{video_base.rstrip('/')}/{view.prefix}",
            title=title,
            desc=(opts.get("description") or "").strip(),
            video=mp4.path,
            poster=jpg.path,
            captions=vtt.path if vtt else None,
            vw=final["width"],
            vh=final["height"],
            pw=pw,
            ph=ph,
            indexable=bool(opts.get("indexable", False)),
            caption_lang=(opts.get("captions") or {}).get("lang"),
        )
        outputs.append(_write_page(ws, name, page))
        details = {
            **details,
            "width": final["width"],
            "height": final["height"],
            "duration": final["duration"],
            "bytes": mp4.bytes,
            "token": opts.get("token"),  # the page names this token's URL: a resume checks it
        }
        return ws.write_done(outputs, details)

    def build_gallery(
        self,
        view: CommandView,
        ws: Workspace,
        tick: Callable[[], None],
        video_base: str = DEFAULT_VIDEO_BASE,
    ) -> Encoded:
        """Every item of a ``kind: gallery`` command through the per-clip steps, then ONE page and a
        ``gallery.json`` item manifest, all under the command's one token. Each item works in
        ``tmp/<i>/`` and is stored as ``<name>-<letter>-<sha10>.mp4`` / ``.jpg``. Raises
        ``MediaRejected`` / ``MediaTransient``."""
        job = _Job(self, ws, tick)
        opts = view.video or {}
        specs = {spec.path: (i, spec) for i, spec in enumerate(view.files)}
        name = view.name
        base = f"{video_base.rstrip('/')}/{view.prefix}"
        url = contract.entry_url(contract.DEFAULT_PUBLIC_BASE, view, video_base) or ""
        title = view.title or name
        outputs: list[Output] = []
        cards: list[dict] = []
        details_items: list[dict] = []

        for index, item in enumerate(view.items or ()):
            tick()
            letter = chr(ord("a") + index)
            at, spec = specs[item["path"]]
            scratch = ws.tmp / str(index)
            scratch.mkdir(parents=True, exist_ok=True)
            try:
                clip = self._encode_source(
                    job, ws.source_path(at, spec.path), scratch,
                    encode=opts.get("encode", "auto"), title="", given=None, poster_at=None,
                )
            except MediaRejected as media:  # say which take was refused (the message is already path-free)
                raise MediaRejected(media.code, f"item {letter.upper()}: {media.message}"[:MESSAGE_LIMIT]) from None
            prefix = f"{name}-{letter}-"
            mp4 = _adopt(ws, outputs, clip.staged, prefix, "mp4", "video/mp4")
            jpg = _adopt(ws, outputs, clip.poster, prefix, "jpg", "image/jpeg")
            pw, ph = clip.poster_size
            cards.append(
                {
                    "letter": letter.upper(),
                    "id": letter,
                    "label": item["label"],
                    "notes": item.get("notes") or "",
                    "video": mp4.path,
                    "poster": jpg.path,
                    "video_url": base + _quote(mp4.path),
                    "poster_url": base + _quote(jpg.path),
                    "sha256": mp4.sha256,
                    "bytes": mp4.bytes,
                    "duration": clip.final["duration"],
                    "width": clip.final["width"],
                    "height": clip.final["height"],
                    "source_path": spec.path,
                    "source_sha256": spec.sha256,
                    "poster_size": (pw, ph),
                }
            )
            details_items.append({"letter": letter.upper(), **clip.details})

        desc = (opts.get("description") or "").strip()
        manifest = {
            "gallery": name,
            "title": title,
            "url": url,
            "items": [
                {k: v for k, v in card.items() if k not in ("id", "poster_size")} for card in cards
            ],
        }
        manifest_bytes = json.dumps(manifest, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
        outputs.append(_write_file(ws, GALLERY_MANIFEST, manifest_bytes, "application/json", "application/json"))
        outputs.append(
            _write_page(ws, name, render_gallery(url=url, title=title, desc=desc, items=cards))
        )
        return ws.write_done(outputs, {"mode": "gallery", "items": details_items, "token": opts.get("token")})


# --------------------------------------------------------------------------- local sink


class LocalVideoSink:
    """``VideoSink`` over a directory: ``<root>/<token>/<path>``. What story 3.2 ships (R2 is 3.3):
    the live proof serves this directory over http, and tests read it back."""

    def __init__(self, root: str | os.PathLike) -> None:
        self.root = Path(root)

    def _path(self, key: str) -> Path:
        parts = key.split("/")
        if not key or key.startswith("/") or any(p in ("", ".", "..") or p.startswith(".") for p in parts):
            raise ValueError("an unsafe sink key")
        return self.root.joinpath(*parts)

    def put_file(self, key: str, path: Path, content_type: str, cache_control: str, sha256: str) -> None:
        target = self._path(key)
        target.parent.mkdir(parents=True, exist_ok=True)
        part = target.with_name(f".{target.name}.part")
        shutil.copyfile(path, part)
        os.replace(part, target)

    def list_keys(self, prefix: str) -> list[str]:
        directory = prefix.rpartition("/")[0]
        if ".." in directory.split("/"):
            return []
        base = self.root.joinpath(*directory.split("/")) if directory else self.root
        if not base.is_dir():
            return []
        found = []
        for path in base.rglob("*"):
            if path.is_file() and not path.name.startswith("."):
                key = path.relative_to(self.root).as_posix()
                if key.startswith(prefix):
                    found.append(key)
        return sorted(found)

    def delete(self, key: str) -> None:
        target = self._path(key)
        target.unlink(missing_ok=True)
        parent = target.parent
        while parent != self.root:
            try:
                parent.rmdir()
            except OSError:
                break
            parent = parent.parent

    def find_token(self, name: str) -> str | None:
        """The token directory that holds a page called ``name``; the newest when several do."""
        found: list[tuple[float, str]] = []
        try:
            entries = list(self.root.iterdir())
        except OSError:
            return None
        for entry in entries:
            if not entry.is_dir() or not _TOKEN_DIR.fullmatch(entry.name):
                continue
            try:
                page = entry / name
                if page.is_file():
                    found.append((page.stat().st_mtime, entry.name))
            except OSError:
                continue
        return max(found)[1] if found else None

    def find_tokens(self, name: str) -> list[str]:
        """Every token directory that holds a page called ``name``, oldest first."""
        found: list[tuple[float, str]] = []
        try:
            entries = list(self.root.iterdir())
        except OSError:
            return []
        for entry in entries:
            if not entry.is_dir() or not _TOKEN_DIR.fullmatch(entry.name):
                continue
            try:
                page = entry / name
                if page.is_file():
                    found.append((page.stat().st_mtime, entry.name))
            except OSError:
                continue
        return [token for _, token in sorted(found)]

    def sha256(self, key: str) -> str | None:
        try:
            target = self._path(key)
            return hash_file(target)[0] if target.is_file() else None
        except (OSError, ValueError):
            return None
