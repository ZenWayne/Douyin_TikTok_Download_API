"""Scene cut detection, contact sheet rendering, and bounded frame extraction.

Provides the ffmpeg-backed visual primitives for Stage 2 of Workflow Lab:
- Scene cut detection (``select='gt(scene,threshold)',showinfo``) combined with
  guaranteed temporal anchor frames.
- Contact sheet (``overview_grid.jpg``) rendering with burnt-in ``MM:SS.mmm``
  timestamps and graceful fallback when ``drawtext`` fonts are unavailable.
- Strictly bounded range extraction (``extract_frames_range``) and single-frame
  capture (``extract_frame_at``) enforced by a per-session ``FrameBudget``.
- Safe workspace-contained frame resolution for authenticated HTTP serving.
"""

from __future__ import annotations

import contextlib
import math
import os
import re
import shutil
import tempfile
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Final, Literal

from pydantic import BaseModel, Field

from dtk.core.errors import InvalidParam, NotFound
from dtk.core.logging import get_logger
from dtk.workflow_lab.media import MediaProbeResult, WorkflowLabMediaError, _run_media_command

log = get_logger(__name__)

FRAMES_SUBDIR: Final[str] = "frames"
OVERVIEW_GRID_FILENAME: Final[str] = "overview_grid.jpg"

DEFAULT_SCENE_THRESHOLD: Final[float] = 0.28
DEFAULT_MIN_SCENE_GAP_SEC: Final[float] = 0.8
DEFAULT_MAX_OVERVIEW_FRAMES: Final[int] = 16
DEFAULT_FALLBACK_ANCHOR_COUNT: Final[int] = 8
DEFAULT_TILE_WIDTH: Final[int] = 360

MIN_FPS: Final[float] = 0.2
MAX_FPS: Final[float] = 6.0
DEFAULT_MAX_FRAMES_PER_CALL: Final[int] = 24
DEFAULT_MAX_TOTAL_FRAMES: Final[int] = 96
DURATION_EPSILON_SEC: Final[float] = 0.05

FFMPEG_FRAME_TIMEOUT_SECONDS: Final[float] = 120.0

SAFE_FRAME_FILENAME_RE: Final[re.Pattern[str]] = re.compile(
    r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}\.(?:jpg|jpeg|png|webp)$",
    re.IGNORECASE,
)
_PTS_TIME_RE: Final[re.Pattern[str]] = re.compile(r"pts_time:\s*([0-9]+(?:\.[0-9]+)?)")

FrameSource = Literal["scene_cut", "anchor", "range_zoom", "single_frame"]


class ExtractedFrame(BaseModel):
    """Metadata for a single extracted JPEG frame stored in the item workspace."""

    filename: str = Field(
        description="Filename of the extracted frame inside the workspace frames directory.",
    )
    timestamp_ms: int = Field(
        ge=0,
        description="Approximate presentation timestamp of the frame in milliseconds.",
    )
    timestamp_label: str = Field(
        description="Human-readable MM:SS.mmm timestamp label.",
    )
    width: int | None = Field(
        default=None,
        description="Extracted image width in pixels when known.",
    )
    height: int | None = Field(
        default=None,
        description="Extracted image height in pixels when known.",
    )
    file_size_bytes: int = Field(
        default=0,
        ge=0,
        description="Size of the extracted JPEG file on disk in bytes.",
    )
    source: FrameSource = Field(
        description="Origin of this frame (scene_cut, anchor, range_zoom, or single_frame).",
    )


class OverviewGridResult(BaseModel):
    """Summary of initial scene detection and overview contact sheet generation."""

    overview_grid_file: str = Field(
        default=OVERVIEW_GRID_FILENAME,
        description="Filename of the rendered contact sheet image in the workspace root.",
    )
    overview_grid_bytes: int = Field(
        default=0,
        ge=0,
        description="Size of overview_grid.jpg in bytes.",
    )
    scene_cut_timestamps_ms: list[int] = Field(
        default_factory=list,
        description="Detected scene cut timestamps in milliseconds.",
    )
    initial_keyframes: list[ExtractedFrame] = Field(
        default_factory=list,
        description="Initial keyframes included in the overview contact sheet.",
    )
    grid_cols: int = Field(
        ge=1,
        description="Number of columns in the rendered contact sheet grid.",
    )
    grid_rows: int = Field(
        ge=1,
        description="Number of rows in the rendered contact sheet grid.",
    )


