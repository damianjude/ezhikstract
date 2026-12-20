"""
Tests for parser.py

What needs testing:
- parse_index_header
- VIDEO_SEGMENT_STRUCT & PICTURE_SEGMENT_STRUCT offsets
- load_video_index
- load_picture_index

Important edge cases:
- Invalid index file sizes (too small)
- Corrupted values (very large av_files) preventing memory exhaustion / tight loops.
- Empty (0 / 0xFFFFFFFF) slots skipped in picture index parsing.
- Max container size enforcement for picture entries.
"""

import struct
from collections.abc import Callable
from pathlib import Path

import pytest
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from ezhikstract.parser import (
    FILE_RECORD_LENGTH,
    HEADER_BUFFER_LENGTH,
    MAX_CONTAINER_FILE_SIZE,
    PICTURE_SEGMENT_STRUCT,
    SEGMENT_RECORD_LENGTH,
    VIDEO_SEGMENT_STRUCT,
    load_picture_index,
    load_video_index,
    parse_index_header,
)


@given(
    modify_counter=st.integers(min_value=0, max_value=2**64 - 1),
    index_version=st.integers(min_value=0, max_value=2**32 - 1),
    av_files=st.integers(min_value=0, max_value=2**32 - 1),
    next_file_no=st.integers(min_value=0, max_value=2**32 - 1),
    last_file_no=st.integers(min_value=0, max_value=2**32 - 1),
    cur_file_info=st.binary(min_size=1176, max_size=1176),
    unknown=st.binary(min_size=76, max_size=76),
    checksum=st.integers(min_value=0, max_value=2**32 - 1),
)
def test_parse_index_header_property(
    modify_counter: int,
    index_version: int,
    av_files: int,
    next_file_no: int,
    last_file_no: int,
    cur_file_info: bytes,
    unknown: bytes,
    checksum: int,
) -> None:
    """Property test: header parsing handles all valid unsigned int ranges."""
    data = struct.pack(
        "<QIIII1176s76sI",
        modify_counter,
        index_version,
        av_files,
        next_file_no,
        last_file_no,
        cur_file_info,
        unknown,
        checksum,
    )
    header = parse_index_header(data)
    assert header.modify_counter == modify_counter
    assert header.av_files == av_files
    assert header.checksum == checksum


@given(st.binary(min_size=0, max_size=HEADER_BUFFER_LENGTH - 1))
@settings(suppress_health_check=[HealthCheck.function_scoped_fixture])
def test_load_video_index_too_small(tmp_path: Path, data: bytes) -> None:
    """Loading an index file smaller than the header buffer should raise ValueError."""
    index_path = tmp_path / "index00.bin"
    index_path.write_bytes(data)

    with pytest.raises(ValueError, match="Index file is too small"):
        load_video_index(str(index_path))


@given(st.binary(min_size=0, max_size=HEADER_BUFFER_LENGTH - 1))
@settings(suppress_health_check=[HealthCheck.function_scoped_fixture])
def test_load_picture_index_too_small(tmp_path: Path, data: bytes) -> None:
    """Picture index file smaller than header buffer should raise ValueError."""
    index_path = tmp_path / "index00p.bin"
    index_path.write_bytes(data)

    with pytest.raises(ValueError, match="Index file is too small"):
        load_picture_index(str(index_path))


def test_load_video_index_valid(create_valid_index00: Callable[..., Path]) -> None:
    """Valid index files should be parsed, yielding the header and segments."""
    index_path: Path = create_valid_index00(num_files=2, num_segments=3)
    header, segments = load_video_index(str(index_path))

    assert header.av_files == 2
    assert len(segments) == 3
    assert segments[0].start_offset == 0
    assert segments[0].end_offset == 1024


def test_load_picture_index_valid(create_valid_index00p: Callable[..., Path]) -> None:
    """Valid picture index files should pack consecutive pictures into segments."""
    index_path: Path = create_valid_index00p(num_segments=3)
    header, segments = load_picture_index(str(index_path))

    assert header.av_files == 1
    assert len(segments) == 3
    # Verify tuple layout is (file_idx, segment)
    assert segments[0][0] == 0
    assert segments[0][1].start_offset == 0


def test_video_segment_struct_offsets() -> None:
    """Verify struct offsets for video segments align correctly with raw bytes."""
    start_time = 1234567890
    end_time = 1234567891
    start_offset = 100
    end_offset = 200

    data = struct.pack("<8xQQ16xII48x", start_time, end_time, start_offset, end_offset)

    assert len(data) == SEGMENT_RECORD_LENGTH
    s_time, e_time, s_off, e_off = VIDEO_SEGMENT_STRUCT.unpack(data)
    assert (s_time, e_time, s_off, e_off) == (
        start_time,
        end_time,
        start_offset,
        end_offset,
    )


