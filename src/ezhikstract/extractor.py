import os
import subprocess
import sys
import tempfile
from collections import deque
from concurrent.futures import Future, ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import BinaryIO

import imageio_ffmpeg  # pyright: ignore[reportMissingTypeStubs]

from .parser import (
    MAX_SEGMENTS_PER_SOURCE_FILE,
    IndexHeader,
    Segment,
    load_index,
)

_DATE_MASK: int = 0x00000000FFFFFFFF  # lower 32 bits of the 64-bit time field


@dataclass
class RecordingSegment:
    raw: Segment

    start_dt: datetime
    end_dt: datetime

    source_file_index: int
    source_file_segment_index: int
    source_file_name: str  # e.g. "hiv00002.mp4"


MIN_VALID_TIMESTAMP: int = 1577836800  # 2020-01-01 00:00:00 UTC


def _find_mpeg_ps_start_offset(path: Path, offset: int) -> int | None:
    """
    Peek at up to 2KB at offset and return stream start offset of MPEG Program Stream
    Start Code (0x000001), or None if invalid or stale.
    """
    try:
        with open(path, "rb") as fh:
            fh.seek(offset)
            buffer = fh.read(2048)
    except (OSError, ValueError):
        return None

    if len(buffer) < 4:
        return None

    pos = buffer.find(b"\x00\x00\x01")
    if pos != -1:
        return offset + pos
    return None


def is_valid_mpeg_ps(path: Path, offset: int) -> bool:
    """Check if MPEG-PS Start Code (0x000001) exists within 2KB of offset."""
    return _find_mpeg_ps_start_offset(path, offset) is not None


def parse_time_filters(
    from_time: str | None, to_time: str | None
) -> tuple[datetime | None, datetime | None]:
    """
    Parse '--from' and '--to' datetime strings into timezone-aware UTC datetime objects.
    Format expected: 'YYYY-MM-DD HH:MM:SS'.
    """
    fmt = "%Y-%m-%d %H:%M:%S"
    start_dt: datetime | None = None
    end_dt: datetime | None = None

    if from_time:
        try:
            start_dt = datetime.strptime(from_time, fmt).replace(tzinfo=timezone.utc)
        except ValueError:
            raise ValueError(
                f"Invalid --from time format. Expected 'YYYY-MM-DD HH:MM:SS', "
                f"got '{from_time}'"
            )

    if to_time:
        try:
            end_dt = datetime.strptime(to_time, fmt).replace(tzinfo=timezone.utc)
        except ValueError:
            raise ValueError(
                f"Invalid --to time format. Expected 'YYYY-MM-DD HH:MM:SS', "
                f"got '{to_time}'"
            )

    if start_dt and end_dt and start_dt >= end_dt:
        raise ValueError(
            f"Invalid time filter range: --from ({from_time}) must be earlier "
            f"than --to ({to_time})"
        )

    return start_dt, end_dt


def _scan_existing_files(camera_dir: Path) -> dict[str, str]:
    """Return a lowercase-to-actual filename map for files in camera_dir."""
    try:
        return {p.name.lower(): p.name for p in camera_dir.iterdir() if p.is_file()}
    except OSError:
        return {}


def _filter_overwritten_segments(
    segments_by_file: dict[int, list[RecordingSegment]],
) -> list[RecordingSegment]:
    """
    Discard stale older-pass slots whose byte ranges were overwritten by a newer
    round-robin pass in the same container file. Assumes each per-file list is in
    slot order (newest pass at lower slots, older leftover passes after a wrap).
    """
    kept: list[RecordingSegment] = []
    for file_segs in segments_by_file.values():
        waterline = 0
        pass_max_end = 0
        for seg in file_segs:
            s_off = seg.raw.start_offset
            e_off = seg.raw.end_offset
            if s_off < pass_max_end:
                waterline = max(waterline, pass_max_end)
                pass_max_end = 0
            if e_off > pass_max_end:
                pass_max_end = e_off
            if s_off >= waterline:
                kept.append(seg)
    return kept


