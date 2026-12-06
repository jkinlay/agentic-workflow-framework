"""History-aware publication scanning and unpublished-branch rewriting.

Findings deliberately contain only match digests.  Git paths are read from
NUL-delimited plumbing, while every content channel that is treated as text
must be strict UTF-8.  Ambiguous, binary, or over-budget content blocks a pass.
"""
from __future__ import annotations

from dataclasses import dataclass
import difflib
import hashlib
import ipaddress
import json
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import stat
import sys
import tempfile
import threading
import uuid
import zlib

try:
    # The public ``re`` API does not expose its parsed expression tree.  This
    # internal parser is used only for an optional fail-closed complexity
    # check; unsupported Python versions keep the original restricted grammar.
    from re import _constants as _re_constants
    from re import _parser as _re_parser
except ImportError:  # pragma: no cover - exercised on older Python runtimes
    _re_constants = None
    _re_parser = None

from . import ValidationError
from .canonical import canonical, loads
from .child_process import (GIT_RUNNER_POLICY, child_env,
                            render_diagnostic)
from .gittree import verify_publisher_tree
from .controller_state import is_link_component
from .path_containment import is_reparse_point
from .interaction import writer_commit_message
from .provenance import (parse_writer_trailer, validate_commit_message,
                         validate_ref_locator)
from .safeio import ChildEnvironmentSnapshot, Tree, relative_parts, run_bounded
from .publication_sqlite_fixture import (
    REGISTERED_PATH as _REGISTERED_SQLITE_PATH,
    REGISTERED_SHA256 as _REGISTERED_SQLITE_SHA256,
    content_addressed_blob_path as _sqlite_fixture_blob_path,
    registered_fixture_identity as _registered_sqlite_identity,
    validate_registered_sqlite_fixture as _validate_registered_sqlite_fixture,
)


# Complete canonical record.json envelope, including escaped payload and key.
MAX_PUBLICATION_RECORD_BYTES = 1024 * 1024


class PublicationRecordStore:
    """Local append-only publication artifacts, without execution authority.

    A directory reserved with exclusive mkdir owns each key. The record is
    fsynced before a separate, exclusively created commit seal. Interrupted
    reservations are retained: only explicit recovery may seal an intact
    pending record. Missing, partial or mismatched bytes are never repaired.
    Digests detect corruption; this store does not authenticate a producer.
    """

    def __init__(self, root):
        self.root = Path(os.path.abspath(root))
        try:
            with Tree(self.root, create=True):
                pass
        except OSError as exc:
            raise ValidationError("Publication record root is unavailable") from exc

    @staticmethod
    def _slot(key):
        relative_parts(key)
        try:
            return hashlib.sha256(key.encode("utf-8", "strict")).hexdigest()
        except UnicodeError as exc:
            raise ValidationError("Publication record key is not UTF-8") from exc

    def path_for(self, key):
        return self.root / self._slot(key) / "record.json"

    @staticmethod
    def _document(raw):
        if not isinstance(raw, bytes) or len(raw) > MAX_PUBLICATION_RECORD_BYTES:
            raise ValidationError("Publication record requires bounded canonical bytes")
        try:
            value = loads(raw.decode("utf-8", "strict"))
            if canonical(value) != raw:
                raise ValidationError("Publication record bytes are not canonical")
            return value
        except UnicodeError as exc:
            raise ValidationError("Publication record is not UTF-8") from exc

    def _record(self, tree, key, slot):
        raw = tree.read(slot + "/record.json", maximum=MAX_PUBLICATION_RECORD_BYTES)
        record = self._document(raw)
        if (not isinstance(record, dict)
                or set(record) != {"version", "key", "payload", "sha256"}
                or type(record["version"]) is not int or record["version"] != 1
                or record["key"] != key or not isinstance(record["payload"], str)):
            raise ValidationError("Publication record schema or key mismatch")
        payload = record["payload"].encode("utf-8", "strict")
        self._document(payload)
        digest = hashlib.sha256(payload).hexdigest()
        if record["sha256"] != digest:
            raise ValidationError("Publication record payload digest mismatch")
        return raw, {"canonical_bytes": payload, "sha256": digest}

    @staticmethod
    def _seal_bytes(raw):
        return canonical({"record_sha256": hashlib.sha256(raw).hexdigest(),
                          "version": 1})

    def _check_seal(self, tree, slot, raw):
        seal = tree.read(slot + "/commit.json", maximum=1024)
        if seal != self._seal_bytes(raw):
            raise ValidationError("Publication record commit seal mismatch")

    def _seal(self, tree, slot, raw):
        relative = slot + "/commit.json"
        parent, handle, name = tree.parent(relative)
        flags = (os.O_WRONLY | os.O_CREAT | os.O_EXCL
                 | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0))
        try:
            fd = (os.open(parent / name, flags, 0o600) if os.name == "nt"
                  else os.open(name, flags, 0o600, dir_fd=handle))
        except FileExistsError:
            self._check_seal(tree, slot, raw)
            return
        # A crash during seal creation leaves a refused partial seal. Never
        # delete it or retry an ambiguous operation by overwriting its bytes.
        with os.fdopen(fd, "wb") as stream:
            stream.write(self._seal_bytes(raw))
            stream.flush()
            os.fsync(stream.fileno())
        if os.name != "nt":
            os.fsync(handle)
        self._check_seal(tree, slot, raw)

    def read(self, key):
        slot = self._slot(key)
        try:
            with Tree(self.root) as tree:
                raw, result = self._record(tree, key, slot)
                self._check_seal(tree, slot, raw)
                return result
        except OSError as exc:
            raise ValidationError("Publication record is missing or unreadable") from exc

    def write(self, key, payload, *, before_commit=None):
        slot = self._slot(key)
        self._document(payload)
        if before_commit is not None and not callable(before_commit):
            raise ValidationError("Publication record before_commit must be callable")
        raw = canonical({"version": 1, "key": key,
                         "payload": payload.decode("utf-8"),
                         "sha256": hashlib.sha256(payload).hexdigest()})
        self._document(raw)
        try:
            with Tree(self.root) as tree:
                parent, handle, name = tree.parent(slot)
                try:
                    if os.name == "nt":
                        (parent / name).mkdir(mode=0o700)
                    else:
                        os.mkdir(name, mode=0o700, dir_fd=handle)
                        os.fsync(handle)
                except FileExistsError:
                    # Even identical retries need a complete, validated record.
                    # An interrupted reservation requires explicit recovery.
                    existing_raw, result = self._record(tree, key, slot)
                    self._check_seal(tree, slot, existing_raw)
                    if existing_raw != raw:
                        raise ValidationError("Publication record is append-only")
                    return result
                relative = slot + "/record.json"
                tree.write(relative, raw, authority='transaction')
                if before_commit is not None:
                    before_commit(self.path_for(key))
                observed, result = self._record(tree, key, slot)
                if observed != raw:
                    raise ValidationError("Publication record changed before commit")
                self._seal(tree, slot, raw)
                return result
        except OSError as exc:
            raise ValidationError("Publication record write could not be completed") from exc

    def recover(self, key):
        """Seal a validated pending record, or verify an already committed one."""
        slot = self._slot(key)
        try:
            with Tree(self.root) as tree:
                raw, result = self._record(tree, key, slot)
                self._seal(tree, slot, raw)
                return result
        except OSError as exc:
            raise ValidationError("Publication record recovery refused") from exc

    def rewrite(self, key, payload):
        raise ValidationError("Publication records cannot be rewritten")

    def delete(self, key):
        raise ValidationError("Publication records cannot be deleted")


DEFAULT_MAPPING = Path(".agentic-state/publication-deny.json")
MAX_TEXT_BYTES = 32 * 1024 * 1024
MAX_REWRITE_PROOF_OBJECT_BYTES = 32 * 1024 * 1024
MAX_REWRITE_PROOF_TOTAL_BYTES = 512 * 1024 * 1024
MAX_REWRITE_PROOF_OBJECTS = 100_000
MAX_REWRITE_MESSAGE_BYTES = 1024 * 1024
MAX_REMOTE_READBACK_BYTES = 32 * 1024 * 1024
MAX_REGEX_ENTRIES = 64
MAX_REGEX_CHARS = 256
MAX_REGEX_REPEAT = 64
MAX_LINEAR_REGEX_BRANCHES = 16
MAX_LINEAR_REGEX_REPEAT_BRANCHES = 4
MAX_LARGE_FILE_ALLOWANCES = 256
ALIAS = re.compile(r"^[a-z][a-z0-9_]*$")
UNC = re.compile(r"(?<![\\])\\\\[A-Za-z0-9][A-Za-z0-9._-]*[\\/][^\s<>:\"|?*]+(?:[\\/][^\s<>:\"|?*]+)*")
WINDOWS_ABSOLUTE = re.compile(r"(?<![A-Za-z0-9])[A-Za-z]:[\\/](?:[^\s<>:\"|?*]+[\\/]?)+")
HOME_PATH = re.compile(r"(?<![A-Za-z0-9])/(?:home|Users)/[^/\s]+(?:/[^\s]*)?")
IP_CANDIDATE = re.compile(r"(?<![0-9A-Fa-f:.])(?:\d{1,3}\.){3}\d{1,3}(?![0-9.])")
IPV6_CANDIDATE = re.compile(r"(?<![0-9A-Fa-f:])(?:[0-9A-Fa-f]{0,4}:){2,7}[0-9A-Fa-f]{0,4}(?![0-9A-Fa-f:])")
IPV4_PRIVATE_NETWORKS = tuple(ipaddress.ip_network((value, prefix)) for value, prefix in (
    (0x0A000000, 8), (0xAC100000, 12), (0xC0A80000, 16)))
IPV6_PRIVATE_NETWORK = ipaddress.ip_network((0xFC << 120, 7))

# Closed identities for public detector-definition/test-vector lines that were
# removed when AWF made its own tracked source scan-clean.  History scanning
# must retain deleted-line coverage, so these exact full-line identities avoid
# self-reference without accepting a value, regex, changed line, or other path.
# Project-tracked configuration cannot extend this set or disable a built-in.
_HISTORICAL_SELF_REFERENCES = {
    (".agentic/lib/agentic/publication.py", "builtin.private_ipv4"): frozenset({
        "4f515107bd58420bfded2fdb4eb0c0488264038ecfad82b5c745b6926af63d83",
        "6665bfc2585ba8a5e193709bd26d347b728432934d5102f9fbfc3ecf4a474cbd",
        "23c73dfb099cbf28a560053f2163b2eef79b93ab6ff5e5e9a09041dcc305e7a6",
    }),
    (".agentic/lib/agentic/publication.py", "builtin.private_ipv6"): frozenset({
        "4c668724866b52e2869dcbc51ca6cca0c9333b0ae8b4805b5a374c05a4518084",
    }),
    (".agentic/tests/test_operating.py", "builtin.windows_absolute"): frozenset({
        "c39c65eb607d83ae03418e589ac08a2a6c9240e0f65757516f364b5b89de522f",
    }),
    (".agentic/tests/fixtures/upgrades/blobs/05da6bcf88c887f911d9fef8e17e4c025c8ecf334f0028ac156d820a0d63b52e", "builtin.windows_absolute"): frozenset({
        "d7fbe3c12939f4b8cc678ef0df2b0ccef6be82e32573a497a8ceec9b152e5623",
        "d14fb78c046c0ef864260fe66d0942cef801f6e2b52c9358648d58fc5a46556a",
        "bf62c11b0d9d2b50b0a90bfc98b89eeeef5671d914a23b65da2426c0aa1e3556",
        "43c6c0fd1a7da22f4509715fe37cc4e707972b3371b6927e9bc2bcdb3623ea04",
        "b1967f3102b3339b073b3592cd2ac53091acc21a9e6d341cbe7f8810cd6e0863",
        "b52fe38587f1b343a408ad51e1136b29eaf10ed43ce87950122e50d90cd32c38",
        "3670657890e919af3fd1ff9433954b72da855899ee8c4fcd09eb7c5f716e3cf3",
    }),
    (".agentic/tests/fixtures/upgrades/blobs/f6fb0ab95c1aa0689a3459298106994075749729f89ec0110e9e8ab21b391c6c", "builtin.windows_absolute"): frozenset({
        "a34f47277920fd175fd2170362ba9c3312e08d77bd4a5191ea951297b216a7f3",
    }),
    # Audited 1.9.5 publication-scan exact line identities (path + detector + full-line digest).
    # No broad allow, no regex. installed-self-test 229/306 and 291/368 share two digests.
    (".agentic/lib/agentic/child_process.py", "builtin.windows_absolute"): frozenset({
        "0d589b71c730efb9d81f7e3a99158b783293b3d97f37da6f19582cd3705ea3ec",
    }),
    (".agentic/tests/test_child_process.py", "builtin.home_path"): frozenset({
        "16b44281e0244ed636f0558497b84d4d8496afdc1a72c783acbd9946f41a3ee5",
    }),
    (".agentic/tests/test_child_process.py", "builtin.unc_path"): frozenset({
        "4e4439d4d4634320e898570a82459393b1406efab33877abe33ad3d07e461e61",
    }),
    (".agentic/tests/test_child_process.py", "builtin.windows_absolute"): frozenset({
        "16b44281e0244ed636f0558497b84d4d8496afdc1a72c783acbd9946f41a3ee5",
    }),
    (".agentic/tests/test_safeio_process.py", "builtin.home_path"): frozenset({
        "cd491224460529341dac97b4568df88ca3442cef4b4ace1d431a2bf1c7f18e58",
        "cffb3d0dd28e2a44f411e54bf877003ed71df7d3e170ca29149f19f4582dc05b",
        "4c96c6830e257c4b2592a051b555e63c49887da66f95c1d8d162a08622ea02c0",
        "8b0c1d84c4b28c7c3b00e23b1d6d998eea83b2682c22d32311ff2c74b7f2c5b7",
        "1c442d86b3e720232988e5153914e1c0204340860cd8ceadaafa17a82a775a98",
    }),
    (".agentic/tests/test_safeio_process.py", "builtin.unc_path"): frozenset({
        "8a392f188d9e493a965084f76100300852b2373275aaf708c8059ccd6be69c95",
        "cffb3d0dd28e2a44f411e54bf877003ed71df7d3e170ca29149f19f4582dc05b",
        "f6f85d03b1f085ec45908d3cd5b2257693eb9f09e20696b450906d46b2da5d66",
    }),
    (".agentic/tests/test_safeio_process.py", "builtin.windows_absolute"): frozenset({
        "cd491224460529341dac97b4568df88ca3442cef4b4ace1d431a2bf1c7f18e58",
        "00e984165fe277f84b8c4576ac7ae6172a7a6de1f4232952260a4bc8859b3889",
        "4c96c6830e257c4b2592a051b555e63c49887da66f95c1d8d162a08622ea02c0",
    }),
    (".agentic/tests/fixtures/upgrades/blobs/b3d641c9cadcc6b713a5b0ac9550e48c25f4e61200f946ae5372f20dc0e205f4", "builtin.windows_absolute"): frozenset({
        "d7fbe3c12939f4b8cc678ef0df2b0ccef6be82e32573a497a8ceec9b152e5623",
        "d14fb78c046c0ef864260fe66d0942cef801f6e2b52c9358648d58fc5a46556a",
        "bf62c11b0d9d2b50b0a90bfc98b89eeeef5671d914a23b65da2426c0aa1e3556",
        "43c6c0fd1a7da22f4509715fe37cc4e707972b3371b6927e9bc2bcdb3623ea04",
        "b1967f3102b3339b073b3592cd2ac53091acc21a9e6d341cbe7f8810cd6e0863",
        "b52fe38587f1b343a408ad51e1136b29eaf10ed43ce87950122e50d90cd32c38",
        "3670657890e919af3fd1ff9433954b72da855899ee8c4fcd09eb7c5f716e3cf3",
    }),
    (".agentic/tests/fixtures/upgrades/blobs/de9a77354f000206249cbc3d50b20252c27b8ac187a76d4f8d9c45400733dfa4", "builtin.windows_absolute"): frozenset({
        "c68711dab3492c11b407e1d891d004dafcb6d7b5c9408b14a91378142726a607",
        "d22f82a2b608d74cc2faeb526575e04c74f5437889fb4a496b1dd9130fd8ed34",
        "21ec298dc9f0515ab566448c090f41ec58f6be00b7e2c2729bc5bd268f40c1d2",
        "d59b852d7f635320fea135330df7eccfe3f5a303bdb4405daf512976ef8d8ce8",
    }),
    ("scripts/tests/test_installed_self_test.py", "builtin.unc_path"): frozenset({
        "91d85c9ffa6f88d94aa442df777d5f623e70600f93f543719f12df18d5e8a170",
        "c6af3ad804842a89ae8a0db0a53e23e84eff7837cf8daa17644ef7deb5324e6c",
    }),
    # Historical pre-push machine-local defaults removed by portable-empty source fix.
    ("tools/windows/pre-push-gate.ps1", "builtin.windows_absolute"): frozenset({
        "78581231c44e5c1a15d7bb629cdd20414f1513729fbf484d9221ba387c9a9cae",
        "547f782b98c9385876a1c483caecddc3f8adec35dc4708a91f98b2a075f78599",
    }),
    # Audited 1.9.6 identities, using the same path + detector + full-line digest.
    (".agentic/tests/test_bootstrap_configuration.py", "builtin.windows_absolute"): frozenset({
        # Line 49: synthetic short-path alias in the mocked retained-stage test.
        "e059da2a49d3c2859d5cb07446e7b79089da9e6439c7ea657d0feb4e231192fc",
        # Line 50: synthetic expanded alias for the same mocked destination.
        "ddf78f0200e1992ac4aed760dae42c6117a8e0d31a21acd8b6c986e7553e719e",
    }),
    ("scripts/tests/test_installed_self_test_shards.py", "builtin.windows_absolute"): frozenset({
        # Line 71 (introduced at 67): synthetic invalid selection-path test vector.
        "c82f1a1b6007051ea0852bc0abf4fa53883fbd6b7b6bd1e1aa403cd64d04cc7f",
    }),
    # AWF-266: audited escaped-newline strings in synthetic call fingerprints.
    # Exact full-line identities only; changed lines, paths and detectors still block.
    ("scripts/tests/path_mutation_allowlist.json", "builtin.unc_path"): frozenset({
        "5e57f3a5d73e7cb3bb6bb9be63bdd3eb96cca8ae53ab2e066e5025e10e189a6e",
        "e86018120f4ef62f0518ec117cc1e64051a6641dc14f4fcc18c1112f96993aa9",
        "04d0e31cc33f85925daaa33475254f83400e9c9784877adbf3d98c1461340823",
        "ef8a3c4eeedb07a3fe5729e26e239601bca427bd43ab6441d28ec719927087ee",
        "e06006434b1997c0c851df19712cb95c79e1157910ac78a27e767d13cf0be12a",
        "1e0306fa0d67dd7a9bd9cd4eaa94bdcbcaeb88a7b5c01af267c84dadb9f97177",
        "fbec46d8eef7f325ae3f127cec53d91a9c56506d9afc9f53b905d18f0b6591e4",
        "70873cc8e32ef2593b8015b7fff7fc28b29e537042bbac59f51791f961a9b9bd",
        "510ea9a59ede9e42111bec69346aca9a2cd1edea4c4a804c9921e0b44ea8783a",
        "5c077e2f4d92f86da36b16073c381862f2ee9ec867f10a816a56417f38131912",
        "b42e7ee590d6be8db043d389a96f1e40695ddef9ff5a925360c75e7f5a3305b8",
        "d3f4460f94902e9668f5ff98b6809b2fb104e5b73791a07c7d70334f631fba8f",
        "dba53e096f34796a8b0962b422f56423be0f97b8378d2626e3b0f0f73d239679",
        "3bc6ecfcc6c03a21bc21f8e3218f4ae23d1dcba872ca75970879ce63c832228c",
        "d73d3371915702cc9a39aa958298913d4c4703feafda889d6c37eea38f2b6b38",
        "e5197bf7b06f3bb460b5ea10cca76591f068f3f4ac87f8cfb4786a254d6cb394",
        "ea5c29fff19b3b7d9d8cc9d2294be41f89f0f53be4ee5d2ecb45dd2f5dc82648",
        "7c129d4878ad82e1fd584b056fa349e720f13ade67b3ce53eacb81a780e79892",
        "410126ed9da9c7049076e0a20d94fefb4757e9297a30faf947a7d1b6f30ad4e4",
        # AWF-304: .agentic/adapters/reference_controller_adapter.py gh_json_etag call.
        "3fd149655c9634222f5c4b3c5055b5ee97a06e4518b6213c800b6beb15ef8cec",
    }),
}