def test_picture_segment_struct_offsets() -> None:
    """Verify struct offsets for picture segments align correctly with raw bytes."""
    time_val = 1234567890
    start_offset = 100
    end_offset = 200

    data = struct.pack("<8xQQ16xII48x", time_val, time_val, start_offset, end_offset)

    assert len(data) == SEGMENT_RECORD_LENGTH
    _, s_time, e_time, s_off, e_off = PICTURE_SEGMENT_STRUCT.unpack(data)
    assert (s_time, e_time, s_off, e_off) == (
        time_val,
        time_val,
        start_offset,
        end_offset,
    )


def test_load_video_index_corrupt_av_files_avoids_memory_error(tmp_path: Path) -> None:
    """Very large av_files should not crash loop via out-of-bounds offset reads."""
    index_path = tmp_path / "index00.bin"
    # Create header with av_files = 1,000,000 but small file size
    header = struct.pack(
        "<QIIII1176s76sI", 1, 3, 1000000, 1, 0, b"\x00" * 1176, b"\x00" * 76, 0
    )
    index_path.write_bytes(header)

    # Should safely terminate loop as offset will exceed file size
    header_res, segments_res = load_video_index(str(index_path))
    assert header_res.av_files == 1000000
    assert len(segments_res) == 0


def test_load_picture_index_skips_empty_and_ffff_slots(tmp_path: Path) -> None:
    """Zero and 0xFFFFFFFF tag slots are skipped without stopping parsing."""
    index_path = tmp_path / "index00p.bin"
    header = struct.pack(
        "<QIIII1176s76sI", 1, 3, 1, 1, 0, b"\x00" * 1176, b"\x00" * 76, 0
    )
    file_record = b"\x00" * FILE_RECORD_LENGTH
    ts = 1234567890
    seg1 = struct.pack("<4s4xQQ16xII48x", b"\x01\x02\x03\x04", ts, ts, 0, 100)
    zero_pad = b"\x00" * SEGMENT_RECORD_LENGTH
    ffff_pad = struct.pack("<I4xQQ16xII48x", 0xFFFFFFFF, ts, ts, 0, 100)
    seg2 = struct.pack("<4s4xQQ16xII48x", b"\x01\x02\x03\x04", ts, ts, 100, 200)

    index_path.write_bytes(header + file_record + zero_pad + seg1 + ffff_pad + seg2)
    _, segments_res = load_picture_index(str(index_path))
    assert [(fi, s.start_offset) for fi, s in segments_res] == [(0, 0), (0, 100)]


def test_load_picture_index_corrupt_offset_prevents_file_index_drift(
    tmp_path: Path,
) -> None:
    """Corrupt inverted offsets must not cause subsequent valid segments to drift."""
    index_path = tmp_path / "index00p.bin"

    header = struct.pack(
        "<QIIII1176s76sI", 1, 3, 1, 1, 0, b"\x00" * 1176, b"\x00" * 76, 0
    )
    file_record = b"\x00" * FILE_RECORD_LENGTH
    time_val = 1234567890

    # Valid seg 1 (offset 0 -> 100)
    seg1 = struct.pack(
        "<4s4xQQ16xII48x", b"\x01\x02\x03\x04", time_val, time_val, 0, 100
    )
    # Corrupt seg 2 with inverted offsets (offset 80 -> 20)
    seg2 = struct.pack(
        "<4s4xQQ16xII48x", b"\x01\x02\x03\x04", time_val, time_val, 80, 20
    )
    # Valid seg 3 (offset 100 -> 200) in the same file
    seg3 = struct.pack(
        "<4s4xQQ16xII48x", b"\x01\x02\x03\x04", time_val, time_val, 100, 200
    )

    index_path.write_bytes(header + file_record + seg1 + seg2 + seg3)

    # Path object should be accepted directly
    _, segments_res = load_picture_index(index_path)

    assert len(segments_res) == 2
    assert segments_res[0][0] == 0
    assert segments_res[0][1].start_offset == 0
    assert segments_res[1][0] == 0
    assert segments_res[1][1].start_offset == 100


def test_load_video_index_bounded_by_av_files(tmp_path: Path) -> None:
    """load_video_index stops at av_files * MAX_VIDEO_SEGMENTS_PER_SOURCE_FILE."""
    from ezhikstract.parser import MAX_VIDEO_SEGMENTS_PER_SOURCE_FILE

    index_path = tmp_path / "index00.bin"
    # Header with av_files = 1
    header = struct.pack(
        "<QIIII1176s76sI", 1, 3, 1, 1, 0, b"\x00" * 1176, b"\x00" * 76, 0
    )
    file_record = b"\x00" * FILE_RECORD_LENGTH
    # 256 valid segments for file 0
    seg_bytes = b""
    for i in range(MAX_VIDEO_SEGMENTS_PER_SOURCE_FILE):
        seg_bytes += struct.pack(
            "<8xQQ16xII48x", 1672574000 + i, 1672574010 + i, i * 1000, (i + 1) * 1000
        )
    # Extra trailing dummy data (simulating large 32MB file)
    extra_bytes = b"\x55" * (SEGMENT_RECORD_LENGTH * 1000)

    index_path.write_bytes(header + file_record + seg_bytes + extra_bytes)

    header_res, segments_res = load_video_index(index_path)
    assert header_res.av_files == 1
    assert len(segments_res) == MAX_VIDEO_SEGMENTS_PER_SOURCE_FILE


