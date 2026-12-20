import os
import sys
from pathlib import Path
from typing import Annotated

import typer

app = typer.Typer(
    name="ezhikstract",
    help=(
        "Extract playable videos and pictures from EZVIZ / Hikvision SD cards' "
        "proprietary round-robin storage format (index00/01[p].bin and "
        "hiv<xxxxx>.{mp4,pic})."
    ),
    no_args_is_help=True,
)


list_cmd = typer.Typer(help="List available data.")
app.add_typer(list_cmd, name="list", no_args_is_help=True)

extract_cmd = typer.Typer(help="Extract data.")
app.add_typer(extract_cmd, name="extract", no_args_is_help=True)


def _silence_broken_pipe() -> None:
    try:
        devnull = os.open(os.devnull, os.O_WRONLY)
        try:
            os.dup2(devnull, sys.stdout.fileno())
        finally:
            os.close(devnull)
    except OSError:
        pass


@list_cmd.command("videos")
def list_videos(
    input_dir: Annotated[
        Path,
        typer.Argument(
            help="Root directory of the SD card (contains index00.bin or index01.bin).",
            exists=True,
            file_okay=False,
            dir_okay=True,
            resolve_path=True,
        ),
    ],
) -> None:
    """List all valid video segments found on the SD card."""
    from .extractor import log_available_videos, process_video_segments

    # Parse index00.bin (or index01.bin) and print all valid video segments
    try:
        _, segments = process_video_segments(input_dir)
        log_available_videos(segments)
    except BrokenPipeError:
        _silence_broken_pipe()
        raise typer.Exit(code=0)
    except (FileNotFoundError, OSError, ValueError) as error:
        typer.echo(f"Error: {error}", err=True)
        raise typer.Exit(code=1)


@list_cmd.command("pictures")
def list_pictures(
    input_dir: Annotated[
        Path,
        typer.Argument(
            help=(
                "Root directory of the SD card (contains index00p.bin or index01p.bin)."
            ),
            exists=True,
            file_okay=False,
            dir_okay=True,
            resolve_path=True,
        ),
    ],
) -> None:
    """List all valid pictures/thumbnails found on the SD card."""
    from .extractor import log_available_pictures, process_picture_segments

    # Parse index00p.bin (or index01p.bin) and print all valid picture segments
    try:
        _, segments = process_picture_segments(input_dir)
        log_available_pictures(segments)
    except BrokenPipeError:
        _silence_broken_pipe()
        raise typer.Exit(code=0)
    except (FileNotFoundError, OSError, ValueError) as error:
        typer.echo(f"Error: {error}", err=True)
        raise typer.Exit(code=1)


@extract_cmd.command("videos")
def extract_videos(
    input_dir: Annotated[
        Path,
        typer.Argument(
            help="Root directory of the SD card (contains index00.bin or index01.bin).",
            exists=True,
            file_okay=False,
            dir_okay=True,
            resolve_path=True,
        ),
    ],
    output_dir: Annotated[
        Path,
        typer.Option(
            "--output",
            "-o",
            help=(
                "Output directory for extracted and merged .mp4 files. "
                'Default: "./recordings".'
            ),
        ),
    ] = Path("./recordings"),
    from_time: Annotated[
        str | None,
        typer.Option(
            "--from",
            help=(
                'Start filter in UTC (format: "YYYY-MM-DD HH:MM:SS"). '
                "Excludes clips ending at or before this time unless they start at it."
            ),
            metavar="DATETIME",
        ),
    ] = None,
    to_time: Annotated[
        str | None,
        typer.Option(
            "--to",
            help='Exclusive end filter in UTC (format: "YYYY-MM-DD HH:MM:SS").',
            metavar="DATETIME",
        ),
    ] = None,
    replace: Annotated[
        bool,
        typer.Option(
            "--replace/--no-replace",
            help="Overwrite existing output files.",
        ),
    ] = True,
) -> None:
    """
    Extract video recording segments from an EZVIZ / Hikvision SD card to .mp4 files,
    merging each day's segments into a single file named by start time
    (DDMMYYYY HHMMSS.mp4).
    """
    from .extractor import (
        extract_all_videos,
        parse_time_filters,
        process_video_segments,
    )

    # Extract all matching video segments and merge them daily
    try:
        parse_time_filters(from_time, to_time)
        output_dir = output_dir.expanduser().resolve()
        _, segments = process_video_segments(input_dir)
        failures = extract_all_videos(
            segments,
            input_dir,
            from_time=from_time,
            to_time=to_time,
            output_dir=output_dir,
            replace=replace,
        )
        if failures:
            typer.echo(
                f"Error: {failures} video extraction/merge operation(s) failed.",
                err=True,
            )
            raise typer.Exit(code=1)
    except BrokenPipeError:
        _silence_broken_pipe()
        raise typer.Exit(code=0)
    except (FileNotFoundError, OSError, RuntimeError, ValueError) as error:
        typer.echo(f"Error: {error}", err=True)
        raise typer.Exit(code=1)


@extract_cmd.command("pictures")
def extract_pictures(
    input_dir: Annotated[
        Path,
        typer.Argument(
            help=(
                "Root directory of the SD card (contains index00p.bin or index01p.bin)."
            ),
            exists=True,
            file_okay=False,
            dir_okay=True,
            resolve_path=True,
        ),
    ],
    output_dir: Annotated[
        Path,
        typer.Option(
            "--output",
            "-o",
            help='Output directory for extracted pictures. Default: "./pictures".',
        ),
    ] = Path("./pictures"),
    from_time: Annotated[
        str | None,
        typer.Option(
            "--from",
            help='Inclusive start filter in UTC (format: "YYYY-MM-DD HH:MM:SS").',
            metavar="DATETIME",
        ),
    ] = None,
    to_time: Annotated[
        str | None,
        typer.Option(
            "--to",
            help='Exclusive end filter in UTC (format: "YYYY-MM-DD HH:MM:SS").',
            metavar="DATETIME",
        ),
    ] = None,
    replace: Annotated[
        bool,
        typer.Option(
            "--replace/--no-replace",
            help="Overwrite existing output files.",
        ),
    ] = True,
) -> None:
    """
    Extract picture segments from an EZVIZ / Hikvision SD card to .jpg files.
    """
    from .extractor import (
        extract_all_pictures,
        parse_time_filters,
        process_picture_segments,
    )

    # Extract picture segments and write them as JPEG files
    try:
        parse_time_filters(from_time, to_time)
        output_dir = output_dir.expanduser().resolve()
        _, segments = process_picture_segments(input_dir)
        failures = extract_all_pictures(
            segments,
            input_dir,
            from_time=from_time,
            to_time=to_time,
            output_dir=output_dir,
            replace=replace,
        )
        if failures:
            typer.echo(
                f"Error: {failures} picture extraction(s) failed.",
                err=True,
            )
            raise typer.Exit(code=1)
    except BrokenPipeError:
        _silence_broken_pipe()
        raise typer.Exit(code=0)
    except (FileNotFoundError, OSError, ValueError) as error:
        typer.echo(f"Error: {error}", err=True)
        raise typer.Exit(code=1)


def main() -> None:
    try:
        app()
    except BrokenPipeError:
        _silence_broken_pipe()
        sys.exit(0)


if __name__ == "__main__":
    main()
