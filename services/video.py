import subprocess


def remove_metadata(input_path: str, output_path: str):
    subprocess.run(
        [
            "ffmpeg",
            "-i",
            input_path,
            "-map_metadata",
            "-1",
            "-c:v",
            "copy",
            "-c:a",
            "copy",
            output_path,
        ],
        check=True,
        capture_output=True,
    )