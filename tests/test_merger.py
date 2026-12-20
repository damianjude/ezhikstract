"""
Tests for merger.py

What needs testing:
- merge_day function.

Important edge cases:
- Empty file lists (should return None).
- Output file exists and replace=False (should return early).
- Output file exists and replace=True (should overwrite).
- Subprocess failures.
- Cleanup of the temporary concat file.
"""

import subprocess
from pathlib import Path
from unittest.mock import MagicMock

from pytest_mock import MockerFixture

from ezhikstract.merger import merge_day


def test_merge_day_empty_list() -> None:
    """Merging an empty list should immediately return None."""
    assert merge_day([], Path("out.mp4")) is None


def test_merge_day_no_replace(tmp_path: Path) -> None:
    """If output file exists and replace=False, return path without doing work."""
    out_file = tmp_path / "out.mp4"
    out_file.touch()

    # Providing a dummy segment
    assert merge_day([tmp_path / "segment.mp4"], out_file, replace=False) == out_file


def test_merge_day_success(
    tmp_path: Path, mock_ffmpeg: None, mocker: MockerFixture
) -> None:
    """Successful multi-segment merge atomically writes output and returns path."""

    def fake_run(cmd: list[str], **kwargs: object) -> MagicMock:
        Path(cmd[-1]).write_bytes(b"new-merged")
        return MagicMock()

    mock_run: MagicMock = mocker.patch("subprocess.run", side_effect=fake_run)

    seg1 = tmp_path / "seg1.mp4"
    seg1.touch()
    seg2 = tmp_path / "seg2.mp4"
    seg2.touch()
    out_file = tmp_path / "out.mp4"
    out_file.write_bytes(b"old-merged")

    result = merge_day([seg1, seg2], out_file, replace=True)

    assert result == out_file
    assert out_file.read_bytes() == b"new-merged"
    assert sorted(p.name for p in tmp_path.iterdir()) == [
        "out.mp4",
        "seg1.mp4",
        "seg2.mp4",
    ]
    mock_run.assert_called_once()
    cmd: list[str] = mock_run.call_args.args[0]
    assert cmd[cmd.index("-f") + 1] == "concat"
    assert "0:a?" in cmd
    assert cmd[cmd.index("-c") + 1] == "copy"


def test_merge_day_single_segment_fast_path(
    tmp_path: Path, mocker: MockerFixture
) -> None:
    """Single-segment day should directly copy file without spawning FFmpeg."""
    mock_run: MagicMock = mocker.patch("subprocess.run")

    seg1 = tmp_path / "seg1.mp4"
    seg1.write_bytes(b"fast-path-content")
    out_file = tmp_path / "out.mp4"

    result = merge_day([seg1], out_file, replace=True)

    assert result == out_file
    assert out_file.read_bytes() == b"fast-path-content"
    mock_run.assert_not_called()


def test_merge_day_single_segment_empty_preserves_existing(tmp_path: Path) -> None:
    """0-byte single segment must return None and preserve existing output."""
    seg1 = tmp_path / "seg1.mp4"
    seg1.write_bytes(b"")
    out_file = tmp_path / "out.mp4"
    out_file.write_bytes(b"keep-me")

    assert merge_day([seg1], out_file, replace=True) is None
    assert out_file.read_bytes() == b"keep-me"
    assert sorted(p.name for p in tmp_path.iterdir()) == ["out.mp4", "seg1.mp4"]


def test_merge_day_subprocess_failure(
    tmp_path: Path, mock_ffmpeg: None, mocker: MockerFixture
) -> None:
    """Failed merge preserves existing output, cleans temp files, and returns None."""
    mock_run: MagicMock = mocker.patch(
        "subprocess.run",
        side_effect=subprocess.CalledProcessError(
            1, cmd="ffmpeg", stderr=b"bad path: \xff\xfe"
        ),
    )

    seg1 = tmp_path / "seg1.mp4"
    seg1.touch()
    seg2 = tmp_path / "seg2.mp4"
    seg2.touch()
    out_file = tmp_path / "out.mp4"
    out_file.write_bytes(b"existing-good-video")

    result = merge_day([seg1, seg2], out_file, replace=True)

    assert result is None
    assert out_file.read_bytes() == b"existing-good-video"
    # Only the original fixtures remain (concat list and .tmp.mp4 cleaned up)
    assert sorted(p.name for p in tmp_path.iterdir()) == [
        "out.mp4",
        "seg1.mp4",
        "seg2.mp4",
    ]
    mock_run.assert_called_once()
    cmd: list[str] = mock_run.call_args.args[0]
    assert cmd[cmd.index("-f") + 1] == "concat"
    assert "0:a?" in cmd
    assert cmd[cmd.index("-c") + 1] == "copy"