def process_segments(camera_dir: Path) -> tuple[IndexHeader, list[RecordingSegment]]:
    """
    Parse index00.bin (or index01.bin backup), map each segment to its container,
    and return a time-sorted list of valid RecordingSegments.
    """
    index_path = camera_dir / "index00.bin"
    if not index_path.exists() and (camera_dir / "index01.bin").exists():
        index_path = camera_dir / "index01.bin"

    # Attempt to load and parse the binary index file
    try:
        header, raw_segments = load_index(index_path)
    except FileNotFoundError:
        raise FileNotFoundError(f"Index file index00.bin not found in '{camera_dir}'.")
    except OSError as error:
        raise OSError(f"Failed to read index file '{index_path}': {error}")

    segments_by_file: dict[int, list[RecordingSegment]] = {}
    skipped = 0
    existing_files = _scan_existing_files(camera_dir)

    for flat_idx, seg in enumerate(raw_segments):
        if seg.end_time_raw == 0:
            continue

        # Filter corrupted records (inverted offsets, timestamps < 2020, start > end)
        start_ts = seg.start_time_raw & _DATE_MASK
        end_ts = seg.end_time_raw & _DATE_MASK
        if (
            seg.start_offset >= seg.end_offset
            or start_ts < MIN_VALID_TIMESTAMP
            or start_ts > end_ts
        ):
            skipped += 1
            continue

        matched_file_index = flat_idx // MAX_SEGMENTS_PER_SOURCE_FILE
        source_file_segment_index = flat_idx % MAX_SEGMENTS_PER_SOURCE_FILE

        source_name = f"hiv{matched_file_index:05d}.mp4"
        if existing_files:
            actual_name = existing_files.get(source_name.lower())
            if not actual_name:
                skipped += 1
                continue
            source_name = actual_name

        segments_by_file.setdefault(matched_file_index, []).append(
            RecordingSegment(
                raw=seg,
                start_dt=datetime.fromtimestamp(start_ts, tz=timezone.utc),
                end_dt=datetime.fromtimestamp(end_ts, tz=timezone.utc),
                source_file_index=matched_file_index,
                source_file_segment_index=source_file_segment_index,
                source_file_name=source_name,
            )
        )

    segments = _filter_overwritten_segments(segments_by_file)
    segments.sort(key=lambda s: s.start_dt)  # sort by datetime

    summary = f"Found {len(segments)} recordings"
    if skipped:
        summary += f", skipped {skipped} invalid"
    print(summary)

    return header, segments


def _run_ffmpeg_extract(
    source_url: str,
    mp4_file: Path,
    *,
    input_format: str | None = "mpeg",
    audio_mode: str | None = "copy",
) -> tuple[bool, str]:
    cmd = [
        imageio_ffmpeg.get_ffmpeg_exe(),
        "-loglevel",
        "error",
        "-err_detect",
        "ignore_err",
    ]
    if input_format:
        cmd.extend(["-f", input_format])

    cmd.extend(
        [
            "-i",
            source_url,
            "-c:v",
            "copy",
            "-tag:v",
            "hvc1",
        ]
    )
    if audio_mode == "copy":
        cmd.extend(["-c:a", "copy"])
    elif audio_mode == "opus":
        cmd.extend(["-c:a", "libopus", "-b:a", "64k"])
    else:
        cmd.extend(["-an"])
    cmd.extend(["-y", str(mp4_file)])

    try:
        proc = subprocess.run(
            cmd,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            check=False,
            timeout=30,
        )
        return_code = proc.returncode
        stderr_bytes = proc.stderr
    except subprocess.TimeoutExpired:
        return False, "FFmpeg process timed out"
    except (subprocess.SubprocessError, OSError) as error:
        return False, str(error)

    stderr_text = (stderr_bytes or b"").decode("utf-8", errors="replace").strip()
    is_ok = return_code == 0 and mp4_file.exists() and mp4_file.stat().st_size > 0
    return is_ok, stderr_text


