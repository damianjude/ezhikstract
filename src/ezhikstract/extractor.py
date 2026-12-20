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
    MAX_CONTAINER_FILE_SIZE,
    MAX_SEGMENTS_PER_SOURCE_FILE,
    IndexHeader,
    Segment,
    load_index,
)

_DATE_MASK: int = 0x00000000FFFFFFFF  # lower 32 bits of the 64-bit time field
MIN_VALID_TIMESTAMP: int = 1577836800  # 2020-01-01 00:00:00 UTC


@dataclass
class RecordingSegment:
    raw: Segment

    start_dt: datetime
    end_dt: datetime

    source_file_index: int
    source_file_segment_index: int
    source_file_name: str  # e.g. "hiv00002.mp4"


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

    if from_time is not None:
        try:
            start_dt = datetime.strptime(from_time, fmt).replace(tzinfo=timezone.utc)
        except ValueError:
            raise ValueError(
                f"Invalid --from time format. Expected 'YYYY-MM-DD HH:MM:SS', "
                f"got '{from_time}'"
            )

    if to_time is not None:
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
    return {p.name.lower(): p.name for p in camera_dir.iterdir() if p.is_file()}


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


def _resolve_index_path(
    camera_dir: Path,
    primary_name: str,
    backup_name: str,
    existing_files: dict[str, str],
) -> Path:
    actual = existing_files.get(primary_name.lower()) or existing_files.get(
        backup_name.lower()
    )
    return camera_dir / (actual or primary_name)


def _build_recording_segments(
    raw_items: list[tuple[int, int, Segment]],
    existing_files: dict[str, str],
    extension: str,
    label: str,
    *,
    initial_skipped: int = 0,
) -> list[RecordingSegment]:
    """Validate raw index entries, discard overwritten slots, and sort by start time."""
    segments_by_file: dict[int, list[RecordingSegment]] = {}
    skipped = initial_skipped

    for file_index, slot_index, seg in raw_items:
        start_ts = seg.start_time_raw & _DATE_MASK
        end_ts = seg.end_time_raw & _DATE_MASK
        if (
            seg.start_offset >= seg.end_offset
            or seg.end_offset > MAX_CONTAINER_FILE_SIZE
            or start_ts < MIN_VALID_TIMESTAMP
            or start_ts > end_ts
        ):
            skipped += 1
            continue

        source_name = f"hiv{file_index:05d}.{extension}"
        actual_name = existing_files.get(source_name.lower())
        if not actual_name:
            skipped += 1
            continue
        source_name = actual_name

        segments_by_file.setdefault(file_index, []).append(
            RecordingSegment(
                raw=seg,
                start_dt=datetime.fromtimestamp(start_ts, tz=timezone.utc),
                end_dt=datetime.fromtimestamp(end_ts, tz=timezone.utc),
                source_file_index=file_index,
                source_file_segment_index=slot_index,
                source_file_name=source_name,
            )
        )

    segments = _filter_overwritten_segments(segments_by_file)
    segments.sort(key=lambda s: s.start_dt)

    summary = f"Found {len(segments)} {label}"
    if skipped:
        summary += f", skipped {skipped} invalid"
    print(summary)

    return segments


def process_segments(camera_dir: Path) -> tuple[IndexHeader, list[RecordingSegment]]:
    """
    Parse index00.bin (or index01.bin backup), map each segment to its container,
    and return a time-sorted list of valid RecordingSegments.
    """
    existing_files = _scan_existing_files(camera_dir)
    index_path = _resolve_index_path(
        camera_dir, "index00.bin", "index01.bin", existing_files
    )

    try:
        header, raw_segments = load_index(index_path)
    except FileNotFoundError:
        raise FileNotFoundError(
            f"Index file index00.bin (or index01.bin) not found in '{camera_dir}'."
        )
    except OSError as error:
        raise OSError(f"Failed to read index file '{index_path}': {error}")

    raw_items = [
        (
            flat_idx // MAX_SEGMENTS_PER_SOURCE_FILE,
            flat_idx % MAX_SEGMENTS_PER_SOURCE_FILE,
            seg,
        )
        for flat_idx, seg in enumerate(raw_segments)
        if seg.end_time_raw != 0
    ]
    return header, _build_recording_segments(
        raw_items, existing_files, "mp4", "recordings"
    )