def test_merge_day_rejects_empty_ffmpeg_output(
    tmp_path: Path, mock_ffmpeg: None, mocker: MockerFixture
) -> None:
    """Exit code 0 with a 0-byte temp file must not overwrite an existing output."""

    def fake_run(cmd: list[str], **kwargs: object) -> MagicMock:
        Path(cmd[-1]).write_bytes(b"")
        return MagicMock()

    mocker.patch("subprocess.run", side_effect=fake_run)

    seg1 = tmp_path / "seg1.mp4"
    seg1.write_bytes(b"a")
    seg2 = tmp_path / "seg2.mp4"
    seg2.write_bytes(b"b")
    out_file = tmp_path / "out.mp4"
    out_file.write_bytes(b"keep-me")

    assert merge_day([seg1, seg2], out_file, replace=True) is None
    assert out_file.read_bytes() == b"keep-me"
    assert sorted(p.name for p in tmp_path.iterdir()) == [
        "out.mp4",
        "seg1.mp4",
        "seg2.mp4",
    ]


def test_merge_day_timeout(
    tmp_path: Path, mock_ffmpeg: None, mocker: MockerFixture
) -> None:
    """If FFmpeg times out during merge, it should clean up and return None."""
    mock_run: MagicMock = mocker.patch(
        "subprocess.run",
        side_effect=subprocess.TimeoutExpired(cmd="ffmpeg", timeout=300),
    )

    seg1 = tmp_path / "seg1.mp4"
    seg1.touch()
    seg2 = tmp_path / "seg2.mp4"
    seg2.touch()
    out_file = tmp_path / "out.mp4"

    result = merge_day([seg1, seg2], out_file, replace=True)

    assert result is None
    mock_run.assert_called_once()
    cmd: list[str] = mock_run.call_args.args[0]
    assert cmd[cmd.index("-f") + 1] == "concat"
    assert "0:a?" in cmd
    assert cmd[cmd.index("-c") + 1] == "copy"


def test_merge_day_escapes_filenames(
    tmp_path: Path, mock_ffmpeg: None, mocker: MockerFixture
) -> None:
    """Filenames with single quotes should be escaped in ffmpeg concat file."""
    concat_contents: list[str] = []

    def fake_run(cmd: list[str], **kwargs: object) -> MagicMock:
        concat_path = Path(cmd[cmd.index("-i") + 1])
        concat_contents.append(concat_path.read_text(encoding="utf-8"))
        Path(cmd[-1]).write_bytes(b"merged")
        return MagicMock()

    mocker.patch("subprocess.run", side_effect=fake_run)

    seg1 = tmp_path / "bad'name.mp4"
    seg2 = tmp_path / "second.mp4"
    seg1.touch()
    seg2.touch()
    out_file = tmp_path / "out.mp4"

    result = merge_day([seg1, seg2], out_file, replace=True)
    assert result == out_file
    assert out_file.read_bytes() == b"merged"
    assert len(concat_contents) == 1
    assert "bad'\\''name.mp4" in concat_contents[0]


def test_merge_day_suppresses_temp_cleanup_oserror(
    tmp_path: Path, mock_ffmpeg: None, mocker: MockerFixture
) -> None:
    """Cleanup OSError on temp files must not escape merge_day."""
    mocker.patch("subprocess.run", side_effect=OSError("disk detached"))
    mock_unlink = mocker.patch.object(Path, "unlink", side_effect=OSError("gone"))

    seg1 = tmp_path / "seg1.mp4"
    seg1.write_bytes(b"a")
    seg2 = tmp_path / "seg2.mp4"
    seg2.write_bytes(b"b")
    out_file = tmp_path / "out.mp4"

    assert merge_day([seg1, seg2], out_file, replace=True) is None
    assert mock_unlink.call_count == 2
