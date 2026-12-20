import struct
from dataclasses import dataclass
from pathlib import Path

# Index file layout
HEADER_BUFFER_LENGTH: int = 1280
FILE_RECORD_LENGTH: int = 32  # bytes per av-file record in the header area
SEGMENT_RECORD_LENGTH: int = 96  # bytes per video or picture segment record
MAX_SEGMENTS_PER_SOURCE_FILE: int = 256
MAX_PIC_SEGMENTS_PER_SOURCE_FILE: int = 4096
MAX_CONTAINER_FILE_SIZE: int = 268_435_456  # 256 MiB fixed hivXXXXX.{mp4,pic} size


HEADER_STRUCT = struct.Struct("<QIIII1176s76sI")
SEGMENT_STRUCT = struct.Struct("<8xQQ16xII48x")
PICTURE_SEGMENT_STRUCT = struct.Struct("<I4xQQ16xII48x")


@dataclass
class IndexHeader:
    modify_counter: int  # modification count of media segments
    index_version: int  # index format version (3 on verified cards)
    av_files: int  # total number of hivXXXXX.{mp4,pic} files on the SD card
    next_file_no: int  # xxxxx of the next container file to be written
    last_file_no: int
    cur_file_info: bytes  # see README.md
    unknown: bytes
    checksum: int


@dataclass
class Segment:
    start_time_raw: int
    end_time_raw: int
    start_offset: int
    end_offset: int  # byte offset of segment end inside hivXXXXX.{mp4,pic}


def parse_index_header(data: bytes) -> IndexHeader:
    """Parse the first HEADER_BUFFER_LENGTH bytes of an index file."""
    (
        modify_counter,
        index_version,
        av_files,
        next_file_no,
        last_file_no,
        cur_file_info,
        unknown,
        checksum,
    ) = HEADER_STRUCT.unpack(data)

    return IndexHeader(
        modify_counter=modify_counter,
        index_version=index_version,
        av_files=av_files,
        next_file_no=next_file_no,
        last_file_no=last_file_no,
        cur_file_info=cur_file_info,
        unknown=unknown,
        checksum=checksum,
    )


def _read_index_and_header(index_path: str | Path) -> tuple[bytes, IndexHeader]:
    """Read an index file and parse its header."""
    with open(index_path, "rb") as fh:
        data = fh.read()

    if len(data) < HEADER_BUFFER_LENGTH:
        raise ValueError(
            f"Index file is too small ({len(data)} bytes). "
            f"Expected at least {HEADER_BUFFER_LENGTH} bytes."
        )

    header = parse_index_header(data[:HEADER_BUFFER_LENGTH])
    return data, header


def load_index(index_path: str | Path) -> tuple[IndexHeader, list[Segment]]:
    """
    Read and parse an index00.bin file.

    Returns the file header plus every segment record found in the file
    (invalid / zero-endTime records are included; callers should filter them).
    """
    data, header = _read_index_and_header(index_path)

    segments: list[Segment] = []

    # Segment table starts immediately after the header + the per-file records.
    offset = HEADER_BUFFER_LENGTH + header.av_files * FILE_RECORD_LENGTH
    max_segments = header.av_files * MAX_SEGMENTS_PER_SOURCE_FILE

    for _ in range(max_segments):
        if offset + SEGMENT_RECORD_LENGTH > len(data):
            break
        start_time_raw, end_time_raw, start_offset, end_offset = (
            SEGMENT_STRUCT.unpack_from(data, offset)
        )
        segments.append(
            Segment(
                start_time_raw=start_time_raw,
                end_time_raw=end_time_raw,
                start_offset=start_offset,
                end_offset=end_offset,
            )
        )
        offset += SEGMENT_RECORD_LENGTH

    return header, segments


def _load_picture_index_with_skipped(
    index_path: str | Path,
) -> tuple[IndexHeader, list[tuple[int, Segment]], int]:
    """
    Read and parse an index00p.bin (or index01p.bin) file, returning
    (header, valid_segments, skipped_invalid_offset_count).

    Empty slots (tag 0 or 0xFFFFFFFF) are ignored and not counted as invalid.
    """
    data, header = _read_index_and_header(index_path)
    if header.av_files == 0:
        return header, [], 0

    segments: list[tuple[int, Segment]] = []
    skipped = 0

    # Segment table starts immediately after the header + the per-file records.
    offset = HEADER_BUFFER_LENGTH + header.av_files * FILE_RECORD_LENGTH
    rem_len = len(data) - offset
    max_slots = min(
        header.av_files * MAX_PIC_SEGMENTS_PER_SOURCE_FILE,
        rem_len // SEGMENT_RECORD_LENGTH,
    )
    for flat_idx in range(max_slots):
        tag, start_time_raw, end_time_raw, start_offset, end_offset = (
            PICTURE_SEGMENT_STRUCT.unpack_from(data, offset)
        )
        offset += SEGMENT_RECORD_LENGTH
        if tag in (0, 0xFFFFFFFF):
            continue
        if 0 < end_offset <= MAX_CONTAINER_FILE_SIZE and start_offset < end_offset:
            segments.append(
                (
                    flat_idx // MAX_PIC_SEGMENTS_PER_SOURCE_FILE,
                    Segment(
                        start_time_raw=start_time_raw,
                        end_time_raw=end_time_raw,
                        start_offset=start_offset,
                        end_offset=end_offset,
                    ),
                )
            )
        else:
            skipped += 1
    return header, segments, skipped


def load_picture_index(
    index_path: str | Path,
) -> tuple[IndexHeader, list[tuple[int, Segment]]]:
    """
    Read and parse an index00p.bin (or index01p.bin) file.

    Returns the file header plus valid (source_file_index, Segment) pairs, skipping
    empty slots (tag 0 or 0xFFFFFFFF) and entries with invalid or out-of-bounds offsets
    (end_offset == 0, end_offset > MAX_CONTAINER_FILE_SIZE, or start >= end).
    """
    header, segments, _ = _load_picture_index_with_skipped(index_path)
    return header, segments
