"""Small ASAR reader/rewriter. Keep all unpacked/native files and link metadata intact.

Only changed main-process JavaScript is buffered. All other packed bytes are streamed,
with their offsets adjusted; existing .asar.unpacked contents are never repackaged.
The layout is Electron's two Chromium Pickles followed by the file data.
"""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
import shutil
import struct


class Asar:
    def __init__(self, file: Path):
        self.file = Path(file)
        with self.file.open("rb") as stream:
            prefix = stream.read(8)
            if len(prefix) != 8:
                raise ValueError("Truncated ASAR prefix")
            payload, size = struct.unpack("<II", prefix)
            if payload != 4 or not 8 <= size <= 64 * 1024 * 1024:
                raise ValueError("Invalid ASAR header size")
            header = stream.read(size)
            if len(header) != size:
                raise ValueError("Truncated ASAR header")
            pickle_size, string_size = struct.unpack("<II", header[:8])
            if pickle_size != size - 4 or string_size > size - 8:
                raise ValueError("Invalid ASAR header pickle")
            self.header_string = header[8:8 + string_size]
            self.header = json.loads(self.header_string)
            self.data_offset = 8 + size
        self.entries = {}
        self._walk(self.header.get("files", {}))

    def _walk(self, files, prefix=""):
        for name, entry in files.items():
            if name in ("", ".", "..") or "/" in name or "\\" in name:
                raise ValueError(f"Invalid ASAR entry name: {name}")
            key = prefix + name
            if "files" in entry:
                self._walk(entry["files"], key + "/")
            else:
                self.entries[key] = entry

    def read(self, name: str) -> bytes:
        entry = self.entries[name]
        if "link" in entry or entry.get("unpacked"):
            raise ValueError(f"Not a packed regular file: {name}")
        offset, size = int(entry["offset"]), int(entry["size"])
        if min(offset, size) < 0 or self.data_offset + offset + size > self.file.stat().st_size:
            raise ValueError(f"Invalid ASAR file range: {name}")
        with self.file.open("rb") as stream:
            stream.seek(self.data_offset + offset)
            return stream.read(size)

    def rewrite(self, replacements: dict[str, bytes]):
        if not replacements or not replacements.keys() <= self.entries.keys():
            raise ValueError("Missing or unknown ASAR replacement files")
        packed = [(name, entry, int(entry["offset"]), int(entry["size"]))
                  for name, entry in self.entries.items() if "offset" in entry and not entry.get("unpacked")]
        packed.sort(key=lambda item: item[2])
        offset = 0
        for name, entry, _, size in packed:
            entry["offset"] = str(offset)
            if name in replacements:
                data = replacements[name]
                entry["size"] = len(data)
                block_size = entry.get("integrity", {}).get("blockSize", 4 * 1024 * 1024)
                if not isinstance(block_size, int) or block_size <= 0:
                    raise ValueError("Invalid ASAR integrity block size")
                entry["integrity"] = {
                    "algorithm": "SHA256", "hash": hashlib.sha256(data).hexdigest(), "blockSize": block_size,
                    "blocks": [hashlib.sha256(data[i:i + block_size]).hexdigest()
                               for i in range(0, len(data), block_size)] or [hashlib.sha256(b"").hexdigest()],
                }
            offset += entry["size"]
        raw = json.dumps(self.header, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
        padding = b"\0" * (-len(raw) % 4)
        header = struct.pack("<II", 4 + len(raw) + len(padding), len(raw)) + raw + padding
        target = self.file.with_name(self.file.name + ".portable-tmp")
        try:
            with self.file.open("rb") as source, target.open("wb") as dest:
                dest.write(struct.pack("<II", 4, len(header)))
                dest.write(header)
                for name, _, old_offset, size in packed:
                    if name in replacements:
                        dest.write(replacements[name])
                        continue
                    source.seek(self.data_offset + old_offset)
                    remaining = size
                    while remaining:
                        block = source.read(min(1024 * 1024, remaining))
                        if not block:
                            raise ValueError(f"Truncated ASAR file: {name}")
                        dest.write(block)
                        remaining -= len(block)
            shutil.copymode(self.file, target)
            target.replace(self.file)
        finally:
            target.unlink(missing_ok=True)
        return hashlib.sha256(raw).hexdigest()