def _run_ffmpeg_extract(source_url: str, mp4_file: Path) -> tuple[bool, str]:
    cmd = [
        imageio_ffmpeg.get_ffmpeg_exe(),
        "-loglevel",
        "error",
        "-err_detect",
        "ignore_err",
        "-f",
        "mpeg",
        "-i",
        source_url,
        "-c:v",
        "copy",
        "-tag:v",
        "hvc1",
        "-c:a",
        "copy",
        "-y",
        str(mp4_file),
    ]

    try:
        # shortcut: fixed 30s per-segment timeout; scale with segment_len
        # if huge clips time out on slow SD card readers.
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
    Extract one MPEG-PS recording segment from source .mp4 container and remux
    into .mp4 via FFmpeg's subfile protocol (stream-copying HEVC as hvc1 and audio).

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

    if segment.raw.start_offset >= segment.raw.end_offset:
        return None

    source_path = camera_dir / segment.source_file_name
    try:
        with open(source_path, "rb") as fh:
            fh.seek(segment.raw.start_offset)
            head = fh.read(4)
    except (OSError, ValueError) as error:
        print(
            f"Error: Failed to read segment {segment.start_dt} from "
            f"{source_path}: {error}",
            file=sys.stderr,
        )
        return None

    if head != b"\x00\x00\x01\xba":
        print(
            f"Warning: Segment {segment.start_dt} lacks MPEG-PS pack start code.",
            file=sys.stderr,
        )
        return None

    source_url = (
        f"subfile,,start,{segment.raw.start_offset},end,{segment.raw.end_offset},,:"
        f"file:{source_path}"
    )

    tmp_out: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            suffix=".tmp.mp4",
            dir=output_dir,
            delete=False,
        ) as tmp_mp4:
            tmp_out = Path(tmp_mp4.name)

        success, stderr_text = _run_ffmpeg_extract(source_url, tmp_out)
        if success:
            os.replace(tmp_out, mp4_file)
            tmp_out = None
            return mp4_file

        print(
            f"Warning: Failed to extract segment {segment.start_dt}.\n"
            f"ffmpeg stderr: {stderr_text}",
            file=sys.stderr,
        )
        return None
    except Exception as error:  # noqa: BLE001
        print(f"Failed to extract segment {segment.start_dt}: {error}", file=sys.stderr)
        return None
    finally:
        if tmp_out is not None:
            try:
                tmp_out.unlink(missing_ok=True)
            except OSError:
                pass