def test_load_video_index_parses_96_byte_records(tmp_path: Path) -> None:
    """96-byte video index files should be parsed correctly."""
    header = struct.pack(
        "<QIIII1176s76sI", 1, 3, 1, 1, 0, b"\x00" * 1176, b"\x00" * 76, 0
    )
    file_records = b"\x00" * FILE_RECORD_LENGTH
    time_val = 1784339497
    seg1 = struct.pack("<8xQQ16xII48x", time_val, time_val + 40, 0, 1024)
    seg2 = struct.pack("<8xQQ16xII48x", time_val + 50, time_val + 90, 1024, 2048)
    data = header + file_records + seg1 + seg2
    index_file = tmp_path / "index00.bin"
    index_file.write_bytes(data)

    header_parsed, segments = load_video_index(index_file)
    assert header_parsed.av_files == 1
    assert len(segments) >= 2
    assert segments[0].start_offset == 0
    assert segments[0].end_offset == 1024
    assert segments[1].start_offset == 1024
    assert segments[1].end_offset == 2048


def test_load_picture_index_4096_partition_no_drift_on_wrap(tmp_path: Path) -> None:
    """Multi-file 4096-slot picture indexes must not drift file indices on wrap."""
    from ezhikstract.parser import MAX_PICTURE_SEGMENTS_PER_SOURCE_FILE

    index_path = tmp_path / "index00p.bin"
    av_files = 3
    header = struct.pack(
        "<QIIII1176s76sI", 1, 3, av_files, 2, 1, b"\x00" * 1176, b"\x00" * 76, 0
    )
    file_records = b"\x00" * (FILE_RECORD_LENGTH * av_files)
    empty_slot = b"\x00" * SEGMENT_RECORD_LENGTH
    table = bytearray(empty_slot * (av_files * MAX_PICTURE_SEGMENTS_PER_SOURCE_FILE))

    def write_slot(
        file_idx: int, slot: int, ts: int, start_off: int, end_off: int
    ) -> None:
        off = (
            file_idx * MAX_PICTURE_SEGMENTS_PER_SOURCE_FILE + slot
        ) * SEGMENT_RECORD_LENGTH
        table[off : off + SEGMENT_RECORD_LENGTH] = struct.pack(
            "<4s4xQQ16xII48x", b"\x0d\x00\x01\x00", ts, ts, start_off, end_off
        )

    # File 0: slot 0 only (remaining 4095 slots zero)
    write_slot(0, 0, 1785000000, 0, 1000)
    # File 1 (active): new pass at slot 0 (0..500), older pass at slot 1 (400..900)
    write_slot(1, 0, 1797000000, 0, 500)
    write_slot(1, 1, 1786000000, 400, 900)
    # File 2: slot 0 (0..1000)
    write_slot(2, 0, 1787000000, 0, 1000)

    index_path.write_bytes(header + file_records + bytes(table))

    _, segments = load_picture_index(index_path)
    assert [(fidx, seg.start_time_raw) for fidx, seg in segments] == [
        (0, 1785000000),
        (1, 1797000000),
        (1, 1786000000),
        (2, 1787000000),
    ]


def test_load_picture_index_enforces_max_container_size(tmp_path: Path) -> None:
    """Picture entries exceeding MAX_CONTAINER_FILE_SIZE are discarded by default."""
    from ezhikstract.parser import MAX_PICTURE_SEGMENTS_PER_SOURCE_FILE

    header = struct.pack(
        "<QIIII1176s76sI", 1, 3, 1, 1, 0, b"\x00" * 1176, b"\x00" * 76, 0
    )
    file_record = b"\x00" * FILE_RECORD_LENGTH
    ts = 1785000000
    valid = struct.pack(
        "<4s4xQQ16xII48x",
        b"\x0d\x00\x01\x00",
        ts,
        ts,
        0,
        MAX_CONTAINER_FILE_SIZE,
    )
    oversize = struct.pack(
        "<4s4xQQ16xII48x",
        b"\x0d\x00\x01\x00",
        ts + 1,
        ts + 1,
        0,
        MAX_CONTAINER_FILE_SIZE + 1,
    )

    empty_slot = b"\x00" * SEGMENT_RECORD_LENGTH
    table = valid + oversize + empty_slot * (MAX_PICTURE_SEGMENTS_PER_SOURCE_FILE - 2)
    part_path = tmp_path / "part_index00p.bin"
    part_path.write_bytes(header + file_record + table)
    _, part_segs = load_picture_index(part_path)
    assert len(part_segs) == 1
    assert part_segs[0][1].end_offset == MAX_CONTAINER_FILE_SIZE

    _, all_segs = load_picture_index(part_path, include_invalid=True)
    assert len(all_segs) == 2