# PR #34 initially used short Jira-shaped labels for synthetic controller test
# tickets. The published commits cannot be rewritten without owner authority.
# These identities cover only those exact historical full lines, in that exact
# test path, for the operator-local restricted-identifier detector. Current
# fixtures use EX-* labels. A changed line, path, detector, or Jira value is
# still a finding.
_HISTORICAL_SYNTHETIC_TEST_REFERENCES = {
    ".agentic/tests/test_continuous_controller.py": frozenset({
        "0a0472d6c185682c5886ba6fe5dc6af41c5afa439a434bb90dd45afb0fca89a3",
        "0db2d0bfb0d2d2ea6af3b5e6d4e1b544b753fe14de176580072795747b7ed1c6",
        "0e2416a558804e03b323b89435ffb6b6a1a5d4b53a1a4f86f8ed0f833fdf6c57",
        "168ef0f6eb2e14bfc3dd281f4457152c3204313b42474724ec8374c26e555fc8",
        "18e161041415c5c2b5568f462a42f3f5c01d76f9774b4f4f56448287bcfcb85b",
        "195f617308ef7689e34a78db6277135d9e53644d752467778c6a096c60213e49",
        "1a39bd27bbc855b7a746124ebfe465a885ff91aaa30a4991a6cb641002b17af1",
        "2fa632f95da7665069ee0dd85f92c9240fd8529c03f07325022e9b9f2bc185f3",
        "457bf8a93440d088996e833d5fdfc336e9dad1d0f66fed91603b8379fab05d5d",
        "47fc1047b6bc1ab8c3a859cdbc0174d2a54ba65a2aadd9c289bab5553cbb5b62",
        "4e20399bb57229eaa1afdb5d97be8b15cf275379a958ad6ad42812066a152619",
        "53f340f5b7419bad5f1293ec03a53253c7546837fc72728b66e8e7044fbf75bd",
        "5498acbf26ec57a3f77e81f3ce65964e80ce61329f8eafcde2581c0f7490f70c",
        "5883dfaeb2709a2d6ac130314dad4d75a6f67ae14ca310dc83d8df1072eb6fa1",
        "5f42210bc3da0981a6160409e6a5be91a0805183d98341569e4d5d483010a593",
        "648c5a3185bd32df97cb0871e7ddfb13a771ceda8311797fac0aecb9a7338be2",
        "6cfc7156b4d100242ca7f84c5ff9f47c166b497a5b7807df4c28d8d0ce7d087f",
        "6fe138c3864e43a93a2a8e3570cdc27e85e26c1a6ae004fb04a3d171150b03fb",
        "7b01bf7a27182c7c1005d73fb666fa9d1ac32139c0c4a5e181168eb349fbe0e5",
        "7ce66651fd1556eaf265ccda36c6cba9ae50f3e02c38bb8d5fa4e521ec2a53b4",
        "7d1978c4d447193cd6181b614a839df63c5e38485167a002fffb5dc9ff610718",
        "7edc6197541b815e71cc2bb6bd71f8ab7105d609d0c57860639a3f14c51e940c",
        "89a0198387ccef34a546e6d3c70fa59a75d3d9571923b6efd917b991fbdd4da9",
        "8d8fcb6aff357d6e6a0d0db8feaf236d3f9961fd140bb38f4582009344c4e71d",
        "982d3d873252621721e6b423e25f16b811e2dd085f85331b5e63b30e745720b8",
        "9a33402f86d5e602e4be01e7a230f33e7b317a7e57366f4f0d7f28677e2edf74",
        "9cf0ce46d56eaece7ab9af8cd18ddc286877c53b5a031cee272157a17445e9e7",
        "a826adddc50cafda162a9e707fe6017c0ccd8b4680243b15eee8ce4c0ece35b3",
        "a884bbd9fdc64dea0738cd8ecd8953fc76942eb3658baa158f792b30dc50f0fa",
        "b1af1cddea32f05eb6f4b939cf844df875c9e174f956dae70660042bafd71066",
        "beb3ffac8b924cf4fae6303be78d142a914616a1a2a6aec7cd925f92caaee328",
        "c778b3303c665ea0f89259037f75046ea46253e4f28ecb05aeab0bd151bda386",
        "ce49c5023cdde26dc105bd516c4828ad859360cf4dc060fa6276be71eaa70534",
        "d8e71f1a9287d97ecdddc4d6b1d2084b2e3e309651cc5915ad81fd20515e7dd4",
        "ebd0ddb6e79206d6b3a7773001b93adc4f565568695d8a33cd0062f613ebe127",
        "ed928b55071730ca2880f0eae5202a63af10a98763a62acdca5b34fb81fbf56b",
        "edca96ab210b7ff2916ca74bc11b5d2dbe8e702241d91924fbbc1f85347f598b",
        "f684483718de3a6cb8f8bf546c22f91f3bffbf3db891f8da706de6d6f8bf2fba",
        "fb650fa803749af726932b21de36cd97c54d5ee33f3478d4d0beb72d0235a9bd",
    }),
}


# Exact historical deleted-line identity; path, channel, change, detector and full line must all match.
_CLOSED_HISTORICAL_SELF_REFERENCES = frozenset({
    ("global/awf-portable/tests/test_install_skill.py", "patch", "deleted",
     "builtin.windows_absolute",
     "9515f6d34fac1b879b719d088f982fa4ecaffa5957045bbf766890abde5853a2"),
})

# Commit-bound closed identities: (commit, path, source, detector_id, full-line sha256).
# The audited 75fc9bac message line is waived only for that exact commit + message channel.
_COMMIT_BOUND_CLOSED_HISTORICAL_SELF_REFERENCES = frozenset({
    ("75fc9bacf0adc2fff492560adc21b25bd0ea444e", "message", "message",
     "builtin.windows_absolute",
     "6126da46f095f5e97d7c20eb23f5c004a24092a81afb42edff33799a4a7133c3"),
})


_BLOB_HASH_HELPER = r"""
import hashlib
import subprocess
import sys

git, root, oid, expected_raw = sys.argv[1:]
expected = int(expected_raw)
command = [
    git, "--no-replace-objects", "-c", "core.fsmonitor=false",
    "-c", "core.hooksPath=" + __import__("os").devnull,
    "-c", "core.quotePath=false", "-c", "protocol.file.allow=never",
    "-C", root, "cat-file", "blob", oid,
]
try:
    process = subprocess.Popen(
        command, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
        shell=False, close_fds=True,
    )
except OSError:
    sys.stderr.write("GIT_BLOB_HASH_START_FAILED\n")
    raise SystemExit(120)

digest = hashlib.sha256()
total = 0
overflow = False
try:
    while True:
        chunk = process.stdout.read(1024 * 1024)
        if not chunk:
            break
        total += len(chunk)
        if total > expected:
            overflow = True
            process.kill()
            break
        digest.update(chunk)
finally:
    process.stdout.close()
returncode = process.wait()
if overflow:
    sys.stderr.write("GIT_BLOB_HASH_SIZE_OVERFLOW\n")
    raise SystemExit(121)
if returncode:
    raise SystemExit(returncode if 0 < returncode < 256 else 122)
if total != expected:
    sys.stderr.write("GIT_BLOB_HASH_SIZE_MISMATCH\n")
    raise SystemExit(123)
sys.stdout.buffer.write(digest.hexdigest().encode("ascii") + b"\n")
"""


_OBJECT_EVIDENCE_HELPER = r"""
import hashlib
import json
import subprocess
import sys

git, root, oid, kind, expected_raw, object_format = sys.argv[1:]
expected = int(expected_raw)
if kind not in {"blob", "tree", "commit"} or object_format not in {"sha1", "sha256"}:
    raise SystemExit(119)
command = [
    git, "--no-replace-objects", "-c", "core.fsmonitor=false",
    "-c", "core.hooksPath=" + __import__("os").devnull,
    "-c", "core.quotePath=false", "-c", "protocol.file.allow=never",
    "-C", root, "cat-file", kind, oid,
]
try:
    process = subprocess.Popen(
        command, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL, shell=False, close_fds=True,
    )
except OSError:
    sys.stderr.write("GIT_OBJECT_EVIDENCE_START_FAILED\n")
    raise SystemExit(120)

content_digest = hashlib.sha256()
object_digest = hashlib.new(object_format)
object_digest.update((kind + " " + str(expected)).encode("ascii") + b"\0")
total = 0
overflow = False
try:
    while True:
        chunk = process.stdout.read(1024 * 1024)
        if not chunk:
            break
        total += len(chunk)
        if total > expected:
            overflow = True
            process.kill()
            break
        content_digest.update(chunk)
        object_digest.update(chunk)
finally:
    process.stdout.close()
returncode = process.wait()
if overflow:
    sys.stderr.write("GIT_OBJECT_EVIDENCE_SIZE_OVERFLOW\n")
    raise SystemExit(121)
if returncode:
    raise SystemExit(returncode if 0 < returncode < 256 else 122)
if total != expected:
    sys.stderr.write("GIT_OBJECT_EVIDENCE_SIZE_MISMATCH\n")
    raise SystemExit(123)
if object_digest.hexdigest() != oid:
    sys.stderr.write("GIT_OBJECT_EVIDENCE_OID_MISMATCH\n")
    raise SystemExit(124)
sys.stdout.buffer.write((json.dumps({
    "content_sha256": content_digest.hexdigest(),
    "kind": kind,
    "oid": oid,
    "size": total,
}, sort_keys=True, separators=(",", ":")) + "\n").encode("ascii"))
"""


@dataclass(frozen=True)
class Detector:
    detector_id: str
    regex: re.Pattern
    private_ip: bool = False


def _safe_env(extra=None):
    env = {key: value for key, value in os.environ.items()
           if not key.upper().startswith("GIT_") and key.upper() not in {"PYTHONPATH", "PYTHONHOME"}}
    env.update(GIT_TERMINAL_PROMPT="0", GIT_OPTIONAL_LOCKS="0", GIT_NO_REPLACE_OBJECTS="1",
               GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull, GIT_NO_LAZY_FETCH="1")
    if extra:
        env.update(extra)
    return env


def _runner_environment(extra_env):
    if type(extra_env) is ChildEnvironmentSnapshot:
        return {"environment_snapshot": extra_env}
    return {"env": child_env(_safe_env(extra_env))}


def _git(root, *args, input_bytes=None, extra_env=None, check=True, timeout=120):
    executable = shutil.which("git")
    if not executable:
        raise ValidationError("GIT_UNAVAILABLE: Git is required for publication safety")
    command = [executable, "--no-replace-objects", "-c", "core.fsmonitor=false",
               "-c", "core.hooksPath=" + os.devnull, "-c", "core.quotePath=false",
               "-c", "protocol.file.allow=never", "-C", str(Path(root).resolve()), *args]
    if (not isinstance(timeout, (int, float)) or isinstance(timeout, bool)
            or timeout <= 0 or timeout > GIT_RUNNER_POLICY.timeout):
        raise ValidationError(
            "GIT_TIMEOUT_POLICY: publication Git timeout exceeds the closed policy"
        )
    cancel_event = None
    timer = None
    if timeout < GIT_RUNNER_POLICY.timeout:
        cancel_event = threading.Event()
        timer = threading.Timer(timeout, cancel_event.set)
        timer.daemon = True
        timer.start()
    try:
        try:
            result = run_bounded(
                command, stdin=input_bytes,
                **_runner_environment(extra_env),
                policy=GIT_RUNNER_POLICY, cancel_event=cancel_event,
            )
        finally:
            if timer is not None:
                timer.cancel()
    except OSError as exc:
        raise ValidationError(
            f"GIT_START_FAILED: git {args[0]} did not start: {type(exc).__name__}"
        ) from exc
    if check and result.returncode:
        detail = render_diagnostic(
            result.stderr, paths=(Path(root).resolve(),)
        )[:300]
        raise ValidationError(
            f"GIT_COMMAND_FAILED: git {args[0]} failed with exit "
            f"{result.returncode}: {detail}"
        )
    return result


def _git_bounded_stdout(root, *args, input_bytes=None, extra_env=None,
                        limit=MAX_REWRITE_PROOF_OBJECT_BYTES + 1024, timeout=120):
    """Run trusted Git plumbing while retaining at most ``limit`` output bytes."""
    result = _git(
        root, *args, input_bytes=input_bytes, extra_env=extra_env,
        timeout=timeout,
    )
    if len(result.stdout) > limit:
        raise ValidationError(
            f"GIT_PROOF_STDOUT_LIMIT: git {args[0]} output exceeded "
            "the publication proof bound"
        )
    return result.stdout


def _bounded_regular_file(path, limit, label):
    """Read one identity-stable regular file without retaining over ``limit`` bytes."""
    path = Path(path)
    try:
        before = path.lstat()
        attributes = getattr(before, "st_file_attributes", 0)
        if (not stat.S_ISREG(before.st_mode) or path.is_symlink() or
                attributes & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0)):
            raise ValidationError(f"{label} is not a canonical regular file")
        if before.st_size > limit:
            raise ValidationError(f"{label} exceeds the publication proof bound")
        flags = os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0)
        descriptor = os.open(path, flags)
        with os.fdopen(descriptor, "rb") as handle:
            opened = os.fstat(handle.fileno())
            identity = (opened.st_dev, opened.st_ino)
            if ((before.st_dev, before.st_ino) != identity or opened.st_size > limit):
                raise ValidationError(f"{label} identity or size changed before bounded read")
            value = handle.read(limit + 1)
        after = path.lstat()
    except ValidationError:
        raise
    except OSError as exc:
        raise ValidationError(f"{label} could not be read with a byte bound") from exc
    if (len(value) > limit or (after.st_dev, after.st_ino) != identity or
            before.st_size != opened.st_size or opened.st_size != after.st_size or
            len(value) != opened.st_size or
            getattr(after, "st_file_attributes", 0) &
            getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0)):
        raise ValidationError(f"{label} changed during bounded read")
    return value


def _json_file(path, label):
    try:
        value = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise ValidationError(f"Invalid {label}: {type(exc).__name__}") from exc
    if not isinstance(value, dict):
        raise ValidationError(f"{label} must be a JSON object")
    return value


def _config_file(path):
    """PROJECT_CONFIG.yaml is JSON-shaped YAML; owner comments survive upgrades."""
    try:
        return _json_file(path, "project configuration")
    except ValidationError:
        from .canonical import load_yaml
        try:
            value = load_yaml(Path(path).read_bytes())
        except (OSError, ValidationError) as exc:
            raise ValidationError(f"Invalid project configuration: {type(exc).__name__}") from exc
        if not isinstance(value, dict):
            raise ValidationError("project configuration must be a JSON object")
        return value