def extract_segment(
    segment: RecordingSegment,
    camera_dir: Path,
    output_dir: Path,
    *,
    replace: bool = True,
) -> Path | None:
    """
    Extract one recording segment from source .mp4 container and remux into .mp4:
      - Video: HEVC stream-copied (hvc1 tag for broad compatibility)
      - Audio: stream-copied directly if compatible (e.g. AAC), fallback to Opus
        transcoding (e.g. PCM G.711) or video-only if audio is missing/invalid.

    Uses FFmpeg's subfile protocol after aligning past any proprietary leading header.
    Returns path to produced .mp4, or None on failure.
    """
    if not output_dir.exists():
        try:
            output_dir.mkdir(parents=True, exist_ok=True)
        except OSError as error:
            print(
                f"Error: Failed to create output directory {output_dir}: {error}",
                file=sys.stderr,
            )
            return None

    start_str = segment.start_dt.strftime("%d%m%Y %H%M%S")
    end_str = segment.end_dt.strftime("%d%m%Y %H%M%S")
    stem = (
        f"{start_str} - {end_str} "
        f"({segment.source_file_index:05d}-{segment.source_file_segment_index:03d})"
    )
    mp4_file = output_dir / f"{stem}.mp4"

    if mp4_file.exists() and not replace:
        return mp4_file

    try:
        mp4_file.unlink(missing_ok=True)
    except OSError as error:
        print(
            f"Error: Failed to delete existing output file {mp4_file}: {error}",
            file=sys.stderr,
        )
        return None

    if segment.raw.start_offset >= segment.raw.end_offset:
        return None

    source_path = camera_dir / segment.source_file_name
    segment_len = segment.raw.end_offset - segment.raw.start_offset
    try:
        with open(source_path, "rb") as fh:
            fh.seek(segment.raw.start_offset)
            head = fh.read(min(2048, segment_len))
    except (OSError, ValueError) as error:
        print(
            f"Error: Failed to read segment {segment.start_dt} from "
            f"{source_path}: {error}",
            file=sys.stderr,
        )
        return None

    # Align segment start offset past proprietary header to start code (0x000001)
    pos = head.find(b"\x00\x00\x01")
    if pos == -1:
        print(
            f"Warning: Segment {segment.start_dt} lacks MPEG-PS / HEVC start code.",
            file=sys.stderr,
        )
        return None

    aligned_start = segment.raw.start_offset + pos
    source_url = (
        f"subfile,,start,{aligned_start},end,{segment.raw.end_offset},,:"
        f"file:{source_path}"
    )

    attempts: tuple[tuple[str, str | None], ...] = (
        ("mpeg", "copy"),
        ("mpeg", "opus"),
        ("mpeg", None),
        ("hevc", None),
    )

    try:
        last_stderr = ""
        for input_format, audio_mode in attempts:
            success, stderr_text = _run_ffmpeg_extract(
                source_url,
                mp4_file,
                input_format=input_format,
                audio_mode=audio_mode,
            )
            if success:
                return mp4_file
            if stderr_text:
                last_stderr = stderr_text
            try:
                mp4_file.unlink(missing_ok=True)
            except OSError:
                pass

        print(
            f"Warning: Failed to extract segment {segment.start_dt}.\n"
            f"ffmpeg stderr: {last_stderr}",
            file=sys.stderr,
        )
        return None
    except Exception as error:  # noqa: BLE001
        print(f"Failed to extract segment {segment.start_dt}: {error}", file=sys.stderr)
        try:
            mp4_file.unlink(missing_ok=True)
        except OSError:
            pass
        return None


