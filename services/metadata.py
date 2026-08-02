import subprocess


def analyze_metadata(file_path: str) -> str:
    result = subprocess.run(
        [
            "exiftool",
            file_path
        ],
        capture_output=True,
        text=True
    )

    if result.returncode != 0:
        return "Failed to read metadata."

    return result.stdout