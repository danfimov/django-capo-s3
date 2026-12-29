import threading
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor

import pytest
from capo_s3.errors import UnknownServiceError
from django.core.files.base import ContentFile, File
from typing_extensions import override

from django_capo_s3.storage import S3Storage
from django_capo_s3.testing import FakeS3

PART = 5 * 1024 * 1024  # S3's minimum part size


@pytest.mark.timeout(20)  # the multipart case moves 20 MiB
@pytest.mark.parametrize(
    ("name", "size", "options"),
    [
        pytest.param("report.bin", 1024, {}, id="single-put"),
        pytest.param("report.bin", PART + 1, {"multipart_threshold": PART}, id="multipart"),
        pytest.param("report.css", 1024, {"gzip": True}, id="gzip"),
    ],
)
def test_when_several_saves_race_for_one_name_then_every_file_is_kept(
    storage_factory: Callable[..., S3Storage],
    monkeypatch: pytest.MonkeyPatch,
    name: str,
    size: int,
    options: dict[str, object],
):
    storage = storage_factory(file_overwrite=False, **options)
    bodies = [bytes([ord("a") + index]) * size for index in range(4)]
    everyone_saw_a_free_name = threading.Barrier(len(bodies))
    pick_name = storage.get_available_name
    synchronized = threading.local()

    def pick_name_together(name: str, max_length: int | None = None) -> str:
        picked = pick_name(name, max_length)
        if not getattr(synchronized, "done", False):  # only the check before the upload, not the one after a refusal
            synchronized.done = True
            everyone_saw_a_free_name.wait()
        return picked

    monkeypatch.setattr(storage, "get_available_name", pick_name_together)
    with ThreadPoolExecutor(max_workers=len(bodies)) as pool:
        names = list(pool.map(lambda body: storage.save(name, ContentFile(body)), bodies))

    assert name in names
    assert [storage.read_bytes(saved) for saved in names] == bodies


@pytest.mark.parametrize(
    ("options", "expected"),
    [
        pytest.param({"file_overwrite": False}, "*", id="sent-when-files-must-not-be-overwritten"),
        pytest.param({"file_overwrite": True}, None, id="not-sent-when-overwriting-is-wanted"),
        pytest.param(
            {"file_overwrite": False, "conditional_writes": False}, None, id="not-sent-when-the-store-cannot-take-it"
        ),
    ],
)
def test_when_a_file_is_saved_then_the_condition_follows_the_options(
    s3: FakeS3, options: dict[str, bool], expected: str | None
):
    s3.storage(**options).save("report.txt", ContentFile(b"x"))

    assert s3.calls.last.headers.get("if-none-match") == expected


def test_when_object_name_picks_an_existing_name_then_it_is_still_overwritten(s3: FakeS3):
    class ContentAddressedStorage(S3Storage):
        @override
        def object_name(self, name: str, content: File) -> str:
            return "same-content.txt"

    storage = ContentAddressedStorage(**s3.storage_options(file_overwrite=False))

    names = [storage.save(name, ContentFile(b"x")) for name in ("one.txt", "two.txt")]

    assert names == ["same-content.txt", "same-content.txt"]


@pytest.mark.parametrize(
    ("code", "status"),
    [
        pytest.param("PreconditionFailed", 412, id="taken"),
        pytest.param("ConditionalRequestConflict", 409, id="being-written"),
    ],
)
def test_when_a_name_is_refused_then_another_one_of_the_allowed_length_is_used(s3: FakeS3, code: str, status: int):
    s3.fail("PutObject", code=code, status=status, times=1)
    longest = f"dir/{'n' * 92}.txt"

    name = s3.storage(file_overwrite=False).save(longest, ContentFile(b"x"), max_length=len(longest))

    assert name != longest
    assert name.startswith("dir/n")
    assert name.endswith(".txt")
    assert len(name) <= len(longest)
    assert s3[name] == b"x"


def test_when_every_name_is_refused_then_the_error_is_raised(s3: FakeS3):
    s3.fail("PutObject", code="PreconditionFailed", status=412)

    with pytest.raises(UnknownServiceError, match="PreconditionFailed"):
        s3.storage(file_overwrite=False).save("report.txt", ContentFile(b"x"))

    assert s3.calls.operations.count("PutObject") == 4


@pytest.mark.parametrize(
    "options",
    [
        pytest.param({}, id="single-put"),
        pytest.param({"multipart_threshold": 1}, id="multipart"),
    ],
)
def test_when_saves_race_on_the_fake_service_then_every_file_is_kept(s3: FakeS3, options: dict[str, int]):
    storage = s3.storage(file_overwrite=False, **options)
    bodies = [str(index).encode() for index in range(32)]

    with ThreadPoolExecutor(max_workers=8) as pool:
        names = list(pool.map(lambda body: storage.save("report.txt", ContentFile(body)), bodies))

    assert [s3[name] for name in names] == bodies


def test_when_a_save_fails_for_another_reason_then_the_error_is_raised(s3: FakeS3):
    s3.fail("PutObject", code="AccessDenied", status=403)

    with pytest.raises(UnknownServiceError):
        s3.storage(file_overwrite=False).save("report.txt", ContentFile(b"x"))

    assert s3.calls.operations.count("PutObject") == 1