def extract_all_segments(
    segments: list[RecordingSegment],
    camera_dir: Path,
    *,
    from_time: str | None = None,
    to_time: str | None = None,
    output_dir: Path = Path("extracted"),
    replace: bool = True,
) -> None:
    """
    Extract recording segments, merging each day's output into a single .mp4
    in output_dir.

    Time filters use "YYYY-MM-DD HH:MM:SS" format (UTC).
    """
    from rich.progress import (
        BarColumn,  # pyright: ignore[reportMissingTypeStubs]
        Progress,
        TextColumn,
        TimeRemainingColumn,
    )

    from .merger import merge_day  # local import avoids circular dependency

    start_dt, end_dt = parse_time_filters(from_time, to_time)
    to_process = [
        s
        for s in segments
        if (start_dt is None or s.end_dt > start_dt)
        and (end_dt is None or s.start_dt < end_dt)
    ]

    print(f"{len(to_process)} of {len(segments)} segments will be extracted")
    if not to_process:
        return

    # Group recording segments by calendar day
    by_day: dict[str, list[RecordingSegment]] = {}
    for seg in to_process:
        by_day.setdefault(seg.start_dt.strftime("%Y-%m-%d"), []).append(seg)

    try:
        output_dir.mkdir(parents=True, exist_ok=True)
    except OSError as error:
        raise OSError(f"Failed to create output directory '{output_dir}': {error}")

    def _merge_and_cleanup(
        extracted: list[Path],
        out_path: Path,
        tmpdir: tempfile.TemporaryDirectory[str],
    ) -> None:
        try:
            if extracted:
                merge_day(extracted, out_path, replace=replace)
        finally:
            tmpdir.cleanup()

    max_workers = min(16, os.cpu_count() or 1)
    pending_merges: deque[Future[None]] = deque()

    with Progress(
        TextColumn("[bold blue]{task.description}"),
        BarColumn(),
        TextColumn("[progress.percentage]{task.percentage:>3.0f}%"),
        TextColumn("({task.completed}/{task.total} segments)"),
        TimeRemainingColumn(),
    ) as progress:
        task_id = progress.add_task(
            "Extracting video segments...", total=len(to_process)
        )

        with (
            ThreadPoolExecutor(max_workers=max_workers) as extract_executor,
            ThreadPoolExecutor(max_workers=2) as merge_executor,
        ):
            try:
                for day_key in sorted(by_day):
                    day_segs = by_day[day_key]
                    progress.console.print(
                        f"[bold green]Processing {day_key} "
                        f"({len(day_segs)} segments)[/bold green]"
                    )

                    # Generate target output path for the daily merged video
                    first_start = day_segs[0].start_dt
                    output_name = first_start.strftime("%d%m%Y %H%M%S") + ".mp4"
                    output_path = output_dir / output_name

                    if output_path.exists() and not replace:
                        progress.console.print(
                            f"Merged file {output_name} already exists. "
                            f"Skipping day {day_key}."
                        )
                        progress.advance(task_id, advance=len(day_segs))
                        continue

                    # Keep at most 2 unmerged day temp dirs on disk at once
                    while len(pending_merges) >= 2:
                        pending_merges.popleft().result()

                    tmpdir_obj = tempfile.TemporaryDirectory()
                    try:
                        tmpdir = Path(tmpdir_obj.name)
                        extracted_map: dict[int, Path] = {}

                        futures = {
                            extract_executor.submit(
                                extract_segment,
                                seg,
                                camera_dir,
                                tmpdir,
                                replace=replace,
                            ): idx
                            for idx, seg in enumerate(day_segs)
                        }
                        for future in as_completed(futures):
                            idx = futures[future]
                            try:
                                path = future.result()
                                if path and path.exists():
                                    extracted_map[idx] = path
                            except Exception as error:  # noqa: BLE001
                                progress.console.print(
                                    f"[bold red]Error extracting segment "
                                    f"{day_segs[idx].start_dt}: {error}[/bold red]",
                                )
                            progress.advance(task_id)

                        extracted = [
                            extracted_map[idx]
                            for idx in range(len(day_segs))
                            if idx in extracted_map
                        ]
                    except BaseException:
                        tmpdir_obj.cleanup()
                        raise

                    if extracted:
                        pending_merges.append(
                            merge_executor.submit(
                                _merge_and_cleanup, extracted, output_path, tmpdir_obj
                            )
                        )
                    else:
                        tmpdir_obj.cleanup()
            finally:
                while pending_merges:
                    pending_merges.popleft().result()


def log_available_recordings(segments: list[RecordingSegment]) -> None:
    """Print a human-readable list of all available recordings."""
    for i, seg in enumerate(segments):
        start = seg.start_dt.strftime("%Y-%m-%d %H:%M:%S")
        end = seg.end_dt.strftime("%Y-%m-%d %H:%M:%S")
        print(
            f"{i:>4}  {seg.source_file_name}  {start} → {end}  "
            f"({seg.raw.start_offset:09d} – {seg.raw.end_offset:09d})"
        )


