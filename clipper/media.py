"""Thin, honest wrappers around ffmpeg / ffprobe.

We shell out directly rather than using a wrapper library so that when a cut
fails we can show the exact command and ffmpeg's own stderr. Silent failures
in a rendering pipeline are expensive to debug.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Optional, Sequence

from .errors import MediaError


def _tool_path(env_var: str, name: str) -> Optional[str]:
    override = os.environ.get(env_var)
    if override:
        return override if Path(override).exists() or shutil.which(override) else None
    return shutil.which(name)


def ffmpeg_path() -> Optional[str]:
    return _tool_path("FFMPEG_BIN", "ffmpeg")


def ffprobe_path() -> Optional[str]:
    return _tool_path("FFPROBE_BIN", "ffprobe")


def require_ffmpeg() -> tuple[str, str]:
    """Return (ffmpeg, ffprobe) paths or raise with install instructions."""
    ff, fp = ffmpeg_path(), ffprobe_path()
    missing = [n for n, p in (("ffmpeg", ff), ("ffprobe", fp)) if not p]
    if missing:
        raise MediaError(
            f"{' and '.join(missing)} not found on PATH.\n"
            "  This project cannot cut video without it. Install one of:\n"
            "    Windows: winget install Gyan.FFmpeg   (then restart the shell)\n"
            "    macOS:   brew install ffmpeg\n"
            "    Debian:  sudo apt install ffmpeg\n"
            "  Or set FFMPEG_BIN / FFPROBE_BIN to the executables."
        )
    return ff, fp  # type: ignore[return-value]


# ffmpeg tags each log line with the address of the internal context that
# emitted it: `[mov,mp4,m4a,3gp,3g2,mj2 @ 000001c42c1ff780] moov atom not
# found`. The address is a raw pointer -- it changes every process, carries no
# diagnostic value, and the useful part (which demuxer complained) is the tag
# beside it, which is kept.
#
# It is dropped because it made the SAME failure render as different bytes on
# every page load. The dashboard shows this text, so a fragment swap and a full
# page load of one broken clip disagreed byte-for-byte, which is what
# `tests/test_dashboard.py` compares to prove the two paths cannot drift. That
# check is worth keeping strict, so the nondeterminism is removed at the source
# rather than masked in the assertion.
_CONTEXT_POINTER_RE = re.compile(r" @ 0x[0-9a-fA-F]+| @ [0-9a-fA-F]{8,16}(?=\])")


def _strip_context_pointers(text: str) -> str:
    """Drop ffmpeg's per-process context addresses from log output."""
    return _CONTEXT_POINTER_RE.sub("", text)


def run(
    cmd: Sequence[str], *, timeout: int = 3600, cwd: Optional[Path] = None
) -> subprocess.CompletedProcess:
    """Run a command, raising MediaError with full stderr on failure.

    `cwd` matters for the subtitles filter: libass filter arguments need
    Windows drive colons and backslashes escaped, which is fiddly and
    error-prone. Running from the subtitle file's own directory lets us pass a
    bare filename and sidestep escaping entirely.
    """
    try:
        proc = subprocess.run(
            list(cmd),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            cwd=str(cwd) if cwd else None,
        )
    except FileNotFoundError as exc:
        raise MediaError(f"Executable not found: {cmd[0]}") from exc
    except subprocess.TimeoutExpired as exc:
        raise MediaError(f"Timed out after {timeout}s: {' '.join(cmd)}") from exc

    if proc.returncode != 0:
        _raise_failed(cmd, proc.returncode, proc.stderr or "")
    return proc


def _raise_failed(cmd: Sequence[str], returncode: int, stderr: str) -> None:
    """The one place a failed ffmpeg/ffprobe becomes a MediaError.

    Shared by `run` and `run_with_progress` so a failure reads identically
    whichever one was used -- including the pointer stripping, without which
    the same failure produces different text on every invocation.
    """
    tail = "\n".join(_strip_context_pointers(stderr.strip()).splitlines()[-20:])
    raise MediaError(
        f"Command failed (exit {returncode}):\n"
        f"  {' '.join(cmd)}\n"
        f"--- ffmpeg stderr (last 20 lines) ---\n{tail}"
    )


