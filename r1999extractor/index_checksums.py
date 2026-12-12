"""Reuse index checksums while their regular-file identity is unchanged."""

import hashlib
import json
import os
import re
import stat
from contextlib import contextmanager, suppress
from pathlib import Path

from vntts_artifacts.atomic_io import atomic_write_json

_CHECKSUM = re.compile("[0-9a-f]{64}")


def _signature(info):
    if not stat.S_ISREG(info.st_mode):
        raise ValueError("Index checksum source must be a regular file")
    return (
        info.st_dev,
        info.st_ino,
        info.st_mode,
        info.st_size,
        info.st_mtime_ns,
        info.st_ctime_ns,
    )


def index_signature(path):
    return _signature(path.stat(follow_symlinks=False))


def _matches_path(opened, expected):
    # On Windows stat() can report birth time for ctime while fstat() reports change time.
    if os.name == "nt":
        return opened[:-1] == expected[:-1]
    return opened == expected


def reusable_index_signature(path):
    if os.name != "posix":
        return None
    signature = index_signature(path)
    if not signature[1] or signature[5] % 1_000_000 == 0:
        return None
    return signature


@contextmanager
def _regular_binary(path):
    def open_index(candidate, flags):
        return os.open(
            candidate, flags | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_NOFOLLOW", 0)
        )

    with open(path, "rb", opener=open_index) as stream:
        if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
            raise ValueError("Index checksum source must be a regular file")
        yield stream


def index_sha256(path):
    path = Path(path)
    if path.is_symlink():
        with _regular_binary(path.resolve(strict=True)) as source:
            return hashlib.file_digest(source, "sha256").hexdigest()
    return verified_index_sha256(path, index_signature(path))


def verified_index_sha256(path, signature):
    """Return a checksum bound to the caller's observed file revision."""
    cache = path.with_suffix(path.suffix + ".sha256.json")
    reusable = reusable_index_signature(path) == signature
    if reusable:
        try:
            with _regular_binary(cache) as stream:
                payload = stream.read(2049)
            saved = json.loads(payload) if len(payload) <= 2048 else None
            checksum = saved.get("sha256") if isinstance(saved, dict) else None
            if (
                isinstance(saved, dict)
                and type(saved.get("version")) is int
                and saved["version"] == 1
                and isinstance(saved.get("signature"), list)
                and all(type(value) is int for value in saved["signature"])
                and saved["signature"] == list(signature)
                and isinstance(checksum, str)
                and _CHECKSUM.fullmatch(checksum)
                and reusable_index_signature(path) == signature
            ):
                return checksum
        except (OSError, ValueError):
            pass
    with _regular_binary(path) as source:
        opened = _signature(os.fstat(source.fileno()))
        if not _matches_path(opened, signature):
            raise ValueError("Index checksum source changed while it was read")
        checksum = hashlib.file_digest(source, "sha256").hexdigest()
        if _signature(os.fstat(source.fileno())) != opened:
            raise ValueError("Index checksum source changed while it was read")
    if index_signature(path) != signature:
        raise ValueError("Index checksum source changed while it was read")
    if reusable:
        with suppress(OSError):
            atomic_write_json(cache, {"version": 1, "signature": signature, "sha256": checksum})
    return checksum
