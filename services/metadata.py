import json
import subprocess
from pathlib import Path


class MediaError(Exception):
    """A file that cannot be cleaned and verified with the supported tools."""


def run(*args: str | Path) -> bytes:
    try:
        result = subprocess.run(args, stdin=subprocess.DEVNULL, capture_output=True,
                                timeout=1800, check=True)
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired) as exc:
        raise MediaError(f"{args[0]} could not process this file safely") from exc
    return result.stdout


def inspect(path: Path) -> dict:
    tags, = json.loads(run("exiftool", "-j", "-G1", "-n", "-a", "-api", "ImageHashType=SHA256",
                          "-all", "-ImageDataHash", path))
    if any(k.split(":")[-1] == "Error" for k in tags):
        raise MediaError("Unreadable metadata")
    return tags


def verify_metadata(tags: dict) -> None:
    for key in tags:
        group, _, name = key.partition(":")
        if (group.startswith(("XMP", "JUMBF", "C2PA", "IPTC", "Photoshop"))
                or name.lower() in {"c2pa", "jumb", "manifeststore", "usercomment"}):
            raise MediaError("Provenance or descriptive metadata remains")