@dataclass
class FrameBudget:
    """Per-session dynamic frame budget to prevent runaway disk usage."""

    max_total_frames: int = DEFAULT_MAX_TOTAL_FRAMES
    max_frames_per_call: int = DEFAULT_MAX_FRAMES_PER_CALL
    used_frames: int = 0

    @property
    def remaining(self) -> int:
        return max(0, self.max_total_frames - self.used_frames)

    def consume(self, count: int) -> None:
        if count < 0:
            raise ValueError("count must be non-negative")
        self.used_frames += count

    def to_dict(self) -> dict[str, int]:
        return {
            "used": self.used_frames,
            "remaining": self.remaining,
            "max_total": self.max_total_frames,
            "max_per_call": self.max_frames_per_call,
        }


def format_timestamp_label(timestamp_ms: int) -> str:
    """Format milliseconds as ``MM:SS.mmm``."""
    clamped = max(0, int(timestamp_ms))
    minutes, rem_ms = divmod(clamped, 60_000)
    seconds, millis = divmod(rem_ms, 1000)
    return f"{minutes:02d}:{seconds:02d}.{millis:03d}"


def format_timestamp_slug(timestamp_ms: int) -> str:
    """Format milliseconds as a filesystem-safe slug such as ``00m01s250``."""
    clamped = max(0, int(timestamp_ms))
    minutes, rem_ms = divmod(clamped, 60_000)
    seconds, millis = divmod(rem_ms, 1000)
    return f"{minutes:02d}m{seconds:02d}s{millis:03d}"


def _escape_drawtext(text: str) -> str:
    """Escape special characters for ffmpeg ``drawtext`` filter arguments."""
    return text.replace("\\", "\\\\").replace(":", "\\:").replace("'", "\\'")


def _probe_jpeg_dimensions(path: Path) -> tuple[int | None, int | None]:
    """Read (width, height) from a JPEG SOF marker without external image libraries."""
    try:
        data = path.read_bytes()
    except OSError:
        return None, None
    if len(data) < 4 or data[0:2] != b"\xff\xd8":
        return None, None
    idx = 2
    size = len(data)
    sof_markers = {
        0xC0,
        0xC1,
        0xC2,
        0xC3,
        0xC5,
        0xC6,
        0xC7,
        0xC9,
        0xCA,
        0xCB,
        0xCD,
        0xCE,
        0xCF,
    }
    while idx + 4 <= size:
        if data[idx] != 0xFF:
            idx += 1
            continue
        while idx < size and data[idx] == 0xFF:
            idx += 1
        if idx >= size:
            break
        marker = data[idx]
        idx += 1
        if marker in (0xD8, 0xD9, 0x01) or (0xD0 <= marker <= 0xD7):
            continue
        if idx + 2 > size:
            break
        seg_len = int.from_bytes(data[idx : idx + 2], "big")
        if seg_len < 2 or idx + seg_len > size:
            break
        if marker in sof_markers and seg_len >= 7:
            height = int.from_bytes(data[idx + 3 : idx + 5], "big")
            width = int.from_bytes(data[idx + 5 : idx + 7], "big")
            return width, height
        idx += seg_len
    return None, None


