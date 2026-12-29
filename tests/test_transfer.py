import gzip
import io
import tempfile
from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING, cast
from unittest.mock import Mock

import pytest
from django.core.files.base import ContentFile, File
from django.core.files.uploadedfile import TemporaryUploadedFile
from typing_extensions import override

from django_capo_s3.storage import S3Storage
from django_capo_s3.transfer import ObjectMeta, S3Uploader

if TYPE_CHECKING:
    from capo_s3 import S3Client

PART = 5 * 1024 * 1024  # S3's minimum part size
PAYLOAD = b"1" * PART + b"2" * PART + b"3" * 2048  # distinct parts, so a wrong order would corrupt the round-trip


class _BoomError(Exception):
    pass


def test_uploader_aborts_when_a_part_fails():
    client = Mock()
    client.create_multipart_upload.return_value = {"upload_id": "u1"}
    client.upload_part.side_effect = _BoomError

    uploader = S3Uploader(cast("S3Client", client), threshold=1, chunk_size=5 * 1024 * 1024)
    with pytest.raises(_BoomError):
        uploader.upload("bucket", "key", content=ContentFile(b"x" * 10), size=10, meta=ObjectMeta())

    client.abort_multipart_upload.assert_called_once()


def _uploaded_file(_path: Path) -> File:
    uploaded = TemporaryUploadedFile("big.bin", "application/octet-stream", len(PAYLOAD), None)
    uploaded.write(PAYLOAD)  # left unflushed, as an upload handler does
    return uploaded


def _open_file(path: Path) -> File:
    path.write_bytes(PAYLOAD)
    return File(path.open("rb"))


def _file_replaced_after_opening(path: Path) -> File:
    opened = _open_file(path)
    path.unlink()
    path.write_bytes(b"x" * len(PAYLOAD))
    return opened


def _file_deleted_after_opening(path: Path) -> File:
    opened = _open_file(path)
    path.unlink()
    return opened


def _gzip_file(path: Path) -> File:
    path.write_bytes(gzip.compress(PAYLOAD, compresslevel=1))
    opened = File(gzip.open(path))  # noqa: SIM115  # the test closes it through the File
    opened.size = len(PAYLOAD)
    return opened


def _buffered_gzip_file(path: Path) -> File:
    path.write_bytes(gzip.compress(PAYLOAD, compresslevel=1))
    opened = File(io.BufferedReader(gzip.open(path)))  # noqa: SIM115  # the test closes it through the File
    opened.size = len(PAYLOAD)
    return opened


class _DecodingFile(File):
    @override
    def read(self, size: int = -1) -> bytes:
        return self.file.read(size).translate(bytes(255 - i for i in range(256)))


def _file_that_decodes_on_read(path: Path) -> File:
    path.write_bytes(PAYLOAD.translate(bytes(255 - i for i in range(256))))
    return _DecodingFile(path.open("rb"))


@pytest.mark.timeout(20)  # each case moves 10 MiB both ways
@pytest.mark.parametrize(
    "make_content",
    [
        pytest.param(_uploaded_file, id="an-upload-django-spooled-to-disk"),
        pytest.param(_open_file, id="an-open-file"),
        pytest.param(_file_replaced_after_opening, id="a-file-whose-path-now-names-another"),
        pytest.param(_file_deleted_after_opening, id="a-file-deleted-while-open"),
        pytest.param(_gzip_file, id="a-file-that-decompresses-on-read"),
        pytest.param(_buffered_gzip_file, id="a-buffer-over-a-file-that-decompresses-on-read"),
        pytest.param(_file_that_decodes_on_read, id="a-file-subclass-that-decodes-on-read"),
        pytest.param(lambda _path: ContentFile(PAYLOAD), id="in-memory-content"),
    ],
)
def test_when_a_file_is_sent_in_parts_then_what_it_reads_as_is_stored(
    storage_factory: Callable[..., S3Storage],
    s3_client: "S3Client",
    tmp_path: Path,
    make_content: Callable[[Path], File],
):
    storage = storage_factory(multipart_threshold=PART, multipart_chunksize=PART)

    with make_content(tmp_path / "source") as content:
        storage.save("big.bin", content)

    assert s3_client.head_object(storage.bucket, "big.bin")["e_tag"].strip('"').endswith("-3")
    assert storage.read_bytes("big.bin") == PAYLOAD


@pytest.mark.parametrize(
    "make_content",
    [
        pytest.param(_uploaded_file, id="an-upload-django-spooled-to-disk"),
        pytest.param(_open_file, id="an-open-file"),
    ],
)
def test_when_a_file_is_already_on_disk_then_it_is_sent_without_a_temporary_copy(
    storage_factory: Callable[..., S3Storage],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    make_content: Callable[[Path], File],
):
    storage = storage_factory(multipart_threshold=PART, multipart_chunksize=PART)

    with make_content(tmp_path / "source") as content:
        monkeypatch.setattr(tempfile, "tempdir", str(tmp_path / "missing"))  # any temporary copy would fail
        storage.save("big.bin", content)

    assert storage.size("big.bin") == len(PAYLOAD)


@pytest.mark.limit_memory("16 MB")
@pytest.mark.timeout(20)  # moves 40 MiB under memray
def test_when_a_large_file_is_sent_in_parts_then_only_the_parts_in_flight_are_in_memory(
    storage_factory: Callable[..., S3Storage],
    tmp_path: Path,
):
    storage = storage_factory(multipart_threshold=PART, multipart_chunksize=PART, multipart_concurrency=2)
    source = tmp_path / "source"
    with source.open("wb") as target:
        target.truncate(8 * PART)

    with source.open("rb") as opened:
        storage.save("big.bin", File(opened))

    assert storage.size("big.bin") == 8 * PART


def test_when_a_checksum_algorithm_is_configured_then_an_upload_in_parts_completes(
    storage_factory: Callable[..., S3Storage],
):
    storage = storage_factory(
        multipart_threshold=PART, multipart_chunksize=PART, object_parameters={"checksum_algorithm": "SHA256"}
    )

    storage.save("big.bin", ContentFile(PAYLOAD))

    assert storage.size("big.bin") == len(PAYLOAD)


def test_when_everything_goes_in_parts_then_an_empty_file_is_still_stored(storage_factory: Callable[..., S3Storage]):
    storage = storage_factory(multipart_threshold=0)

    storage.save("empty.bin", ContentFile(b""))

    assert storage.size("empty.bin") == 0
