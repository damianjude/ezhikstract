# ezhikstract

`ezhikstract` is a command-line tool. It extracts playable videos and pictures from EZVIZ and Hikvision SD cards.

The tool reads `index00.bin` (or `index01.bin`) and `hiv<xxxxx>.mp4` files for video. It reads `index00p.bin` (or `index01p.bin`) and `hiv<xxxxx>.pic` files for pictures. It extracts raw MPEG-PS streams into standard `.mp4` files, and it merges segments from the same UTC day into one file.

The tool does not re-encode video or audio. It copies both streams directly into the `.mp4` container.

## Installation

Install Python 3.10 or higher. Then install the CLI with `pipx`:

```bash
pipx install ezhikstract
```

`ezhikstract` installs a bundled FFmpeg binary through `imageio-ffmpeg`. You do not need a separate FFmpeg installation.

## Usage

The CLI has two command groups: `list` and `extract`. Both groups accept `videos` or `pictures`.

### 1. The `list` Command Group

Use `list` to show valid records on the SD card. It does not extract files. It prints timestamps in UTC (`YYYY-MM-DD HH:MM:SS`).

#### Videos

List all valid video segments:

```bash
ezhikstract list videos INPUT_DIR
```

* `INPUT_DIR` (Mandatory): SD card root directory that contains `index00.bin` or `index01.bin`.

#### Pictures

List all valid picture records:

```bash
ezhikstract list pictures INPUT_DIR
```

* `INPUT_DIR` (Mandatory): SD card root directory that contains `index00p.bin` or `index01p.bin`.

---

### 2. The `extract` Command Group

Use `extract` to write videos or pictures from the SD card to disk. The CLI exits with code `1` if any extraction or merge fails.

#### Videos

Extract video segments, remux them to `.mp4`, and merge segments from the same UTC calendar day into one file. The file name uses the UTC start time of the first segment in that day (`DDMMYYYY HHMMSS.mp4`).

```bash
ezhikstract extract videos INPUT_DIR [OPTIONS]
```

* `INPUT_DIR` (Mandatory): SD card root directory that contains `index00.bin` or `index01.bin`.

**Options:**

* `-o, --output PATH`: Output directory for merged `.mp4` files. Default: `./recordings`.
* `--from DATETIME`: Start time filter in UTC. Format: `"YYYY-MM-DD HH:MM:SS"`. Clips ending before or at this time are excluded, unless they start at this time.
* `--to DATETIME`: Exclusive end time filter in UTC. Format: `"YYYY-MM-DD HH:MM:SS"`.
* `--replace / --no-replace`: Overwrite existing output files. Default: `--replace`.

#### Pictures

Extract picture snapshots from `.pic` container files. The tool writes JPEG files named `DDMMYYYY HHMMSS (<file_index>-<start_offset>).jpg` using UTC timestamps (`<file_index>` is zero-padded to 5 digits).

```bash
ezhikstract extract pictures INPUT_DIR [OPTIONS]
```

* `INPUT_DIR` (Mandatory): SD card root directory that contains `index00p.bin` or `index01p.bin`.

**Options:**

* `-o, --output PATH`: Output directory for `.jpg` files. Default: `./pictures`.
* `--from DATETIME`: Inclusive start time filter in UTC. Format: `"YYYY-MM-DD HH:MM:SS"`.
* `--to DATETIME`: Exclusive end time filter in UTC. Format: `"YYYY-MM-DD HH:MM:SS"`.
* `--replace / --no-replace`: Overwrite existing output files. Default: `--replace`.

## How It Works

1. The tool opens `index00.bin` (or `index01.bin`) for video, or `index00p.bin` (or `index01p.bin`) for pictures. File matching is case-insensitive.
2. It reads the 1280-byte header, skips the 32-byte container-file records, and parses 96-byte segment records.
3. It maps each record slot directly to its container file: `slot // 256` for video, and `slot // 4096` for pictures.
4. It discards invalid records (inverted offsets, offsets above 256 MiB, timestamps before 2020, missing container files) and stale round-robin slots overwritten by a newer pass.
5. For video extraction, it checks that the segment starts with `0x000001BA`, then passes the byte range to FFmpeg with the `subfile` protocol (`-f mpeg -c:v copy -tag:v hvc1 -c:a copy`).
6. It groups extracted segments by UTC calendar day. For a one-segment day, it copies the file directly. For a multi-segment day, it joins them with the FFmpeg concat demuxer (`-f concat -safe 0 -map 0:v -map 0:a? -c copy`).
7. For picture extraction, it reads each slice in batches of 128 per container file, verifies `0xFF 0xD8` at offset `0`, trims bytes after the last `0xFF 0xD9`, and writes the `.jpg` file.

## Architecture and Design Decisions