def _linear_terminal_repeat_regex(pattern):
    """Recognize a small alternation subset with a linear matching bound.

    A flat alternation has bounded branch work.  Its only open repeat may be a
    terminal, consuming one-character atom.  Such a branch either fails before
    the repeat or succeeds by consuming its run; with no suffix, the engine
    never has to backtrack over the run to satisfy a later condition.  Branch
    and source limits bound the constant factor.  Anything the parser cannot
    represent is rejected by the caller.
    """
    if _re_parser is None or _re_constants is None:
        return False
    try:
        parsed = _re_parser.parse(pattern, re.IGNORECASE)
        constants = _re_constants
        group = parsed
        if len(parsed) == 1 and parsed[0][0] is constants.SUBPATTERN:
            _, add_flags, del_flags, group = parsed[0][1]
            if add_flags or del_flags:
                return False
        if not group or group[-1][0] is not constants.BRANCH:
            return False
        prefix = group[:-1]
        one_character_ops = {
            constants.LITERAL,
            constants.NOT_LITERAL,
            constants.ANY,
            constants.CATEGORY,
            constants.IN,
        }
        if any(op not in one_character_ops | {constants.AT} for op, _ in prefix):
            return False
        branches = group[-1][1][1]
        if not 2 <= len(branches) <= MAX_LINEAR_REGEX_BRANCHES:
            return False

        repeat_branches = 0
        for branch in branches:
            if not branch:
                return False
            repeats = [
                (index, op, argument)
                for index, (op, argument) in enumerate(branch)
                if op in (constants.MAX_REPEAT, constants.MIN_REPEAT)
            ]
            if not repeats:
                if any(op not in one_character_ops | {constants.AT} for op, _ in branch):
                    return False
                if not any(op in one_character_ops for op, _ in branch):
                    return False
                continue
            if len(repeats) != 1:
                return False
            index, op, (lower, upper, body) = repeats[0]
            if (op is not constants.MAX_REPEAT or index != len(branch) - 1
                    or lower < 1 or lower > MAX_REGEX_REPEAT or upper != constants.MAXREPEAT
                    or len(body) != 1 or body[0][0] not in one_character_ops):
                return False
            if any(part_op not in one_character_ops | {constants.AT}
                   for part_op, _ in branch[:index]):
                return False
            repeat_branches += 1
            if repeat_branches > MAX_LINEAR_REGEX_REPEAT_BRANCHES:
                return False
        return repeat_branches > 0
    except (re.error, ValueError, TypeError, AttributeError, IndexError):
        return False


def _validate_safe_regex(pattern, label):
    """Accept bounded regexes plus a small structurally linear subset."""
    if not isinstance(pattern, str) or not pattern or len(pattern) > MAX_REGEX_CHARS:
        raise ValidationError(f"{label} contains an empty or over-budget regular expression")
    # Character classes and escaped characters are literals for this structural
    # check.  The default grammar permits anchors, dots, and bounded repeats.
    # Grouping, alternation, or open repetition is accepted only by the strict
    # AST-checked terminal-repeat grammar above.
    structural = re.sub(r"\[(?:\\.|[^]\\])*\]", "", pattern)
    structural = re.sub(r"\\.", "", structural)
    if any(token in structural for token in ("(", ")", "|", "*", "+", "?")):
        if not _linear_terminal_repeat_regex(pattern):
            raise ValidationError(f"{label} contains an unsafe regular expression")
    else:
        spans = []
        ranged_repeats = 0
        for match in re.finditer(r"\{([0-9]+)(?:,([0-9]+))?\}", structural):
            lower = int(match.group(1))
            upper = int(match.group(2)) if match.group(2) is not None else lower
            if lower < 1 or lower > upper or upper > MAX_REGEX_REPEAT:
                raise ValidationError(f"{label} contains an unsafe regular expression")
            ranged_repeats += lower != upper
            spans.append(match.span())
        if ranged_repeats > 1:
            raise ValidationError(f"{label} contains an unsafe regular expression")
        without_repeats = structural
        for start, end in reversed(spans):
            without_repeats = without_repeats[:start] + without_repeats[end:]
        if "{" in without_repeats or "}" in without_repeats:
            raise ValidationError(f"{label} contains an unsafe regular expression")
    try:
        compiled = re.compile(pattern, re.IGNORECASE)
    except re.error as exc:
        raise ValidationError(f"{label} contains an invalid regular expression") from exc
    if compiled.search("") is not None:
        raise ValidationError(f"{label} contains an empty-matching regular expression")
    return compiled


def _require_operator_local_mapping(root, path, extra_env=None):
    """Reject a repository-controlled mapping before it can suppress built-ins."""
    root = Path(root).resolve()
    lexical = Path(path).absolute()
    try:
        resolved = lexical.resolve(strict=True)
    except (OSError, RuntimeError) as exc:
        raise ValidationError("Operator-local publication mapping identity could not be resolved") from exc

    def reparse_point(candidate):
        try:
            if candidate.is_symlink() or is_reparse_point(candidate):
                return True
            attributes = getattr(candidate.lstat(), "st_file_attributes", 0)
            return bool(attributes & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0))
        except (FileNotFoundError, NotADirectoryError):
            return False
        except OSError as exc:
            raise ValidationError("Operator-local publication mapping path could not be inspected") from exc

    # Inspect every existing lexical component.  resolve() alone is not a
    # provenance proof on Windows because junction/reparse traversal can make
    # an apparently external path name repository-controlled content.
    cursor = Path(lexical.anchor)
    for component in lexical.parts[1:]:
        cursor /= component
        if reparse_point(cursor):
            raise ValidationError("Operator-local publication mapping must not traverse symlinks, junctions, or reparse points")

    def relative_to_root(candidate):
        try:
            return candidate.relative_to(root)
        except ValueError:
            return None

    lexical_relative = relative_to_root(lexical)
    resolved_relative = relative_to_root(resolved)
    raw_index = _git(root, "ls-files", "-z", extra_env=extra_env).stdout
    raw_head = _git(root, "ls-tree", "-rz", "--name-only", "HEAD", extra_env=extra_env).stdout
    tracked_paths = {item.decode("utf-8", "surrogateescape") for raw in (raw_index, raw_head)
                     for item in raw.split(b"\0") if item}
    key = (lambda value: value.casefold()) if os.name == "nt" else (lambda value: value)
    tracked_keys = {key(value) for value in tracked_paths}
    for relative in (lexical_relative, resolved_relative):
        if relative is not None and key(relative.as_posix()) in tracked_keys:
            raise ValidationError("Operator-local publication mapping must not resolve to tracked content")
    # File identity closes hard-link and alternate-spelling aliases that path
    # normalization cannot prove, including Windows case-insensitive names.
    for tracked_path in tracked_paths:
        candidate = root / Path(tracked_path)
        try:
            if candidate.exists() and os.path.samefile(resolved, candidate):
                raise ValidationError("Operator-local publication mapping must not share identity with tracked content")
        except OSError as exc:
            raise ValidationError("Tracked mapping identity could not be verified") from exc
    for relative in {item for item in (lexical_relative, resolved_relative) if item is not None}:
        ignored = _git(root, "check-ignore", "--quiet", "--no-index", "--", relative.as_posix(),
                       extra_env=extra_env, check=False)
        if ignored.returncode != 0:
            raise ValidationError("Operator-local publication mapping must be untracked and ignored")


