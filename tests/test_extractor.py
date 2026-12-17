"""
Tests for extractor.py

What needs testing:
- _is_valid_mpeg_ps
- process_segments & process_picture_segments
- extract_segment & extract_picture_segment
- extract_all_segments & extract_all_pictures

Important edge cases:
- Invalid MPEG-PS markers.
- Time filtering overlapping edges.
- Subprocess mocking for ffmpeg extraction.
"""

from collections.abc import Callable
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import pytest
from pytest_mock import MockerFixture

from ezhikstract.extractor import (
    RecordingSegment,
    extract_all_segments,
    extract_picture_segment,
    extract_segment,
    is_valid_mpeg_ps,
    parse_time_filters,
    process_picture_segments,
    process_segments,
)
from ezhikstract.parser import Segment


def test_is_valid_mpeg_ps(
    tmp_path: Path, create_valid_mpeg_ps: Callable[..., Path]
) -> None:
    """Valid and invalid MPEG headers should be recognized."""
    # Valid with system header
    valid_file: Path = create_valid_mpeg_ps("valid.mp4")
    assert is_valid_mpeg_ps(valid_file, offset=0) is True

    # Valid MPEG-PS Pack Header (0x000001BA + 0x40) WITHOUT System Header (0x000001BB)
    valid_no_sys = tmp_path / "valid_no_sys.mp4"
    valid_no_sys.write_bytes(b"\x00\x00\x01\xba\x40" + b"\x00" * 100)
    assert is_valid_mpeg_ps(valid_no_sys, offset=0) is True

    # Invalid (missing marker)
    invalid_file = tmp_path / "invalid.mp4"
    invalid_file.write_bytes(b"\x00" * 2048)
    assert is_valid_mpeg_ps(invalid_file, offset=0) is False

    # Invalid (too short)
    short_file = tmp_path / "short.mp4"
    short_file.write_bytes(b"\x00\x00")
    assert is_valid_mpeg_ps(short_file, offset=0) is False

    # File not found
    assert is_valid_mpeg_ps(tmp_path / "missing.mp4", offset=0) is False


def test_process_segments(camera_dir: Path) -> None:
    """process_segments should discover available videos in camera directory."""
    header, segments = process_segments(camera_dir)
    assert header.av_files == 1
    assert len(segments) == 2
    assert segments[0].source_file_name == "hiv00000.mp4"
    # Ensure it's parsed as datetime
    assert isinstance(segments[0].start_dt, datetime)


def test_process_segments_missing_source_file(camera_dir: Path) -> None:
    """If the source hivXXXXX.mp4 is missing, the segments are skipped gracefully."""
    (camera_dir / "hiv00000.mp4").unlink()

    _, segments = process_segments(camera_dir)
    assert len(segments) == 0


def test_process_segments_unfinalized_active_file(tmp_path: Path) -> None:
    """Ensure active/unfinalized files (segment_count=0) are processed."""
    import struct

    from ezhikstract.parser import MAX_SEGMENTS_PER_SOURCE_FILE, SEGMENT_RECORD_LENGTH

    cam_dir = tmp_path / "camera_active"
    cam_dir.mkdir()

    # 2 files total
    num_files = 2
    header_bytes = struct.pack(
        "<QIIII1176s76sI",
        1,
        3,
        num_files,
        num_files,
        1,
        b"\x00" * 1176,
        b"\x00" * 76,
        0,
    )

    # File 0 covers seg0, File 1 (active) covers seg1
    rec0 = struct.pack("<IIII16x", 0, 5, 1672574000, 1672574408)
    rec1 = struct.pack("<IIII16x", 1, 0, 0, 0)
    file_records = rec0 + rec1

    # Segment for File 0 (timestamp 1672574400, inside rec0 range)
    seg0 = struct.pack("<8xQQ16xII32x", 1672574400, 1672574405, 0, 1024)
    # Segment for File 1 (timestamp 1672580000 -> active file hiv00001)
    seg1 = struct.pack("<8xQQ16xII32x", 1672580000, 1672580005, 0, 1024)

    # Pad segments array up to 2 * MAX_SEGMENTS_PER_SOURCE_FILE
    segments_bytes = seg0 + b"\x00" * (
        SEGMENT_RECORD_LENGTH * (MAX_SEGMENTS_PER_SOURCE_FILE - 1)
    )
    segments_bytes += seg1 + b"\x00" * (
        SEGMENT_RECORD_LENGTH * (MAX_SEGMENTS_PER_SOURCE_FILE - 1)
    )

    index_path = cam_dir / "index00.bin"
    index_path.write_bytes(header_bytes + file_records + segments_bytes)

    # Create video files for both
    valid_mpeg = (
        b"\x00\x00\x01\xba\x40" + b"\x00" * 100 + b"\x00\x00\x01\xbb" + b"\x00" * 2000
    )
    (cam_dir / "hiv00000.mp4").write_bytes(valid_mpeg)
    (cam_dir / "hiv00001.mp4").write_bytes(valid_mpeg)

    _, segments = process_segments(cam_dir)
    assert len(segments) == 2
    assert segments[0].source_file_name == "hiv00000.mp4"
    assert segments[1].source_file_name == "hiv00001.mp4"


