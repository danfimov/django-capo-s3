import gzip
import io
from collections.abc import Callable
from pathlib import Path
from typing import IO

import pytest
from capo_s3.errors import UnknownServiceError
from django.core.files.base import ContentFile
from typing_extensions import Buffer, override

from django_capo_s3.storage import S3Storage
from django_capo_s3.testing import FakeS3

RANGE = 1024 * 1024


@pytest.mark.parametrize(
    "size",
    [
        pytest.param(0, id="empty"),
        pytest.param(10, id="smaller-than-a-range"),
        pytest.param(RANGE, id="exactly-one-range"),
        pytest.param(3 * RANGE + 7, id="several-ranges"),
    ],
)
def test_when_a_file_is_read_in_ranges_then_its_content_is_intact(storage_factory: Callable[..., S3Storage], size: int):
    storage = storage_factory(download_concurrency=3, multipart_chunksize=RANGE, max_memory_size=2 * RANGE)
    # Every 4 bytes differ, so a misplaced range would show.
    body = b"".join(index.to_bytes(4, "big") for index in range(size // 4 + 1))[:size]
    storage.save("big.bin", ContentFile(body))

    with storage.open("big.bin") as handle:
        assert handle.read() == body


def test_when_the_target_already_holds_data_then_the_object_is_written_after_it(
    storage_factory: Callable[..., S3Storage],
):
    storage = storage_factory(download_concurrency=3, multipart_chunksize=RANGE)
    body = b"1" * RANGE + b"2" * RANGE + b"3"
    storage.save("big.bin", ContentFile(body))
    target = io.BytesIO()
    target.write(b"header")

    storage.download_into("big.bin", target)
    target.write(b"footer")

    assert target.getvalue() == b"header" + body + b"footer"


def test_when_a_missing_file_is_read_in_ranges_then_file_not_found_is_raised(storage_factory: Callable[..., S3Storage]):
    with pytest.raises(FileNotFoundError, match=r"missing\.bin"):
        storage_factory(download_concurrency=3).read_bytes("missing.bin")


class _Pipe(io.BytesIO):
    @override
    def seekable(self) -> bool:
        return False


@pytest.mark.parametrize(
    ("options", "target", "expected_requests"),
    [
        pytest.param({"download_concurrency": 3}, io.BytesIO(), 3, id="one-per-range"),
        pytest.param({}, io.BytesIO(), 1, id="one-by-default"),
        pytest.param({"download_concurrency": 3, "gzip": True}, io.BytesIO(), 1, id="one-on-a-gzip-storage"),
        pytest.param({"download_concurrency": 3}, _Pipe(), 1, id="one-into-a-target-that-cannot-seek"),
    ],
)
def test_when_a_file_is_downloaded_then_the_number_of_requests_follows_the_options(
    s3: FakeS3, options: dict[str, object], target: io.BytesIO, expected_requests: int
):
    body = b"1" * RANGE + b"2" * RANGE + b"3"
    s3.put("big.bin", body)

    s3.storage(multipart_chunksize=RANGE, **options).download_into("big.bin", target)

    assert target.getvalue() == body
    assert s3.calls.operations == ["GetObject"] * expected_requests


@pytest.mark.parametrize(
    ("open_target", "read_back", "expected_requests"),
    [
        pytest.param(lambda path: path.open("wb"), Path.read_bytes, 12, id="a-file-in-ranges"),
        pytest.param(lambda path: path.open("w+b"), Path.read_bytes, 12, id="a-read-write-file-in-ranges"),
        pytest.param(lambda path: path.open("ab"), Path.read_bytes, 1, id="a-file-opened-for-appending-in-one-request"),
        pytest.param(
            lambda path: gzip.open(path, "wb"),  # noqa: SIM115  # closed by the test
            lambda path: gzip.decompress(path.read_bytes()),
            1,
            id="a-gzip-file-in-one-request",
        ),
    ],
)
def test_when_a_file_is_downloaded_to_disk_then_its_bytes_are_in_order(
    s3: FakeS3,
    tmp_path: Path,
    open_target: Callable[[Path], IO[bytes]],
    read_back: Callable[[Path], bytes],
    expected_requests: int,
):
    size = 256 * 1024
    body = b"".join(bytes([index]) * size for index in range(12))
    s3.put("big.bin", body)
    path = tmp_path / "target"

    with open_target(path) as target:
        s3.storage(download_concurrency=6, multipart_chunksize=size).download_into("big.bin", target)

    assert read_back(path) == body
    assert s3.calls.operations == ["GetObject"] * expected_requests


def test_when_the_object_is_replaced_during_the_download_then_versions_are_not_mixed(s3: FakeS3):
    s3.put("big.bin", b"1" * 3 * RANGE)

    class ReplacingTarget(io.BytesIO):
        @override
        def write(self, data: Buffer) -> int:
            s3.put("big.bin", b"2" * 3 * RANGE)
            return super().write(data)

    with pytest.raises(UnknownServiceError, match="PreconditionFailed"):
        s3.storage(download_concurrency=2, multipart_chunksize=RANGE).download_into("big.bin", ReplacingTarget())


@pytest.mark.limit_memory("16 MB")
@pytest.mark.timeout(20)  # moves 64 MiB under memray
def test_when_a_large_file_is_read_in_ranges_then_it_is_not_held_in_memory(storage_factory: Callable[..., S3Storage]):
    storage = storage_factory(
        download_concurrency=4,
        multipart_chunksize=8 * RANGE,
        multipart_threshold=128 * RANGE,  # one streamed PUT, as the parts of an upload would be held in memory
        max_memory_size=64 * 1024,
    )
    chunk = b"x" * RANGE
    with storage.open("big.bin", "wb") as handle:
        for _ in range(64):
            handle.write(chunk)

    with storage.open("big.bin") as handle:
        assert handle.read(16) == b"x" * 16
