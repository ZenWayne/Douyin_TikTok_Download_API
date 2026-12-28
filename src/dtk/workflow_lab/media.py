"""Media probing, isolated workspace setup, and audio extraction for Workflow Lab.

All subprocess invocations use ``asyncio.create_subprocess_exec`` with explicit
argument vectors (never a shell) and enforce strict path-traversal containment
inside the configured media root and Workflow Lab workspace root.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import shutil
import tempfile
import uuid
from collections.abc import Mapping
from pathlib import Path
from typing import Any, Final

from pydantic import BaseModel, Field

from dtk.core.errors import InvalidParam, NotFound
from dtk.core.logging import get_logger
from dtk.db.models import MediaDownload
from dtk.ops import capacity

log = get_logger(__name__)

WORKSPACES_SUBDIR: Final[str] = "workspaces"
VIDEO_FILENAME: Final[str] = "video.mp4"
AUDIO_FILENAME: Final[str] = "audio.mp3"
POST_META_FILENAME: Final[str] = "post_meta.json"
TRANSCRIPT_FILENAME: Final[str] = "transcript.json"

VIDEO_EXTENSIONS: Final[frozenset[str]] = frozenset({".mp4", ".mov", ".mkv", ".webm", ".m4v"})

FFPROBE_TIMEOUT_SECONDS: Final[float] = 30.0
FFMPEG_AUDIO_TIMEOUT_SECONDS: Final[float] = 120.0
STDERR_DIAGNOSTIC_LIMIT: Final[int] = 2048


class WorkflowLabMediaError(RuntimeError):
    """Raised when ffprobe or ffmpeg fails while preparing a lab workspace."""

    def __init__(self, message: str, *, details: Mapping[str, Any] | None = None) -> None:
        super().__init__(message)
        self.details: dict[str, Any] = dict(details) if details else {}


class MediaProbeResult(BaseModel):
    """Technical metadata extracted from a video file via ``ffprobe``."""

    duration_ms: int | None = Field(
        default=None,
        description="Video duration in milliseconds, or null when unavailable.",
    )
    width: int | None = Field(
        default=None,
        description="Primary video stream width in pixels.",
    )
    height: int | None = Field(
        default=None,
        description="Primary video stream height in pixels.",
    )
    fps: float | None = Field(
        default=None,
        description="Primary video stream frame rate in frames per second.",
    )
    has_audio: bool = Field(
        default=False,
        description="Whether the video contains at least one audio stream.",
    )
    video_codec: str | None = Field(
        default=None,
        description="Codec name of the primary video stream.",
    )
    audio_codec: str | None = Field(
        default=None,
        description="Codec name of the primary audio stream when present.",
    )
    file_size_bytes: int = Field(
        default=0,
        ge=0,
        description="Size of the probed video file on disk in bytes.",
    )


def resolve_media_root(configured_dir: str = "") -> Path:
    """Resolve the controlled root directory holding downloaded media files."""
    raw = configured_dir.strip() or os.environ.get("DTK_MEDIA_DIR", "").strip()
    if not raw:
        raw = capacity.MEDIA_PATH
    return Path(raw).resolve()


def workspace_relative_dir(item_id: uuid.UUID) -> str:
    """Return the canonical relative workspace path for a Workflow Lab item."""
    return f"{WORKSPACES_SUBDIR}/{item_id}"


def _validate_relative_path(raw: str, *, field_name: str) -> Path:
    if not raw or "\x00" in raw:
        raise InvalidParam(
            f"{field_name} must be a non-empty relative path",
            details={"field": field_name},
        )
    candidate = Path(raw)
    if candidate.is_absolute() or ".." in candidate.parts:
        raise InvalidParam(
            f"{field_name} must not escape its root directory",
            details={"field": field_name},
        )
    return candidate


def resolve_workspace_dir(data_dir: Path | str, relative_workspace: str) -> Path:
    """Resolve an item workspace directory and verify containment under ``workspaces/``."""
    rel = _validate_relative_path(relative_workspace, field_name="workspace_dir")
    workspaces_root = (Path(data_dir).resolve() / WORKSPACES_SUBDIR).resolve()
    target = (Path(data_dir).resolve() / rel).resolve()
    try:
        relative = target.relative_to(workspaces_root)
    except ValueError:
        raise InvalidParam(
            "workspace_dir escapes the Workflow Lab workspaces directory",
            details={"field": "workspace_dir"},
        ) from None
    if not relative.parts:
        raise InvalidParam(
            "workspace_dir must name a subdirectory under workspaces",
            details={"field": "workspace_dir"},
        )
    return target


def resolve_media_file(media_root: Path | str, relative_media_path: str) -> Path:
    """Resolve a downloaded video path and verify it stays inside ``media_root``."""
    rel = _validate_relative_path(relative_media_path, field_name="media_path")
    root = Path(media_root).resolve()
    try:
        target = (root / rel).resolve()
        target.relative_to(root)
    except (ValueError, OSError):
        raise InvalidParam(
            "media_path escapes the configured media root",
            details={"field": "media_path"},
        ) from None
    if not target.is_file():
        raise NotFound(
            "source video file is not available on disk",
            details={"media_path": relative_media_path},
        )
    return target


def find_download_video_relative_path(download: MediaDownload) -> str | None:
    """Select the primary completed video file from a ``MediaDownload`` record."""
    if download.files_removed_at is not None:
        return None
    directory = str(download.directory or "").strip("/")
    if not directory:
        return None
    files = [item for item in (download.files or []) if isinstance(item, dict)]

    # Prefer entries explicitly tagged as video by the media planner.
    for entry in files:
        if entry.get("state") != "done":
            continue
        name = str(entry.get("name") or "").strip("/")
        if name and entry.get("kind") == "video":
            return f"{directory}/{name}"

    # Fall back to common video filename extensions when kind is omitted.
    for entry in files:
        if entry.get("state") != "done":
            continue
        name = str(entry.get("name") or "").strip("/")
        if name and Path(name).suffix.lower() in VIDEO_EXTENSIONS:
            return f"{directory}/{name}"

    return None


def atomic_write_json(path: Path, payload: Any) -> None:
    """Atomically write UTF-8 JSON to ``path`` via a sibling temporary file."""
    path.parent.mkdir(parents=True, exist_ok=True)
    serialized = json.dumps(payload, ensure_ascii=False, indent=2) + "\n"
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(serialized)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, path)
    except Exception:
        with contextlib.suppress(OSError):
            tmp_path.unlink()
        raise


def prepare_item_workspace(
    workspace_dir: Path,
    source_video: Path,
    post_meta: Mapping[str, Any],
) -> Path:
    """Create the isolated workspace directory with ``video.mp4`` and ``post_meta.json``.

    Links ``video.mp4`` as a symlink to ``source_video`` to avoid duplicating
    large video files, falling back to a controlled file copy when symlinks are
    not supported by the underlying filesystem.
    """
    workspace_dir.mkdir(parents=True, exist_ok=True)
    resolved_source = source_video.resolve()
    if not resolved_source.is_file():
        raise NotFound(
            "source video file does not exist",
            details={"source_video": str(source_video)},
        )

    video_link = workspace_dir / VIDEO_FILENAME
    if video_link.exists() or video_link.is_symlink():
        video_link.unlink()

    try:
        video_link.symlink_to(resolved_source)
    except OSError:
        shutil.copy2(resolved_source, video_link)

    atomic_write_json(workspace_dir / POST_META_FILENAME, dict(post_meta))
    return video_link


def cleanup_workspace(data_dir: Path | str, relative_workspace: str) -> None:
    """Safely delete an item's isolated workspace directory if it exists."""
    target = resolve_workspace_dir(data_dir, relative_workspace)
    if target.exists():
        shutil.rmtree(target)