def extract_all_segments(
    segments: list[RecordingSegment],
    camera_dir: Path,
    *,
    from_time: str | None = None,
    to_time: str | None = None,
    output_dir: Path = Path("./recordings"),
    replace: bool = True,
) -> int:
    """
    Extract recording segments (already time-sorted by start_dt), merging each day's
    output into a single .mp4 in output_dir.

    Time filters use "YYYY-MM-DD HH:MM:SS" format (UTC).
    Returns the number of failed segment extractions and failed daily merges.
    """
    from rich.progress import (
        BarColumn,  # pyright: ignore[reportMissingTypeStubs]
        Progress,
        TextColumn,
        TimeRemainingColumn,
    )

    from .merger import merge_day

    start_dt, end_dt = parse_time_filters(from_time, to_time)
    to_process = [
        s
        for s in segments
        if (start_dt is None or s.end_dt > start_dt or s.start_dt >= start_dt)
        and (end_dt is None or s.start_dt < end_dt)
    ]

    print(f"{len(to_process)} of {len(segments)} segments will be extracted")
    if not to_process:
        return 0

    # Fail fast if FFmpeg binary is missing before spawning worker threads
    imageio_ffmpeg.get_ffmpeg_exe()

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
    ) -> bool:
        try:
            if extracted:
                return merge_day(extracted, out_path, replace=replace) is not None
            return True
        finally:
            tmpdir.cleanup()

    max_workers = min(16, os.cpu_count() or 1)
    pending_merges: deque[Future[bool]] = deque()
    failures = 0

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
                        if not pending_merges.popleft().result():
                            failures += 1

                    tmpdir_obj = tempfile.TemporaryDirectory(dir=output_dir)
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
                                else:
                                    failures += 1
                            except Exception as error:  # noqa: BLE001
                                failures += 1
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
                        # Stop queued work and wait for running workers before deleting
                        extract_executor.shutdown(wait=True, cancel_futures=True)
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
                    if not pending_merges.popleft().result():
                        failures += 1

    return failures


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
    Parse index00p.bin (or index01p.bin backup), map each entry to its container,
    and return a time-sorted list of valid RecordingSegments for pictures.
    """
    from .parser import _load_picture_index_with_skipped

    existing_files = _scan_existing_files(camera_dir)
    index_path = _resolve_index_path(
        camera_dir, "index00p.bin", "index01p.bin", existing_files
    )

    try:
        header, raw_segments, skipped_invalid = _load_picture_index_with_skipped(
            index_path
        )
    except FileNotFoundError:
        raise FileNotFoundError(
            f"Index file index00p.bin (or index01p.bin) not found in '{camera_dir}'."
        )
    except OSError as error:
        raise OSError(f"Failed to read index file '{index_path}': {error}")

    raw_items = [(source_file_index, 0, seg) for source_file_index, seg in raw_segments]
    return header, _build_recording_segments(
        raw_items,
        existing_files,
        "pic",
        "pictures",
        initial_skipped=skipped_invalid,
    )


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
    # shortcut: reads full picture span (up to 256 MiB) into RAM; real snapshots
    # are <50 KiB. Cap or stream if corrupt huge-span entries occur.
    raw = fh.read(segment.raw.end_offset - segment.raw.start_offset)

    # Require JPEG SOI marker (0xFFD8) at offset 0
    if not raw.startswith(b"\xff\xd8"):
        print(
            f"Error: Missing JPEG SOI in segment {segment.start_dt}",
            file=sys.stderr,
        )
        return None

    # Require and trim past the last JPEG EOI marker (0xFFD9)
    eoi_idx = raw.rfind(b"\xff\xd9")
    if eoi_idx == -1:
        print(
            f"Error: Missing JPEG EOI in segment {segment.start_dt}",
            file=sys.stderr,
        )
        return None
    raw = raw[: eoi_idx + 2]

    tmp_out: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            suffix=".tmp.jpg",
            dir=jpg_file.parent,
            delete=False,
        ) as tmp_jpg:
            tmp_out = Path(tmp_jpg.name)
            tmp_jpg.write(raw)
        os.replace(tmp_out, jpg_file)
        tmp_out = None
    finally:
        if tmp_out is not None:
            tmp_out.unlink(missing_ok=True)
    return jpg_file


def _extract_picture_batch(
    batch: list[RecordingSegment],
    camera_dir: Path,
    output_dir: Path,
) -> int:
    failures = 0
    source_path = camera_dir / batch[0].source_file_name
    try:
        with open(source_path, "rb") as fh:
            for seg in batch:
                if seg.raw.start_offset >= seg.raw.end_offset:
                    failures += 1
                    continue
                jpg_file = output_dir / _picture_filename(seg)
                try:
                    if _write_picture_from_fh(fh, seg, jpg_file) is None:
                        failures += 1
                except OSError as error:
                    failures += 1
                    print(
                        f"Error: Failed to extract picture {seg.start_dt}: {error}",
                        file=sys.stderr,
                    )
    except OSError as error:
        print(
            f"Error: Failed to open picture container {source_path}: {error}",
            file=sys.stderr,
        )
        return len(batch)
    return failures


def extract_all_pictures(
    segments: list[RecordingSegment],
    camera_dir: Path,
    *,
    from_time: str | None = None,
    to_time: str | None = None,
    output_dir: Path = Path("./pictures"),
    replace: bool = True,
) -> int:
    """
    Extract picture segments to JPEG files in output_dir.

    Returns the number of failed picture extractions.
    """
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

    if not replace and output_dir.exists():
        with os.scandir(output_dir) as entries:
            existing = {entry.name for entry in entries if entry.is_file()}
        to_process = [s for s in to_process if _picture_filename(s) not in existing]

    print(f"{len(to_process)} of {len(segments)} pictures will be extracted")
    if not to_process:
        return 0

    try:
        output_dir.mkdir(parents=True, exist_ok=True)
    except OSError as error:
        raise OSError(f"Failed to create output directory '{output_dir}': {error}")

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

    failures = 0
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
            try:
                futures = {
                    executor.submit(
                        _extract_picture_batch, batch, camera_dir, output_dir
                    ): len(batch)
                    for batch in batches
                }
                for future in as_completed(futures):
                    try:
                        failures += future.result()
                    except Exception as error:  # noqa: BLE001
                        failures += futures[future]
                        progress.console.print(
                            f"[bold red]Error extracting picture: {error}[/bold red]",
                        )
                    progress.advance(task_id, advance=futures[future])
            except BaseException:
                executor.shutdown(wait=True, cancel_futures=True)
                raise

    return failures


def log_available_pictures(segments: list[RecordingSegment]) -> None:
    for i, seg in enumerate(segments):
        start = seg.start_dt.strftime("%Y-%m-%d %H:%M:%S")
        print(
            f"{i:>4}  {seg.source_file_name}  {start}  "
            f"({seg.raw.start_offset:09d} – {seg.raw.end_offset:09d})"
        )
