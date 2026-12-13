from pathlib import Path

from .image import clean_image
from .metadata import MediaError, inspect, verify_metadata
from .video import clean_video


def clean(source: Path) -> Path:
    tags = inspect(source)
    filetype = tags.get("File:FileType")
    extensions = {"JPEG": ".jpg", "PNG": ".png", "APNG": ".png", "WEBP": ".webp", "Extended WEBP": ".webp", "MP4": ".mp4",
                  "MOV": ".mov", "MKV": ".mkv", "WEBM": ".webm", "M4V": ".m4v"}
    if filetype not in extensions:
        raise MediaError("Unsupported format")
    output = source.with_name("cleaned" + extensions[filetype])
    if output.suffix in {".jpg", ".png", ".webp"}:
        clean_image(source, output, tags)
    else:
        clean_video(source, output)
    result = inspect(output)
    verify_metadata(result)
    if output.suffix in {".jpg", ".png", ".webp"}:
        fields = ("File:ImageDataHash", "File:ImageWidth", "File:ImageHeight",
                  "IFD0:Orientation", "ExifIFD:ColorSpace", "ICC-header:ProfileID")
        if not tags.get("File:ImageDataHash") or any(tags.get(k) != result.get(k) for k in fields):
            raise MediaError("Image preservation check failed")
    return output