def test_process_segments_backup_index01_fallback(
    tmp_path: Path,
    create_valid_index00: Callable[..., Path],
    create_valid_mpeg_ps: Callable[..., Path],
) -> None:
    """If index00.bin is missing but index01.bin exists, fallback to index01.bin."""
    cam_dir = tmp_path / "camera_backup"
    cam_dir.mkdir()
    index_path = create_valid_index00(num_files=1, num_segments=1)
    index_path.rename(cam_dir / "index01.bin")  # backup only

    mpeg_path = create_valid_mpeg_ps("hiv00000.mp4", 4096)
    mpeg_path.rename(cam_dir / "hiv00000.mp4")

    _, segments = process_segments(cam_dir)
    assert len(segments) == 1
    assert segments[0].source_file_name == "hiv00000.mp4"


def test_process_segments_slot_mapping_independent_of_timestamp_order(
    tmp_path: Path,
) -> None:
    """Slots belong to file index (slot // 256) even if timestamps reset on reboot."""
    import struct

    from ezhikstract.parser import MAX_SEGMENTS_PER_SOURCE_FILE, SEGMENT_RECORD_LENGTH

    cam_dir = tmp_path / "camera_reboot"
    cam_dir.mkdir()

    num_files = 2
    header_bytes = struct.pack(
        "<QIIII1176s76sI",
        1,
        3,
        num_files,
        num_files,
        1,
        b"\x00" * 1176,
        b"\x00" * 76,
        0,
    )
    # File 0 has 2026 timestamps, File 1 has a 2022 timestamp (simulating reboot)
    rec0 = struct.pack("<IIII16x", 0, 1, 1784339497, 1784339538)
    rec1 = struct.pack("<IIII16x", 1, 1, 1664582422, 1664582423)
    file_records = rec0 + rec1

    seg0 = struct.pack("<8xQQ16xII32x", 1784339497, 1784339538, 0, 1024)
    seg1 = struct.pack("<8xQQ16xII32x", 1664582422, 1664582423, 0, 1024)

    segments_bytes = seg0 + b"\x00" * (
        SEGMENT_RECORD_LENGTH * (MAX_SEGMENTS_PER_SOURCE_FILE - 1)
    )
    segments_bytes += seg1 + b"\x00" * (
        SEGMENT_RECORD_LENGTH * (MAX_SEGMENTS_PER_SOURCE_FILE - 1)
    )

    (cam_dir / "index00.bin").write_bytes(header_bytes + file_records + segments_bytes)
    (cam_dir / "hiv00000.mp4").write_bytes(b"\x00" * 1024)
    (cam_dir / "hiv00001.mp4").write_bytes(b"\x00" * 1024)

    _, segments = process_segments(cam_dir)
    assert len(segments) == 2
    # seg1 has earlier timestamp (2022), so after sorting by datetime it comes first
    assert segments[0].start_dt.year == 2022
    assert segments[0].source_file_name == "hiv00001.mp4"
    assert segments[0].source_file_index == 1
    assert segments[1].start_dt.year == 2026
    assert segments[1].source_file_name == "hiv00000.mp4"
    assert segments[1].source_file_index == 0