def load_mapping(root, mapping_path=None, *, extra_env=None):
    """Load the ignored operator-local mapping without returning private values in errors."""
    path = Path(mapping_path) if mapping_path else Path(root) / DEFAULT_MAPPING
    if not path.is_absolute():
        path = Path(root) / path
    if not path.exists():
        return {"version": 1, "aliases": {}, "deny_literals": [], "deny_regexes": [],
                "internal_hostnames": [], "builtin_allow": []}, None, path
    _require_operator_local_mapping(root, path, extra_env)
    value = _json_file(path, "operator-local publication mapping")
    allowed = {"version", "aliases", "deny_literals", "deny_regexes", "internal_hostnames", "builtin_allow"}
    if set(value) - allowed or value.get("version") != 1:
        raise ValidationError("Operator-local publication mapping has unsupported fields or version")
    aliases = value.get("aliases", {})
    if not isinstance(aliases, dict) or not all(ALIAS.fullmatch(key) for key in aliases):
        raise ValidationError("Mapping aliases must use lower-case logical names")
    for values in aliases.values():
        if not isinstance(values, list) or not values or not all(isinstance(item, str) and item for item in values):
            raise ValidationError("Each mapping alias must contain nonempty private strings")
    for key in ("deny_literals", "internal_hostnames"):
        values = value.get(key, [])
        if not isinstance(values, list) or not all(isinstance(item, str) and item for item in values):
            raise ValidationError(f"Mapping {key} must contain nonempty strings")
    for key in ("deny_regexes", "builtin_allow"):
        values = value.get(key, [])
        if not isinstance(values, list) or len(values) > MAX_REGEX_ENTRIES:
            raise ValidationError(f"Mapping {key} must be a bounded list")
        identifiers = set()
        for item in values:
            if not isinstance(item, dict) or set(item) != {"id", "pattern"} or not ALIAS.fullmatch(item["id"]):
                raise ValidationError(f"Mapping {key} entries need lower-case id and pattern")
            if item["id"] in identifiers:
                raise ValidationError(f"Mapping {key} entries need unique ids")
            identifiers.add(item["id"])
            _validate_safe_regex(item["pattern"], f"Mapping {key}")
    canonical = json.dumps(value, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return value, hashlib.sha256(canonical).hexdigest(), path


def render_aliases(text, mapping):
    """Replace private mapping values with their tracked logical aliases."""
    if not isinstance(text, str):
        raise ValidationError("Alias rendering requires text")
    replacements = []
    for alias, values in mapping.get("aliases", {}).items():
        replacements.extend((value, "{" + alias + "}") for value in values)
    for value, alias in sorted(replacements, key=lambda item: len(item[0]), reverse=True):
        text = re.sub(re.escape(value), lambda _match, replacement=alias: replacement, text, flags=re.IGNORECASE)
    return text


def _project_declarations(root, config_path=None):
    path = Path(config_path) if config_path else Path(root) / ".agentic/PROJECT_CONFIG.yaml"
    if not path.is_absolute():
        path = Path(root) / path
    if not path.is_file():
        return {}, None
    from .canonical import load_yaml
    raw = _bounded_regular_file(path, 8 * 1024 * 1024, "Supplemental project configuration")
    config = load_yaml(raw)
    return _validated_project_declarations(config), hashlib.sha256(raw).hexdigest()


def _validated_project_declarations(config):
    from .configuration import validate_publication_project_config
    from .contracts import Contracts
    validate_publication_project_config(config, Contracts(Path(__file__).resolve().parents[2] / "schemas"))
    publication = config.get("publication", {})
    if not isinstance(publication, dict) or set(publication) - {"deny_literals", "deny_regexes", "internal_hostnames", "large_file_allowances"}:
        raise ValidationError("Project publication declarations have unsupported fields")
    for key in ("deny_literals", "internal_hostnames"):
        if not isinstance(publication.get(key, []), list) or not all(isinstance(x, str) and x for x in publication.get(key, [])):
            raise ValidationError(f"Project publication {key} must contain nonempty strings")
    regexes = publication.get("deny_regexes", [])
    if not isinstance(regexes, list) or len(regexes) > MAX_REGEX_ENTRIES:
        raise ValidationError("Project publication deny_regexes must be a bounded list")
    identifiers = set()
    for item in regexes:
        if not isinstance(item, dict) or set(item) != {"id", "pattern"} or not ALIAS.fullmatch(item["id"]):
            raise ValidationError("Project publication regex entries need lower-case id and pattern")
        if item["id"] in identifiers:
            raise ValidationError("Project publication regex entries need unique ids")
        identifiers.add(item["id"])
        _validate_safe_regex(item["pattern"], "Project publication declarations")
    return publication


def _head_project_declarations(root, head_tree, extra_env):
    """Tracked head bytes alone grant configuration allowance authority."""
    entry = head_tree.get(".agentic/PROJECT_CONFIG.yaml")
    if entry is None:
        return {}, None
    if entry[0] not in {"100644", "100755"} or entry[1] != "blob":
        raise ValidationError("Tracked project configuration must be a regular file")
    text, reason = _blob(root, entry[2], extra_env)
    if reason:
        raise ValidationError("Tracked project configuration is unscannable: " + reason)
    from .canonical import load_yaml
    raw = text.encode("utf-8")
    config = load_yaml(raw)
    return _validated_project_declarations(config), hashlib.sha256(raw).hexdigest()


def _detectors(mapping, declarations):
    result = [Detector("builtin.unc_path", UNC), Detector("builtin.windows_absolute", WINDOWS_ABSOLUTE),
              Detector("builtin.home_path", HOME_PATH), Detector("builtin.private_ipv4", IP_CANDIDATE, True),
              Detector("builtin.private_ipv6", IPV6_CANDIDATE, True)]
    for alias, values in mapping.get("aliases", {}).items():
        result.extend(Detector("local.alias." + alias, re.compile(re.escape(value), re.IGNORECASE)) for value in values)
    literals = list(mapping.get("deny_literals", [])) + list(declarations.get("deny_literals", []))
    result.extend(Detector(f"declared.literal.{index}", re.compile(re.escape(value), re.IGNORECASE))
                  for index, value in enumerate(literals, 1))
    hostnames = list(mapping.get("internal_hostnames", [])) + list(declarations.get("internal_hostnames", []))
    result.extend(Detector(f"declared.hostname.{index}", re.compile(r"(?<![A-Za-z0-9_.-])" + re.escape(value) + r"(?![A-Za-z0-9_.-])", re.IGNORECASE))
                  for index, value in enumerate(hostnames, 1))
    for source, values in (("local", mapping.get("deny_regexes", [])), ("project", declarations.get("deny_regexes", []))):
        result.extend(Detector(f"{source}.regex.{item['id']}", _validate_safe_regex(
            item["pattern"], f"{source} publication regex")) for item in values)
    allows = [(item["id"], _validate_safe_regex(item["pattern"], "Local built-in allowance"))
              for item in mapping.get("builtin_allow", [])]
    return result, allows


def _redacted(value):
    return "sha256:" + hashlib.sha256(value.encode("utf-8", "surrogatepass")).hexdigest()


def _private_ip(value):
    try:
        address = ipaddress.ip_address(value)
    except ValueError:
        return False
    if isinstance(address, ipaddress.IPv4Address):
        return any(address in network for network in IPV4_PRIVATE_NETWORKS)
    return address in IPV6_PRIVATE_NETWORK


def _historical_self_reference(path, detector_id, line):
    identities = _HISTORICAL_SELF_REFERENCES.get((path, detector_id), ())
    return hashlib.sha256(line.encode("utf-8", "surrogatepass")).hexdigest() in identities


def _historical_synthetic_test_reference(path, detector_id, line, value):
    if detector_id != "local.regex.restricted_identifier":
        return False
    if re.fullmatch("QA-" + r"[1-6]", value, re.IGNORECASE) is None:
        return False
    identities = _HISTORICAL_SYNTHETIC_TEST_REFERENCES.get(path, ())
    return hashlib.sha256(line.encode("utf-8", "surrogatepass")).hexdigest() in identities
def _closed_historical_self_reference(line, *, path, source, change, detector_id, commit=None):
    digest = hashlib.sha256(line.encode("utf-8", "surrogatepass")).hexdigest()
    if (path, source, change, detector_id, digest) in _CLOSED_HISTORICAL_SELF_REFERENCES:
        return True
    if commit is not None and (
            commit, path, source, detector_id, digest
    ) in _COMMIT_BOUND_CLOSED_HISTORICAL_SELF_REFERENCES:
        return True
    return False

def _matching_values(text, *, path, detectors, allows, line_offset=0, source=None, change=None,
                     commit=None):
    """Yield detector matches without normalizing the raw matched value."""
    for number, line in enumerate(text.splitlines() or [text], 1):
        for detector in detectors:
            for match in detector.regex.finditer(line):
                value = match.group(0)
                if detector.private_ip and not _private_ip(value):
                    continue
                if (_historical_self_reference(path, detector.detector_id, line)
                        or _closed_historical_self_reference(
                            line, path=path, source=source, change=change,
                            detector_id=detector.detector_id, commit=commit)):
                    continue
                if _historical_synthetic_test_reference(path, detector.detector_id, line, value):
                    continue
                if detector.detector_id.startswith("builtin.") and any(
                        allow_id in {"all", detector.detector_id.removeprefix("builtin.")} and pattern.search(value)
                        for allow_id, pattern in allows):
                    continue
                yield number + line_offset, detector.detector_id, value


def _scan_text(text, *, commit, path, source, detectors, allows, line_offset=0, change=None,
               base_membership=(), force_blocking=False):
    findings = []
    for number, detector_id, value in _matching_values(
            text, path=path, detectors=detectors, allows=allows, line_offset=line_offset,
            source=source, change=change, commit=commit):
        classification = "BLOCKING" if force_blocking or change == "added" else (
            "PRE_EXISTING" if (detector_id, value) in base_membership else "BLOCKING")
        findings.append({"commit": commit, "path": path, "line": number,
                         "source": source, "change": change, "detector_id": detector_id,
                         "classification": classification, "redacted_excerpt": _redacted(value)})
    return findings


def _tree(root, commit, extra_env=None):
    raw = _git(root, "ls-tree", "-rz", "--full-tree", commit, extra_env=extra_env).stdout
    result = {}
    for record in raw.split(b"\0"):
        if not record:
            continue
        metadata, raw_path = record.split(b"\t", 1)
        mode, kind, oid = metadata.decode("ascii").split(" ")
        result[raw_path.decode("utf-8", "surrogateescape")] = (mode, kind, oid)
    return result


def _blob(root, oid, extra_env=None, *, classification=False):
    size_result = _git(root, "cat-file", "-s", oid, extra_env=extra_env, check=False)
    if size_result.returncode:
        raise ValidationError("Git blob size could not be verified before reading")
    try:
        size = int(size_result.stdout.strip())
    except (TypeError, ValueError) as exc:
        raise ValidationError("Git blob size is invalid") from exc
    if size > MAX_TEXT_BYTES:
        return None, "oversize"
    value = _git(root, "cat-file", "blob", oid, extra_env=extra_env).stdout
    if len(value) > MAX_TEXT_BYTES:
        return None, "oversize"
    if classification:
        # Base membership is not publication output. Search every bounded byte
        # losslessly so binary/invalid bytes cannot hide a proven exact value.
        return value.decode("utf-8", "surrogateescape"), None
    if b"\0" in value:
        return None, "binary"
    try:
        return value.decode("utf-8"), None
    except UnicodeDecodeError:
        return None, "invalid-utf8"


def _blob_bytes(root, oid, extra_env=None):
    """Return raw blob bytes or an unscanned reason; null bytes are retained."""
    size_result = _git(root, "cat-file", "-s", oid, extra_env=extra_env, check=False)
    if size_result.returncode:
        raise ValidationError("Git blob size could not be verified before reading")
    try:
        size = int(size_result.stdout.strip())
    except (TypeError, ValueError) as exc:
        raise ValidationError("Git blob size is invalid") from exc
    if size > MAX_TEXT_BYTES:
        return None, "oversize"
    value = _git(root, "cat-file", "blob", oid, extra_env=extra_env).stdout
    if len(value) > MAX_TEXT_BYTES:
        return None, "oversize"
    return value, None


def _scan_registered_sqlite_blob(root, oid, path, *, commit, source, parent, detectors, allows,
                                 extra_env=None, base_membership=(), force_blocking=False):
    """Scan a closed registered SQLite fixture; otherwise keep binary/unscanned."""
    raw, reason = _blob_bytes(root, oid, extra_env)
    if reason:
        return [], [{"commit": commit, "path": path, "source": source, "reason": reason, "parent": parent}]
    digest = hashlib.sha256(raw).hexdigest()
    identity = _registered_sqlite_identity(path, digest)
    if identity is None:
        # Registered path or its content-addressed store with a drifted digest is a
        # changed fixture (BLOCKING). All other binaries stay unscanned.
        if path in {_REGISTERED_SQLITE_PATH, _sqlite_fixture_blob_path(_REGISTERED_SQLITE_SHA256)}:
            return ([{"commit": commit, "path": path, "line": None, "source": source, "change": None,
                      "detector_id": "fixture.sqlite.changed", "classification": "BLOCKING",
                      "redacted_excerpt": "sha256:" + digest}], [])
        return [], [{"commit": commit, "path": path, "source": source, "reason": "binary", "parent": parent}]
    views, fail_reason = _validate_registered_sqlite_fixture(raw, path=path, sha256=digest)
    if fail_reason is not None:
        return ([{"commit": commit, "path": path, "line": None, "source": source, "change": None,
                  "detector_id": "fixture.sqlite." + fail_reason, "classification": "BLOCKING",
                  "redacted_excerpt": "sha256:" + digest}], [])
    findings = []
    for view in views:
        findings += _scan_text(view, commit=commit, path=path, source=source, detectors=detectors,
                               allows=allows, base_membership=base_membership,
                               force_blocking=force_blocking)
    return findings, []


def _validate_large_file_allowances(value):
    """Validate explicit, reviewed baseline entries before inspecting content."""
    if not isinstance(value, (list, tuple)) or len(value) > MAX_LARGE_FILE_ALLOWANCES:
        raise ValidationError("Publication large-file allowances must be a bounded list")
    result = {}
    for item in value:
        if not isinstance(item, dict) or set(item) != {"path", "sha256", "reason", "approver"}:
            raise ValidationError("Publication large-file allowances require path, sha256, reason, and approver")
        path = item["path"]
        if (not isinstance(path, str) or not path or len(path) > 4096 or "\\" in path
                or path.startswith("/") or any(c in path for c in ":*?[]")
                or PurePosixPath(path).as_posix() != path
                or any(part in {"", ".", ".."} for part in path.split("/"))
                or any(ord(character) < 32 or ord(character) == 127 for character in path)):
            raise ValidationError("Publication large-file allowance paths must be canonical repository-relative POSIX paths")
        digest = item["sha256"]
        if not isinstance(digest, str) or re.fullmatch(r"[0-9a-f]{64}", digest) is None:
            raise ValidationError("Publication large-file allowance sha256 must be a lower-case SHA-256 digest")
        for field, limit in (("reason", 1024), ("approver", 255)):
            text = item[field]
            if (not isinstance(text, str) or not text or text.strip() != text or len(text) > limit
                    or any(ord(character) < 32 or ord(character) == 127 for character in text)):
                raise ValidationError(f"Publication large-file allowance {field} must be bounded printable text")
        if path in result:
            raise ValidationError("Publication large-file allowance paths must be unique")
        canonical = json.dumps(item, sort_keys=True, separators=(",", ":")).encode("utf-8")
        result[path] = {**item, "allowance_sha256": hashlib.sha256(canonical).hexdigest()}
    return result


def _blob_sha256(root, oid, extra_env=None):
    """Hash a Git blob incrementally without retaining its potentially large bytes."""
    size_result = _git(root, "cat-file", "-s", oid, extra_env=extra_env, check=False)
    if size_result.returncode:
        raise ValidationError("Git blob size could not be verified before hashing")
    try:
        expected_size = int(size_result.stdout.strip())
    except (TypeError, ValueError) as exc:
        raise ValidationError("Git blob size is invalid") from exc
    executable = shutil.which("git")
    if not executable:
        raise ValidationError("GIT_UNAVAILABLE: Git is required for publication safety")
    command = [
        str(Path(sys.executable).resolve(strict=True)), "-I", "-B", "-c",
        _BLOB_HASH_HELPER, executable, str(Path(root).resolve()), oid,
        str(expected_size),
    ]
    try:
        result = run_bounded(
            command, **_runner_environment(extra_env),
            policy=GIT_RUNNER_POLICY,
        )
    except OSError as exc:
        raise ValidationError(
            "GIT_BLOB_HASH_START_FAILED: owned blob hasher did not start"
        ) from exc
    if result.returncode:
        detail = render_diagnostic(
            result.stderr, paths=(Path(root).resolve(),)
        )[:300]
        raise ValidationError(
            "GIT_BLOB_HASH_FAILED: git cat-file failed with exit "
            f"{result.returncode}: {detail}"
        )
    try:
        rendered = result.stdout.decode("ascii")
    except UnicodeDecodeError as exc:
        raise ValidationError(
            "GIT_BLOB_HASH_INVALID: blob digest output is not ASCII"
        ) from exc
    if re.fullmatch(r"[0-9a-f]{64}\n", rendered) is None:
        raise ValidationError(
            "GIT_BLOB_HASH_INVALID: blob digest output is not canonical"
        )
    return rendered.rstrip("\n")


def _provider_file(path):
    """Read provider text with bounded memory while hashing all supplied bytes."""
    digest = hashlib.sha256()
    chunks, total = [], 0
    try:
        with Path(path).open("rb") as handle:
            while True:
                chunk = handle.read(min(1024 * 1024, MAX_TEXT_BYTES + 1))
                if not chunk:
                    break
                digest.update(chunk)
                total += len(chunk)
                if total <= MAX_TEXT_BYTES:
                    chunks.append(chunk)
                else:
                    chunks.clear()
    except OSError as exc:
        raise ValidationError(f"Publication provider input could not be read: {type(exc).__name__}") from exc
    if total > MAX_TEXT_BYTES:
        return None, digest.hexdigest(), "oversize"
    raw = b"".join(chunks)
    if b"\0" in raw:
        return None, digest.hexdigest(), "binary"
    try:
        return raw.decode("utf-8"), digest.hexdigest(), None
    except UnicodeDecodeError:
        return None, digest.hexdigest(), "invalid-utf8"


def _provider_text(value):
    """Hash already-supplied provider text without a second unbounded allocation."""
    if not isinstance(value, str):
        raise ValidationError("Publication provider text must be a string")
    digest = hashlib.sha256()
    total, binary, invalid = 0, False, False
    for offset in range(0, len(value), 256 * 1024):
        chunk = value[offset:offset + 256 * 1024]
        try:
            raw = chunk.encode("utf-8")
        except UnicodeEncodeError:
            raw = chunk.encode("utf-8", "surrogatepass")
            invalid = True
        digest.update(raw)
        total += len(raw)
        binary = binary or b"\0" in raw
    reason = "oversize" if total > MAX_TEXT_BYTES else (
        "binary" if binary else ("invalid-utf8" if invalid else None))
    return (value if reason is None else None), digest.hexdigest(), reason


def _changed_pairs(root, old, new, extra_env=None):
    arguments = ["diff-tree", "-r", "-z", "--no-commit-id", "--name-status", "-M"]
    if old is None:
        arguments.extend(("--root", new))
    else:
        arguments.extend((old, new))
    raw = _git(root, *arguments, extra_env=extra_env).stdout.split(b"\0")
    result, index = [], 0
    while index < len(raw) and raw[index]:
        status = raw[index].decode("ascii", "replace")
        index += 1
        if status.startswith(("R", "C")):
            before = raw[index].decode("utf-8", "surrogateescape")
            after = raw[index + 1].decode("utf-8", "surrogateescape")
            index += 2
        else:
            path = raw[index].decode("utf-8", "surrogateescape")
            index += 1
            before, after = (None, path) if status.startswith("A") else ((path, None) if status.startswith("D") else (path, path))
        result.append((status, before, after))
    return result


def _path_for_output(path, detectors, allows):
    if path is None:
        return None
    if _scan_text(path, commit=None, path="path", source="path", detectors=detectors, allows=allows):
        return "redacted-path sha256:" + hashlib.sha256(path.encode("utf-8", "surrogatepass")).hexdigest()[:12]
    return path


def scan_repository(root, base, head, *, pr_body_paths=(), comment_paths=(), pr_body_texts=(), comment_texts=(),
                    mapping_path=None, config_path=None, large_file_allowances=(), extra_env=None):
    """Scan branch history, final changed files, and prospective provider text."""
    root = Path(root).resolve()
    large_allowances = _validate_large_file_allowances(large_file_allowances)
    extra_env = ChildEnvironmentSnapshot.capture(_safe_env(extra_env))
    base_sha = _git(root, "rev-parse", "--verify", base + "^{commit}", extra_env=extra_env).stdout.decode("ascii").strip()
    head_sha = _git(root, "rev-parse", "--verify", head + "^{commit}", extra_env=extra_env).stdout.decode("ascii").strip()
    ancestor = _git(root, "merge-base", "--is-ancestor", base_sha, head_sha, extra_env=extra_env, check=False)
    if ancestor.returncode != 0:
        raise ValidationError("Publication base must be an ancestor of head")
    mapping, mapping_sha, mapping_file = load_mapping(root, mapping_path, extra_env=extra_env)
    tree_cache = {}

    def cached_tree(commit):
        if commit not in tree_cache:
            tree_cache[commit] = _tree(root, commit, extra_env)
        return tree_cache[commit]

    declarations, config_sha = _head_project_declarations(root, cached_tree(head_sha), extra_env)
    configured_allowances = _validate_large_file_allowances(declarations.get("large_file_allowances", []))
    for path, allowance in configured_allowances.items():
        if path in large_allowances and large_allowances[path] != allowance:
            raise ValidationError("Conflicting publication large-file allowances")
        large_allowances[path] = allowance
    supplemental_sha = None
    if config_path is not None:
        supplemental, supplemental_sha = _project_declarations(root, config_path)
        if supplemental_sha is None:
            raise ValidationError("Supplemental project configuration is unavailable")
        declarations = {key: list(declarations.get(key, [])) + list(supplemental.get(key, []))
                        for key in ("deny_literals", "deny_regexes", "internal_hostnames")}
    detectors, allows = _detectors(mapping, declarations)
    commits = [item.decode("ascii") for item in _git(root, "rev-list", "--reverse", "--topo-order", base_sha + ".." + head_sha,
                                                       extra_env=extra_env).stdout.splitlines()]
    findings, unscanned = [], []
    base_tree = cached_tree(base_sha)
    # Classification is exact and case-sensitive.  Known positives survive an
    # incomplete base scan, while every unknown remains blocking and the
    # unscanned base entry independently prevents PASS.
    base_membership = set()
    allowed_large_oids = {}
    observed_allowance_paths = set()
    for base_path, (_mode, kind, oid) in sorted(base_tree.items()):
        if kind != "blob":
            continue
        output_path = _path_for_output(base_path, detectors, allows)
        base_text, base_reason = _blob(root, oid, extra_env, classification=True)
        if base_reason:
            if base_reason == "oversize" and base_path in large_allowances:
                observed_allowance_paths.add(base_path)
                allowance = large_allowances[base_path]
                actual_sha256 = _blob_sha256(root, oid, extra_env)
                if actual_sha256 == allowance["sha256"]:
                    allowed_large_oids[base_path] = oid
                    findings.append({"commit": base_sha, "path": output_path, "line": None,
                                     "source": "large-file-allowance", "change": None,
                                     "detector_id": "allowance.large_file.sha256." + actual_sha256,
                                     "classification": "PRE_EXISTING",
                                     "redacted_excerpt": "sha256:" + allowance["allowance_sha256"]})
                    continue
                findings.append({"commit": base_sha, "path": output_path, "line": None,
                                 "source": "large-file-allowance", "change": None,
                                 "detector_id": "allowance.large_file.sha256." + allowance["sha256"],
                                 "classification": "BLOCKING",
                                 "redacted_excerpt": "sha256:" + actual_sha256})
            unscanned.append({"commit": base_sha, "path": output_path, "source": "base-classification",
                              "reason": base_reason, "parent": None})
            continue
        for _line, detector_id, value in _matching_values(
                base_text, path=base_path, detectors=detectors, allows=allows):
            base_membership.add((detector_id, value))
    unused_allowances = sorted(set(large_allowances) - observed_allowance_paths)
    if unused_allowances:
        raise ValidationError("Publication large-file allowance does not identify an oversized base blob: "
                              + unused_allowances[0])
    # Keep provenance per commit.  A traversal-global pathname map makes merge
    # results depend on parent order when disconnected roots reuse a path.
    # Each parent transition is derived independently and merge results retain
    # a base origin if any parent carries one.
    origin_maps = {base_sha: {path: path for path in base_tree}}
    touched_head_paths = set()
    merge_base_cache = {}
    sync_parent_reachability_cache = {}
    historical_lines_cache = {}
    allowance_mismatches = set()

    def historical_lines(commit, path):
        key = (commit, path)
        if key in historical_lines_cache:
            return historical_lines_cache[key]
        tree = cached_tree(commit)
        entry = tree.get(path)
        if entry is None:
            lines = frozenset()
        elif entry[1] != "blob":
            lines = None
        else:
            text, reason = _blob(root, entry[2], extra_env)
            lines = None if reason else frozenset(text.splitlines())
        historical_lines_cache[key] = lines
        return lines

    def sync_merge_deleted_lines(parents, parent, path):
        """Prove exact lines deleted by a merge's base-reachable second parent."""
        if path is None or len(parents) < 2 or parent != parents[0]:
            return frozenset()
        main_parent = parents[1]
        if main_parent not in sync_parent_reachability_cache:
            result = _git(root, "merge-base", "--is-ancestor", main_parent, base_sha,
                          extra_env=extra_env, check=False)
            if result.returncode not in {0, 1}:
                raise ValidationError("Sync merge second-parent reachability could not be verified")
            sync_parent_reachability_cache[main_parent] = result.returncode == 0
        if not sync_parent_reachability_cache[main_parent]:
            return frozenset()
        merge_key = (parent, main_parent)
        if merge_key not in merge_base_cache:
            result = _git(root, "merge-base", "--all", parent, main_parent,
                          extra_env=extra_env, check=False)
            candidates = result.stdout.decode("ascii", "replace").splitlines()
            merge_base_cache[merge_key] = (
                candidates[0] if result.returncode == 0 and len(candidates) == 1 else None
            )
        common = merge_base_cache[merge_key]
        if common is None:
            return frozenset()
        common_lines = historical_lines(common, path)
        main_parent_lines = historical_lines(main_parent, path)
        if common_lines is None or main_parent_lines is None:
            return frozenset()
        return common_lines - main_parent_lines

    for commit in commits:
        raw_commit = _git_bounded_stdout(
            root, "cat-file", "commit", commit, extra_env=extra_env,
            limit=MAX_REWRITE_PROOF_OBJECT_BYTES)
        message = raw_commit.split(b"\n\n", 1)[1] if b"\n\n" in raw_commit else b""
        try:
            message_text = message.decode("utf-8")
        except UnicodeDecodeError:
            unscanned.append({"commit": commit, "path": "message", "source": "message",
                              "reason": "invalid-utf8", "parent": None})
        else:
            findings += _scan_text(message_text, commit=commit, path="message", source="message",
                                   detectors=detectors, allows=allows)
        parents = _git(root, "rev-list", "--parents", "-n", "1", commit, extra_env=extra_env).stdout.decode("ascii").split()[1:]
        commit_tree = cached_tree(commit)
        transition_maps = []
        for parent in parents or [None]:
            if parent is None:
                parent_origins = {}
            elif parent in origin_maps:
                parent_origins = origin_maps[parent]
            elif _git(root, "merge-base", "--is-ancestor", parent, base_sha,
                      extra_env=extra_env, check=False).returncode == 0:
                parent_tree = cached_tree(parent)
                parent_origins = {path: path for path in parent_tree}
            else:
                raise ValidationError("Publication history traversal omitted a merge parent")
            transitioned = dict(parent_origins)
            transition_maps.append(transitioned)
            for status, before_path, after_path in _changed_pairs(root, parent, commit, extra_env):
                old_tree = {} if parent is None else cached_tree(parent)
                origin = parent_origins.get(before_path)
                if after_path is not None:
                    touched_head_paths.add(after_path)
                    if status.startswith("A"):
                        transitioned[after_path] = None
                    elif status.startswith(("R", "C")):
                        transitioned[after_path] = origin
                    else:
                        transitioned[after_path] = origin
                if status.startswith("R") and before_path != after_path:
                    transitioned.pop(before_path, None)
                elif status.startswith("D"):
                    transitioned.pop(before_path, None)
                output_path = _path_for_output(after_path or before_path, detectors, allows)
                path_text = (before_path or "") + "\n" + (after_path or "")
                findings += _scan_text(path_text, commit=commit, path=output_path, source="patch-path",
                                       detectors=detectors, allows=allows)
                old_text, old_reason = ("", None)
                new_text, new_reason = ("", None)
                if before_path and before_path in old_tree and old_tree[before_path][1] == "blob":
                    old_text, old_reason = _blob(root, old_tree[before_path][2], extra_env)
                if after_path and after_path in commit_tree and commit_tree[after_path][1] == "blob":
                    new_text, new_reason = _blob(root, commit_tree[after_path][2], extra_env)
                    if after_path in allowed_large_oids and commit_tree[after_path][2] != allowed_large_oids[after_path]:
                        mismatch_key = (commit, after_path, commit_tree[after_path][2])
                        if mismatch_key not in allowance_mismatches:
                            allowance_mismatches.add(mismatch_key)
                            actual_sha256 = _blob_sha256(root, commit_tree[after_path][2], extra_env)
                            allowance = large_allowances[after_path]
                            findings.append({"commit": commit, "path": output_path, "line": None,
                                             "source": "large-file-allowance", "change": None,
                                             "detector_id": "allowance.large_file.sha256." + allowance["sha256"],
                                             "classification": "BLOCKING",
                                             "redacted_excerpt": "sha256:" + actual_sha256})
                if (old_reason == "oversize" and before_path in allowed_large_oids
                        and before_path in old_tree and old_tree[before_path][2] == allowed_large_oids[before_path]):
                    old_text, old_reason = "", None
                if (new_reason == "oversize" and after_path in allowed_large_oids
                        and after_path in commit_tree and commit_tree[after_path][2] == allowed_large_oids[after_path]):
                    new_text, new_reason = "", None
                if old_reason or new_reason:
                    # Inspect BOTH sides independently. Never drop an old-side
                    # reason/content when the new side is a registered specimen.
                    handled = False
                    if (old_reason and before_path and before_path in old_tree
                            and old_tree[before_path][1] == "blob"):
                        handled = True
                        old_out = _path_for_output(before_path, detectors, allows)
                        if old_reason == "binary":
                            sq_findings, sq_unscanned = _scan_registered_sqlite_blob(
                                root, old_tree[before_path][2], before_path, commit=commit,
                                source="patch", parent=parent, detectors=detectors,
                                allows=allows, extra_env=extra_env,
                                base_membership=base_membership, force_blocking=False)
                            findings += sq_findings
                            unscanned.extend(sq_unscanned)
                        else:
                            unscanned.append({"commit": commit, "path": old_out, "source": "patch",
                                              "reason": old_reason, "parent": parent})
                    elif old_reason:
                        handled = True
                        unscanned.append({"commit": commit, "path": output_path, "source": "patch",
                                          "reason": old_reason, "parent": parent})
                    if (new_reason and after_path and after_path in commit_tree
                            and commit_tree[after_path][1] == "blob"):
                        handled = True
                        new_out = _path_for_output(after_path, detectors, allows)
                        if new_reason == "binary":
                            sq_findings, sq_unscanned = _scan_registered_sqlite_blob(
                                root, commit_tree[after_path][2], after_path, commit=commit,
                                source="patch", parent=parent, detectors=detectors,
                                allows=allows, extra_env=extra_env,
                                base_membership=base_membership, force_blocking=True)
                            findings += sq_findings
                            unscanned.extend(sq_unscanned)
                        else:
                            unscanned.append({"commit": commit, "path": new_out, "source": "patch",
                                              "reason": new_reason, "parent": parent})
                    elif new_reason:
                        handled = True
                        unscanned.append({"commit": commit, "path": output_path, "source": "patch",
                                          "reason": new_reason, "parent": parent})
                    if not handled:
                        unscanned.append({"commit": commit, "path": output_path, "source": "patch",
                                          "reason": old_reason or new_reason, "parent": parent})
                    continue
                old_lines, new_lines = old_text.splitlines(), new_text.splitlines()
                matcher = difflib.SequenceMatcher(a=old_lines, b=new_lines, autojunk=False)
                sync_deleted_lines = sync_merge_deleted_lines(parents, parent, before_path)
                for opcode, a1, a2, b1, b2 in matcher.get_opcodes():
                    if opcode in {"delete", "replace"}:
                        for line_index in range(a1, a2):
                            line = old_lines[line_index]
                            membership = base_membership
                            if line in sync_deleted_lines:
                                sync_membership = {
                                    (detector_id, value)
                                    for _number, detector_id, value in _matching_values(
                                        line, path=before_path, detectors=detectors, allows=allows,
                                        source="patch", change="deleted", commit=commit)
                                }
                                membership = base_membership | sync_membership
                            findings += _scan_text(line, commit=commit, path=output_path,
                                                   source="patch", change="deleted",
                                                   line_offset=line_index,
                                                   detectors=detectors, allows=allows,
                                                   base_membership=membership)
                    if opcode in {"insert", "replace"}:
                        findings += _scan_text("\n".join(new_lines[b1:b2]), commit=commit, path=output_path,
                                               source="patch", change="added", line_offset=b1,
                                               detectors=detectors, allows=allows,
                                               base_membership=base_membership, force_blocking=True)
        for transitioned in transition_maps:
            for path in list(transitioned):
                if path not in commit_tree:
                    transitioned.pop(path)
            for path in commit_tree:
                transitioned.setdefault(path, None)
        origin_maps[commit] = {
            path: next((origin for origin in (values.get(path) for values in transition_maps)
                        if origin is not None), None)
            for path in commit_tree
        }
    head_tree = cached_tree(head_sha)
    for path in sorted(touched_head_paths):
        if path is None or path not in head_tree or head_tree[path][1] != "blob":
            continue
        output_path = _path_for_output(path, detectors, allows)
        new_text, reason = _blob(root, head_tree[path][2], extra_env)
        if reason == "oversize" and path in allowed_large_oids and head_tree[path][2] == allowed_large_oids[path]:
            continue
        if reason == "binary":
            sq_findings, sq_unscanned = _scan_registered_sqlite_blob(
                root, head_tree[path][2], path, commit=head_sha, source="current-file",
                parent=None, detectors=detectors, allows=allows, extra_env=extra_env,
                base_membership=base_membership)
            findings += sq_findings
            unscanned.extend(sq_unscanned)
        elif reason:
            unscanned.append({"commit": head_sha, "path": output_path, "source": "current-file", "reason": reason,
                              "parent": None})
        else:
            findings += _scan_text(new_text, commit=head_sha, path=output_path, source="current-file",
                                   detectors=detectors, allows=allows, base_membership=base_membership)
    body_entries, comment_entries = [], []
    for values, entries, channel in ((pr_body_texts, body_entries, "pr-body"),
                                     (comment_texts, comment_entries, "comment")):
        for value in values:
            try:
                entries.append(_provider_text(value))
            except ValidationError as exc:
                raise ValidationError(f"Publication {channel} text must be a string") from exc
    for paths, entries, channel in ((pr_body_paths, body_entries, "pr-body"),
                                    (comment_paths, comment_entries, "comment")):
        for source_path in paths:
            text, digest, reason = _provider_file(source_path)
            entries.append((text, digest, reason))
    body_hashes = [digest for _text, digest, _reason in body_entries]
    comment_hashes = [digest for _text, digest, _reason in comment_entries]
    for entries, channel in ((body_entries, "pr-body"), (comment_entries, "comment")):
        for text, _digest, reason in entries:
            if reason:
                unscanned.append({"commit": head_sha, "path": channel, "source": channel,
                                  "reason": reason, "parent": None})
            else:
                findings += _scan_text(text, commit=head_sha, path=channel, source=channel,
                                       detectors=detectors, allows=allows)
    findings.sort(key=lambda item: (item["commit"] or "", item["path"] or "", item["line"] or 0, item["detector_id"]))
    blocking_count = sum(item["classification"] == "BLOCKING" for item in findings)
    pre_existing_count = sum(item["classification"] == "PRE_EXISTING" for item in findings)
    status = "BLOCKED" if blocking_count or unscanned else "PASS"
    result = {"schema_version": 3, "status": status, "base_sha": base_sha, "head_sha": head_sha,
            "pr_body_sha256": body_hashes[0] if len(body_hashes) == 1 else None,
            "additional_pr_body_sha256": body_hashes[1:], "comment_sha256": comment_hashes,
            "mapping_sha256": mapping_sha, "project_config_sha256": config_sha,
            "mapping_loaded": mapping_sha is not None, "mapping_location": DEFAULT_MAPPING.as_posix(),
            "commits_scanned": commits, "findings": findings,
            "total_findings": len(findings), "blocking_findings": blocking_count,
            "pre_existing_findings": pre_existing_count,
            "unscanned": unscanned, "unscanned_count": len(unscanned),
            "coverage": {"current_files": True, "commit_messages": True, "every_patch": True,
                         "generated_reports": "when committed or passed as provider text",
                         "captured_command_output": "when committed or passed as provider text",
                         "strict_utf8": True, "pr_bodies": bool(body_entries),
                         "pr_comments": bool(comment_entries)},
            "execution_authority": False}
    if supplemental_sha is not None:
        result["supplemental_project_config_sha256"] = supplemental_sha
    return result


def render_scan(result):
    lines = [f"Publication scan: {result['status']}", f"Base: {result['base_sha']}", f"Head: {result['head_sha']}",
             f"Commits scanned: {len(result['commits_scanned'])}",
             f"Findings: {result['total_findings']} ({result['blocking_findings']} blocking, "
             f"{result['pre_existing_findings']} pre-existing)",
             f"Unscanned binary/oversize/invalid-UTF-8 entries: {len(result['unscanned'])}"]
    for item in result["findings"]:
        line = "" if item["line"] is None else f":{item['line']}"
        lines.append(f"- {item['classification']} {item['commit']} {item['path']}{line} "
                     f"{item['detector_id']} {item['redacted_excerpt']}")
    for item in result["unscanned"]:
        lines.append(f"- NOT SCANNED {item['commit']} {item['path']} ({item['reason']})")
    return "\n".join(lines) + "\n"


def _ref_tips(root):
    """Enumerate every ref namespace."""
    raw = _git(root, "for-each-ref", "--format=%(refname)%00%(objectname)%00").stdout.split(b"\0")
    values = [item.decode("utf-8", "surrogateescape").lstrip("\n") for item in raw if item.strip(b"\n")]
    return list(zip(values[0::2], values[1::2]))


def _is_ancestor(root, older, newer):
    """Distinguish a proven non-ancestor from a failed reachability lookup."""
    result = _git(root, "merge-base", "--is-ancestor", older, newer, check=False)
    if result.returncode == 0:
        return True
    if result.returncode == 1:
        return False
    raise ValidationError("Git reachability lookup failed; rewrite refused without changes")


def _repository_commit_identity(root):
    """Return an explicit repository-local identity for ``commit-tree``.

    Publication Git children intentionally cannot read the caller's global
    configuration.  Resolve both identity fields from local configuration,
    validate them with Git itself, and pass them explicitly so ``commit-tree``
    cannot fall through to an inherited identity source or a raw identity
    error.
    """
    values = {}
    for key, environment_name in (("user.name", "GIT_AUTHOR_NAME"),
                                  ("user.email", "GIT_AUTHOR_EMAIL")):
        result = _git(root, "config", "--local", "--get", key, check=False)
        if result.returncode not in {0, 1}:
            raise ValidationError("Repository-local commit identity could not be read")
        try:
            value = result.stdout.decode("utf-8").rstrip("\n") if result.returncode == 0 else ""
        except UnicodeDecodeError as exc:
            raise ValidationError(
                "IDENTITY_REQUIRED: repository-local user.name and user.email must be UTF-8") from exc
        if (not value.strip() or "\x00" in value or "\r" in value or "\n" in value):
            raise ValidationError(
                "IDENTITY_REQUIRED: repository-local user.name and user.email are required; "
                "global Git configuration is intentionally not inherited")
        if len(value.encode('utf-8')) > 4096 or any(
                ord(char) < 32 or 0x7f <= ord(char) <= 0x9f for char in value):
            raise ValidationError(
                "IDENTITY_REQUIRED: repository-local identity exceeds 4 KiB or contains controls")
        values[environment_name] = value
    values["GIT_COMMITTER_NAME"] = values["GIT_AUTHOR_NAME"]
    values["GIT_COMMITTER_EMAIL"] = values["GIT_AUTHOR_EMAIL"]
    for variable in ("GIT_AUTHOR_IDENT", "GIT_COMMITTER_IDENT"):
        probe = _git(root, "var", variable, extra_env=values, check=False)
        if probe.returncode:
            raise ValidationError(
                "IDENTITY_REQUIRED: repository-local user.name and user.email do not form "
                "a valid explicit commit identity")
    return values


_PSEUDOREFS = ("ORIG_HEAD", "FETCH_HEAD", "MERGE_HEAD", "CHERRY_PICK_HEAD",
               "REVERT_HEAD", "REBASE_HEAD", "AUTO_MERGE", "BISECT_HEAD")


def _pseudoref_oids(name, content, object_format):
    """Parse every OID from canonical pseudoref bytes; ambiguity fails closed."""
    if content is None:
        return ()
    length = 40 if object_format == "sha1" else 64
    oid_pattern = rb"([0-9a-f]{" + str(length).encode("ascii") + rb"})"
    if not content or not content.endswith(b"\n") or b"\r" in content:
        raise ValidationError("Pseudoref bytes are not canonical")
    values = []
    for line in content.splitlines():
        if name == "FETCH_HEAD":
            match = re.fullmatch(oid_pattern + rb"\t(?:not-for-merge)?\t.*", line)
        else:
            match = re.fullmatch(oid_pattern, line)
        if match is None:
            raise ValidationError("Pseudoref contains an invalid or unparsed object identity")
        values.append(match.group(1).decode("ascii"))
    if name not in {"FETCH_HEAD", "MERGE_HEAD"} and len(values) != 1:
        raise ValidationError("Single-object pseudoref contains multiple identities")
    return tuple(values)


def _git_common_dir(root):
    value = _git(root, "rev-parse", "--path-format=absolute", "--git-common-dir").stdout.decode("utf-8").strip()
    return Path(value).resolve(strict=True)


def _file_bytes(path):
    try:
        path = Path(path)
        if is_link_component(path):
            raise ValidationError("Rewrite state file is not a canonical regular file")
        if not path.exists():
            return None
        attributes = getattr(path.lstat(), "st_file_attributes", 0)
        if (not path.is_file() or path.is_symlink() or
                is_reparse_point(path) or
                attributes & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0)):
            raise ValidationError("Rewrite state file is not a canonical regular file")
        return path.read_bytes()
    except OSError as exc:
        raise ValidationError("Rewrite state file could not be read") from exc


