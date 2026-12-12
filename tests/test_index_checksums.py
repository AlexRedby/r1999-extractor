import hashlib
import os
import unittest
from contextlib import contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch

from r1999extractor import index_checksums


class IndexChecksumWindowsTests(unittest.TestCase):
    def setUp(self):
        self.path = Path(self.enterContext(TemporaryDirectory())) / "index.json"
        self.path.write_bytes(b"index contents")
        self.descriptor_ctime = self.path.stat().st_ctime_ns + 1000
        # Simulate Windows only in the checksum module, leaving pathlib on the host OS.
        windows = SimpleNamespace(name="nt", open=os.open, fstat=self.descriptor_stat)
        self.enterContext(patch.object(index_checksums, "os", windows))

    def descriptor_stat(self, fd):
        info = os.fstat(fd)
        return SimpleNamespace(
            st_dev=info.st_dev,
            st_ino=info.st_ino,
            st_mode=info.st_mode,
            st_size=info.st_size,
            st_mtime_ns=info.st_mtime_ns,
            st_ctime_ns=self.descriptor_ctime,
        )

    def test_descriptor_ctime_can_differ_from_path_ctime(self):
        checksum = index_checksums.index_sha256(self.path)
        self.assertEqual(checksum, hashlib.sha256(b"index contents").hexdigest())

    def test_descriptor_change_during_read_is_rejected(self):
        file_digest = hashlib.file_digest

        def digest_and_change(source, algorithm):
            result = file_digest(source, algorithm)
            self.descriptor_ctime += 1000
            return result

        with patch.object(hashlib, "file_digest", digest_and_change):
            with self.assertRaisesRegex(ValueError, "changed while it was read"):
                index_checksums.index_sha256(self.path)

    def test_opened_file_must_match_the_observed_index(self):
        other = self.path.with_suffix(".other")
        other.write_bytes(self.path.read_bytes())
        signature = index_checksums.index_signature(other)
        with patch.object(hashlib, "file_digest", side_effect=AssertionError("unexpected read")):
            with self.assertRaisesRegex(ValueError, "changed while it was read"):
                index_checksums.verified_index_sha256(self.path, signature)

    def test_same_content_replacement_after_read_is_rejected(self):
        regular_binary = index_checksums._regular_binary
        replacement = self.path.with_suffix(".new")
        replacement.write_bytes(self.path.read_bytes())

        @contextmanager
        def replace_after_close(path):
            with regular_binary(path) as source:
                yield source
            replacement.replace(path)

        with patch.object(index_checksums, "_regular_binary", replace_after_close):
            with self.assertRaisesRegex(ValueError, "changed while it was read"):
                index_checksums.index_sha256(self.path)