async def detect_scene_cuts(
    video_path: Path,
    *,
    duration_sec: float | None = None,
    threshold: float = DEFAULT_SCENE_THRESHOLD,
    min_gap_sec: float = DEFAULT_MIN_SCENE_GAP_SEC,
    timeout: float = FFMPEG_FRAME_TIMEOUT_SECONDS,
) -> list[float]:
    """Detect visual scene cut timestamps in seconds using ffmpeg scene scoring."""
    resolved = video_path.resolve()
    if not resolved.is_file():
        raise NotFound(
            "video file not found for scene detection", details={"path": str(video_path)}
        )

    _, stderr = await _run_media_command(
        [
            "ffmpeg",
            "-hide_banner",
            "-v",
            "info",
            "-i",
            str(resolved),
            "-vf",
            f"select='gt(scene,{threshold:.3f})',showinfo",
            "-an",
            "-f",
            "null",
            "-",
        ],
        timeout=timeout,
        tool_name="ffmpeg",
    )

    stderr_text = stderr.decode("utf-8", errors="replace")
    raw_times: list[float] = []
    for match in _PTS_TIME_RE.finditer(stderr_text):
        try:
            ts = float(match.group(1))
        except ValueError:
            continue
        if ts < 0:
            continue
        if duration_sec is not None and duration_sec > 0:
            ts = min(ts, max(0.0, duration_sec - 0.02))
        raw_times.append(ts)

    raw_times.sort()
    filtered: list[float] = []
    for ts in raw_times:
        if not filtered or (ts - filtered[-1]) >= min_gap_sec:
            filtered.append(round(ts, 3))
    return filtered


def select_overview_timestamps(
    scene_cuts_sec: list[float],
    *,
    duration_sec: float,
    min_anchors: int = DEFAULT_FALLBACK_ANCHOR_COUNT,
    max_frames: int = DEFAULT_MAX_OVERVIEW_FRAMES,
) -> list[tuple[float, Literal["scene_cut", "anchor"]]]:
    """Merge scene cuts with guaranteed temporal anchors and cap to ``max_frames``."""
    safe_duration = max(0.0, float(duration_sec))
    max_allowed = max(1, int(max_frames))

    if safe_duration <= 0.05:
        return [(0.0, "anchor")]

    # Always include t=0.0 for the opening hook frame.
    candidates: list[tuple[float, Literal["scene_cut", "anchor"]]] = [(0.0, "anchor")]
    for ts in sorted(scene_cuts_sec):
        clamped = max(0.0, min(ts, max(0.0, safe_duration - 0.02)))
        if all(abs(clamped - existing) >= 0.25 for existing, _ in candidates):
            candidates.append((round(clamped, 3), "scene_cut"))

    target_min = min(max_allowed, max(1, min_anchors))
    if len(candidates) < target_min:
        step = safe_duration / target_min
        for i in range(1, target_min):
            anchor = round(min(i * step, max(0.0, safe_duration - 0.02)), 3)
            if all(abs(anchor - existing) >= 0.25 for existing, _ in candidates):
                candidates.append((anchor, "anchor"))

    candidates.sort(key=lambda item: item[0])

    if len(candidates) <= max_allowed:
        return candidates

    # Downsample evenly across the timeline while preserving the first and last frames.
    selected_indices = {0, len(candidates) - 1}
    if max_allowed > 2:
        span = len(candidates) - 1
        for k in range(1, max_allowed - 1):
            idx = round(k * span / (max_allowed - 1))
            selected_indices.add(idx)
    return [candidates[i] for i in sorted(selected_indices)[:max_allowed]]