### 1. Direct Subfile I/O and Atomic Writes

* **Subfile Protocol**: FFmpeg reads each segment directly from its container byte range through the `subfile` protocol. This avoids loading full video segments into memory or piping them over `stdin`.
* **Bounded Concurrency**: Extraction uses a `ThreadPoolExecutor` capped at `min(16, os.cpu_count() or 1)` workers. Daily merges run on a separate 2-worker pool, with at most two unmerged staging folders inside the output directory at once.
* **Timeouts**: Per-segment extraction times out after 30 seconds. Daily merges time out after 300 seconds.
* **Atomic Replacement**: Videos, merged files, and pictures write to temporary files in the target directory first, then move into place with `os.replace` only after success. Existing files stay intact if a run fails.
* **Clean Cancellation**: On `KeyboardInterrupt`, the tool shuts down queued extraction workers before deleting active temporary directories, and finishes pending merges.

### 2. Lossless Remuxing and Fast Merging

* **Video & Audio Quality**: Video and audio copy directly with `-c:v copy -tag:v hvc1 -c:a copy`. The `hvc1` tag ensures compatibility with Apple platforms and standard players.
* **Single-Segment Fast Path**: Days with one segment use `shutil.copyfile` instead of spawning FFmpeg.

### 3. Data Integrity and Validation

* **Backup Index Fallback**: If `index00.bin` or `index00p.bin` is absent, the tool falls back to `index01.bin` or `index01p.bin`.
* **Case-Insensitive Lookup**: Both index files and container files match regardless of letter case.
* **Container Bounds**: Both video and picture parsers reject offsets above `268,435,456` bytes (256 MiB) and inverted ranges (`start_offset >= end_offset`).
* **Round-Robin Overwrite Filtering**: For each container file, a waterline pass in slot order drops older-pass slots whose byte range overlaps a newer pass.
* **Timestamp Filtering**: Records with masked 32-bit start timestamps before `1577836800` (2020-01-01 00:00:00 UTC) or `start_ts > end_ts` are skipped. Empty `--from ""` or `--to ""` values fail validation.
* **Start-Code & JPEG Checks**: Video extraction checks that each segment starts with `0x000001BA` (listing does not inspect container bytes). Picture extraction requires `0xFF 0xD8` (SOI) at offset `0` and `0xFF 0xD9` (EOI), trimming trailing alignment bytes after the last EOI.
* **Pipe & Error Handling**: All commands suppress broken-pipe errors and exit `0` when piped to tools like `head`. Extraction functions return failure counts, and the CLI exits `1` if any clip, picture, or merge fails. FFmpeg merge `stderr` is decoded as UTF-8 with replacement characters.

## Storage Format

SD cards use pre-allocated fixed-size files in a round-robin layout. Both `hivxxxxx.mp4` and `hivxxxxx.pic` containers are fixed at **256 MiB (`268,435,456` bytes, 268.4 MB decimal)**; verified index files are 32 MiB (`index00.bin` / `index01.bin`) and 64 MiB (`index00p.bin` / `index01p.bin`).

---

### Files

1. **`index00.bin`** / **`index01.bin`**: Primary and backup video index files.
2. **`hivxxxxx.mp4`**: Pre-allocated 256 MiB video containers (numbered from `hiv00000.mp4`) holding raw MPEG-PS streams.
3. **`index00p.bin`** / **`index01p.bin`**: Primary and backup picture index files.
4. **`hivxxxxx.pic`**: Pre-allocated 256 MiB picture containers (numbered from `hiv00000.pic`) holding raw JPEG images.

---

### Index File Structure (`index00.bin` / `index00p.bin`)

Each index file has three contiguous sections:

1. A **1280-byte header** (`HEADER_BUFFER_LENGTH`).
2. An array of **32-byte container-file records** (`FILE_RECORD_LENGTH`), skipped by the parser when locating the segment table.
3. An array of **96-byte segment records** (`SEGMENT_RECORD_LENGTH`).

#### 1. File Header (1280 Bytes)

Both video and picture index files share the same little-endian header layout (`<QIIII1176s76sI`):

| Offset | Size (Bytes) | Field Name | Data Type | Description |
| :--- | :--- | :--- | :--- | :--- |
| `0` | `8` | `modify_counter` | `uint64_t` (LE) | Modification counter. |
| `8` | `4` | `index_version` | `uint32_t` (LE) | Index format version (`3` on verified cards). |
| `12` | `4` | `av_files` | `uint32_t` (LE) | Total count of pre-allocated container files. |
| `16` | `4` | `next_file_no` | `uint32_t` (LE) | Number (`xxxxx`) of the next container file to write. |
| `20` | `4` | `last_file_no` | `uint32_t` (LE) | Number of the most recently written container file. |
| `24` | `1176` | `cur_file_info` | `bytes` | Current write-state info and padding. |
| `1200` | `76` | `unknown` | `bytes` | Reserved bytes. |
| `1276` | `4` | `checksum` | `uint32_t` (LE) | Header checksum (parsed, not validated). |