def _tree_files(path):
    root = Path(path)
    if not root.exists():
        return {}
    try:
        result = {}
        for current, directories, files in os.walk(root, followlinks=False):
            for name in directories + files:
                item = Path(current) / name
                attributes = getattr(item.lstat(), "st_file_attributes", 0)
                if (item.is_symlink() or is_reparse_point(item) or
                        attributes & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0)):
                    raise ValidationError("Rewrite state inventory contains an alias")
            for name in files:
                item = Path(current) / name
                if not item.is_file():
                    raise ValidationError("Rewrite state inventory contains a non-file")
                result[item.relative_to(root).as_posix()] = item.read_bytes()
        return result
    except OSError as exc:
        raise ValidationError("Rewrite state inventory could not be read") from exc


def _worktree_state(root):
    records, current = [], {}
    for raw in _git(root, "worktree", "list", "--porcelain").stdout.decode("utf-8", "surrogateescape").splitlines() + [""]:
        if not raw:
            if current:
                records.append(current)
                current = {}
            continue
        key, _, value = raw.partition(" ")
        current[key] = value
    result = {}
    object_format = _git(root, "rev-parse", "--show-object-format").stdout.decode("ascii").strip()
    if object_format not in {"sha1", "sha256"}:
        raise ValidationError("Unsupported Git object format")
    for record in records:
        path = str(Path(record["worktree"]).resolve())
        git_dir = Path(_git(path, "rev-parse", "--path-format=absolute", "--absolute-git-dir")
                       .stdout.decode("utf-8").strip()).resolve(strict=True)
        head = _git(path, "rev-parse", "--verify", "HEAD^{commit}").stdout.decode("ascii").strip()
        symbolic = _git(path, "symbolic-ref", "-q", "HEAD", check=False)
        symbol = symbolic.stdout.decode("utf-8").strip() if symbolic.returncode == 0 else None
        status = _git(path, "status", "--porcelain=v1", "-z", "--untracked-files=all").stdout
        pseudo_files = {name: _file_bytes(git_dir / name) for name in _PSEUDOREFS}
        pseudos = {name: _pseudoref_oids(name, content, object_format)
                   for name, content in pseudo_files.items() if content is not None}
        for values in pseudos.values():
            for oid in values:
                probe = _git(path, "cat-file", "-e", oid, check=False)
                if probe.returncode != 0:
                    raise ValidationError("Pseudoref object identity could not be validated")
        result[path] = {"head": head, "symbolic": symbol, "status": status,
                        "pseudos": pseudos, "pseudo_files": pseudo_files}
    return result


def _rewrite_reachability_state(root):
    """Capture the same ref, pseudoref, and worktree-HEAD tips used after CAS."""
    return {"refs": dict(_ref_tips(root)), "worktrees": _worktree_state(root)}


def _rewrite_reachability_tips(state, target_ref):
    """Yield labelled claimants, excluding only the target ref and its HEAD."""
    for name, oid in sorted(state["refs"].items()):
        if name != target_ref:
            yield name, oid
    for _path, worktree in sorted(state["worktrees"].items()):
        if worktree["symbolic"] != target_ref:
            yield "linked-worktree HEAD", worktree["head"]
        for name, values in sorted(worktree["pseudos"].items()):
            for oid in values:
                yield name, oid


def _old_commit_claimant(root, state, target_ref, old_commits):
    """Return the first labelled tip retaining an old commit, if any."""
    for label, tip in _rewrite_reachability_tips(state, target_ref):
        peeled = _git(root, "rev-parse", "--verify", "--quiet", tip + "^{commit}", check=False)
        if peeled.returncode in {1, 128}:
            continue
        if peeled.returncode != 0:
            raise ValidationError("Claimant type lookup failed; rewrite refused without changes")
        commit_tip = peeled.stdout.decode("ascii").strip()
        if any(_is_ancestor(root, old_commit, commit_tip) for old_commit in old_commits):
            return label
    return None


def _stale_tip_detail(label):
    category = ("; old branch commits are reachable from another local or remote-tracking ref"
                if label.startswith("refs/") else "")
    return (f"{label} points at an old commit{category}; inspect and clear that stale tip, "
            "then re-run publication-rewrite")


def _object_ids(root):
    raw = _git(root, "cat-file", "--batch-all-objects", "--batch-check=%(objectname)").stdout
    return tuple(sorted(line.decode("ascii") for line in raw.splitlines() if line))


