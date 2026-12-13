import shutil
import struct
import zlib
from pathlib import Path
from typing import BinaryIO

from .metadata import MediaError, run


PNG_RENDER_CHUNKS = frozenset((
    b"IHDR PLTE IDAT IEND tRNS cHRM gAMA iCCP sBIT sRGB cICP mDCV cLLI "
    b"bKGD hIST pHYs sPLT tIME acTL fcTL fdAT pCAL sCAL oFFs"
).split())


def display_exif(tags: dict) -> bytes:
    # Preserve the standardized orientation and color-space values in a fresh TIFF IFD.
    orientation = tags.get("IFD0:Orientation")
    color = tags.get("ExifIFD:ColorSpace")
    entries = []
    if orientation in range(1, 9):
        entries.append(struct.pack("<HHIHH", 274, 3, 1, orientation, 0))
    sub_ifd = b""
    if isinstance(color, int) and 0 <= color <= 65535:
        offset = 8 + 2 + 12 * (len(entries) + 1) + 4
        entries.append(struct.pack("<HHII", 34665, 4, 1, offset))
        sub_ifd = struct.pack("<HHHIHHI", 1, 40961, 3, 1, color, 0, 0)
    if not entries:
        return b""
    return (b"II\x2a\x00\x08\x00\x00\x00" + struct.pack("<H", len(entries))
            + b"".join(entries) + bytes(4) + sub_ifd)


def read_exact(reader: BinaryIO, size: int) -> bytes:
    data = reader.read(size)
    if len(data) != size:
        raise MediaError("Truncated image")
    return data


def transfer_chunk(reader: BinaryIO, writer: BinaryIO | None, size: int,
                   crc: int | None = None) -> int | None:
    while size:
        block = read_exact(reader, min(size, 1024 * 1024))
        if crc is not None:
            crc = zlib.crc32(block, crc)
        if writer is not None:
            writer.write(block)
        size -= len(block)
    return crc


def clean_png(reader: BinaryIO, writer: BinaryIO, exif: bytes) -> None:
    writer.write(read_exact(reader, 8))
    while True:
        header = read_exact(reader, 8)
        size, kind = struct.unpack(">I4s", header)
        keep = kind in PNG_RENDER_CHUNKS
        if keep:
            writer.write(header)
        elif kind not in {b"eXIf", b"tEXt", b"zTXt", b"iTXt", b"caBX"}:
            raise MediaError("Unrecognized PNG chunk")
        crc = transfer_chunk(reader, writer if keep else None, size, zlib.crc32(kind))
        checksum = read_exact(reader, 4)
        if crc != int.from_bytes(checksum, "big"):
            raise MediaError("Invalid PNG checksum")
        if keep:
            writer.write(checksum)
        elif kind == b"eXIf" and exif:
            body = kind + exif
            writer.write(struct.pack(">I", len(exif)) + body + struct.pack(">I", zlib.crc32(body)))
        if kind == b"IEND":
            if reader.read(1):
                raise MediaError("Extra data after PNG")
            return


def clean_webp(reader: BinaryIO, writer: BinaryIO, exif: bytes) -> None:
    header = read_exact(reader, 12)
    if header[:4] != b"RIFF" or header[8:] != b"WEBP":
        raise MediaError("Invalid WebP container")
    end = int.from_bytes(header[4:8], "little") + 8
    writer.write(header)
    while reader.tell() < end:
        chunk = read_exact(reader, 8)
        kind, size = struct.unpack("<4sI", chunk)
        padded = size + size % 2
        if kind == b"VP8X":
            if size != 10:
                raise MediaError("Invalid WebP header")
            flags = bytearray(read_exact(reader, 10))
            flags[0] &= ~(0x04 if exif else 0x0C)
            writer.write(chunk + flags)
        elif kind in {b"EXIF", b"XMP ", b"C2PA"}:
            transfer_chunk(reader, None, padded)
            if kind == b"EXIF" and exif:
                writer.write(struct.pack("<4sI", kind, len(exif)) + exif + bytes(len(exif) % 2))
        elif kind in {b"ICCP", b"ALPH", b"VP8 ", b"VP8L", b"ANIM", b"ANMF"}:
            writer.write(chunk)
            transfer_chunk(reader, writer, padded)
        else:
            raise MediaError("Unrecognized WebP chunk")
    if reader.tell() != end or reader.read(1):
        raise MediaError("Invalid WebP size")
    result_size = writer.tell() - 8
    writer.seek(4)
    writer.write(struct.pack("<I", result_size))


def clean_image(source: Path, output: Path, tags: dict) -> None:
    if any(k.startswith(("MPF:", "XMP-hdrgm:", "XMP-GCamera:", "XMP-Container:"))
           or "GainMap" in k or "MotionPhoto" in k for k in tags):
        raise MediaError("Layered or motion image")
    if output.suffix == ".jpg":
        shutil.copyfile(source, output)
        run("exiftool", "-overwrite_original", "-all=", "--JFIF:All", "-trailer:all=", "-tagsFromFile", "@", "-icc_profile",
            "-IFD0:Orientation", "-ExifIFD:ColorSpace", "-IFD0:XResolution",
            "-IFD0:YResolution", "-IFD0:ResolutionUnit", output)
    else:
        cleaner = clean_png if output.suffix == ".png" else clean_webp
        with source.open("rb") as reader, output.open("wb") as writer:
            cleaner(reader, writer, display_exif(tags))