async def _extract_single_jpeg(
    video_path: Path,
    output_path: Path,
    *,
    timestamp_sec: float,
    max_width: int,
    quality: int,
    timeout: float,
) -> None:
    output_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = output_path.parent / f".{output_path.name}.{uuid.uuid4().hex[:8]}.jpg"
    try:
        await _run_media_command(
            [
                "ffmpeg",
                "-y",
                "-v",
                "error",
                "-ss",
                f"{max(0.0, timestamp_sec):.3f}",
                "-i",
                str(video_path),
                "-frames:v",
                "1",
                "-vf",
                f"scale='min({max_width},iw)':-2",
                "-q:v",
                str(quality),
                str(tmp_path),
            ],
            timeout=timeout,
            tool_name="ffmpeg",
        )
        if not tmp_path.is_file() or tmp_path.stat().st_size == 0:
            # Retry at t=0 if seeking near EOF produced no frame.
            await _run_media_command(
                [
                    "ffmpeg",
                    "-y",
                    "-v",
                    "error",
                    "-i",
                    str(video_path),
                    "-frames:v",
                    "1",
                    "-vf",
                    f"scale='min({max_width},iw)':-2",
                    "-q:v",
                    str(quality),
                    str(tmp_path),
                ],
                timeout=timeout,
                tool_name="ffmpeg",
            )
        if not tmp_path.is_file() or tmp_path.stat().st_size == 0:
            raise WorkflowLabMediaError(
                "ffmpeg produced no frame image",
                details={"video_path": str(video_path), "timestamp_sec": timestamp_sec},
            )
        os.replace(tmp_path, output_path)
    except BaseException:
        with contextlib.suppress(OSError):
            tmp_path.unlink()
        raise


async def _render_contact_sheet(
    frame_paths: list[tuple[Path, str]],
    output_path: Path,
    *,
    cols: int,
    rows: int,
    tile_width: int,
    with_labels: bool,
    timeout: float,
) -> None:
    args: list[str] = ["ffmpeg", "-y", "-v", "error"]
    for img_path, _ in frame_paths:
        args.extend(["-i", str(img_path)])

    filter_parts: list[str] = []
    concat_inputs: list[str] = []
    for idx, (_, label) in enumerate(frame_paths):
        chain = f"[{idx}:v]scale={tile_width}:-2,setsar=1"
        if with_labels:
            escaped = _escape_drawtext(label)
            chain += (
                f",drawtext=text='{escaped}':fontcolor=white:fontsize=18:"
                "box=1:boxcolor=black@0.65:boxborderw=4:x=8:y=h-th-8"
            )
        chain += f"[v{idx}]"
        filter_parts.append(chain)
        concat_inputs.append(f"[v{idx}]")

    if len(frame_paths) == 1:
        filter_parts.append(f"[v0]tile={cols}x{rows}:padding=4:margin=4:color=0x18181B[grid]")
    else:
        filter_parts.append(
            f"{''.join(concat_inputs)}concat=n={len(frame_paths)}:v=1:a=0,"
            f"tile={cols}x{rows}:padding=4:margin=4:color=0x18181B[grid]"
        )

    tmp_output = output_path.parent / f".{output_path.name}.{uuid.uuid4().hex[:8]}.jpg"
    args.extend(
        [
            "-filter_complex",
            ";".join(filter_parts),
            "-map",
            "[grid]",
            "-frames:v",
            "1",
            "-q:v",
            "4",
            str(tmp_output),
        ]
    )
    try:
        await _run_media_command(args, timeout=timeout, tool_name="ffmpeg")
        os.replace(tmp_output, output_path)
    except BaseException:
        with contextlib.suppress(OSError):
            tmp_output.unlink()
        raise