# `-progress pipe:1` makes ffmpeg write machine-readable progress to STDOUT,
# which is free here because output always goes to a file. `-nostats` drops the
# human progress line it would otherwise scribble into stderr, so the stderr we
# capture stays the error log it is meant to be.
_PROGRESS_FLAGS = ("-progress", "pipe:1", "-nostats")


def run_with_progress(
    cmd: Sequence[str],
    *,
    total_seconds: float,
    on_progress: Optional[Callable[[int], None]],
    timeout: int = 3600,
    cwd: Optional[Path] = None,
) -> None:
    """Run ffmpeg, reporting integer percent complete as it encodes.

    Deliberately NOT folded into `run`. Every ffprobe call and every existing
    error path goes through `run`, and its `subprocess.run(capture_output=True)`
    is what guarantees stderr arrives whole -- so this takes the Popen risk on
    the single caller that benefits (the encode) instead of imposing it on all
    of them. With no callback it simply delegates to `run`.

    stdout and stderr are drained CONCURRENTLY, on separate threads. Reading
    one to completion before the other is the classic pipe deadlock: ffmpeg
    blocks writing to a full stderr buffer while we sit waiting on stdout, and
    the render hangs forever with no output and no error.

    `on_progress` is best-effort and observational -- anything it raises is
    swallowed, because a listener must never kill an encode that is mid-write.
    """
    if on_progress is None or total_seconds <= 0:
        run(cmd, timeout=timeout, cwd=cwd)
        return

    full = [cmd[0], *_PROGRESS_FLAGS, *cmd[1:]]
    proc = subprocess.Popen(
        full,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
        cwd=str(cwd) if cwd else None,
    )

    err_parts: list[str] = []

    def drain_err() -> None:
        assert proc.stderr is not None
        for line in proc.stderr:
            err_parts.append(line)

    err_thread = threading.Thread(target=drain_err, daemon=True)
    err_thread.start()

    last_pct = -1
    try:
        assert proc.stdout is not None
        for line in proc.stdout:
            key, _, value = line.strip().partition("=")
            # `out_time_us` is microseconds and is the reliable field.
            # `out_time_ms` is ALSO microseconds in most builds despite its
            # name, so it is read only as a fallback and treated the same way.
            if key not in ("out_time_us", "out_time_ms"):
                continue
            try:
                elapsed = int(value) / 1_000_000.0
            except ValueError:
                continue  # "N/A" before the first frame lands
            # Capped below 100: the encode is not finished until the process
            # exits, and showing 100% while it is still muxing reads as a hang.
            pct = max(0, min(99, int(elapsed * 100.0 / total_seconds)))
            if pct != last_pct:
                last_pct = pct
                try:
                    on_progress(pct)
                except Exception:  # noqa: BLE001 - a listener never kills an encode
                    pass
    finally:
        try:
            proc.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            proc.kill()
            raise MediaError(f"Timed out after {timeout}s: {' '.join(cmd)}")
        err_thread.join(timeout=5)

    if proc.returncode != 0:
        # `cmd`, not `full`: the reported command is the one worth re-running
        # by hand, and the progress plumbing is not part of it.
        _raise_failed(cmd, proc.returncode, "".join(err_parts))


@dataclass
class MediaInfo:
    path: Path
    duration: float
    width: int
    height: int
    fps: float
    has_video: bool
    has_audio: bool
    video_codec: Optional[str] = None
    audio_codec: Optional[str] = None
    audio_sample_rate: Optional[int] = None
    bitrate: Optional[int] = None

    @property
    def aspect(self) -> float:
        return self.width / self.height if self.height else 0.0

    def summary(self) -> str:
        if not self.has_video:
            return f"{self.path.name}: audio-only, {self.duration:.1f}s"
        return (
            f"{self.path.name}: {self.width}x{self.height} @ {self.fps:.2f}fps, "
            f"{self.duration:.1f}s, audio={'yes' if self.has_audio else 'NO'}"
        )