def test_process_picture_segments_backup_index01p_fallback(
    tmp_path: Path,
    create_valid_index00p: Callable[..., Path],
    create_valid_pic: Callable[..., Path],
) -> None:
    """If index00p.bin is missing but index01p.bin exists, fallback to index01p.bin."""
    cam_dir = tmp_path / "camera_pic_backup"
    cam_dir.mkdir()
    index_path = create_valid_index00p(num_segments=1)
    index_path.rename(cam_dir / "index01p.bin")

    pic_path = create_valid_pic("hiv00000.pic", 100)
    pic_path.rename(cam_dir / "hiv00000.pic")

    _, segments = process_picture_segments(cam_dir)
    assert len(segments) == 1
    assert segments[0].source_file_name == "hiv00000.pic"


def test_extract_segment_success(
    camera_dir: Path,
    tmp_path: Path,
    mock_ffmpeg: None,
    mocker: MockerFixture,
) -> None:
    """Mock subprocess.run to simulate successful extraction."""
    _, segments = process_segments(camera_dir)
    segment = segments[0]

    out_dir = tmp_path / "out"

    def mock_run(
        cmd: list[str],
        stdout: Any,
        stderr: Any,
        **kwargs: Any,
    ) -> MagicMock:
        # Create output file so stat().st_size > 0 passes
        mp4_out = Path(cmd[-1])
        mp4_out.parent.mkdir(parents=True, exist_ok=True)
        mp4_out.write_bytes(b"\x00" * 100)
        res: MagicMock = mocker.MagicMock()
        res.returncode = 0
        res.stderr = b""
        return res

    mock_sub_run: MagicMock = mocker.patch("subprocess.run", side_effect=mock_run)

    result = extract_segment(segment, camera_dir, out_dir, replace=True)

    assert result is not None
    assert result.parent == out_dir
    assert result.suffix == ".mp4"
    mock_sub_run.assert_called()


def test_extract_segment_ffmpeg_failure(
    camera_dir: Path,
    tmp_path: Path,
    mock_ffmpeg: None,
    mocker: MockerFixture,
) -> None:
    """If ffmpeg fails, it should clean up the output file and return None."""
    _, segments = process_segments(camera_dir)
    segment = segments[0]

    mock_res: MagicMock = mocker.MagicMock()
    mock_res.returncode = 1
    mock_res.stderr = b"Error parsing stream"
    mocker.patch("subprocess.run", return_value=mock_res)

    out_dir = tmp_path / "out"
    result = extract_segment(segment, camera_dir, out_dir, replace=True)

    assert result is None


def test_extract_all_segments(
    camera_dir: Path,
    tmp_path: Path,
    mock_ffmpeg: None,
    mocker: MockerFixture,
) -> None:
    """Extracting all segments should handle concurrency and call merger."""
    _, segments = process_segments(camera_dir)

    def mock_extract(
        seg: RecordingSegment, cam: Path, out: Path, replace: bool
    ) -> Path:
        p: Path = out / "dummy.mp4"
        p.touch(exist_ok=True)
        return p

    # Mock extract_segment to bypass real extraction logic inside the ThreadPoolExecutor
    mock_extract_segment: MagicMock = mocker.patch(
        "ezhikstract.extractor.extract_segment", side_effect=mock_extract
    )
    mock_merge: MagicMock = mocker.patch("ezhikstract.merger.merge_day")

    out_dir = tmp_path / "recordings"
    extract_all_segments(segments, camera_dir, output_dir=out_dir)

    assert mock_extract_segment.call_count == len(segments)
    mock_merge.assert_called_once()