async def generate_overview_grid(
    video_path: Path,
    workspace_dir: Path,
    *,
    probe: MediaProbeResult,
    threshold: float = DEFAULT_SCENE_THRESHOLD,
    min_gap_sec: float = DEFAULT_MIN_SCENE_GAP_SEC,
    min_anchors: int = DEFAULT_FALLBACK_ANCHOR_COUNT,
    max_frames: int = DEFAULT_MAX_OVERVIEW_FRAMES,
    tile_width: int = DEFAULT_TILE_WIDTH,
    timeout: float = FFMPEG_FRAME_TIMEOUT_SECONDS,
) -> OverviewGridResult:
    """Detect scene cuts, extract initial keyframes, and render ``overview_grid.jpg``."""
    resolved_video = video_path.resolve()
    frames_dir = workspace_dir / FRAMES_SUBDIR
    frames_dir.mkdir(parents=True, exist_ok=True)

    # Clear stale initial frames before a fresh Stage 2 pass.
    for old_file in frames_dir.glob("init_*.jpg"):
        with contextlib.suppress(OSError):
            old_file.unlink()

    duration_sec = (probe.duration_ms / 1000.0) if probe.duration_ms is not None else 0.0
    scene_cuts_sec = await detect_scene_cuts(
        resolved_video,
        duration_sec=duration_sec if duration_sec > 0 else None,
        threshold=threshold,
        min_gap_sec=min_gap_sec,
        timeout=timeout,
    )
    selected = select_overview_timestamps(
        scene_cuts_sec,
        duration_sec=duration_sec,
        min_anchors=min_anchors,
        max_frames=max_frames,
    )

    initial_keyframes: list[ExtractedFrame] = []
    sheet_inputs: list[tuple[Path, str]] = []
    for idx, (ts_sec, source) in enumerate(selected, start=1):
        ts_ms = round(ts_sec * 1000)
        filename = f"init_{idx:02d}_{format_timestamp_slug(ts_ms)}.jpg"
        target_path = frames_dir / filename
        await _extract_single_jpeg(
            resolved_video,
            target_path,
            timestamp_sec=ts_sec,
            max_width=640,
            quality=4,
            timeout=timeout,
        )
        width, height = _probe_jpeg_dimensions(target_path)
        label = format_timestamp_label(ts_ms)
        initial_keyframes.append(
            ExtractedFrame(
                filename=filename,
                timestamp_ms=ts_ms,
                timestamp_label=label,
                width=width,
                height=height,
                file_size_bytes=target_path.stat().st_size,
                source=source,
            )
        )
        sheet_inputs.append((target_path, label))

    count = len(sheet_inputs)
    cols = min(4, max(1, math.ceil(math.sqrt(count))))
    rows = max(1, math.ceil(count / cols))
    grid_path = workspace_dir / OVERVIEW_GRID_FILENAME

    try:
        await _render_contact_sheet(
            sheet_inputs,
            grid_path,
            cols=cols,
            rows=rows,
            tile_width=tile_width,
            with_labels=True,
            timeout=timeout,
        )
    except WorkflowLabMediaError as exc:
        log.warning(
            "workflow_lab.overview_grid_drawtext_fallback",
            workspace=str(workspace_dir),
            error=str(exc),
        )
        await _render_contact_sheet(
            sheet_inputs,
            grid_path,
            cols=cols,
            rows=rows,
            tile_width=tile_width,
            with_labels=False,
            timeout=timeout,
        )

    return OverviewGridResult(
        overview_grid_file=OVERVIEW_GRID_FILENAME,
        overview_grid_bytes=grid_path.stat().st_size,
        scene_cut_timestamps_ms=[round(ts * 1000) for ts in scene_cuts_sec],
        initial_keyframes=initial_keyframes,
        grid_cols=cols,
        grid_rows=rows,
    )


