import contextlib
import io
import os
import tempfile
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path

from capo_s3 import S3Client, TransferManager
from capo_s3.types.object_canned_acl import ObjectCannedACL
from django.core.files.base import File


@dataclass(frozen=True)
class ObjectMeta:
    """Metadata attached to an uploaded object, shared by the single-PUT and multipart paths."""

    content_type: str | None = None
    content_encoding: str | None = None
    acl: ObjectCannedACL | None = None
    extra: Mapping[str, str] = field(default_factory=dict)


class S3Uploader:
    """Store a file in S3, either in one PUT or as a multipart transfer once it crosses a size threshold.

    The multipart side is capo's TransferManager, which only takes files on disk and reads a small one into memory
    whole. This class covers the rest of what Django hands a storage: content with no path of its own, and small
    files, which are streamed.
    """

    def __init__(self, client: S3Client, *, threshold: int, chunk_size: int, concurrency: int = 1) -> None:
        """Bind the client and size limits; S3's own limits on part size and count override the part size."""
        self._client = client
        self._threshold = threshold
        self._chunk_size = chunk_size
        self._concurrency = concurrency

    def upload(self, bucket: str, key: str, *, content: File, size: int, meta: ObjectMeta) -> None:
        """Store content, splitting it into a multipart transfer once it reaches the threshold."""
        if size >= self._threshold:
            self._multipart(bucket, key, content, meta)
        else:
            self._single(bucket, key, content, size, meta)

    def _single(self, bucket: str, key: str, content: File, size: int, meta: ObjectMeta) -> None:
        self._client.put_object(
            bucket,
            key,
            body=content.chunks(),
            content_length=size,
            content_type=meta.content_type,
            content_encoding=meta.content_encoding,
            acl=meta.acl,
            **meta.extra,  # type: ignore[arg-type]
        )

    def _multipart(self, bucket: str, key: str, content: File, meta: ObjectMeta) -> None:
        content.seek(0)  # also flushes pending writes, which reading through the path would miss
        with contextlib.ExitStack() as cleanup:
            path = self._own_path(content)
            if path is None:
                # A directory rather than a named temporary file, which Windows does not let anyone open a second time.
                directory = cleanup.enter_context(tempfile.TemporaryDirectory(prefix="django-capo-s3."))
                path = Path(directory) / "content"
                copy_chunk_size = 1024 * 1024  # Django's default of 64 KiB makes this copy measurably slower
                with path.open("wb") as target:
                    # Read directly rather than through File.chunks(), which for Django's InMemoryUploadedFile yields
                    # the whole body in one piece.
                    while chunk := content.read(copy_chunk_size):
                        target.write(chunk)
            # A manager per upload rather than one per storage: its threads would not survive the fork of a preloading
            # server, and an upload in the child would then wait for them forever.
            manager = cleanup.enter_context(
                TransferManager(
                    self._client,
                    target_part_size_bytes=self._chunk_size,
                    multipart_upload_threshold_bytes=self._threshold,
                    max_concurrency=self._concurrency,
                )
            )
            manager.upload(
                path,
                bucket,
                key,
                content_type=meta.content_type,
                content_encoding=meta.content_encoding,
                acl=meta.acl,
                **meta.extra,  # type: ignore[arg-type]
            )

    @staticmethod
    def _own_path(content: File) -> Path | None:
        """Return the path content is read from, or None unless that path is sure to hold the very same bytes.

        A file object can read differently from the file beneath it (decompressing, decrypting), and a path can by now
        name another file or none, so anything short of a plain open file is refused.
        """
        handle: object = content
        while not isinstance(handle, io.BufferedReader | io.BufferedRandom):
            if isinstance(handle, File) and type(handle).read is not File.read:
                return None
            # Only Django's File and tempfile's wrapper are known to pass reads through to the file they hold.
            if not isinstance(handle, File | tempfile._TemporaryFileWrapper):  # noqa: SLF001  # it has no public name
                return None
            handle = handle.file
        # A buffer can sit on a decompressing stream, which still reports the path of the compressed file, or be a
        # subclass that decodes by itself.
        if type(handle) not in {io.BufferedReader, io.BufferedRandom} or type(handle.raw) is not io.FileIO:
            return None
        if not isinstance(handle.name, str):
            return None
        path = Path(handle.name)
        try:
            with path.open("rb") as reopened:
                is_same_file = os.path.sameopenfile(reopened.fileno(), handle.fileno())
        except OSError:
            return None
        return path if is_same_file else None