def test_extract_all_segments_time_filter(
    camera_dir: Path, tmp_path: Path, mocker: MockerFixture
) -> None:
    """Time filters should correctly exclude segments outside the range."""
    # Create two segments, manually bypassing parser for speed
    seg1 = RecordingSegment(
        raw=Segment(0, 0, 0, 0),
        start_dt=datetime(2023, 1, 1, 12, 0, 0, tzinfo=timezone.utc),
        end_dt=datetime(2023, 1, 1, 12, 5, 0, tzinfo=timezone.utc),
        source_file_index=0,
        source_file_segment_index=0,
        source_file_name="test.mp4",
    )

    mock_extract: MagicMock = mocker.patch("ezhikstract.extractor.extract_segment")
    mocker.patch("ezhikstract.merger.merge_day")

    # Time filter completely outside segment
    extract_all_segments([seg1], camera_dir, from_time="2023-01-01 13:00:00")
    mock_extract.assert_not_called()

    # Time filter overlaps segment
    extract_all_segments([seg1], camera_dir, from_time="2023-01-01 11:00:00")
    mock_extract.assert_called_once()


def test_process_picture_segments(
    tmp_path: Path,
    create_valid_index00p: Callable[..., Path],
    create_valid_pic: Callable[..., Path],
) -> None:
    """Valid picture directories should be processed."""
    cam_dir = tmp_path / "camera"
    cam_dir.mkdir()

    index_path: Path = create_valid_index00p(1)
    index_path.rename(cam_dir / "index00p.bin")

    pic_path: Path = create_valid_pic("hiv00000.pic", 200)
    pic_path.rename(cam_dir / "hiv00000.pic")

    header, segments = process_picture_segments(cam_dir)
    assert header.av_files == 1
    assert len(segments) == 1
    assert segments[0].source_file_name == "hiv00000.pic"


def test_extract_picture_segment(tmp_path: Path) -> None:
    """Pictures are extracted by slicing bytes and trimming SOI/EOI padding."""
    cam_dir = tmp_path / "camera"
    cam_dir.mkdir()

    # Raw picture data with 4 leading padding bytes, JPEG payload, and 3 trailing bytes
    lead_pad = b"\x00\x00\x00\x00"
    jpeg = (
        b"\xff\xd8\xff\xe0\x00\x10JFIF\x00\x01\x01\x00\x00\x01\x00\x01\x00\x00\xff\xd9"
    )
    trail_pad = b"\x00\x00\x00"
    raw_payload = lead_pad + jpeg + trail_pad
    (cam_dir / "hiv00000.pic").write_bytes(raw_payload)

    out_dir = tmp_path / "out"

    seg = RecordingSegment(
        raw=Segment(
            start_time_raw=123,
            end_time_raw=123,
            start_offset=0,
            end_offset=len(raw_payload),
        ),
        start_dt=datetime(2023, 1, 1, 12, 0, 0, tzinfo=timezone.utc),
        end_dt=datetime(2023, 1, 1, 12, 0, 0, tzinfo=timezone.utc),
        source_file_index=0,
        source_file_segment_index=0,
        source_file_name="hiv00000.pic",
    )

    result = extract_picture_segment(seg, cam_dir, out_dir, replace=True)
    assert result is not None
    assert result.exists()

    data = result.read_bytes()
    assert data.startswith(b"\xff\xd8")
    assert data.endswith(b"\xff\xd9")
    assert len(data) == 22


def test_parse_time_filters() -> None:
    """parse_time_filters should parse valid UTC timestamps or raise ValueError."""
    s, e = parse_time_filters(None, None)
    assert s is None and e is None

    s, e = parse_time_filters("2023-01-01 10:00:00", "2023-01-01 12:00:00")
    assert s == datetime(2023, 1, 1, 10, 0, 0, tzinfo=timezone.utc)
    assert e == datetime(2023, 1, 1, 12, 0, 0, tzinfo=timezone.utc)

    with pytest.raises(ValueError, match="Invalid --from time format"):
        parse_time_filters("invalid", None)

    with pytest.raises(ValueError, match="Invalid --to time format"):
        parse_time_filters(None, "invalid")