def _reachability_metadata(root):
    """Reject local metadata that can make Git silently truncate a closure.

    The rewrite proof deliberately runs with replacement refs disabled.  Git's
    shallow boundary and legacy grafts are different: both can change the
    parents that ``rev-list`` walks without changing a commit object.  AWF
    cannot safely share those mutable pathnames with an external writer, so a
    rewrite is supported only when both are absent.  The checks are repeated
    around every replacement-closure walk and by each repository snapshot.
    """
    common = _git_common_dir(root)
    candidates = {
        "shallow": common / "shallow",
        # Git reads legacy grafts from the common Git directory, alongside
        # shallow, not from the object database's info directory.
        "grafts": common / "info" / "grafts",
    }
    result = {}
    for name, path in candidates.items():
        try:
            path.lstat()
        except FileNotFoundError:
            result[name] = None
            continue
        except OSError as exc:
            raise ValidationError(
                "Reachability-altering Git metadata could not be proved absent") from exc
        raise ValidationError(
            "Reachability-altering Git metadata is unsupported for publication rewrite: " + name)
    return result


def _fanout_snapshot(object_dir):
    """Capture every possible loose-object fanout while the rewrite lock is held."""
    result = {}
    for value in range(256):
        prefix = f"{value:02x}"
        path = Path(object_dir) / prefix
        try:
            details = path.lstat()
        except FileNotFoundError:
            result[prefix] = None
            continue
        except OSError as exc:
            raise ValidationError("Loose object fanout snapshot could not be proved") from exc
        attributes = getattr(details, "st_file_attributes", 0)
        try:
            canonical = (path.is_dir() and not path.is_symlink() and
                         not is_reparse_point(path) and
                         not attributes & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0) and
                         path.resolve(strict=True).parent == Path(object_dir))
        except OSError as exc:
            raise ValidationError("Loose object fanout snapshot could not be proved") from exc
        if not canonical:
            raise ValidationError("Loose object fanout snapshot contains an alias")
        result[prefix] = (details.st_dev, details.st_ino)
    return result


def _rewrite_snapshot(root):
    reachability_metadata = _reachability_metadata(root)
    common = _git_common_dir(root)
    object_dir = Path(_git(root, "rev-parse", "--path-format=absolute", "--git-path", "objects").stdout.decode("utf-8").strip())
    try:
        object_resolved = object_dir.resolve(strict=True)
        object_identity = (object_resolved.stat().st_dev, object_resolved.stat().st_ino)
    except OSError as exc:
        raise ValidationError("Primary object directory identity could not be proved") from exc
    indexes = {"index": _file_bytes(common / "index")}
    logs = _tree_files(common / "logs")
    worktrees = common / "worktrees"
    if worktrees.exists():
        for item in worktrees.iterdir():
            indexes["worktrees/" + item.name + "/index"] = _file_bytes(item / "index")
            for key, value in _tree_files(item / "logs").items():
                logs["worktrees/" + item.name + "/" + key] = value
    alternate = _file_bytes(object_resolved / "info" / "alternates")
    object_format = _git(root, "rev-parse", "--show-object-format").stdout.decode("ascii").strip()
    if object_format not in {"sha1", "sha256"}:
        raise ValidationError("Unsupported Git object format")
    return {"refs": dict(_ref_tips(root)), "worktrees": _worktree_state(root),
            "logs": logs, "indexes": indexes,
            "alternate": alternate, "object_format": object_format,
            "reachability_metadata": reachability_metadata,
            "object_dir": str(object_resolved), "object_identity": object_identity,
            "fanouts": _fanout_snapshot(object_resolved),
            "objects": _object_ids(root)}


class _RewriteLock:
    def __init__(self, root):
        self.path = _git_common_dir(root) / "awf-publication-rewrite.lock"
        self.token = (str(os.getpid()) + ":" + uuid.uuid4().hex).encode("ascii")

    def __enter__(self):
        try:
            descriptor = os.open(self.path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(descriptor, "wb") as handle:
                handle.write(self.token)
                handle.flush()
                os.fsync(handle.fileno())
        except OSError as exc:
            raise ValidationError("Repository-wide publication rewrite lock is unavailable") from exc
        return self

    def __exit__(self, *_args):
        try:
            if self.path.read_bytes() == self.token:
                self.path.unlink()
        except OSError:
            pass


def _canonical_object_dir(root, snapshot):
    common = _git_common_dir(root)
    expected = common / "objects"
    try:
        resolved = expected.resolve(strict=True)
        if str(resolved) != snapshot["object_dir"] or (resolved.stat().st_dev, resolved.stat().st_ino) != snapshot["object_identity"]:
            raise ValidationError("Primary object directory identity changed")
        cursor = common
        for component in expected.relative_to(common).parts:
            cursor /= component
            attributes = getattr(cursor.lstat(), "st_file_attributes", 0)
            if cursor.is_symlink() or is_reparse_point(cursor) or attributes & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0):
                raise ValidationError("Primary object directory traverses an alias")
    except (OSError, ValueError) as exc:
        raise ValidationError("Primary object directory identity could not be proved") from exc
    return resolved


def _quarantine_objects(root, object_dir, extra_env, object_format):
    length = 40 if object_format == "sha1" else 64
    records = []
    total_raw = 0
    total_loose = 0
    object_dir = Path(object_dir)

    def census(retain_paths):
        # The fanout namespace is fixed at 256 directories. scandir keeps the
        # enumeration lazy; the bounded helper below retains at most the
        # configured object limit plus the one over-count sentinel.
        fanouts = {}

        def pathnames():
            for value in range(256):
                fanout = object_dir / f"{value:02x}"
                try:
                    details = fanout.lstat()
                except FileNotFoundError:
                    continue
                except OSError as exc:
                    raise ValidationError("Quarantine object inventory changed during enumeration") from exc
                attributes = getattr(details, "st_file_attributes", 0)
                if (not stat.S_ISDIR(details.st_mode) or fanout.is_symlink() or
                        is_reparse_point(fanout) or
                        attributes & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0)):
                    raise ValidationError("Quarantine fanout directory is not canonical")
                fanouts[fanout.name] = (details.st_dev, details.st_ino,
                                        details.st_mtime_ns, details.st_ctime_ns)
                try:
                    with os.scandir(fanout) as entries:
                        for entry in entries:
                            yield fanout / entry.name
                except OSError as exc:
                    raise ValidationError("Quarantine object inventory changed during enumeration") from exc

        if retain_paths:
            paths = _bounded_quarantine_paths(pathnames(), MAX_REWRITE_PROOF_OBJECTS)
            return paths, fanouts, _quarantine_path_fingerprint(paths)
        count = 0
        xor_digest = bytearray(32)
        sum_digest = 0
        for path in pathnames():
            count += 1
            if count > MAX_REWRITE_PROOF_OBJECTS:
                raise ValidationError("Quarantine object inventory exceeds the object-count bound")
            digest = hashlib.sha256(str(path).encode("utf-8", "surrogatepass")).digest()
            for index, value in enumerate(digest):
                xor_digest[index] ^= value
            sum_digest = (sum_digest + int.from_bytes(digest, "big")) % (1 << 256)
        return None, fanouts, (count, bytes(xor_digest), sum_digest)

    paths, fanouts, fingerprint = census(True)
    # A second streaming census detects additions/removals without retaining a
    # second pathname inventory; only fixed-size fingerprints are accumulated.
    _, second_fanouts, second_fingerprint = census(False)
    if fanouts != second_fanouts or fingerprint != second_fingerprint:
        raise ValidationError("Quarantine object inventory changed during enumeration")
    for path in paths:
        oid = path.parent.name + path.name
        if not re.fullmatch(rf"[0-9a-f]{{{length}}}", oid):
            raise ValidationError("Quarantine contains an invalid object path")
        loose_bytes = _bounded_regular_file(
            path, MAX_REWRITE_PROOF_OBJECT_BYTES * 2 + 1024,
            "Quarantine loose object")
        try:
            kind = _git_bounded_stdout(
                root, "cat-file", "-t", oid, extra_env=extra_env,
                limit=64).decode("ascii").strip()
        except UnicodeError as exc:
            raise ValidationError("Quarantine object type is not ASCII") from exc
        if kind not in {"blob", "tree", "commit"}:
            raise ValidationError("Quarantine contains an unsupported object type")
        raw = _git_bounded_stdout(
            root, "cat-file", kind, oid, extra_env=extra_env,
            limit=MAX_REWRITE_PROOF_OBJECT_BYTES)
        total_raw += len(raw)
        total_loose += len(loose_bytes)
        if (total_raw > MAX_REWRITE_PROOF_TOTAL_BYTES or
                total_loose > MAX_REWRITE_PROOF_TOTAL_BYTES * 2 + 1024):
            raise ValidationError("Quarantine object inventory exceeds the total byte bound")
        records.append({"oid": oid, "kind": kind, "raw": raw, "loose_bytes": loose_bytes})
    if not records:
        raise ValidationError("Quarantine object inventory is empty")
    return records


def _bounded_quarantine_paths(paths, limit):
    """Consume at most limit+1 quarantine names, then return a stable order."""
    bounded = []
    for path in paths:
        bounded.append(Path(path))
        if len(bounded) > limit:
            raise ValidationError("Quarantine object inventory exceeds the object-count bound")
    return tuple(sorted(bounded, key=lambda path: (path.parent.name, path.name)))


def _quarantine_path_fingerprint(paths):
    xor_digest = bytearray(32)
    sum_digest = 0
    for path in paths:
        digest = hashlib.sha256(str(path).encode("utf-8", "surrogatepass")).digest()
        for index, value in enumerate(digest):
            xor_digest[index] ^= value
        sum_digest = (sum_digest + int.from_bytes(digest, "big")) % (1 << 256)
    return len(paths), bytes(xor_digest), sum_digest


def _loose_path(object_dir, oid, object_format):
    length = 40 if object_format == "sha1" else 64
    if not re.fullmatch(rf"[0-9a-f]{{{length}}}", oid):
        raise ValidationError("Object identity is invalid")
    path = Path(object_dir) / oid[:2] / oid[2:]
    try:
        fanout = Path(object_dir) / oid[:2]
        if path.resolve(strict=False).parent != fanout.resolve(strict=False):
            raise ValidationError("Loose object path escaped the primary object directory")
        if is_link_component(fanout):
            raise ValidationError("Loose object fanout directory is aliased")
        if fanout.exists():
            attributes = getattr(fanout.lstat(), "st_file_attributes", 0)
            if (not fanout.is_dir() or fanout.is_symlink() or
                    is_reparse_point(fanout) or
                    attributes & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0) or
                    fanout.resolve(strict=True).parent != Path(object_dir)):
                raise ValidationError("Loose object fanout directory is aliased")
    except OSError as exc:
        raise ValidationError("Loose object path could not be proved") from exc
    return path


def _object_digest(kind, raw, object_format):
    encoded = (kind + " " + str(len(raw))).encode("ascii") + b"\0" + raw
    algorithm = hashlib.sha1 if object_format == "sha1" else hashlib.sha256
    return algorithm(encoded).hexdigest()


def _loose_object_evidence(path, oid, object_format, expected_identity=None):
    """Read one primary loose object with no-follow identity and byte bounds."""
    compressed_limit = MAX_REWRITE_PROOF_OBJECT_BYTES * 2 + 1024
    try:
        before = path.lstat()
        attributes = getattr(before, "st_file_attributes", 0)
        if (not stat.S_ISREG(before.st_mode) or path.is_symlink() or
                attributes & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0) or
                before.st_size > compressed_limit):
            raise ValidationError("Snapshot-present loose object storage is not canonical or bounded")
        flags = os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0)
        descriptor = os.open(path, flags)
        with os.fdopen(descriptor, "rb") as handle:
            opened = os.fstat(handle.fileno())
            identity = (opened.st_dev, opened.st_ino)
            if ((before.st_dev, before.st_ino) != identity or
                    expected_identity is not None and identity != expected_identity):
                raise ValidationError("Snapshot-present loose object identity changed")
            compressed = handle.read(compressed_limit + 1)
        after = path.lstat()
        if (len(compressed) > compressed_limit or
                (after.st_dev, after.st_ino) != identity or
                getattr(after, "st_file_attributes", 0) &
                getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0)):
            raise ValidationError("Snapshot-present loose object changed during bounded read")
        inflater = zlib.decompressobj()
        decoded = inflater.decompress(compressed, MAX_REWRITE_PROOF_OBJECT_BYTES + 128)
        if inflater.unconsumed_tail or len(decoded) > MAX_REWRITE_PROOF_OBJECT_BYTES + 127:
            raise ValidationError("Snapshot-present object exceeds the publication proof bound")
        decoded += inflater.flush(MAX_REWRITE_PROOF_OBJECT_BYTES + 128 - len(decoded))
    except (OSError, zlib.error) as exc:
        raise ValidationError("Snapshot-present loose object evidence could not be read") from exc
    if not inflater.eof or inflater.unused_data or inflater.unconsumed_tail or b"\0" not in decoded:
        raise ValidationError("Snapshot-present loose object encoding is invalid")
    header, raw = decoded.split(b"\0", 1)
    try:
        kind_bytes, declared = header.split(b" ", 1)
        kind = kind_bytes.decode("ascii")
        size = int(declared.decode("ascii"))
    except (ValueError, UnicodeError) as exc:
        raise ValidationError("Snapshot-present loose object header is invalid") from exc
    if (kind not in {"blob", "tree", "commit"} or size != len(raw) or
            size > MAX_REWRITE_PROOF_OBJECT_BYTES or
            _object_digest(kind, raw, object_format) != oid):
        raise ValidationError("Snapshot-present loose object content or OID is invalid")
    return {"oid": oid, "kind": kind, "size": size,
            "content_sha256": hashlib.sha256(raw).hexdigest(),
            "loose_identity": identity}


def _git_object_evidence(root, oid, object_format, extra_env=None):
    """Read one packed/alternate object through bounded, replacement-disabled plumbing."""
    kind_result = _git(root, "cat-file", "-t", oid, extra_env=extra_env,
                       check=False)
    size_result = _git(root, "cat-file", "-s", oid, extra_env=extra_env,
                       check=False)
    if kind_result.returncode or size_result.returncode:
        raise ValidationError("Snapshot-present object metadata could not be verified")
    try:
        kind_text = kind_result.stdout.decode("ascii")
        size_text = size_result.stdout.decode("ascii")
        if (re.fullmatch(r"(?:blob|tree|commit)\n", kind_text) is None
                or re.fullmatch(r"[0-9]+\n", size_text) is None):
            raise ValueError
        kind = kind_text[:-1]
        size = int(size_text)
    except (ValueError, UnicodeError) as exc:
        raise ValidationError("Snapshot-present object metadata is invalid") from exc
    if size > MAX_REWRITE_PROOF_OBJECT_BYTES:
        raise ValidationError("Snapshot-present object exceeds the publication proof bound")
    executable = shutil.which("git")
    if not executable:
        raise ValidationError("GIT_UNAVAILABLE: Git is required for publication safety")
    command = [
        str(Path(sys.executable).resolve(strict=True)), "-I", "-B", "-c",
        _OBJECT_EVIDENCE_HELPER, executable, str(Path(root).resolve()), oid,
        kind, str(size), object_format,
    ]
    try:
        result = run_bounded(
            command, env=child_env(_safe_env(extra_env)),
            policy=GIT_RUNNER_POLICY,
        )
    except OSError as exc:
        raise ValidationError(
            "GIT_OBJECT_EVIDENCE_START_FAILED: owned object reader did not start"
        ) from exc
    if result.returncode:
        detail = render_diagnostic(
            result.stderr, paths=(Path(root).resolve(),)
        )[:300]
        raise ValidationError(
            "GIT_OBJECT_EVIDENCE_FAILED: git cat-file failed with exit "
            f"{result.returncode}: {detail}"
        )
    try:
        evidence = json.loads(result.stdout.decode("ascii"))
    except (UnicodeError, json.JSONDecodeError) as exc:
        raise ValidationError(
            "GIT_OBJECT_EVIDENCE_INVALID: object proof is not canonical JSON"
        ) from exc
    canonical = (json.dumps(evidence, sort_keys=True, separators=(",", ":"))
                 + "\n").encode("ascii") if isinstance(evidence, dict) else b""
    expected = {"oid": oid, "kind": kind, "size": size}
    if (not isinstance(evidence, dict)
            or result.stdout != canonical
            or set(evidence) != {"oid", "kind", "size", "content_sha256"}
            or any(evidence.get(key) != value for key, value in expected.items())
            or not isinstance(evidence.get("content_sha256"), str)
            or re.fullmatch(r"[0-9a-f]{64}", evidence["content_sha256"]) is None):
        raise ValidationError(
            "GIT_OBJECT_EVIDENCE_INVALID: object proof fields are invalid"
        )
    return {**evidence, "loose_identity": None}


def _snapshot_object_evidence(root, snapshot, oid, extra_env=None, expected=None):
    object_dir = _canonical_object_dir(root, snapshot)
    path = _loose_path(object_dir, oid, snapshot["object_format"])
    try:
        path.lstat()
    except FileNotFoundError:
        if expected is not None and expected.get("loose_identity") is not None:
            raise ValidationError("Snapshot-present loose object disappeared")
        evidence = _git_object_evidence(root, oid, snapshot["object_format"], extra_env)
        try:
            path.lstat()
        except FileNotFoundError:
            return evidence
        except OSError as exc:
            raise ValidationError("Snapshot-present object storage could not be rechecked") from exc
        raise ValidationError("Snapshot-present object storage changed during proof")
    except OSError as exc:
        raise ValidationError("Snapshot-present object storage could not be inspected") from exc
    fanout_identity = snapshot["fanouts"].get(oid[:2])
    parent = path.parent.lstat()
    if fanout_identity is None or (parent.st_dev, parent.st_ino) != fanout_identity:
        raise ValidationError("Snapshot-present loose object fanout identity changed")
    expected_identity = expected.get("loose_identity") if expected is not None else None
    evidence = _loose_object_evidence(path, oid, snapshot["object_format"], expected_identity)
    parent_after = path.parent.lstat()
    if (parent_after.st_dev, parent_after.st_ino) != fanout_identity:
        raise ValidationError("Snapshot-present loose object fanout changed during proof")
    return evidence