def process_picture_segments(
    camera_dir: Path,
) -> tuple[IndexHeader, list[RecordingSegment]]:
    """
    Parse index00p.bin, validate each segment against its source file,
    and return a time-sorted list of valid RecordingSegments for pictures.
    """
    from .parser import load_picture_index

    index_path = camera_dir / "index00p.bin"
    if not index_path.exists() and (camera_dir / "index01p.bin").exists():
        index_path = camera_dir / "index01p.bin"

    # Attempt to load and parse the binary index file
    try:
        header, raw_segments = load_picture_index(index_path)
    except FileNotFoundError:
        raise FileNotFoundError(f"Index file index00p.bin not found in '{camera_dir}'.")
    except OSError as error:
        raise OSError(f"Failed to read index file '{index_path}': {error}")

    segments_by_file: dict[int, list[RecordingSegment]] = {}
    skipped = 0
    existing_files = _scan_existing_files(camera_dir)

    for source_file_index, seg in raw_segments:
        # Filter corrupted records (inverted offsets, timestamps < 2020, start > end)
        start_ts = seg.start_time_raw & _DATE_MASK
        end_ts = seg.end_time_raw & _DATE_MASK
        if (
            seg.start_offset >= seg.end_offset
            or start_ts < MIN_VALID_TIMESTAMP
            or start_ts > end_ts
        ):
            skipped += 1
            continue

        source_name = f"hiv{source_file_index:05d}.pic"
        if existing_files:
            actual_name = existing_files.get(source_name.lower())
            if not actual_name:
                skipped += 1
                continue
            source_name = actual_name

        segments_by_file.setdefault(source_file_index, []).append(
            RecordingSegment(
                raw=seg,
                start_dt=datetime.fromtimestamp(start_ts, tz=timezone.utc),
                end_dt=datetime.fromtimestamp(end_ts, tz=timezone.utc),
                source_file_index=source_file_index,
                source_file_segment_index=0,
                source_file_name=source_name,
            )
        )

    segments = _filter_overwritten_segments(segments_by_file)
    segments.sort(key=lambda s: s.start_dt)  # sort by datetime

    summary = f"Found {len(segments)} pictures"
    if skipped:
        summary += f", skipped {skipped} invalid"
    print(summary)

    return header, segments


def _picture_filename(segment: RecordingSegment) -> str:
    start_str = segment.start_dt.strftime("%d%m%Y %H%M%S")
    return (
        f"{start_str} ({segment.source_file_index:05d}-{segment.raw.start_offset}).jpg"
    )


def _write_picture_from_fh(
    fh: BinaryIO,
    segment: RecordingSegment,
    jpg_file: Path,
) -> Path | None:
    fh.seek(segment.raw.start_offset)
    raw = fh.read(segment.raw.end_offset - segment.raw.start_offset)

    # Check for JPEG SOI marker (0xFFD8)
    soi_idx = raw.find(b"\xff\xd8")
    if soi_idx == -1:
        print(
            f"Error: Missing JPEG SOI in segment {segment.start_dt}",
            file=sys.stderr,
        )
        return None

    if soi_idx > 0:
        raw = raw[soi_idx:]

    # Trim trailing alignment padding past JPEG EOI marker (0xFFD9)
    eoi_idx = raw.rfind(b"\xff\xd9")
    if eoi_idx != -1:
        raw = raw[: eoi_idx + 2]

    if len(raw) < 4:
        return None

    jpg_file.write_bytes(raw)
    return jpg_file