async def extract_frames_range(
    video_path: Path,
    workspace_dir: Path,
    *,
    start_sec: float,
    end_sec: float,
    fps: float,
    max_frames: int,
    duration_sec: float | None,
    budget: FrameBudget,
    call_index: int = 1,
    timeout: float = FFMPEG_FRAME_TIMEOUT_SECONDS,
) -> list[ExtractedFrame]:
    """Extract a bounded high-density burst of frames from ``[start_sec, end_sec]``."""
    if not (math.isfinite(start_sec) and math.isfinite(end_sec) and math.isfinite(fps)):
        raise InvalidParam(
            "start_sec, end_sec, and fps must be finite numbers",
            details={"start_sec": str(start_sec), "end_sec": str(end_sec), "fps": str(fps)},
        )
    if start_sec < 0 or end_sec <= start_sec:
        raise InvalidParam(
            "start_sec must be >= 0 and strictly less than end_sec",
            details={"start_sec": start_sec, "end_sec": end_sec},
        )
    if duration_sec is not None and duration_sec > 0:
        if start_sec >= duration_sec + DURATION_EPSILON_SEC:
            raise InvalidParam(
                "start_sec exceeds video duration",
                details={"start_sec": start_sec, "duration_sec": duration_sec},
            )
        if end_sec > duration_sec + DURATION_EPSILON_SEC:
            raise InvalidParam(
                "end_sec exceeds video duration",
                details={"end_sec": end_sec, "duration_sec": duration_sec},
            )
        end_sec = min(end_sec, duration_sec)
        if end_sec <= start_sec:
            raise InvalidParam(
                "clamped time range is empty",
                details={"start_sec": start_sec, "end_sec": end_sec},
            )

    if fps < MIN_FPS or fps > MAX_FPS:
        raise InvalidParam(
            f"fps must be between {MIN_FPS} and {MAX_FPS}",
            details={"fps": fps, "min_fps": MIN_FPS, "max_fps": MAX_FPS},
        )
    if max_frames < 1 or max_frames > budget.max_frames_per_call:
        raise InvalidParam(
            f"max_frames must be between 1 and {budget.max_frames_per_call}",
            details={"max_frames": max_frames, "limit": budget.max_frames_per_call},
        )
    if budget.remaining <= 0:
        raise InvalidParam(
            "session dynamic frame budget exhausted",
            details=budget.to_dict(),
        )

    effective_limit = min(max_frames, budget.remaining)
    span_sec = end_sec - start_sec
    frames_dir = workspace_dir / FRAMES_SUBDIR
    frames_dir.mkdir(parents=True, exist_ok=True)
    tmp_dir = Path(tempfile.mkdtemp(prefix=".zoom_", dir=str(frames_dir)))

    try:
        pattern = tmp_dir / "frame_%03d.jpg"
        await _run_media_command(
            [
                "ffmpeg",
                "-y",
                "-v",
                "error",
                "-ss",
                f"{start_sec:.3f}",
                "-i",
                str(video_path.resolve()),
                "-t",
                f"{span_sec:.3f}",
                "-vf",
                f"fps={fps:.3f},scale='min(960,iw)':-2",
                "-frames:v",
                str(effective_limit),
                "-q:v",
                "3",
                str(pattern),
            ],
            timeout=timeout,
            tool_name="ffmpeg",
        )
        raw_files = sorted(tmp_dir.glob("frame_*.jpg"))
        if not raw_files:
            fallback_path = tmp_dir / "frame_001.jpg"
            await _extract_single_jpeg(
                video_path.resolve(),
                fallback_path,
                timestamp_sec=start_sec,
                max_width=960,
                quality=3,
                timeout=timeout,
            )
            raw_files = [fallback_path]

        results: list[ExtractedFrame] = []
        end_ms = round(end_sec * 1000)
        for idx, raw_file in enumerate(raw_files[:effective_limit], start=1):
            est_sec = start_sec + ((idx - 1) / fps)
            ts_ms = min(end_ms, round(est_sec * 1000))
            filename = f"zoom_{call_index:02d}_{idx:02d}_{format_timestamp_slug(ts_ms)}.jpg"
            dest = frames_dir / filename
            os.replace(raw_file, dest)
            width, height = _probe_jpeg_dimensions(dest)
            results.append(
                ExtractedFrame(
                    filename=filename,
                    timestamp_ms=ts_ms,
                    timestamp_label=format_timestamp_label(ts_ms),
                    width=width,
                    height=height,
                    file_size_bytes=dest.stat().st_size,
                    source="range_zoom",
                )
            )
        budget.consume(len(results))
        return results
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)


