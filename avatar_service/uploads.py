"""Private, bounded sketch staging."""
from __future__ import annotations

import hashlib
import os
from pathlib import Path
import struct
import tempfile

from avatar_harness import MAX_IMAGE_BYTES, image_type


MAX_PIXELS = 16_000_000
JPEG_SOF = {0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7, 0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF}


def dimensions(data: bytes, media_type: str) -> tuple[int, int]:
    if media_type == "image/png" and len(data) >= 33 and data[8:16] == b"\0\0\0\rIHDR":
        return struct.unpack_from(">II", data, 16)
    if media_type == "image/jpeg":
        index = 2
        while index + 4 <= len(data) and data[index] == 0xFF:
            index += 1
            while index < len(data) and data[index] == 0xFF:
                index += 1
            if index + 3 > len(data):
                break
            kind = data[index]
            if kind in (0xDA, 0xD9):
                break
            length = int.from_bytes(data[index + 1:index + 3], "big")
            if length < 2 or index + 1 + length > len(data):
                break
            if kind in JPEG_SOF and length >= 8:
                height, width = struct.unpack_from(">HH", data, index + 4)
                return width, height
            index += 1 + length
    if media_type == "image/webp" and len(data) >= 30:
        chunk = data[12:16]
        if chunk == b"VP8X":
            return 1 + int.from_bytes(data[24:27], "little"), 1 + int.from_bytes(data[27:30], "little")
        if chunk == b"VP8L" and data[20] == 0x2F:
            bits = int.from_bytes(data[21:25], "little")
            return 1 + (bits & 0x3FFF), 1 + ((bits >> 14) & 0x3FFF)
        if chunk == b"VP8 " and data[23:26] == b"\x9d\x01\x2a":
            width, height = struct.unpack_from("<HH", data, 26)
            return width & 0x3FFF, height & 0x3FFF
    raise ValueError("Image dimensions could not be read")


def stage_upload(store, root: Path, owner: str, stream):
    if not owner:
        raise ValueError("Upload owner is required")
    data = stream.read(MAX_IMAGE_BYTES + 1)
    if not 0 < len(data) <= MAX_IMAGE_BYTES:
        raise ValueError("Sketch exceeds the upload limit")
    media_type = image_type(data)
    width, height = dimensions(data, media_type)
    if min(width, height) <= 0 or width * height > MAX_PIXELS:
        raise ValueError("Sketch exceeds the pixel limit")
    store.check_upload_space(len(data))
    digest = hashlib.sha256(data).hexdigest()
    directory = root.resolve() / "inputs"
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=directory) as staged:
        staged.write(data)
        staged.flush()
        os.fsync(staged.fileno())

        def publish():
            try:
                os.link(staged.name, directory / digest)
            except FileExistsError:
                pass
            fd = os.open(directory, os.O_RDONLY)
            try:
                os.fsync(fd)
            finally:
                os.close(fd)

        upload_id = store.register_upload(owner, digest, media_type, len(data), publish)
    return {"input_id": upload_id, "sha256": digest, "media_type": media_type, "bytes": len(data)}