def test_extract_segment_aligns_mpeg_ps_start(
    tmp_path: Path, mocker: MockerFixture
) -> None:
    """extract_segment should align to 0x000001 start code within leading padding."""
    cam_dir = tmp_path / "camera"
    cam_dir.mkdir()
    out_dir = tmp_path / "out"

    # Segment data with 12 bytes of proprietary header preceding MPEG-PS start code
    prefix = b"\xaa\xbb\xcc\xdd" * 3
    mpeg_ps = b"\x00\x00\x01\xba\x40" + b"\x00" * 100
    (cam_dir / "hiv00000.mp4").write_bytes(prefix + mpeg_ps)

    seg = RecordingSegment(
        raw=Segment(
            start_time_raw=1672574400,
            end_time_raw=1672574405,
            start_offset=0,
            end_offset=len(prefix + mpeg_ps),
        ),
        start_dt=datetime(2023, 1, 1, 12, 0, 0, tzinfo=timezone.utc),
        end_dt=datetime(2023, 1, 1, 12, 0, 5, tzinfo=timezone.utc),
        source_file_index=0,
        source_file_segment_index=0,
        source_file_name="hiv00000.mp4",
    )

    captured_cmds: list[list[str]] = []

    def mock_run(
        cmd: list[str],
        stdout: Any,
        stderr: Any,
        **kwargs: Any,
    ) -> MagicMock:
        captured_cmds.append(cmd)
        res: MagicMock = mocker.MagicMock()
        res.returncode = 0
        res.stderr = b""
        # Write output file
        mp4_out = Path(cmd[-1])
        mp4_out.write_bytes(b"\x00" * 50)
        return res

    mocker.patch("subprocess.run", side_effect=mock_run)

    result = extract_segment(seg, cam_dir, out_dir, replace=True)
    assert result is not None
    assert len(captured_cmds) == 1
    # Verify the subfile URL aligns past the 12-byte proprietary prefix
    input_arg = captured_cmds[0][captured_cmds[0].index("-i") + 1]
    assert input_arg.startswith(f"subfile,,start,12,end,{len(prefix + mpeg_ps)},,:")


def test_parse_time_filters_invalid_range() -> None:
    """parse_time_filters should raise ValueError when --from is >= --to."""
    with pytest.raises(ValueError, match="Invalid time filter range: --from"):
        parse_time_filters("2026-08-01 12:00:00", "2026-07-01 12:00:00")

    with pytest.raises(ValueError, match="Invalid time filter range: --from"):
        parse_time_filters("2026-08-01 12:00:00", "2026-08-01 12:00:00")


def test_extract_picture_segment_missing_soi(tmp_path: Path) -> None:
    """extract_picture_segment returns None when data lacks JPEG SOI marker."""
    cam_dir = tmp_path / "camera"
    cam_dir.mkdir()
    out_dir = tmp_path / "out"

    raw_corrupted = b"\x00\x00\x00\x00" * 10
    (cam_dir / "hiv00000.pic").write_bytes(raw_corrupted)

    seg = RecordingSegment(
        raw=Segment(
            start_time_raw=123,
            end_time_raw=123,
            start_offset=0,
            end_offset=len(raw_corrupted),
        ),
        start_dt=datetime(2023, 1, 1, 12, 0, 0, tzinfo=timezone.utc),
        end_dt=datetime(2023, 1, 1, 12, 0, 0, tzinfo=timezone.utc),
        source_file_index=0,
        source_file_segment_index=0,
        source_file_name="hiv00000.pic",
    )

    result = extract_picture_segment(seg, cam_dir, out_dir, replace=True)
    assert result is None
    # No file should have been written to out_dir
    assert len(list(out_dir.glob("*.jpg"))) == 0