def _replacement_closure_evidence(root, created, snapshot, records, extra_env):
    """Bind every object reachable from the exact replacement commit."""
    if _reachability_metadata(root) != snapshot["reachability_metadata"]:
        raise ValidationError("Reachability-altering Git metadata changed before closure proof")
    limit = MAX_REWRITE_PROOF_OBJECTS * 70
    raw = _git_bounded_stdout(root, "rev-list", "--objects", "--no-object-names", created,
                              extra_env=extra_env, limit=limit)
    if _reachability_metadata(root) != snapshot["reachability_metadata"]:
        raise ValidationError("Reachability-altering Git metadata changed during closure proof")
    object_format = snapshot["object_format"]
    length = 40 if object_format == "sha1" else 64
    oids = []
    seen = set()
    for line in raw.splitlines():
        try:
            oid = line.decode("ascii")
        except UnicodeError as exc:
            raise ValidationError("Replacement graph contains a non-ASCII object identity") from exc
        if not re.fullmatch(rf"[0-9a-f]{{{length}}}", oid) or oid in seen:
            raise ValidationError("Replacement graph object inventory is invalid")
        seen.add(oid)
        oids.append(oid)
    if created not in seen or not oids or len(oids) > MAX_REWRITE_PROOF_OBJECTS:
        raise ValidationError("Replacement graph object inventory is incomplete or over budget")
    snapshot_objects = set(snapshot["objects"])
    record_by_oid = {record["oid"]: record for record in records}
    installed = set(record_by_oid)
    if any(oid not in snapshot_objects and oid not in installed for oid in oids):
        raise ValidationError("Replacement graph contains an object without locked provenance")
    evidence = []
    total = 0
    for oid in oids:
        if oid in snapshot_objects:
            item = _snapshot_object_evidence(root, snapshot, oid, extra_env)
        else:
            record = record_by_oid[oid]
            raw_object = record["raw"]
            item = {"oid": oid, "kind": record["kind"], "size": len(raw_object),
                    "content_sha256": hashlib.sha256(raw_object).hexdigest(),
                    "loose_identity": None}
            if (_object_digest(record["kind"], raw_object, object_format) != oid or
                    record["kind"] not in {"blob", "tree", "commit"} or
                    len(raw_object) > MAX_REWRITE_PROOF_OBJECT_BYTES):
                raise ValidationError("Replacement graph object evidence is invalid")
        total += item["size"]
        if total > MAX_REWRITE_PROOF_TOTAL_BYTES:
            raise ValidationError("Replacement graph evidence exceeds the total byte bound")
        evidence.append(item)
    if not evidence:
        raise ValidationError("Replacement graph lacks complete closure evidence")
    return tuple(evidence)


def _snapshot_closure_matches(root, snapshot, evidence):
    total = 0
    snapshot_objects = set(snapshot["objects"])
    for expected in evidence:
        try:
            if expected["oid"] in snapshot_objects:
                current = _snapshot_object_evidence(
                    root, snapshot, expected["oid"], expected=expected)
            else:
                current = _git_object_evidence(
                    root, expected["oid"], snapshot["object_format"])
        except ValidationError as exc:
            return False, str(exc)
        total += current["size"]
        if total > MAX_REWRITE_PROOF_TOTAL_BYTES or current != expected:
            return False, "snapshot-present replacement graph object changed"
    return True, "proved"


def _replacement_closure_matches(root, created, snapshot, records, expected):
    """Re-walk and compare the complete post-CAS replacement closure."""
    try:
        current = _replacement_closure_evidence(root, created, snapshot, records, None)
    except ValidationError as exc:
        return False, str(exc)
    if tuple(item["oid"] for item in current) != tuple(item["oid"] for item in expected):
        return False, "replacement graph object inventory changed"
    if current != expected:
        return False, "replacement graph object evidence changed"
    return True, "proved"


def _install_quarantine_objects(root, records, snapshot):
    object_dir = _canonical_object_dir(root, snapshot)
    snapshot_objects = set(snapshot["objects"])
    fanouts = {}
    # The snapshot was taken while the repository-wide rewrite lock was held;
    # it is the only authoritative pre-existence observation.  Any unlocked
    # probe made while the quarantine was prepared would be racy.
    for record in records:
        path = _loose_path(object_dir, record["oid"], snapshot["object_format"])
        record["path"] = path
        record["snapshot_present"] = record["oid"] in snapshot_objects
        record["created_by_operation"] = False
        record["installed_identity"] = None
        key = str(path.parent)
        if key not in fanouts:
            identity = snapshot["fanouts"][path.parent.name]
            fanouts[key] = {"path": path.parent, "snapshot_present": identity is not None,
                            "snapshot_identity": identity, "created_by_operation": False,
                            "installed_identity": None, "ambiguous": False}
        record["fanout"] = fanouts[key]
        if not record["snapshot_present"]:
            try:
                path.lstat()
            except FileNotFoundError:
                pass
            except OSError as exc:
                raise ValidationError("New object path snapshot could not be proved") from exc
            else:
                raise ValidationError("New object has an ambiguous pre-install loose path")
    for record in records:
        path = record["path"]
        if record["snapshot_present"]:
            if _git(root, "cat-file", "-e", record["oid"], check=False).returncode:
                raise ValidationError("Snapshot-present object disappeared during installation")
            continue
        try:
            fanout = record["fanout"]
            if not fanout["snapshot_present"] and not fanout["created_by_operation"]:
                try:
                    path.parent.mkdir(mode=0o755, exist_ok=False)
                    fanout["created_by_operation"] = True
                    details = path.parent.lstat()
                    fanout["installed_identity"] = (details.st_dev, details.st_ino)
                except FileExistsError as exc:
                    fanout["ambiguous"] = True
                    raise ValidationError("Loose object fanout appeared after the locked snapshot") from exc
            details = path.parent.lstat()
            expected_fanout = (fanout["installed_identity"] if fanout["created_by_operation"]
                               else fanout["snapshot_identity"])
            if (details.st_dev, details.st_ino) != expected_fanout:
                fanout["ambiguous"] = True
                raise ValidationError("Loose object fanout identity changed after the locked snapshot")
            # Re-run the alias proof after mkdir so a concurrent fanout
            # replacement cannot redirect the operation outside objects/.
            path = _loose_path(object_dir, record["oid"], snapshot["object_format"])
            record["path"] = path
            temporary = path.parent / (".awf-install-" + uuid.uuid4().hex + ".tmp")
            # Keep the staging name writable until it is unlinked.  Windows
            # refuses to unlink a read-only hard-link name; the canonical name
            # is made read-only only after the staging name is gone.
            descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            try:
                with os.fdopen(descriptor, "wb") as handle:
                    handle.write(record["loose_bytes"])
                    handle.flush()
                    os.fsync(handle.fileno())
                if not _loose_object_matches({**record, "path": temporary}, snapshot["object_format"]):
                    raise ValidationError("Quarantine loose object identity changed before installation")
                # A hard link gives an atomic create-if-absent operation.  A
                # destination installed by any concurrent writer makes link()
                # fail, so AWF never claims ownership of that path.
                os.link(temporary, path)
                identity = path.lstat()
                temp_identity = temporary.lstat()
                if ((identity.st_dev, identity.st_ino) != (temp_identity.st_dev, temp_identity.st_ino) or
                        not path.is_file() or path.is_symlink() or
                        getattr(identity, "st_file_attributes", 0) & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0)):
                    raise ValidationError("New object installation identity could not be proved")
                record["created_by_operation"] = True
                record["installed_identity"] = (identity.st_dev, identity.st_ino)
            finally:
                try:
                    temporary.unlink(missing_ok=True)
                except OSError as exc:
                    raise ValidationError("Temporary loose object cleanup failed") from exc
            path.chmod(stat.S_IREAD)
        except FileExistsError as exc:
            raise ValidationError("New object destination changed during atomic installation") from exc
        except OSError as exc:
            raise ValidationError("Atomic replacement object installation failed") from exc
        if (_git(root, "cat-file", "-e", record["oid"], check=False).returncode or
                not _loose_object_matches(record, snapshot["object_format"])):
            raise ValidationError("Replacement object installation did not preserve its identity")


def _claimant_tips(root):
    tips = set(dict(_ref_tips(root)).values())
    for state in _worktree_state(root).values():
        tips.add(state["head"])
        for values in state["pseudos"].values():
            tips.update(values)
    length = 40 if _git(root, "rev-parse", "--show-object-format").stdout.strip() == b"sha1" else 64
    expression = re.compile(rb"(?<![0-9a-f])[0-9a-f]{" + str(length).encode("ascii") + rb"}(?![0-9a-f])")
    for content in _tree_files(_git_common_dir(root) / "logs").values():
        tips.update(value.decode("ascii") for value in expression.findall(content))
    common = _git_common_dir(root) / "worktrees"
    if common.exists():
        for item in common.iterdir():
            for content in _tree_files(item / "logs").values():
                tips.update(value.decode("ascii") for value in expression.findall(content))
    return tips


def _has_claimant(root, oid):
    for tip in _claimant_tips(root):
        if tip == oid:
            return True
        peeled = _git(root, "rev-parse", "--verify", "--quiet", tip + "^{commit}", check=False)
        if peeled.returncode in {1, 128}:
            continue
        if peeled.returncode != 0:
            raise ValidationError("Claimant type lookup failed; cleanup refused")
        if _is_ancestor(root, oid, peeled.stdout.decode("ascii").strip()):
            return True
    return False


def _loose_object_matches(record, object_format, expected_identity=None):
    path = record["path"]
    expected = (record["kind"] + " " + str(len(record["raw"]))).encode("ascii") + b"\0" + record["raw"]
    try:
        before = path.lstat()
        attributes = getattr(before, "st_file_attributes", 0)
        if (not stat.S_ISREG(before.st_mode) or path.is_symlink() or
                attributes & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0)):
            return False
        flags = os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0)
        descriptor = os.open(path, flags)
        with os.fdopen(descriptor, "rb") as handle:
            opened = os.fstat(handle.fileno())
            identity = (opened.st_dev, opened.st_ino)
            if ((before.st_dev, before.st_ino) != identity or
                    expected_identity is not None and identity != expected_identity or
                    opened.st_size > len(expected) * 2 + 1024):
                return False
            compressed = handle.read(len(expected) * 2 + 1025)
        after = path.lstat()
        if ((after.st_dev, after.st_ino) != identity or
                getattr(after, "st_file_attributes", 0) &
                getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0)):
            return False
        inflater = zlib.decompressobj()
        decoded = inflater.decompress(compressed, len(expected) + 1)
        if len(decoded) > len(expected) or inflater.unconsumed_tail:
            return False
        decoded += inflater.flush(len(expected) + 1 - len(decoded))
    except (OSError, zlib.error):
        return False
    algorithm = hashlib.sha1 if object_format == "sha1" else hashlib.sha256
    return (inflater.eof and not inflater.unused_data and not inflater.unconsumed_tail and
            decoded == expected and algorithm(expected).hexdigest() == record["oid"])


def _cleanup_new_objects(root, records, snapshot):
    _canonical_object_dir(root, snapshot)
    retained = [record for record in records
                if not record.get("snapshot_present", record["oid"] in set(snapshot["objects"]))
                and record.get("path") is not None and record["path"].exists()]
    for record in retained:
        path = record["path"]
        attributes = getattr(path.lstat(), "st_file_attributes", 0)
        if (not path.is_file() or path.is_symlink() or
                attributes & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0)):
            raise ValidationError("Replacement object is not a canonical primary loose object")
        if not record.get("created_by_operation"):
            raise ValidationError("Replacement object ownership is ambiguous; cleanup refused")
        identity = path.lstat()
        if (identity.st_dev, identity.st_ino) != record.get("installed_identity"):
            raise ValidationError("Replacement object installation identity changed; cleanup refused")
        if not _loose_object_matches(record, snapshot["object_format"]):
            raise ValidationError("Replacement loose object identity could not be proved")
    fanouts = {}
    for record in records:
        fanout = record.get("fanout")
        if fanout is not None:
            fanouts[str(fanout["path"])] = fanout
    if any(_has_claimant(root, record["oid"]) for record in retained):
        raise ValidationError("A replacement object has a concurrent claimant")
    for fanout in fanouts.values():
        if fanout.get("ambiguous"):
            raise ValidationError("Loose object fanout provenance is ambiguous; recovery required")
        if not fanout.get("created_by_operation"):
            continue
        path = fanout["path"]
        try:
            details = path.lstat()
        except FileNotFoundError:
            continue
        except OSError as exc:
            raise ValidationError("Operation-created fanout identity could not be read") from exc
        try:
            attributes = getattr(details, "st_file_attributes", 0)
            if ((details.st_dev, details.st_ino) != fanout.get("installed_identity") or
                    not path.is_dir() or path.is_symlink() or
                    is_reparse_point(path) or
                    attributes & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0) or
                    path.resolve(strict=True).parent != Path(snapshot["object_dir"])):
                raise ValidationError("Operation-created fanout identity changed; cleanup refused")
            # Directory enumeration and pathname-based rmdir cannot be bound
            # atomically to the identity just validated.  An external writer
            # can replace the fanout between either operation.  No portable
            # primitive available here removes an empty directory by an open
            # identity handle, so retain every operation-created fanout and
            # report recovery required.  This can leave harmless empty
            # namespace residue, but can never delete a replacement directory.
            raise ValidationError(
                "Atomic identity-bound fanout removal is unavailable; operation-created fanout retained")
        except ValidationError:
            raise
        except OSError as exc:
            raise ValidationError("Operation-created empty fanout cleanup failed") from exc
    if retained:
        # Git exposes no transaction that can exclude arbitrary external ref,
        # pseudoref, reflog, or linked-worktree HEAD writers while a loose
        # object is unlinked.  Even a complete census can become stale before
        # unlink.  Retaining the object is the only fail-closed result that
        # guarantees a claimant created at any time cannot lose its object.
        raise ValidationError("Atomic claimant exclusion is unavailable; operation-owned objects retained")


def _restore_rewrite_reflogs(root, snapshot, ref):
    # pathlib/open/replace/unlink pathname operations cannot bind every parent
    # component and the destination identity across Windows junction, reparse,
    # symlink, and directory-swap races.  Restoring or deleting even one
    # reflog through a mutable alias could modify bytes outside the Git common
    # directory.  Refuse before resolving, reading, creating, writing,
    # replacing, or unlinking any destination.  The caller reports the exact
    # retained objects/fanouts and leaves the repository in the named
    # POST_CAS_RECOVERY_REQUIRED state for non-destructive owner recovery.
    raise ValidationError(
        "Automatic reflog restoration is unavailable without identity-bound no-follow replacement and deletion; reflogs retained")


def _recovery_message(code, records, old_head, new_head, detail):
    retained = ",".join(record["oid"] for record in records
                        if not record.get("snapshot_present", False)
                        and record.get("path") is not None and record["path"].exists())
    fanouts = {}
    ambiguous = {}
    for record in records:
        state = record.get("fanout")
        if state is None:
            continue
        try:
            details = state["path"].lstat()
            evidence = f"{state['path'].name}@{details.st_dev}:{details.st_ino}"
        except FileNotFoundError:
            continue
        except OSError:
            evidence = state["path"].name + "@unresolved"
        if state.get("created_by_operation"):
            fanouts[str(state["path"])] = evidence
        elif state.get("ambiguous"):
            ambiguous[str(state["path"])] = evidence
    command = (("git cat-file -t " + retained.split(",")[0] + " && ") if retained else "") + "git fsck --full --no-reflogs"
    recovery_steps = ""
    if code.startswith("POST_CAS_STALE_TIP_"):
        recovery_steps = ("; recovery_steps=verify the target branch equals old_head; inspect and clear "
                          "the named stale tip only if disposable; run the non-destructive recovery "
                          "check; re-run publication-rewrite")
    return (f"{code}: old_head={old_head}; new_head={new_head}; retained_objects={retained or 'none'}; "
            f"retained_fanouts={','.join(fanouts.values()) or 'none'}; "
            f"ambiguous_fanouts={','.join(ambiguous.values()) or 'none'}; "
            f"detail={detail}; non_destructive_recovery={command}{recovery_steps}")


def _failure_state_matches(root, snapshot):
    return _rewrite_snapshot(root) == snapshot


def _expected_post_cas_fanouts(snapshot, records):
    expected = dict(snapshot["fanouts"])
    object_dir = Path(snapshot["object_dir"])
    for record in records:
        oid = record.get("oid", "")
        prefix = oid[:2]
        state = record.get("fanout")
        if prefix not in expected or state is None or state.get("ambiguous"):
            raise ValidationError("Installed loose object fanout provenance is ambiguous")
        canonical = object_dir / prefix
        if os.path.normcase(str(Path(state.get("path", "")))) != os.path.normcase(str(canonical)):
            raise ValidationError("Installed loose object fanout path is not canonical")
        locked_identity = snapshot["fanouts"][prefix]
        if (state.get("snapshot_identity") != locked_identity or
                bool(state.get("snapshot_present")) != (locked_identity is not None)):
            raise ValidationError("Installed loose object fanout disagrees with the locked snapshot")
        if state.get("created_by_operation"):
            installed = state.get("installed_identity")
            if locked_identity is not None or installed is None:
                raise ValidationError("Operation-created fanout provenance is inconsistent")
            if expected[prefix] not in {None, installed}:
                raise ValidationError("Operation-created fanout identities disagree")
            expected[prefix] = installed
        elif locked_identity is None and not record.get("snapshot_present"):
            raise ValidationError("New loose object lacks an operation-created fanout")
    return expected


