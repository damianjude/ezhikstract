"""
merger.py

Concatenates per-segment .mp4 files for a single day into one merged .mp4
using ffmpeg's concat demuxer (stream-copy, no re-encoding).
"""

import contextlib
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

import imageio_ffmpeg  # pyright: ignore[reportMissingTypeStubs]


def merge_day(
    segment_files: list[Path],
    output_path: Path,
    *,
    replace: bool = True,
) -> Path | None:
    """
    Concatenate segment_files (already time-sorted) into a single .mp4 at output_path.

    Writes to a temp file in output_path.parent and atomically replaces output_path
    only on success. Returns output_path, or None if merge fails.
    """
    if not segment_files:
        return None

    if output_path.exists() and not replace:
        return output_path

    tmp_out: Path | None = None
    concat_list: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            suffix=".tmp.mp4",
            dir=output_path.parent,
            delete=False,
        ) as tmp_mp4:
            tmp_out = Path(tmp_mp4.name)

        # Fast path: copy single segment directly without FFmpeg concat overhead
        if len(segment_files) == 1:
            shutil.copyfile(segment_files[0], tmp_out)
            if tmp_out.stat().st_size == 0:
                print("Merge failed: single segment file is empty.", file=sys.stderr)
                return None
            os.replace(tmp_out, output_path)
            tmp_out = None
            print(f"Merged → {output_path.name}")
            return output_path

        # Escape single quotes to prevent syntax errors in the ffmpeg concat file
        lines: list[str] = []
        for f in segment_files:
            escaped_path = f.resolve().as_posix().replace("'", "'\\''")
            lines.append(f"file '{escaped_path}'")

        # Create temporary concat instruction file for ffmpeg
        with tempfile.NamedTemporaryFile(
            mode="w", suffix=".txt", delete=False, encoding="utf-8"
        ) as tmp:
            concat_list = Path(tmp.name)
            tmp.write("\n".join(lines))

        # Stream-copy concatenate segment files without re-encoding
        cmd = [
            imageio_ffmpeg.get_ffmpeg_exe(),
            "-loglevel",
            "error",
            "-f",
            "concat",
            "-safe",
            "0",
            "-i",
            str(concat_list),
            "-map",
            "0:v",
            "-map",
            "0:a?",
            "-c",
            "copy",
            "-y",
            str(tmp_out),
        ]

        # shortcut: fixed 300s merge timeout; scale with input size if huge
        # days time out on slow external drives.
        subprocess.run(cmd, capture_output=True, check=True, timeout=300)
        if not tmp_out.exists() or tmp_out.stat().st_size == 0:
            print(
                "Merge failed: FFmpeg produced an empty output file.",
                file=sys.stderr,
            )
            return None
        os.replace(tmp_out, output_path)
        tmp_out = None
        print(f"Merged → {output_path.name}")
        return output_path
    except subprocess.TimeoutExpired:
        print(
            "Merge failed: FFmpeg process timed out after 300 seconds.",
            file=sys.stderr,
        )
    except subprocess.CalledProcessError as error:
        print(f"Merge failed with exit code {error.returncode}.", file=sys.stderr)
        stderr_text = (error.stderr or b"").decode("utf-8", errors="replace").strip()
        if stderr_text:
            print(f"ffmpeg stderr:\n{stderr_text}", file=sys.stderr)
    except (subprocess.SubprocessError, OSError) as error:
        print(f"Merge failed: {error}", file=sys.stderr)
    finally:
        if concat_list is not None:
            with contextlib.suppress(OSError):
                concat_list.unlink(missing_ok=True)
        if tmp_out is not None:
            with contextlib.suppress(OSError):
                tmp_out.unlink(missing_ok=True)

    return None