def test_extract_segment_missing_start_code(
    tmp_path: Path, mocker: MockerFixture
) -> None:
    """extract_segment returns None without calling FFmpeg if 0x000001 missing."""
    cam_dir = tmp_path / "camera"
    cam_dir.mkdir()
    out_dir = tmp_path / "out"

    raw_corrupted = b"\xff\xff\xff\xff" * 100
    (cam_dir / "hiv00000.mp4").write_bytes(raw_corrupted)

    mock_run: MagicMock = mocker.patch("subprocess.run")

    seg = RecordingSegment(
        raw=Segment(
            start_time_raw=1672574400,
            end_time_raw=1672574405,
            start_offset=0,
            end_offset=len(raw_corrupted),
        ),
        start_dt=datetime(2023, 1, 1, 12, 0, 0, tzinfo=timezone.utc),
        end_dt=datetime(2023, 1, 1, 12, 0, 5, tzinfo=timezone.utc),
        source_file_index=0,
        source_file_segment_index=0,
        source_file_name="hiv00000.mp4",
    )

    result = extract_segment(seg, cam_dir, out_dir, replace=True)
    assert result is None
    mock_run.assert_not_called()


def test_process_segments_case_insensitive_filename(
    tmp_path: Path,
    create_valid_index00: Callable[..., Path],
    create_valid_mpeg_ps: Callable[..., Path],
) -> None:
    """process_segments should match uppercase container files (e.g. HIV00000.MP4)."""
    cam_dir = tmp_path / "camera_caps"
    cam_dir.mkdir()
    index_path = create_valid_index00(num_files=1, num_segments=1)
    index_path.rename(cam_dir / "index00.bin")

    mpeg_path = create_valid_mpeg_ps("HIV00000.MP4", 4096)
    mpeg_path.rename(cam_dir / "HIV00000.MP4")

    _, segments = process_segments(cam_dir)
    assert len(segments) == 1
    assert segments[0].source_file_name == "HIV00000.MP4"


def test_process_segments_filters_overwritten_round_robin_slots(tmp_path: Path) -> None:
    """Discard overwritten older-pass slots while keeping intact ones."""
    import struct

    from ezhikstract.parser import (
        FILE_RECORD_LENGTH,
        MAX_SEGMENTS_PER_SOURCE_FILE,
        SEGMENT_RECORD_LENGTH,
    )

    cam_dir = tmp_path / "camera_rr"
    cam_dir.mkdir()

    header = struct.pack(
        "<QIIII1176s76sI", 1, 3, 1, 1, 0, b"\x00" * 1176, b"\x00" * 76, 0
    )
    file_record = b"\x00" * FILE_RECORD_LENGTH
    empty_slot = b"\x00" * SEGMENT_RECORD_LENGTH
    table = bytearray(empty_slot * MAX_SEGMENTS_PER_SOURCE_FILE)

    def put(slot: int, ts: int, start_off: int, end_off: int) -> None:
        off = slot * SEGMENT_RECORD_LENGTH
        table[off : off + SEGMENT_RECORD_LENGTH] = struct.pack(
            "<8xQQ16xII32x", ts, ts + 10, start_off, end_off
        )

    # New pass occupies 0..5000 (slots 0..1)
    put(0, 1797000000, 0, 2500)
    put(1, 1797000020, 2500, 5000)
    # Older pass: slot 2 (4000..5500) is overlapped by new pass (< 5000),
    # slot 3 (5500..7000) is beyond new pass write head and still intact.
    put(2, 1790000000, 4000, 5500)
    put(3, 1790000020, 5500, 7000)

    (cam_dir / "index00.bin").write_bytes(header + file_record + bytes(table))
    (cam_dir / "hiv00000.mp4").write_bytes(b"\x00" * 8192)

    _, segments = process_segments(cam_dir)
    assert [(s.source_file_segment_index, s.raw.start_offset) for s in segments] == [
        (3, 5500),
        (0, 0),
        (1, 2500),
    ]


