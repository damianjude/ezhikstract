"""
Tests for cli.py

What needs testing:
- list videos / list pictures
- extract videos / extract pictures

Important edge cases:
- Missing/invalid input directories.
- Bad time string formats.
- Exception handling in CLI.
"""

from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

from pytest_mock import MockerFixture
from typer.testing import CliRunner

from ezhikstract.cli import app

runner = CliRunner()


def test_cli_list_videos_invalid_dir() -> None:
    """Invalid directory should exit with code 2 gracefully via Typer checks."""
    result = runner.invoke(app, ["list", "videos", "/does/not/exist"])
    assert result.exit_code != 0
    assert "does not exist" in result.output


def test_cli_list_videos_no_index(tmp_path: Path) -> None:
    """Missing index00.bin in existing directory should raise clear error."""
    result = runner.invoke(app, ["list", "videos", str(tmp_path)])
    assert result.exit_code == 1
    assert "not found" in result.stderr


def test_cli_extract_videos(tmp_path: Path, mocker: MockerFixture) -> None:
    """Extract videos command should parse arguments and call the extractor."""
    # Setup dummy directory
    cam_dir = tmp_path / "camera"
    cam_dir.mkdir()

    # Mock the internal logic
    mock_process: MagicMock = mocker.patch(
        "ezhikstract.extractor.process_video_segments", return_value=(None, [])
    )
    mock_extract: MagicMock = mocker.patch(
        "ezhikstract.extractor.extract_all_videos", return_value=0
    )

    out_dir = tmp_path / "out"

    result = runner.invoke(
        app,
        [
            "extract",
            "videos",
            str(cam_dir),
            "--output",
            str(out_dir),
            "--from",
            "2023-01-01 12:00:00",
        ],
    )

    assert result.exit_code == 0
    mock_process.assert_called_once_with(cam_dir)
    mock_extract.assert_called_once()

    # Verify the time argument is passed properly
    call_args: Any = mock_extract.call_args
    _, kwargs = call_args
    assert kwargs["from_time"] == "2023-01-01 12:00:00"


def test_cli_extract_pictures(tmp_path: Path, mocker: MockerFixture) -> None:
    """Extract pictures command should parse arguments and call extractor."""
    cam_dir = tmp_path / "camera"
    cam_dir.mkdir()

    mock_process: MagicMock = mocker.patch(
        "ezhikstract.extractor.process_picture_segments", return_value=(None, [])
    )
    mock_extract: MagicMock = mocker.patch(
        "ezhikstract.extractor.extract_all_pictures", return_value=0
    )

    result = runner.invoke(app, ["extract", "pictures", str(cam_dir)])

    assert result.exit_code == 0
    mock_process.assert_called_once_with(cam_dir)
    mock_extract.assert_called_once()


def test_cli_extract_videos_invalid_time(tmp_path: Path) -> None:
    """Invalid --from or --to format should fail before processing segments."""
    cam_dir = tmp_path / "camera"
    cam_dir.mkdir()

    result = runner.invoke(
        app,
        ["extract", "videos", str(cam_dir), "--from", "invalid-date-format"],
    )

    assert result.exit_code == 1
    assert "Invalid --from time format" in result.stderr


def test_cli_extract_pictures_invalid_time(tmp_path: Path) -> None:
    """Invalid --from or --to format in extract pictures should fail immediately."""
    cam_dir = tmp_path / "camera"
    cam_dir.mkdir()

    result = runner.invoke(
        app,
        ["extract", "pictures", str(cam_dir), "--to", "invalid-date-format"],
    )

    assert result.exit_code == 1
    assert "Invalid --to time format" in result.stderr


def test_cli_list_videos_broken_pipe_exits_cleanly(
    tmp_path: Path, mocker: MockerFixture
) -> None:
    """Downstream closed stdout (e.g. piped to head) should exit with 0."""
    cam_dir = tmp_path / "camera"
    cam_dir.mkdir()
    mocker.patch(
        "ezhikstract.extractor.process_video_segments", return_value=(None, [])
    )
    mocker.patch(
        "ezhikstract.extractor.log_available_videos",
        side_effect=BrokenPipeError("[Errno 32] Broken pipe"),
    )

    result = runner.invoke(app, ["list", "videos", str(cam_dir)])
    assert result.exit_code == 0


def test_cli_list_pictures_broken_pipe_exits_cleanly(
    tmp_path: Path, mocker: MockerFixture
) -> None:
    """When stdout is closed downstream for pictures, BrokenPipeError exits with 0."""
    cam_dir = tmp_path / "camera"
    cam_dir.mkdir()
    mocker.patch(
        "ezhikstract.extractor.process_picture_segments",
        return_value=(None, []),
    )
    mocker.patch(
        "ezhikstract.extractor.log_available_pictures",
        side_effect=BrokenPipeError("[Errno 32] Broken pipe"),
    )

    result = runner.invoke(app, ["list", "pictures", str(cam_dir)])
    assert result.exit_code == 0


def test_cli_list_videos_and_pictures_output(
    tmp_path: Path,
    camera_dir: Path,
    create_valid_index00p: Any,
    create_valid_pic: Any,
) -> None:
    """list videos and list pictures print formatted UTC rows end-to-end."""
    res_vid = runner.invoke(app, ["list", "videos", str(camera_dir)])
    assert res_vid.exit_code == 0
    assert "hiv00000.mp4" in res_vid.stdout
    assert "2023-01-01 12:00:00" in res_vid.stdout

    pic_dir = tmp_path / "pics"
    pic_dir.mkdir()
    create_valid_index00p(1).rename(pic_dir / "index00p.bin")
    create_valid_pic("hiv00000.pic", 200).rename(pic_dir / "hiv00000.pic")
    res_pic = runner.invoke(app, ["list", "pictures", str(pic_dir)])
    assert res_pic.exit_code == 0
    assert "hiv00000.pic" in res_pic.stdout
    assert "2023-01-01 12:00:00" in res_pic.stdout


def test_cli_extract_exits_nonzero_on_failures(
    tmp_path: Path, mocker: MockerFixture
) -> None:
    """extract videos and extract pictures exit 1 when any operation fails."""
    cam_dir = tmp_path / "camera"
    cam_dir.mkdir()

    mocker.patch(
        "ezhikstract.extractor.process_video_segments", return_value=(None, [])
    )
    mocker.patch("ezhikstract.extractor.extract_all_videos", return_value=2)
    res_vid = runner.invoke(app, ["extract", "videos", str(cam_dir)])
    assert res_vid.exit_code == 1
    assert "2 video extraction/merge operation(s) failed" in res_vid.stderr

    mocker.patch(
        "ezhikstract.extractor.process_picture_segments", return_value=(None, [])
    )
    mocker.patch("ezhikstract.extractor.extract_all_pictures", return_value=3)
    res_pic = runner.invoke(app, ["extract", "pictures", str(cam_dir)])
    assert res_pic.exit_code == 1
    assert "3 picture extraction(s) failed" in res_pic.stderr