#### 2. AV-File Records Section

Starts at offset `1280`, occupies `av_files * 32` bytes (`1280` to `1280 + av_files * 32`). `ezhikstract` advances past this region directly and does not interpret individual fields.

#### 3. Segment Records Section

Starts immediately after the AV-file records section.

##### Video Segments (`index00.bin`)

Each container file holds **256** fixed slots (`MAX_VIDEO_SEGMENTS_PER_SOURCE_FILE`), 96 bytes per slot (`<8xQQ16xII48x`):

| Offset | Size (Bytes) | Field Name | Data Type | Description |
| :--- | :--- | :--- | :--- | :--- |
| `0` | `8` | *Unused* | `bytes` | Skipped by parser. |
| `8` | `8` | `start_time_raw` | `uint64_t` (LE) | Start time; lower 32 bits hold the Unix epoch (seconds, UTC). |
| `16` | `8` | `end_time_raw` | `uint64_t` (LE) | End time; lower 32 bits hold the Unix epoch (`0` marks an empty slot). |
| `24` | `16` | *Unused* | `bytes` | Skipped by parser. |
| `40` | `4` | `start_offset` | `uint32_t` (LE) | Segment start byte offset inside `hivxxxxx.mp4`. |
| `44` | `4` | `end_offset` | `uint32_t` (LE) | Segment end byte offset inside `hivxxxxx.mp4` (`<= 268,435,456`). |
| `48` | `32` | `info` | `bytes` | Contains `OFNI` (little-endian `INFO`) descriptor metadata (skipped by parser). |
| `80` | `16` | `watermark` | `bytes` | Trailing ASCII device/watermark bytes (skipped by parser). |

##### Picture Segments (`index00p.bin`)

Each container file holds **4096** fixed slots (`MAX_PICTURE_SEGMENTS_PER_SOURCE_FILE`), 96 bytes per slot (`<I4xQQ16xII48x`). A leading `tag` of `0` or `0xFFFFFFFF` marks an empty slot.

| Offset | Size (Bytes) | Field Name | Data Type | Description |
| :--- | :--- | :--- | :--- | :--- |
| `0` | `4` | `tag` | `uint32_t` (LE) | Record status/type tag (`0` or `0xFFFFFFFF` = empty; non-empty e.g. `0x0001000D`). |
| `4` | `4` | *Unused* | `bytes` | Skipped by parser. |
| `8` | `8` | `start_time_raw` | `uint64_t` (LE) | Capture time; lower 32 bits hold the Unix epoch (seconds, UTC). |
| `16` | `8` | `end_time_raw` | `uint64_t` (LE) | End time (equals `start_time_raw` for snapshots). |
| `24` | `16` | *Unused* | `bytes` | Skipped by parser. |
| `40` | `4` | `start_offset` | `uint32_t` (LE) | Start byte offset inside `hivxxxxx.pic`. |
| `44` | `4` | `end_offset` | `uint32_t` (LE) | End byte offset inside `hivxxxxx.pic` (`<= 268,435,456`). |
| `48` | `32` | `info` | `bytes` | Contains `OFNI` descriptor metadata (skipped by parser). |
| `80` | `16` | `watermark` | `bytes` | Trailing ASCII device/watermark bytes (skipped by parser). |

---

### Media Container Formats

#### Video File Format (`hivxxxxx.mp4`)

Pre-allocated 256 MiB files storing raw **MPEG Program Streams (MPEG-PS)** addressed by byte ranges from `index00.bin`:

* **Observed streams**: HEVC (H.265) video (e.g., 2048×1296 @ 15 fps, Main profile) and AAC-LC audio (e.g., 16 kHz mono), stream-copied without re-encoding.
* **Start codes**: Verified segments begin at offset `0` with Pack Start Code `0x000001BA` (MPEG-2 marker bits `01xxxxxx` in byte 4, e.g., `0x6C`) followed by System Header `0x000001BB` within the first 2 KB. The extractor verifies the leading `0x000001BA` bytes.

#### Picture File Format (`hivxxxxx.pic`)

Pre-allocated 256 MiB files storing raw **JPEG images** addressed by byte ranges from `index00p.bin`:

* Verified snapshots start at offset `0` with `0xFF 0xD8 0xFF` and end with `0xFF 0xD9`.
* Extraction requires `0xFF 0xD8` (SOI) at offset `0` and `0xFF 0xD9` (EOI), trimming 0–3 bytes of trailing alignment padding after the last EOI (preserving double-EOI sequences such as `ffd9ffd9`).