async def extract_frame_at(
    video_path: Path,
    workspace_dir: Path,
    *,
    timestamp_sec: float,
    duration_sec: float | None,
    budget: FrameBudget,
    call_index: int = 1,
    timeout: float = FFMPEG_FRAME_TIMEOUT_SECONDS,
) -> ExtractedFrame:
    """Extract one high-resolution JPEG frame at ``timestamp_sec``."""
    if not math.isfinite(timestamp_sec):
        raise InvalidParam(
            "timestamp_sec must be a finite number",
            details={"timestamp_sec": str(timestamp_sec)},
        )
    if timestamp_sec < 0:
        raise InvalidParam(
            "timestamp_sec must be >= 0",
            details={"timestamp_sec": timestamp_sec},
        )
    if duration_sec is not None and duration_sec > 0:
        if timestamp_sec > duration_sec + DURATION_EPSILON_SEC:
            raise InvalidParam(
                "timestamp_sec exceeds video duration",
                details={"timestamp_sec": timestamp_sec, "duration_sec": duration_sec},
            )
        timestamp_sec = min(timestamp_sec, max(0.0, duration_sec - 0.01))
    if budget.remaining <= 0:
        raise InvalidParam(
            "session dynamic frame budget exhausted",
            details=budget.to_dict(),
        )

    frames_dir = workspace_dir / FRAMES_SUBDIR
    frames_dir.mkdir(parents=True, exist_ok=True)
    ts_ms = round(timestamp_sec * 1000)
    filename = f"snap_{call_index:02d}_{format_timestamp_slug(ts_ms)}.jpg"
    dest = frames_dir / filename
    await _extract_single_jpeg(
        video_path.resolve(),
        dest,
        timestamp_sec=timestamp_sec,
        max_width=1280,
        quality=2,
        timeout=timeout,
    )
    budget.consume(1)
    width, height = _probe_jpeg_dimensions(dest)
    return ExtractedFrame(
        filename=filename,
        timestamp_ms=ts_ms,
        timestamp_label=format_timestamp_label(ts_ms),
        width=width,
        height=height,
        file_size_bytes=dest.stat().st_size,
        source="single_frame",
    )


def resolve_frame_file(workspace_dir: Path, filename: str) -> Path:
    """Safely resolve ``overview_grid.jpg`` or a frame inside ``workspace_dir/frames/``."""
    if not filename or "\x00" in filename or not SAFE_FRAME_FILENAME_RE.match(filename):
        raise InvalidParam(
            "invalid frame filename",
            details={"field": "filename"},
        )

    ws_root = workspace_dir.resolve()
    if filename == OVERVIEW_GRID_FILENAME:
        candidate = (ws_root / OVERVIEW_GRID_FILENAME).resolve()
        allowed_root = ws_root
    else:
        frames_root = (ws_root / FRAMES_SUBDIR).resolve()
        candidate = (frames_root / filename).resolve()
        allowed_root = frames_root

    try:
        candidate.relative_to(allowed_root)
    except ValueError:
        raise InvalidParam(
            "frame filename escapes the item workspace",
            details={"field": "filename"},
        ) from None

    if not candidate.is_file():
        raise NotFound(
            "requested frame image not found",
            details={"filename": filename},
        )
    return candidate


__all__ = [
    "DEFAULT_FALLBACK_ANCHOR_COUNT",
    "DEFAULT_MAX_FRAMES_PER_CALL",
    "DEFAULT_MAX_OVERVIEW_FRAMES",
    "DEFAULT_MAX_TOTAL_FRAMES",
    "DEFAULT_MIN_SCENE_GAP_SEC",
    "DEFAULT_SCENE_THRESHOLD",
    "DEFAULT_TILE_WIDTH",
    "FFMPEG_FRAME_TIMEOUT_SECONDS",
    "FRAMES_SUBDIR",
    "MAX_FPS",
    "MIN_FPS",
    "OVERVIEW_GRID_FILENAME",
    "SAFE_FRAME_FILENAME_RE",
    "ExtractedFrame",
    "FrameBudget",
    "FrameSource",
    "OverviewGridResult",
    "detect_scene_cuts",
    "extract_frame_at",
    "extract_frames_range",
    "format_timestamp_label",
    "format_timestamp_slug",
    "generate_overview_grid",
    "resolve_frame_file",
    "select_overview_timestamps",
]