def _post_cas_proof(root, snapshot, ref, created, old_commits, records, closure_evidence):
    current = _rewrite_snapshot(root)
    claimant = _old_commit_claimant(root, current, ref, old_commits)
    if claimant is not None:
        return False, "STALE_TIP: " + _stale_tip_detail(claimant)
    expected_refs = dict(snapshot["refs"])
    expected_refs[ref] = created
    if current["refs"] != expected_refs:
        return False, "ref census changed"
    for path, before in snapshot["worktrees"].items():
        after = current["worktrees"].get(path)
        if (after is None or after["symbolic"] != before["symbolic"] or
                after["status"] != before["status"] or
                after["pseudo_files"] != before["pseudo_files"]):
            return False, "worktree census changed"
        expected_head = created if before["symbolic"] == ref else before["head"]
        if after["head"] != expected_head or after["pseudos"] != before["pseudos"]:
            return False, "worktree or pseudoref changed"
    if set(current["worktrees"]) != set(snapshot["worktrees"]):
        return False, "worktree set changed"
    allowed_logs = {"HEAD", ref}
    for key in set(current["logs"]) | set(snapshot["logs"]):
        if key not in allowed_logs and current["logs"].get(key) != snapshot["logs"].get(key):
            return False, "unexpected reflog changed"
    for key in ("indexes", "alternate", "object_format", "reachability_metadata",
                "object_dir", "object_identity"):
        if current[key] != snapshot[key]:
            return False, key + " changed"
    try:
        expected_fanouts = _expected_post_cas_fanouts(snapshot, records)
    except ValidationError as exc:
        return False, str(exc)
    if current["fanouts"] != expected_fanouts:
        return False, "loose object fanout identity map changed"
    expected_objects = set(snapshot["objects"]) | {record["oid"] for record in records}
    if set(current["objects"]) != expected_objects:
        return False, "object inventory changed"
    object_dir = Path(snapshot["object_dir"])
    for record in records:
        if not record.get("created_by_operation"):
            continue
        try:
            canonical = _loose_path(object_dir, record["oid"], snapshot["object_format"])
            if (os.path.normcase(str(Path(record.get("path", "")))) !=
                    os.path.normcase(str(canonical))):
                return False, "installed loose object path is not canonical"
            state = record["fanout"]
            parent = canonical.parent.lstat()
            expected_parent = (state.get("installed_identity") if state.get("created_by_operation")
                               else state.get("snapshot_identity"))
            if ((parent.st_dev, parent.st_ino) != expected_parent or
                    not _loose_object_matches(record, snapshot["object_format"],
                                              record.get("installed_identity"))):
                return False, "installed loose object identity or content changed"
            parent_after = canonical.parent.lstat()
            if (parent_after.st_dev, parent_after.st_ino) != expected_parent:
                return False, "installed loose object fanout changed during proof"
        except (OSError, KeyError, TypeError, ValueError, ValidationError):
            return False, "installed loose object identity could not be proved"
    closure_proved, closure_detail = _replacement_closure_matches(
        root, created, snapshot, records, closure_evidence)
    if not closure_proved:
        return False, closure_detail
    return True, "proved"


def _local_remote_has_ref(root, url, ref):
    """Sandbox-safe fallback after ls-remote was attempted for a local bare remote."""
    if re.match(r"^[A-Za-z][A-Za-z0-9+.-]*://", url) and not url.lower().startswith("file://"):
        return None
    value = url[7:] if url.lower().startswith("file://") else url
    path = Path(value)
    if not path.is_absolute():
        path = Path(root) / path
    path = path.resolve()
    probe = _git(root, "--git-dir=" + str(path), "rev-parse", "--is-bare-repository", check=False)
    if probe.returncode or probe.stdout.strip() != b"true":
        return None
    present = _git(root, "--git-dir=" + str(path), "show-ref", "--verify", "--quiet", ref, check=False)
    if present.returncode not in {0, 1}:
        return None
    return present.returncode == 0


def _remote_urls(root, remote):
    """Return every distinct fetch and push endpoint configured for a remote."""
    values = set()
    for arguments in (("--all", remote), ("--push", "--all", remote)):
        try:
            output = _git_bounded_stdout(
                root, "remote", "get-url", *arguments,
                limit=MAX_REMOTE_READBACK_BYTES)
            values.update(line.decode("utf-8", "strict")
                          for line in output.splitlines() if line)
        except (UnicodeDecodeError, ValidationError) as exc:
            raise ValidationError(
                "REMOTE_READBACK_INVALID: remote URL inventory could not be verified") from exc
    if not values:
        raise ValidationError(
            "REMOTE_READBACK_INVALID: remote URL inventory is empty")
    return sorted(values)


def _remote_ref_readback(root, url, ref):
    """Bound and validate the exact remote carrier for one frozen branch ref."""
    try:
        validate_ref_locator(ref, "Remote branch ref")
        output = _git_bounded_stdout(
            root, "-c", "protocol.file.allow=always", "ls-remote", "--heads",
            url, ref, limit=MAX_REMOTE_READBACK_BYTES, timeout=60)
        text = output.decode("ascii", "strict")
        lines = text.splitlines()
        if len(lines) > 1:
            raise ValidationError("remote returned more than one exact ref")
        if not lines:
            return False
        matched = re.fullmatch(r"([0-9a-f]{40}|[0-9a-f]{64})\t(.+)", lines[0])
        if matched is None or matched.group(2) != ref:
            raise ValidationError("remote returned a malformed or mismatched ref carrier")
        return True
    except (UnicodeDecodeError, ValidationError) as exc:
        raise ValidationError(
            "REMOTE_READBACK_INVALID: exact remote branch readback failed") from exc


def _writer_emitted_rewrite_message(message):
    """Require the exact non-mechanical message shape emitted for a Codex run."""
    reason = ("REWRITE_MESSAGE_INVALID: Rewrite message must be produced by "
              "the Writer emitter with a valid Codex run id")
    try:
        text = message.decode("utf-8")
        text = validate_commit_message(text)
        trailer = parse_writer_trailer(text)
        if trailer is None or trailer["kind"] != "codex":
            raise ValidationError(reason)
        suffix = "\n\n" + trailer["trailer"]
        if not text.endswith(suffix):
            raise ValidationError(reason)
        body = text[:-len(suffix)]
        emitted = writer_commit_message(body, codex_run_id=trailer["identity"])
        if emitted != text:
            raise ValidationError(reason)
    except (UnicodeDecodeError, ValidationError) as exc:
        raise ValidationError(reason + ": " + str(exc)) from exc
    return emitted.encode("utf-8")


def rewrite_unpublished(root, base, branch, commits, message_file, *, mapping_path=None, config_path=None):
    """Atomically squash one unpublished branch after scanning the replacement history."""
    root = Path(root).resolve()
    if type(commits) is not int or commits != 1:
        raise ValidationError(
            "REWRITE_ARGUMENT_INVALID: Only --commits 1 (the integer) is supported")
    try:
        if not isinstance(branch, str):
            raise ValidationError("branch must be text")
        validate_ref_locator("refs/heads/" + branch, "Rewrite branch")
        validate_ref_locator(base, "Rewrite base")
    except ValidationError as exc:
        raise ValidationError(
            "REWRITE_REF_INVALID: rewrite branch/base is not a safe frozen ref or OID: "
            + str(exc)) from exc
    commit_identity = _repository_commit_identity(root)
    ref = "refs/heads/" + branch
    old_head = _git(root, "rev-parse", "--verify", ref + "^{commit}").stdout.decode("ascii").strip()
    if _git(root, "symbolic-ref", "-q", "HEAD").stdout.decode("utf-8").strip() != ref:
        raise ValidationError("Rewrite requires the named branch to be checked out")
    if _git(root, "rev-parse", "HEAD").stdout.decode("ascii").strip() != old_head:
        raise ValidationError("Checked-out HEAD differs from the named branch")
    if _git(root, "status", "--porcelain=v1", "-z", "--untracked-files=all").stdout:
        raise ValidationError("Rewrite requires a clean working tree and index")
    _reachability_metadata(root)
    base_sha = _git(root, "rev-parse", "--verify", base + "^{commit}").stdout.decode("ascii").strip()
    if not _is_ancestor(root, base_sha, old_head):
        raise ValidationError("Rewrite base must be an ancestor of the branch")
    old_commits = [line.decode("ascii") for line in _git(root, "rev-list", base_sha + ".." + old_head).stdout.splitlines()]
    if not old_commits:
        raise ValidationError("Rewrite range contains no commits")
    upstream = _git(root, "for-each-ref", "--format=%(upstream)", ref).stdout.decode("utf-8").strip()
    if upstream:
        raise ValidationError("Published-history rewrite refused: branch has an upstream; owner decision is out of scope")
    try:
        remote_output = _git_bounded_stdout(
            root, "remote", limit=MAX_REMOTE_READBACK_BYTES)
        remotes = [line.decode("utf-8", "strict")
                   for line in remote_output.splitlines()]
    except (UnicodeDecodeError, ValidationError) as exc:
        raise ValidationError(
            "REMOTE_READBACK_INVALID: remote inventory could not be verified") from exc
    for remote in remotes:
        for url in _remote_urls(root, remote):
            if _remote_ref_readback(root, url, ref):
                raise ValidationError("Published-history rewrite refused: branch exists on a configured remote URL; owner decision is out of scope")
    claimant = _old_commit_claimant(
        root, _rewrite_reachability_state(root), ref, old_commits)
    if claimant is not None:
        raise ValidationError("PRE_CAS_STALE_TIP: " + _stale_tip_detail(claimant))
    try:
        message = _bounded_regular_file(
            message_file, MAX_REWRITE_MESSAGE_BYTES, "Rewrite message")
    except ValidationError as exc:
        raise ValidationError("REWRITE_MESSAGE_INVALID: " + str(exc)) from exc
    if not message or b"\0" in message:
        raise ValidationError(
            "REWRITE_MESSAGE_INVALID: Rewrite message file must contain a non-NUL commit message")
    try:
        message.decode("utf-8", "strict")
    except UnicodeDecodeError as exc:
        raise ValidationError(
            "REWRITE_MESSAGE_INVALID: Rewrite message file must be strict UTF-8") from exc
    message = _writer_emitted_rewrite_message(message)
    old_tree = _git(root, "rev-parse", old_head + "^{tree}").stdout.decode("ascii").strip()
    verify_publisher_tree(root, old_tree)
    with tempfile.TemporaryDirectory(prefix="awf-publication-rewrite-") as temporary:
        temp_objects = Path(temporary) / "objects"
        temp_objects.mkdir()
        object_dir = Path(_git(root, "rev-parse", "--path-format=absolute", "--git-path", "objects").stdout.decode("utf-8").strip())
        alternate = str(object_dir)
        extra = {"GIT_OBJECT_DIRECTORY": str(temp_objects),
                 "GIT_ALTERNATE_OBJECT_DIRECTORIES": alternate, **commit_identity}
        created = _git(root, "commit-tree", old_tree, "-p", base_sha, input_bytes=message, extra_env=extra).stdout.decode("ascii").strip()
        replacement_tree = _git(root, "rev-parse", created + "^{tree}", extra_env=extra).stdout.decode("ascii").strip()
        if replacement_tree != old_tree:
            raise ValidationError("Replacement commit tree differs from the original HEAD tree")
        scan = scan_repository(root, base_sha, created, mapping_path=mapping_path, config_path=config_path, extra_env=extra)
        if scan["status"] != "PASS":
            raise ValidationError("Replacement history failed publication scan; branch was not changed")
        if len(_git(root, "rev-list", base_sha + ".." + created, extra_env=extra).stdout.splitlines()) != 1:
            raise ValidationError("Replacement history does not contain exactly one commit")
        object_format = _git(root, "rev-parse", "--show-object-format").stdout.decode("ascii").strip()
        if object_format not in {"sha1", "sha256"}:
            raise ValidationError("Unsupported Git object format")
        records = _quarantine_objects(root, temp_objects, extra, object_format)
        if created not in {record["oid"] for record in records}:
            raise ValidationError("Replacement commit is absent from the quarantine inventory")
        with _RewriteLock(root):
            snapshot = _rewrite_snapshot(root)
            if snapshot["refs"].get(ref) != old_head:
                raise ValidationError("Target ref changed before installation; rewrite refused without changes")
            claimant = _old_commit_claimant(root, snapshot, ref, old_commits)
            if claimant is not None:
                raise ValidationError("PRE_CAS_STALE_TIP: " + _stale_tip_detail(claimant))
            closure_evidence = _replacement_closure_evidence(
                root, created, snapshot, records, extra)
            try:
                _install_quarantine_objects(root, records, snapshot)
            except ValidationError as install_error:
                try:
                    current = _rewrite_snapshot(root)
                    if any(current[key] != snapshot[key] for key in snapshot
                           if key not in {"objects", "fanouts"}):
                        raise ValidationError("repository state changed during installation failure")
                    _cleanup_new_objects(root, records, snapshot)
                    if not _failure_state_matches(root, snapshot):
                        raise ValidationError("repository snapshot was not restored")
                except ValidationError as recovery_error:
                    raise ValidationError(_recovery_message(
                        "PRE_CAS_RECOVERY_REQUIRED", records, old_head, created,
                        str(install_error) + "; recovery: " + str(recovery_error))) from recovery_error
                raise ValidationError(_recovery_message(
                    "PRE_CAS_FAILED_RECOVERED", records, old_head, created,
                    str(install_error) + "; exact pre-operation snapshot restored")) from install_error
            try:
                update = _git(root, "update-ref", ref, created, old_head, check=False)
            except Exception as update_error:
                # update-ref can apply its CAS before the process/transport
                # reports an error. Reconcile the exact target ref before
                # deciding whether cleanup is safe; never replace a value we
                # did not create.
                detail = ("initial CAS invocation raised " + type(update_error).__name__ +
                          ": " + (str(update_error) or "no detail"))
                try:
                    current = _rewrite_snapshot(root)
                    actual = current["refs"].get(ref)
                    if actual == created:
                        try:
                            rollback = _git(root, "update-ref", ref, old_head, created, check=False)
                        except Exception as rollback_error:
                            raise ValidationError(
                                "exact-CAS rollback invocation failed: " + type(rollback_error).__name__ +
                                ": " + (str(rollback_error) or "no detail")) from rollback_error
                        if rollback.returncode:
                            raise ValidationError("exact-CAS rollback failed")
                        _restore_rewrite_reflogs(root, snapshot, ref)
                    elif actual != old_head:
                        raise ValidationError(
                            "target ref is neither the original nor operation-created head; concurrent value preserved")
                    current = _rewrite_snapshot(root)
                    if any(current[key] != snapshot[key] for key in snapshot
                           if key not in {"objects", "fanouts"}):
                        raise ValidationError("repository state changed during indeterminate CAS recovery")
                    _cleanup_new_objects(root, records, snapshot)
                    if not _failure_state_matches(root, snapshot):
                        raise ValidationError("repository snapshot was not restored")
                except Exception as recovery_error:
                    raise ValidationError(_recovery_message(
                        "CAS_INDETERMINATE_RECOVERY_REQUIRED", records, old_head, created,
                        detail + "; recovery: " + type(recovery_error).__name__ + ": " +
                        (str(recovery_error) or "no detail"))) from recovery_error
                raise ValidationError(_recovery_message(
                    "CAS_INDETERMINATE_RECOVERED", records, old_head, created,
                    detail + "; exact pre-operation snapshot restored")) from update_error
            if update.returncode:
                try:
                    current = _rewrite_snapshot(root)
                    if any(current[key] != snapshot[key] for key in snapshot
                           if key not in {"objects", "fanouts"}):
                        raise ValidationError("repository state changed during failed CAS")
                    _cleanup_new_objects(root, records, snapshot)
                    if not _failure_state_matches(root, snapshot):
                        raise ValidationError("repository snapshot was not restored")
                except ValidationError as exc:
                    raise ValidationError(_recovery_message(
                        "CAS_FAILED_RECOVERY_REQUIRED", records, old_head, created, str(exc))) from exc
                raise ValidationError(_recovery_message(
                    "CAS_FAILED_RECOVERED", records, old_head, created, "exact pre-operation snapshot restored"))
            try:
                proved, detail = _post_cas_proof(
                    root, snapshot, ref, created, old_commits, records, closure_evidence)
            except Exception as proof_error:
                # The target ref has already moved.  Snapshot, alias, identity,
                # permission, and reachability failures are proof failures, not
                # an exit around exact-CAS rollback.  Catch ordinary exceptions
                # only; process-control BaseException values still propagate.
                proved = False
                detail = ("post-CAS proof exception " + type(proof_error).__name__ +
                          ": " + (str(proof_error) or "no detail")).replace("\r", " ").replace("\n", " ")
            if not proved:
                stale_tip = detail.startswith("STALE_TIP: ")
                recovery_code = ("POST_CAS_STALE_TIP_RECOVERY_REQUIRED" if stale_tip
                                 else "POST_CAS_RECOVERY_REQUIRED")
                recovered_code = ("POST_CAS_STALE_TIP_PROOF_FAILED_RECOVERED" if stale_tip
                                  else "POST_CAS_PROOF_FAILED_RECOVERED")
                try:
                    rollback = _git(root, "update-ref", ref, old_head, created, check=False)
                except Exception as rollback_error:
                    rollback_detail = ("exact-CAS rollback invocation failed after " + detail +
                                       "; rollback exception " + type(rollback_error).__name__ +
                                       ": " + (str(rollback_error) or "no detail"))
                    raise ValidationError(_recovery_message(
                        recovery_code, records, old_head, created,
                        rollback_detail.replace("\r", " ").replace("\n", " "))) from rollback_error
                if rollback.returncode:
                    raise ValidationError(_recovery_message(
                        recovery_code, records, old_head, created,
                        "exact-CAS rollback failed after " + detail))
                try:
                    _restore_rewrite_reflogs(root, snapshot, ref)
                    current = _rewrite_snapshot(root)
                    if any(current[key] != snapshot[key] for key in snapshot
                           if key not in {"objects", "fanouts"}):
                        raise ValidationError("repository state changed during post-CAS recovery")
                    _cleanup_new_objects(root, records, snapshot)
                    if not _failure_state_matches(root, snapshot):
                        raise ValidationError("repository snapshot was not restored")
                except Exception as exc:
                    raise ValidationError(_recovery_message(
                        recovery_code, records, old_head, created,
                        ("after " + detail + "; recovery exception " + type(exc).__name__ +
                         ": " + (str(exc) or "no detail")).replace("\r", " ").replace("\n", " "))) from exc
                raise ValidationError(_recovery_message(
                    recovered_code, records, old_head, created,
                    "exact-CAS rollback restored the pre-operation snapshot after " + detail))
    return {"status": "PASS", "branch": branch, "base_sha": base_sha, "old_head": old_head,
            "head_sha": created, "head_tree": old_tree, "commits": 1, "publication_scan": scan,
            "old_commits_reachable_from_branches_or_tags": False,
            "old_commits_reachable_from_local_or_remote_tracking_refs": False,
            "remote_branch_absent": True,
            "remote_push_branch_absent": True,
            "reflog_notice": "The old commit can remain in local reflogs. Failure recovery retains operation-created objects because Git cannot atomically exclude external claimants during loose-object cleanup.",
            "execution_authority": False}