def _parse_fps(raw_rate: Any) -> float | None:
    if not isinstance(raw_rate, str) or not raw_rate or raw_rate in ("0/0", "N/A"):
        return None
    if "/" in raw_rate:
        num_str, den_str = raw_rate.split("/", 1)
        try:
            num = float(num_str)
            den = float(den_str)
        except ValueError:
            return None
        if den <= 0 or num <= 0:
            return None
        return round(num / den, 3)
    try:
        val = float(raw_rate)
    except ValueError:
        return None
    return round(val, 3) if val > 0 else None


def _parse_duration_ms(raw_duration: Any) -> int | None:
    if raw_duration is None or raw_duration == "N/A":
        return None
    try:
        seconds = float(raw_duration)
    except (TypeError, ValueError):
        return None
    if seconds < 0:
        return None
    return round(seconds * 1000)


async def _run_media_command(
    args: list[str],
    *,
    timeout: float,
    tool_name: str,
) -> tuple[bytes, bytes]:
    try:
        proc = await asyncio.create_subprocess_exec(
            *args,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
    except FileNotFoundError as exc:
        raise WorkflowLabMediaError(
            f"{tool_name} binary was not found on PATH",
            details={"tool": tool_name},
        ) from exc

    try:
        stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=timeout)
    except TimeoutError as exc:
        with contextlib.suppress(ProcessLookupError):
            proc.kill()
        with contextlib.suppress(Exception):
            await proc.wait()
        raise WorkflowLabMediaError(
            f"{tool_name} timed out after {timeout:.0f}s",
            details={"tool": tool_name, "timeout_seconds": timeout},
        ) from exc
    except BaseException:
        with contextlib.suppress(ProcessLookupError):
            proc.kill()
        with contextlib.suppress(Exception):
            await proc.wait()
        raise

    if proc.returncode != 0:
        stderr_tail = stderr.decode("utf-8", errors="replace").strip()[-STDERR_DIAGNOSTIC_LIMIT:]
        raise WorkflowLabMediaError(
            f"{tool_name} exited with code {proc.returncode}",
            details={
                "tool": tool_name,
                "returncode": proc.returncode,
                "stderr": stderr_tail,
            },
        )
    return stdout, stderr


