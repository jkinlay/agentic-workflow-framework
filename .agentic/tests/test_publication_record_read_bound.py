"""AWF-167: pin publication record disk I/O independently of validation."""
from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import source_only  # noqa: E402,F401

from agentic import ValidationError, publication, safeio
from agentic.canonical import canonical


class PublicationRecordReadBoundTests(unittest.TestCase):
    LIMIT = publication.MAX_PUBLICATION_RECORD_BYTES
    KEY = "publication/read-bound"

    def fixture(self, size):
        self.assertEqual(self.LIMIT, 1_048_576)

        def envelope(payload):
            return canonical({"version": 1, "key": self.KEY,
                              "payload": payload.decode("utf-8"),
                              "sha256": hashlib.sha256(payload).hexdigest()})

        padding = size - len(envelope(canonical("")))
        self.assertGreaterEqual(padding, 0)
        payload = canonical("x" * padding)
        raw = envelope(payload)
        self.assertEqual(len(raw), size)
        self.assertEqual(canonical(json.loads(raw)), raw)
        self.assertEqual(canonical(json.loads(payload)), payload)
        self.assertEqual(json.loads(raw)["payload"].encode("utf-8"), payload)
        self.assertEqual(json.loads(raw)["sha256"], hashlib.sha256(payload).hexdigest())
        return payload, raw

    def install_record(self, root, raw):
        store = publication.PublicationRecordStore(root)
        record = store.path_for(self.KEY)
        record.parent.mkdir()
        record.write_bytes(raw)
        record.with_name("commit.json").write_bytes(canonical({
            "version": 1, "record_sha256": hashlib.sha256(raw).hexdigest()}))
        return store, record

    @contextmanager
    def observe_reads(self, record, *, stale_size=None):
        """Observe the real unbuffered file, without replacing its data."""
        requested, returned = [], []
        identity = record.stat()
        real_fdopen, real_fstat = os.fdopen, os.fstat
        observed_fd = None
        hint_used = False

        class Reader:
            def __init__(self, stream):
                self.stream = stream

            def __enter__(self):
                self.stream.__enter__()
                return self

            def __exit__(self, *args):
                return self.stream.__exit__(*args)

            def fileno(self):
                return self.stream.fileno()

            def read(self, size=-1):
                requested.append(size)
                data = self.stream.read(size)
                returned.append(len(data))
                return data

        def fdopen(fd, *args, **kwargs):
            nonlocal observed_fd
            stream = real_fdopen(fd, *args, **kwargs)
            info = real_fstat(fd)
            if (info.st_dev, info.st_ino) == (identity.st_dev, identity.st_ino):
                observed_fd = fd
                return Reader(stream)
            return stream

        def fstat(fd):
            nonlocal hint_used
            info = real_fstat(fd)
            if stale_size is not None and fd == observed_fd and not hint_used:
                # Simulate growth after the size hint, with real oversized disk
                # bytes. Only the initial size hint changes; reads stay real.
                hint_used = True
                fields = list(info)
                fields[6] = stale_size
                return os.stat_result(fields)
            return info

        with patch.object(safeio.os, "fdopen", side_effect=fdopen), \
                patch.object(safeio.os, "fstat", side_effect=fstat):
            yield requested, returned
        if stale_size is not None:
            self.assertTrue(hint_used, "must exercise the record's stale size hint")

    def test_exact_one_mib_record_is_accepted(self):
        # Main accepts a 1,048,576-byte envelope. The read requests 1,048,577
        # bytes (one EOF/oversize probe) and returns exactly 1,048,576 bytes.
        payload, raw = self.fixture(self.LIMIT)
        with tempfile.TemporaryDirectory() as directory:
            store, record = self.install_record(Path(directory), raw)
            with self.observe_reads(record) as (requested, returned):
                result = store.read(self.KEY)
            self.assertEqual(result, {"canonical_bytes": payload,
                                      "sha256": hashlib.sha256(payload).hexdigest()})
            self.assertEqual(sum(requested), self.LIMIT + 1)
            self.assertEqual(sum(returned), self.LIMIT)
            self.assertEqual(record.read_bytes(), raw)

    def test_one_mib_plus_one_is_refused_before_disk_read(self):
        # A known 1,048,577-byte envelope needs zero requested/read bytes.
        _, raw = self.fixture(self.LIMIT + 1)
        with tempfile.TemporaryDirectory() as directory:
            store, record = self.install_record(Path(directory), raw)
            for operation in (store.read, store.recover):
                with self.subTest(operation=operation.__name__):
                    with self.observe_reads(record) as (requested, returned):
                        with self.assertRaises(ValidationError) as caught:
                            operation(self.KEY)
                    self.assertEqual(requested, [])
                    self.assertEqual(returned, [])
                    self.assertEqual(str(caught.exception), "Unsafe file type/link count/size")
                    self.assertEqual(record.read_bytes(), raw)

    def test_stale_size_hint_cannot_read_past_one_byte_probe(self):
        # Disk holds 1,048,578 bytes but the initial hint says 1,048,576.
        # Request AND actual read must stop at 1,048,577, leaving one byte
        # unread. Document validation alone cannot prove this I/O contract.
        _, raw = self.fixture(self.LIMIT + 2)
        with tempfile.TemporaryDirectory() as directory:
            store, record = self.install_record(Path(directory), raw)
            for operation in (store.read, store.recover):
                with self.subTest(operation=operation.__name__):
                    with self.observe_reads(record, stale_size=self.LIMIT) as counts:
                        with self.assertRaises(ValidationError) as caught:
                            operation(self.KEY)
                    requested, returned = counts
                    self.assertTrue(requested)
                    self.assertTrue(all(0 <= size <= self.LIMIT + 1 for size in requested))
                    self.assertLessEqual(sum(requested), self.LIMIT + 1)
                    self.assertEqual(sum(returned), self.LIMIT + 1)
                    self.assertEqual(str(caught.exception), "File exceeds size limit")
                    self.assertEqual(record.read_bytes(), raw)


if __name__ == "__main__":
    unittest.main()