def _parse_fraction(value: str) -> float:
    try:
        if "/" in value:
            num, den = value.split("/", 1)
            d = float(den)
            return float(num) / d if d else 0.0
        return float(value)
    except (ValueError, ZeroDivisionError):
        return 0.0


def probe(path: Path) -> MediaInfo:
    """Read stream metadata, or raise MediaError explaining what is wrong."""
    _, fp = require_ffmpeg()
    path = Path(path)
    if not path.is_file():
        raise MediaError(f"Source file does not exist: {path}")

    cmd = [fp, "-v", "error", "-print_format", "json", "-show_format", "-show_streams", str(path)]
    try:
        proc = run(cmd, timeout=120)
    except MediaError as exc:
        raise MediaError(
            f"ffprobe could not read '{path.name}'. The file is likely corrupt "
            f"or not a media file.\n{exc}"
        ) from exc

    try:
        data = json.loads(proc.stdout)
    except json.JSONDecodeError as exc:
        raise MediaError(f"ffprobe returned unparseable output for '{path.name}'") from exc

    streams = data.get("streams", [])
    fmt = data.get("format", {})
    video = next((s for s in streams if s.get("codec_type") == "video"), None)
    audio = next((s for s in streams if s.get("codec_type") == "audio"), None)

    duration = 0.0
    for source in (fmt.get("duration"), (video or {}).get("duration"), (audio or {}).get("duration")):
        try:
            duration = float(source)
            if duration > 0:
                break
        except (TypeError, ValueError):
            continue

    if duration <= 0:
        raise MediaError(
            f"'{path.name}' reports zero/unknown duration. The file may be "
            f"truncated or still downloading."
        )

    fps = 0.0
    if video:
        fps = _parse_fraction(video.get("avg_frame_rate") or "0") or _parse_fraction(
            video.get("r_frame_rate") or "0"
        )

    try:
        bitrate = int(fmt.get("bit_rate")) if fmt.get("bit_rate") else None
    except (TypeError, ValueError):
        bitrate = None

    try:
        sample_rate = int(audio["sample_rate"]) if audio and audio.get("sample_rate") else None
    except (TypeError, ValueError):
        sample_rate = None

    return MediaInfo(
        path=path,
        duration=duration,
        width=int(video.get("width", 0)) if video else 0,
        height=int(video.get("height", 0)) if video else 0,
        fps=fps,
        has_video=video is not None,
        has_audio=audio is not None,
        video_codec=(video or {}).get("codec_name"),
        audio_codec=(audio or {}).get("codec_name"),
        audio_sample_rate=sample_rate,
        bitrate=bitrate,
    )


def extract_audio_pcm(path: Path, dest: Path, sample_rate: int = 16000) -> Path:
    """Decode to mono 16-bit PCM WAV for analysis (and whisper input)."""
    ff, _ = require_ffmpeg()
    dest.parent.mkdir(parents=True, exist_ok=True)
    run([
        ff, "-hide_banner", "-nostdin", "-y",
        "-i", str(path),
        "-vn", "-ac", "1", "-ar", str(sample_rate),
        "-acodec", "pcm_s16le",
        str(dest),
    ])
    return dest


def cut_preview(source: Path, start: float, duration: float, dest: Path) -> Path:
    """Fast, re-encoded preview cut. Not the final render.

    Seeks before -i for speed but re-encodes so the cut is frame-accurate at
    the requested start; stream-copy would snap to the nearest keyframe and
    silently shift timings, which matters when the brief fixes duration.
    """
    ff, _ = require_ffmpeg()
    dest.parent.mkdir(parents=True, exist_ok=True)
    run([
        ff, "-hide_banner", "-nostdin", "-y",
        "-ss", f"{max(0.0, start):.3f}",
        "-i", str(source),
        "-t", f"{duration:.3f}",
        "-c:v", "libx264", "-preset", "veryfast", "-crf", "20",
        "-pix_fmt", "yuv420p",
        "-c:a", "aac", "-b:a", "160k",
        "-movflags", "+faststart",
        str(dest),
    ])
    return dest