def extract_picture_segment(
    segment: RecordingSegment,
    camera_dir: Path,
    output_dir: Path,
    *,
    replace: bool = True,
) -> Path | None:
    if not output_dir.exists():
        try:
            output_dir.mkdir(parents=True, exist_ok=True)
        except OSError as error:
            print(
                f"Error: Failed to create output directory {output_dir}: {error}",
                file=sys.stderr,
            )
            return None

    jpg_file = output_dir / _picture_filename(segment)

    if jpg_file.exists() and not replace:
        return jpg_file

    if segment.raw.start_offset >= segment.raw.end_offset:
        return None

    try:
        with open(camera_dir / segment.source_file_name, "rb") as fh:
            return _write_picture_from_fh(fh, segment, jpg_file)
    except OSError as error:
        print(
            f"Error: Failed to extract picture {segment.start_dt}: {error}",
            file=sys.stderr,
        )
        return None


def _extract_picture_batch(
    batch: list[RecordingSegment],
    camera_dir: Path,
    output_dir: Path,
) -> None:
    source_path = camera_dir / batch[0].source_file_name
    try:
        with open(source_path, "rb") as fh:
            for seg in batch:
                if seg.raw.start_offset >= seg.raw.end_offset:
                    continue
                jpg_file = output_dir / _picture_filename(seg)
                try:
                    _write_picture_from_fh(fh, seg, jpg_file)
                except OSError as error:
                    print(
                        f"Error: Failed to extract picture {seg.start_dt}: {error}",
                        file=sys.stderr,
                    )
    except OSError as error:
        print(
            f"Error: Failed to open picture container {source_path}: {error}",
            file=sys.stderr,
        )


def extract_all_pictures(
    segments: list[RecordingSegment],
    camera_dir: Path,
    *,
    from_time: str | None = None,
    to_time: str | None = None,
    output_dir: Path = Path("extracted"),
    replace: bool = True,
) -> None:
    from rich.progress import (
        BarColumn,  # pyright: ignore[reportMissingTypeStubs]
        Progress,
        TextColumn,
        TimeRemainingColumn,
    )

    start_dt, end_dt = parse_time_filters(from_time, to_time)
    # For pictures, start_dt and end_dt are equal, so standard overlap check works:
    to_process = [
        s
        for s in segments
        if (start_dt is None or s.end_dt >= start_dt)
        and (end_dt is None or s.start_dt < end_dt)
    ]

    try:
        output_dir.mkdir(parents=True, exist_ok=True)
    except OSError as error:
        raise OSError(f"Failed to create output directory '{output_dir}': {error}")

    if not replace:
        existing = {entry.name for entry in os.scandir(output_dir) if entry.is_file()}
        to_process = [s for s in to_process if _picture_filename(s) not in existing]

    print(f"{len(to_process)} of {len(segments)} pictures will be extracted")
    if not to_process:
        return

    # Batch by source container file so each worker reuses one open file handle
    by_source: dict[str, list[RecordingSegment]] = {}
    for seg in to_process:
        by_source.setdefault(seg.source_file_name, []).append(seg)

    batch_size = 128
    batches = [
        file_segs[i : i + batch_size]
        for file_segs in by_source.values()
        for i in range(0, len(file_segs), batch_size)
    ]

    with Progress(
        TextColumn("[bold blue]{task.description}"),
        BarColumn(),
        TextColumn("[progress.percentage]{task.percentage:>3.0f}%"),
        TextColumn("({task.completed}/{task.total} pictures)"),
        TimeRemainingColumn(),
    ) as progress:
        task_id = progress.add_task("Extracting pictures...", total=len(to_process))

        max_workers = min(16, os.cpu_count() or 1)
        with ThreadPoolExecutor(max_workers=max_workers) as executor:
            futures = {
                executor.submit(_extract_picture_batch, batch, camera_dir, output_dir): len(
                    batch
                )
                for batch in batches
            }
            for future in as_completed(futures):
                try:
                    future.result()
                except Exception as error:  # noqa: BLE001
                    progress.console.print(
                        f"[bold red]Error extracting picture: {error}[/bold red]",
                    )
                progress.advance(task_id, advance=futures[future])


def log_available_pictures(segments: list[RecordingSegment]) -> None:
    for i, seg in enumerate(segments):
        start = seg.start_dt.strftime("%Y-%m-%d %H:%M:%S")
        print(
            f"{i:>4}  {seg.source_file_name}  {start}  "
            f"({seg.raw.start_offset:09d} – {seg.raw.end_offset:09d})"
        )
