import json
from pathlib import Path

from .metadata import MediaError, run


def streams(path: Path) -> list[dict]:
    return json.loads(run("ffprobe", "-v", "error", "-show_streams", "-of", "json", path))["streams"]


def stream_hashes(path: Path) -> bytes:
    # Hash compressed packet data for each mapped stream without decoding.
    return run("ffmpeg", "-v", "error", "-nostdin", "-i", path, "-map", "0",
               "-c", "copy", "-f", "streamhash", "-hash", "sha256", "-")


def presentation(stream: dict) -> list:
    keys = ("codec_type", "codec_name", "width", "height", "pix_fmt", "color_space",
            "color_range", "color_transfer", "color_primaries", "sample_aspect_ratio",
            "channels", "sample_rate", "channel_layout")
    tags = stream.get("tags", {})
    return [stream.get(key) for key in keys] + [
        stream.get("side_data_list", []), stream.get("disposition", {}), tags.get("alpha_mode"),
        tags.get("stereo_mode"), tags.get("language", "und"),
    ]


def clean_video(source: Path, output: Path) -> None:
    before = streams(source)
    if not any(s["codec_type"] == "video" for s in before):
        raise MediaError("Missing video stream")
    if any(s["codec_type"] not in {"video", "audio", "subtitle"} or
           s.get("disposition", {}).get("attached_pic") for s in before):
        raise MediaError("Auxiliary tracks require separate inspection")
    args = ["-map", "0", "-c", "copy", "-map_metadata", "-1",
            "-map_metadata:s", "-1", "-map_metadata:c", "-1", "-map_chapters", "0"]
    for i, stream in enumerate(before):
        language = stream.get("tags", {}).get("language")
        flags = [name for name, enabled in stream.get("disposition", {}).items() if enabled]
        args.extend([f"-disposition:{i}", "+".join(flags) or "0"])
        if language:
            args.extend([f"-metadata:s:{i}", f"language={language}"])
    run("ffmpeg", "-v", "error", "-nostdin", "-i", source, *args, output)
    after = streams(output)
    if ([presentation(s) for s in before] != [presentation(s) for s in after]
            or stream_hashes(source) != stream_hashes(output)):
        raise MediaError("Stream preservation check failed")
    # C2PA's ISO BMFF UUID can also occur in a nested manifest box.
    marker = bytes.fromhex("d8fec3d61b0e483c92975828877ec481")
    tail = b""
    with output.open("rb") as video:
        while block := video.read(1024 * 1024):
            data = tail + block
            if marker in data:
                raise MediaError("C2PA box remains")
            tail = data[-(len(marker) - 1):]