async def probe_video(
    video_path: Path,
    *,
    timeout: float = FFPROBE_TIMEOUT_SECONDS,
) -> MediaProbeResult:
    """Inspect a video file using ``ffprobe`` and return structured technical metadata."""
    resolved = video_path.resolve()
    if not resolved.is_file():
        raise NotFound("video file not found for probing", details={"path": str(video_path)})

    stdout, _ = await _run_media_command(
        [
            "ffprobe",
            "-v",
            "error",
            "-print_format",
            "json",
            "-show_format",
            "-show_streams",
            str(resolved),
        ],
        timeout=timeout,
        tool_name="ffprobe",
    )
    try:
        raw = json.loads(stdout.decode("utf-8", errors="replace"))
    except json.JSONDecodeError as exc:
        raise WorkflowLabMediaError(
            "ffprobe returned invalid JSON output",
            details={"error": str(exc)},
        ) from exc

    streams = [s for s in (raw.get("streams") or []) if isinstance(s, Mapping)]
    fmt = raw.get("format") if isinstance(raw.get("format"), Mapping) else {}

    video_stream = next((s for s in streams if s.get("codec_type") == "video"), None)
    audio_stream = next((s for s in streams if s.get("codec_type") == "audio"), None)

    duration_ms = _parse_duration_ms(fmt.get("duration"))
    if duration_ms is None and video_stream is not None:
        duration_ms = _parse_duration_ms(video_stream.get("duration"))

    width: int | None = None
    height: int | None = None
    fps: float | None = None
    video_codec: str | None = None
    if video_stream is not None:
        raw_w = video_stream.get("width")
        raw_h = video_stream.get("height")
        width = int(raw_w) if isinstance(raw_w, int) and raw_w > 0 else None
        height = int(raw_h) if isinstance(raw_h, int) and raw_h > 0 else None
        fps = _parse_fps(video_stream.get("avg_frame_rate")) or _parse_fps(
            video_stream.get("r_frame_rate")
        )
        raw_vcodec = video_stream.get("codec_name")
        video_codec = str(raw_vcodec) if raw_vcodec else None

    audio_codec: str | None = None
    if audio_stream is not None:
        raw_acodec = audio_stream.get("codec_name")
        audio_codec = str(raw_acodec) if raw_acodec else None

    file_size_bytes = resolved.stat().st_size
    return MediaProbeResult(
        duration_ms=duration_ms,
        width=width,
        height=height,
        fps=fps,
        has_audio=audio_stream is not None,
        video_codec=video_codec,
        audio_codec=audio_codec,
        file_size_bytes=file_size_bytes,
    )


async def extract_mono_audio(
    video_path: Path,
    workspace_dir: Path,
    *,
    probe: MediaProbeResult,
    timeout: float = FFMPEG_AUDIO_TIMEOUT_SECONDS,
) -> Path | None:
    """Extract lightweight 16 kHz mono MP3 audio into ``workspace_dir/audio.mp3``.

    Returns ``None`` without error when ``probe.has_audio`` is ``False``.
    """
    audio_output = workspace_dir / AUDIO_FILENAME
    if not probe.has_audio:
        if audio_output.exists():
            with contextlib.suppress(OSError):
                audio_output.unlink()
        return None

    workspace_dir.mkdir(parents=True, exist_ok=True)
    tmp_audio = workspace_dir / f".{AUDIO_FILENAME}.{uuid.uuid4().hex[:8]}.tmp"
    try:
        await _run_media_command(
            [
                "ffmpeg",
                "-y",
                "-v",
                "error",
                "-i",
                str(video_path),
                "-vn",
                "-ac",
                "1",
                "-ar",
                "16000",
                "-b:a",
                "48k",
                "-f",
                "mp3",
                str(tmp_audio),
            ],
            timeout=timeout,
            tool_name="ffmpeg",
        )
        os.replace(tmp_audio, audio_output)
    except BaseException:
        with contextlib.suppress(OSError):
            tmp_audio.unlink()
        raise

    log.info(
        "workflow_lab.audio_extracted",
        workspace=str(workspace_dir),
        bytes=audio_output.stat().st_size,
    )
    return audio_output


__all__ = [
    "AUDIO_FILENAME",
    "POST_META_FILENAME",
    "TRANSCRIPT_FILENAME",
    "VIDEO_FILENAME",
    "WORKSPACES_SUBDIR",
    "MediaProbeResult",
    "WorkflowLabMediaError",
    "atomic_write_json",
    "cleanup_workspace",
    "extract_mono_audio",
    "find_download_video_relative_path",
    "prepare_item_workspace",
    "probe_video",
    "resolve_media_file",
    "resolve_media_root",
    "resolve_workspace_dir",
    "workspace_relative_dir",
]
