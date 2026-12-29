from collections.abc import Callable

import pytest
from capo_s3 import S3Client
from django.core.files.base import ContentFile

from django_capo_s3.files import TypedContentFile
from django_capo_s3.storage import S3Storage
from django_capo_s3.testing import FakeS3

PART = 5 * 1024 * 1024  # S3's minimum part size


@pytest.mark.timeout(20)  # the case in parts moves 5 MiB both ways
@pytest.mark.parametrize(
    ("size", "is_multipart"),
    [
        pytest.param(1024, False, id="in-one-request"),
        pytest.param(PART + 1, True, id="in-parts"),
    ],
)
def test_when_a_file_is_copied_then_the_copy_has_its_content_and_description(
    storage_factory: Callable[..., S3Storage], s3_client: S3Client, *, size: int, is_multipart: bool
):
    options = {"location": "media", "multipart_threshold": PART, "multipart_chunksize": PART}
    described = storage_factory(
        **options, object_parameters={"metadata": {"owner": "reports"}, "cache_control": "max-age=60", "tagging": "a=b"}
    )
    body = bytes(range(256)) * (size // 256) + b"x" * (size % 256)
    described.save("tmp/a b+ü.bin", TypedContentFile(body, content_type="application/pdf"))

    # A storage that describes its files differently, so what the copy reports can only come from the source.
    storage = storage_factory(**options, object_parameters={"content_type": "text/plain"})
    name = storage.copy("tmp/a b+ü.bin", "final.bin")

    head = s3_client.head_object(storage.bucket, "media/final.bin")
    tags = s3_client.get_object_tagging(storage.bucket, "media/final.bin")
    assert name == "final.bin"
    assert storage.read_bytes("final.bin") == body
    assert storage.exists("tmp/a b+ü.bin")
    assert head.get("content_type") == "application/pdf"
    assert head.get("cache_control") == "max-age=60"
    assert head.get("metadata") == {"owner": "reports"}
    assert tags["tag_set"] == [{"key": "a", "value": "b"}]
    assert ("-" in head["e_tag"]) is is_multipart  # a multipart object's ETag is <hash>-<part-count>


@pytest.mark.parametrize("file_overwrite", [pytest.param(True, id="overwriting"), pytest.param(False, id="keeping")])
def test_when_the_destination_exists_then_file_overwrite_decides(
    storage_factory: Callable[..., S3Storage], *, file_overwrite: bool
):
    storage = storage_factory(file_overwrite=file_overwrite)
    storage.save("source.txt", ContentFile(b"new"))
    storage.save("destination.txt", ContentFile(b"old"))

    name = storage.copy("source.txt", "destination.txt")

    assert (name == "destination.txt") is file_overwrite
    assert storage.read_bytes(name) == b"new"
    assert storage.read_bytes("destination.txt") == (b"new" if file_overwrite else b"old")


def test_when_the_source_is_missing_then_file_not_found_is_raised(storage: S3Storage):
    with pytest.raises(FileNotFoundError, match=r"missing\.txt"):
        storage.copy("missing.txt", "destination.txt")


@pytest.mark.parametrize(
    ("size", "expected_operations"),
    [
        pytest.param(1024, ["HeadObject", "CopyObject"], id="in-one-request"),
        pytest.param(
            PART + 1,
            [
                "HeadObject",
                "GetObjectTagging",
                "CreateMultipartUpload",
                "UploadPartCopy",
                "UploadPartCopy",
                "CompleteMultipartUpload",
            ],
            id="in-parts",
        ),
    ],
)
def test_when_the_fake_service_copies_then_it_answers_like_s3(s3: FakeS3, size: int, expected_operations: list[str]):
    body = b"1" * size
    source = s3.storage(object_parameters={"metadata": {"owner": "reports"}, "storage_class": "GLACIER_IR"})
    source.save("source.bin", TypedContentFile(body, content_type="application/pdf"))
    storage = s3.storage(multipart_threshold=PART, multipart_chunksize=PART, default_acl="private")
    before = len(s3.calls)

    storage.copy("source.bin", "copy.bin")

    copied = s3.stored("copy.bin")
    assert s3.calls.operations[before:] == expected_operations
    assert copied.data == body
    assert copied.content_type == "application/pdf"
    assert copied.metadata == {"owner": "reports"}
    assert copied.headers["x-amz-acl"] == "private"
    assert "x-amz-storage-class" not in copied.headers  # S3 does not carry it over
    assert not any("copy" in name for name in copied.headers)


@pytest.mark.parametrize(
    ("directives", "expected_owner", "expected_tags"),
    [
        pytest.param({}, "source", "from=source", id="both-kept-by-default"),
        pytest.param({"tagging_directive": "REPLACE"}, "source", "from=request", id="only-tags-replaced"),
        pytest.param({"metadata_directive": "REPLACE"}, "request", "from=source", id="only-metadata-replaced"),
    ],
)
def test_when_the_fake_service_copies_then_each_directive_decides_its_own_part(
    s3: FakeS3, directives: dict[str, str], expected_owner: str, expected_tags: str
):
    client = s3.storage().client
    client.put_object(s3.bucket, "source.txt", body=b"x", metadata={"owner": "source"}, tagging="from=source")

    client.copy_object(
        s3.bucket,
        f"{s3.bucket}/source.txt",
        "copy.txt",
        metadata={"owner": "request"},
        tagging="from=request",
        **directives,
    )

    copied = s3.stored("copy.txt")
    assert copied.metadata == {"owner": expected_owner}
    assert copied.headers["x-amz-tagging"] == expected_tags
    assert not any("directive" in name for name in copied.headers)