def test_process_picture_segments_filters_overwritten_round_robin_slots(
    tmp_path: Path,
) -> None:
    """Drop overwritten picture slots after wrap while keeping intact ones."""
    import struct

    from ezhikstract.parser import (
        FILE_RECORD_LENGTH,
        MAX_PIC_SEGMENTS_PER_SOURCE_FILE,
        SEGMENT_RECORD_LENGTH_PIC,
    )

    cam_dir = tmp_path / "camera_pic_rr"
    cam_dir.mkdir()

    av_files = 2
    header = struct.pack(
        "<QIIII1176s76sI", 1, 3, av_files, 1, 1, b"\x00" * 1176, b"\x00" * 76, 0
    )
    file_records = b"\x00" * FILE_RECORD_LENGTH * av_files
    empty_slot = b"\x00" * SEGMENT_RECORD_LENGTH_PIC
    table = bytearray(empty_slot * (av_files * MAX_PIC_SEGMENTS_PER_SOURCE_FILE))

    def put(file_idx: int, slot: int, ts: int, start_off: int, end_off: int) -> None:
        off = (
            file_idx * MAX_PIC_SEGMENTS_PER_SOURCE_FILE + slot
        ) * SEGMENT_RECORD_LENGTH_PIC
        table[off : off + SEGMENT_RECORD_LENGTH_PIC] = struct.pack(
            "<4s4xQQ16xII48x", b"\x0d\x00\x01\x00", ts, ts, start_off, end_off
        )

    put(0, 0, 1796000000, 0, 1000)
    # File 1 wraps at slot 1: slot 0 is 0..500, slot 1 (300..500) is overwritten,
    # slot 2 (600..900) is intact (>= 500).
    put(1, 0, 1797000000, 0, 500)
    put(1, 1, 1785000000, 300, 500)
    put(1, 2, 1785000010, 600, 900)

    (cam_dir / "index00p.bin").write_bytes(header + file_records + bytes(table))
    (cam_dir / "hiv00000.pic").write_bytes(b"\xff\xd8\xff" + b"\x00" * 1000)
    (cam_dir / "hiv00001.pic").write_bytes(b"\xff\xd8\xff" + b"\x00" * 1000)

    _, segments = process_picture_segments(cam_dir)
    assert [(s.source_file_index, s.raw.start_offset) for s in segments] == [
        (1, 600),
        (0, 0),
        (1, 0),
    ]


def test_extract_all_pictures_batches_and_no_replace(tmp_path: Path) -> None:
    """extract_all_pictures extracts batches cleanly and honors replace=False."""
    from ezhikstract.extractor import extract_all_pictures

    cam_dir = tmp_path / "camera"
    cam_dir.mkdir()
    out_dir = tmp_path / "pics"

    jpeg1 = b"\xff\xd8\xff\xe0\x00\x02\xff\xd9"
    jpeg2 = b"\xff\xd8\xff\xe1\x00\x02\xff\xd9"
    (cam_dir / "hiv00000.pic").write_bytes(jpeg1 + b"\x00\x00" + jpeg2)

    segs = [
        RecordingSegment(
            raw=Segment(1700000000, 1700000000, 0, len(jpeg1) + 2),
            start_dt=datetime(2023, 11, 14, 22, 13, 20, tzinfo=timezone.utc),
            end_dt=datetime(2023, 11, 14, 22, 13, 20, tzinfo=timezone.utc),
            source_file_index=0,
            source_file_segment_index=0,
            source_file_name="hiv00000.pic",
        ),
        RecordingSegment(
            raw=Segment(
                1700000010, 1700000010, len(jpeg1) + 2, len(jpeg1) + 2 + len(jpeg2)
            ),
            start_dt=datetime(2023, 11, 14, 22, 13, 30, tzinfo=timezone.utc),
            end_dt=datetime(2023, 11, 14, 22, 13, 30, tzinfo=timezone.utc),
            source_file_index=0,
            source_file_segment_index=0,
            source_file_name="hiv00000.pic",
        ),
    ]

    extract_all_pictures(segs, cam_dir, output_dir=out_dir, replace=True)
    written = sorted(out_dir.glob("*.jpg"))
    assert len(written) == 2
    assert written[0].read_bytes() == jpeg1
    assert written[1].read_bytes() == jpeg2

    # Sentinel content must be preserved when replace=False
    written[0].write_bytes(b"keep-me")
    extract_all_pictures(segs, cam_dir, output_dir=out_dir, replace=False)
    assert written[0].read_bytes() == b"keep-me"


