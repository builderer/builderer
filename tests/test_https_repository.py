"""Tests for https_repository.

The URL-name parsing tests are pure (urllib.parse only -- no sockets). The
download/checksum tests drive the real do_pre_build logic with the underlying
network API (urllib.request.urlopen) mocked, so no network access ever happens;
a temporary directory is used only as a scratch sink for the unavoidable
archive I/O.
"""

import hashlib
import io
import shutil
import tarfile
import tempfile
import unittest
import urllib.request
import zipfile
from pathlib import Path
from textwrap import dedent
from unittest import mock

from builderer.details.targets.https_repository import (
    _archive_name_from_url,
    HttpsRepository,
)


def _targz_bytes():
    """A .tar.gz holding a single top-level directory with one file."""
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        data = b"hello"
        info = tarfile.TarInfo(name="pkgroot/file.txt")
        info.size = len(data)
        tar.addfile(info, io.BytesIO(data))
    return buf.getvalue()


def _zip_bytes(entries):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, mode="w") as zf:
        for name, data in entries.items():
            zf.writestr(name, data)
    return buf.getvalue()


def _tarbz2_bytes():
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:bz2") as tar:
        data = b"bzip"
        info = tarfile.TarInfo(name="pkgroot/file.txt")
        info.size = len(data)
        tar.addfile(info, io.BytesIO(data))
    return buf.getvalue()


def _repo(sha256, sandbox_root, patches=[], url="https://example.com/pkg.tar.gz"):
    repo = HttpsRepository(
        url=url,
        sha256=sha256,
        name="dep",
        workspace_root="pkg",
        patches=patches,
    )
    repo.sandbox_root = str(sandbox_root)
    return repo


class TestArchiveNameFromUrl(unittest.TestCase):
    def test_archive_name_from_url_uses_path_basename(self):
        self.assertEqual(
            _archive_name_from_url("https://example.com/a/file.zip?token=abc"),
            "file.zip",
        )

    def test_archive_name_from_url_falls_back_when_no_filename(self):
        self.assertEqual(_archive_name_from_url("https://example.com/"), "archive")


class TestHttpsRepositoryPreBuild(unittest.TestCase):
    def test_do_pre_build_extracts_when_checksum_matches(self):
        archive = _targz_bytes()
        with tempfile.TemporaryDirectory() as scratch:
            sandbox = Path(scratch) / "sb"
            with mock.patch.object(
                urllib.request, "urlopen", lambda request: io.BytesIO(archive)
            ):
                repo = _repo(hashlib.sha256(archive).hexdigest(), sandbox)
                repo.do_pre_build()
            # single-dir archive is unwrapped, so the file lands directly in
            # the sandbox
            self.assertEqual((sandbox / "file.txt").read_text(), "hello")

    def test_do_pre_build_rejects_checksum_mismatch(self):
        archive = _targz_bytes()
        with tempfile.TemporaryDirectory() as scratch:
            sandbox = Path(scratch) / "sb"
            with mock.patch.object(
                urllib.request, "urlopen", lambda request: io.BytesIO(archive)
            ):
                repo = _repo("00" * 32, sandbox)
                with self.assertRaisesRegex(
                    RuntimeError, "checksum verification failed"
                ):
                    repo.do_pre_build()
            # nothing is left behind on failure
            self.assertFalse(sandbox.exists())

    def test_do_pre_build_patches_extracted_root(self):
        archive = _targz_bytes()
        with tempfile.TemporaryDirectory() as scratch:
            sandbox = Path(scratch) / "sb"
            patch = Path(scratch) / "fix.patch"
            patch.write_text(dedent("""\
                --- a/file.txt
                +++ b/file.txt
                @@ -1 +1 @@
                -hello
                \\ No newline at end of file
                +hello patched
                """))
            with mock.patch.object(
                urllib.request, "urlopen", lambda request: io.BytesIO(archive)
            ):
                repo = _repo(hashlib.sha256(archive).hexdigest(), sandbox, [str(patch)])
                repo.do_pre_build()
            # patch paths are relative to the unwrapped archive root
            self.assertEqual((sandbox / "file.txt").read_text(), "hello patched\n")

    def test_do_pre_build_extracts_nupkg_without_mutating_shutil(self):
        formats_before = shutil.get_unpack_formats()
        archive = _zip_bytes(
            {
                "[Content_Types].xml": b"<Types/>",
                "build/native/include/d3d12.h": b"#define D3D12_SDK_VERSION 620\n",
                "build/native/bin/x64/D3D12Core.dll": b"MZ",
            }
        )
        for url in [
            "https://example.com/microsoft.direct3d.d3d12.1.620.2.nupkg",
            "https://example.com/PACKAGE.NUPKG",
            "https://example.com/lib-1.0-py3-none-any.whl",
        ]:
            with self.subTest(url=url):
                with tempfile.TemporaryDirectory() as scratch:
                    sandbox = Path(scratch) / "sb"
                    with mock.patch.object(
                        urllib.request, "urlopen", lambda request: io.BytesIO(archive)
                    ):
                        repo = _repo(
                            hashlib.sha256(archive).hexdigest(), sandbox, url=url
                        )
                        repo.do_pre_build()
                    self.assertEqual(
                        (sandbox / "build/native/include/d3d12.h").read_text(),
                        "#define D3D12_SDK_VERSION 620\n",
                    )
                    self.assertEqual(
                        (sandbox / "build/native/bin/x64/D3D12Core.dll").read_bytes(),
                        b"MZ",
                    )
        self.assertEqual(shutil.get_unpack_formats(), formats_before)

    def test_do_pre_build_extracts_tbz_archive(self):
        archive = _tarbz2_bytes()
        with tempfile.TemporaryDirectory() as scratch:
            sandbox = Path(scratch) / "sb"
            with mock.patch.object(
                urllib.request, "urlopen", lambda request: io.BytesIO(archive)
            ):
                repo = _repo(
                    hashlib.sha256(archive).hexdigest(),
                    sandbox,
                    url="https://example.com/pkg.tbz",
                )
                repo.do_pre_build()
            self.assertEqual((sandbox / "file.txt").read_text(), "bzip")