def test_extract_segment_fallback_to_opus(
    camera_dir: Path,
    tmp_path: Path,
    mock_ffmpeg: None,
    mocker: MockerFixture,
) -> None:
    """When stream-copy audio fails, extract_segment falls back to libopus."""
    _, segments = process_segments(camera_dir)
    out_dir = tmp_path / "out"
    calls: list[list[str]] = []

    def mock_run(cmd: list[str], **kwargs: Any) -> MagicMock:
        calls.append(cmd)
        res: MagicMock = mocker.MagicMock()
        if "copy" in cmd and "-c:a" in cmd and cmd[cmd.index("-c:a") + 1] == "copy":
            res.returncode = 1
            res.stderr = b"aac copy failed"
        else:
            Path(cmd[-1]).write_bytes(b"\x00" * 64)
            res.returncode = 0
            res.stderr = b""
        return res

    mocker.patch("subprocess.run", side_effect=mock_run)
    result = extract_segment(segments[0], camera_dir, out_dir, replace=True)

    assert result is not None
    assert len(calls) == 2
    assert calls[1][calls[1].index("-c:a") + 1] == "libopus"


def test_extract_all_segments_multiday_and_no_replace(
    tmp_path: Path, mocker: MockerFixture
) -> None:
    """Multi-day extraction merges each day and skips existing days on replace=False."""
    cam_dir = tmp_path / "camera"
    cam_dir.mkdir()
    out_dir = tmp_path / "recordings"
    out_dir.mkdir()

    seg_day1 = RecordingSegment(
        raw=Segment(1672574400, 1672574410, 0, 100),
        start_dt=datetime(2023, 1, 1, 12, 0, 0, tzinfo=timezone.utc),
        end_dt=datetime(2023, 1, 1, 12, 0, 10, tzinfo=timezone.utc),
        source_file_index=0,
        source_file_segment_index=0,
        source_file_name="hiv00000.mp4",
    )
    seg_day2 = RecordingSegment(
        raw=Segment(1672660800, 1672660810, 100, 200),
        start_dt=datetime(2023, 1, 2, 12, 0, 0, tzinfo=timezone.utc),
        end_dt=datetime(2023, 1, 2, 12, 0, 10, tzinfo=timezone.utc),
        source_file_index=0,
        source_file_segment_index=1,
        source_file_name="hiv00000.mp4",
    )

    def fake_extract(
        seg: RecordingSegment, cam: Path, out: Path, replace: bool = True
    ) -> Path:
        p = out / f"{seg.source_file_segment_index}.mp4"
        p.write_bytes(b"mp4")
        return p

    mock_extract = mocker.patch(
        "ezhikstract.extractor.extract_segment", side_effect=fake_extract
    )

    def fake_merge(files: list[Path], out_path: Path, replace: bool = True) -> Path:
        out_path.write_bytes(b"merged")
        return out_path

    mock_merge = mocker.patch("ezhikstract.merger.merge_day", side_effect=fake_merge)

    extract_all_segments(
        [seg_day1, seg_day2], cam_dir, output_dir=out_dir, replace=True
    )
    assert mock_extract.call_count == 2
    assert mock_merge.call_count == 2
    assert (out_dir / "01012023 120000.mp4").exists()
    assert (out_dir / "02012023 120000.mp4").exists()

    # With replace=False, both existing daily files must be skipped
    mock_extract.reset_mock()
    mock_merge.reset_mock()
    extract_all_segments(
        [seg_day1, seg_day2], cam_dir, output_dir=out_dir, replace=False
    )
    mock_extract.assert_not_called()
    mock_merge.assert_not_called()
