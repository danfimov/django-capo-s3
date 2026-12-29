import gzip
import io
import tempfile
import time
import zlib
from dataclasses import replace
from datetime import datetime
from functools import cached_property
from pathlib import PurePosixPath
from typing import IO, TYPE_CHECKING, Any, Self, Unpack, cast
from urllib.parse import urlencode

from capo_s3 import (
    AssumeRoleCredentialsProvider,
    CachedProvider,
    ChainedProvider,
    CredentialsProvider,
    PostCondition,
    PresignedPost,
    ProcessCredentialsProvider,
    ProfileCredentialsProvider,
    S3Client,
    SsoCredentialsProvider,
    TransferManager,
    WebIdentityCredentialsProvider,
)
from capo_s3.errors import NoSuchKey, NotFound, ServiceError
from capo_s3.types.head_object_output import HeadObjectOutput
from django.conf import settings
from django.core.exceptions import ImproperlyConfigured
from django.core.files.base import ContentFile, File
from django.core.files.storage import Storage
from django.utils import timezone
from django.utils.deconstruct import deconstructible
from typing_extensions import override
from zapros import BaseHandler, Client, StdNetworkHandler, SyncTransport

from django_capo_s3.cloudfront import CloudFrontSigner
from django_capo_s3.core import (
    DEFAULTS,
    ClientBuilder,
    S3StorageOptions,
    batched,
    build_public_url,
    configure_builder,
    guess_content_type,
    normalize_key,
    options_from_settings,
    ssl_context_for,
)
from django_capo_s3.files import S3File
from django_capo_s3.proxy import ProxyHandler
from django_capo_s3.transfer import ObjectMeta, S3Uploader

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence

    from capo_s3.types.object_identifier import ObjectIdentifier


@deconstructible
class S3Storage(Storage):
    """Store Django files in an S3-compatible bucket through the capo-s3 client.

    Everything is configured through the storage options in settings; only the
    bucket is required.
    """

    def __init__(self, **options: Unpack[S3StorageOptions]) -> None:
        """Fill in the defaults and require a bucket to be configured."""
        merged: S3StorageOptions = {**DEFAULTS, **options_from_settings(), **options}
        if not merged.get("bucket"):
            msg = "S3Storage requires a non-empty 'bucket' option."
            raise ImproperlyConfigured(msg)
        # Both come from untyped settings, so they are checked at startup rather than at first request.
        handler: object = merged.get("http_handler")
        if handler is not None and not callable(handler):
            msg = "http_handler must be a callable taking the client builder and returning a handler."
            raise ImproperlyConfigured(msg)
        builder: object = merged.get("http_client_builder")
        if builder is not None and not callable(builder):
            msg = "http_client_builder must be a callable returning a fresh client builder."
            raise ImproperlyConfigured(msg)
        if builder is not None and handler is None:
            msg = "http_client_builder does nothing without an http_handler to hand the builder to."
            raise ImproperlyConfigured(msg)
        # capo takes any mode and treats everything but "adaptive" as standard, so a typo would silently turn off the
        # client-side rate limiting it was meant to enable.
        if merged.get("retry_mode") not in {None, "standard", "adaptive"}:
            msg = f"retry_mode must be 'standard' or 'adaptive', got {merged.get('retry_mode')!r}."
            raise ImproperlyConfigured(msg)
        # Only the storage's own options count: global AWS_* keys meant for other storages must not break this one.
        if merged.get("anonymous") and (options.get("credentials") or options.get("session_profile")):
            msg = "anonymous sends requests unsigned, so it cannot be combined with credentials or session_profile."
            raise ImproperlyConfigured(msg)
        self.options = merged

    @property
    def bucket(self) -> str:
        """The target bucket name."""
        return self.options["bucket"]

    @property
    def location(self) -> str:
        """The key prefix every file name is stored under, for code that builds object keys or URLs by hand."""
        return self.options.get("location", "")

    @property
    def region(self) -> str | None:
        """The region the client signs for, or None when it is left to the environment, for building sibling clients."""
        return self.options.get("region")

    @cached_property
    def _clones(self) -> dict[tuple[str, str], Self]:
        return {}

    def for_region(self, region: str) -> Self:
        """Return a storage bound to a different region, reusing this instance's other options.

        Clones are cached per region, so repeated calls reuse the same client and connection pool. Build the
        base storage once, then call for_region(...) to route objects to different regions at runtime — e.g.
        from a FileField that picks the region per model instance.
        """
        return self._clone_with("region", region)

    def for_bucket(self, bucket: str) -> Self:
        """Return a storage bound to a different bucket, reusing this instance's other options.

        Cached per bucket like for_region, so reaching a second bucket costs one storage rather than one per
        call — worth caring about, since a fresh storage means a fresh client and a fresh TLS handshake.
        """
        return self._clone_with("bucket", bucket)

    def _clone_with(self, option: str, value: str) -> Self:
        if value == self.options.get(option):
            return self
        clone = self._clones.get((option, value))
        if clone is None:
            overridden = {**self.options, option: value}
            clone = type(self)(**cast("S3StorageOptions", overridden))
            self._clones[(option, value)] = clone
        return clone

    @cached_property
    def client(self) -> S3Client:
        """A single long-lived client, built lazily from the storage options."""
        return S3Client(
            endpoint=self.options.get("endpoint"),
            region=self.options.get("region"),
            force_path_style=self.options.get("force_path_style"),
            credentials=self.options.get("credentials"),
            credentials_provider=self._credentials_provider(),
            anonymous=self.options.get("anonymous"),
            retry_max_attempts=self.options.get("retry_max_attempts"),
            retry_mode=self.options.get("retry_mode"),
            http_handler=self.http_handler,
        )

    def _credentials_provider(self) -> CredentialsProvider | None:
        """Build the provider for a named AWS profile, or None so capo uses its default resolution chain.

        For a named profile we mirror the relevant slice of capo's default chain (assume-role, web-identity,
        SSO, static keys, then credential_process) bound to that profile, wrapped in CachedProvider. That way a
        profile backed by role_arn / web_identity_token_file / SSO / a credential_process helper such as aws-vault
        resolves and auto-refreshes on expiry — a bare ProfileCredentialsProvider only reads static keys and would
        fail outright on those profiles.
        """
        if self.options.get("credentials") is not None:
            return None
        profile = self.options.get("session_profile")
        if not profile:
            return None
        client = Client(self.http_handler)
        # Providers built by hand don't learn the client's region, and without one the STS call is refused.
        region = self.options.get("region")
        chain = CachedProvider(
            ChainedProvider(
                AssumeRoleCredentialsProvider(client, profile, region=region),
                WebIdentityCredentialsProvider(client, profile, region=region),
                SsoCredentialsProvider(client, profile),
                ProfileCredentialsProvider(profile=profile),
                ProcessCredentialsProvider(profile=profile),
            )
        )
        return cast("CredentialsProvider", chain)  # capo's public credentials_provider param is typed narrower

    def _client_builder(self) -> ClientBuilder | None:
        factory = self.options.get("http_client_builder")
        if factory is None:
            return None
        return configure_builder(factory(), cast("Mapping[str, Any]", self.options))

    @cached_property
    def http_handler(self) -> BaseHandler | None:
        """The handler for every outbound request, or None to let capo use its default."""
        configured_http_handler = self.options.get("http_handler")
        if configured_http_handler is not None:
            return configured_http_handler(self._client_builder())
        context = ssl_context_for(verify=self.options.get("verify", True))
        pool = self.options.get("max_connections_per_host")
        proxies = self.options.get("proxies")
        timeouts = (
            self.options.get("connect_timeout"),
            self.options.get("read_timeout"),
            self.options.get("write_timeout"),
            self.options.get("total_timeout"),
        )
        if context is None and pool is None and not proxies and all(timeout is None for timeout in timeouts):
            return None
        handler: BaseHandler = StdNetworkHandler(
            transport=SyncTransport(ssl_context=context) if context is not None else None,
            connect_timeout=timeouts[0],
            read_timeout=timeouts[1],
            write_timeout=timeouts[2],
            total_timeout=timeouts[3],
            http1={"max_connections_per_host": pool} if pool is not None else True,
        )
        if proxies:
            handler = ProxyHandler(handler, proxies)
        return handler

    @cached_property
    def _cloudfront_signer(self) -> CloudFrontSigner | None:
        key = self.options.get("cloudfront_key")
        key_id = self.options.get("cloudfront_key_id")
        if key and key_id:
            return CloudFrontSigner(key_id, key)
        return None

    def key(self, name: str) -> str:
        """Return the full object key for a file, including the location prefix."""
        return normalize_key(self.options.get("location", ""), name)

    def read_bytes(self, name: str) -> bytes:
        """Download an object in full and return its bytes."""
        buffer = io.BytesIO()
        self.download_into(name, buffer)
        return buffer.getvalue()

    def download_into(self, name: str, target: IO[bytes]) -> None:
        """Stream an object into a writable binary target, one chunk at a time.

        Only a gzip storage undoes Content-Encoding: gzip. Elsewhere that header is how django-storages labels
        .gz files it stores as-is, and callers of such a storage expect the compressed bytes they wrote.

        With download_concurrency above 1 the object arrives in ranges over several connections. That takes a target
        known to write where it was told to seek, and no gzip on the storage, since compressed content has to be read
        from the start.
        """
        concurrency = self.options["download_concurrency"]
        # seekable() alone is not enough: a file opened for appending says yes and still writes at its end, and so does
        # a gzip file, which then cannot go back.
        stream = target.file if isinstance(target, tempfile._TemporaryFileWrapper) else target  # noqa: SLF001  # it has no public name
        writes_anywhere = isinstance(stream, io.BytesIO | tempfile.SpooledTemporaryFile) or (
            isinstance(stream, io.BufferedWriter | io.BufferedRandom)
            and isinstance(stream.raw, io.FileIO)
            and "a" not in stream.raw.mode
        )
        try:
            if concurrency > 1 and not self.options.get("gzip") and writes_anywhere and target.seekable():
                start = target.tell()
                size = 0
                with (
                    TransferManager(
                        self.client,
                        target_part_size_bytes=self.options["multipart_chunksize"],
                        # The other mode follows the parts of the upload, so an object sent in one PUT would come in one
                        # piece.
                        multipart_download_type="range",
                        max_concurrency=concurrency,
                    ) as manager,
                    manager.download_iter(self.bucket, self.key(name)) as events,
                ):
                    for event in events:
                        _ = target.seek(start + event.offset)
                        _ = target.write(event.data)
                        size = event.total_bytes
                _ = target.seek(start + size)  # the last range to arrive need not be the last one of the object
                return
            with self.client.get_object(self.bucket, self.key(name)) as output:
                if self.options.get("gzip") and output.get("content_encoding") == "gzip":
                    gzip_window_bits = zlib.MAX_WBITS | 16
                    decompressor = zlib.decompressobj(gzip_window_bits)
                    for chunk in output["body"]:
                        target.write(decompressor.decompress(chunk))
                    target.write(decompressor.flush())
                else:
                    for chunk in output["body"]:
                        target.write(chunk)
        except NoSuchKey as exc:
            msg = f"File does not exist: {name}"
            raise FileNotFoundError(msg) from exc

    def write_file(self, name: str, content: File, size: int) -> None:
        """Upload an open file to a file's exact key, without collision-avoidance renaming."""
        self._uploader.upload(
            self.bucket,
            key=self.key(name),
            content=content,
            size=size,
            meta=self._object_meta(name, content=content),
        )

    def write_bytes(self, name: str, data: bytes) -> None:
        """Upload bytes to a file's exact key, without collision-avoidance renaming."""
        body = ContentFile(data)
        self.write_file(
            name=name,
            content=body,
            size=body.size,
        )

    @cached_property
    def _uploader(self) -> S3Uploader:
        return S3Uploader(
            self.client,
            threshold=self.options["multipart_threshold"],
            chunk_size=self.options["multipart_chunksize"],
            concurrency=self.options["multipart_concurrency"],
        )

    def content_type(self, name: str, content: File | None = None) -> str:
        """Resolve the Content-Type to store an object under."""
        return (
            self.options.get("object_parameters", {}).get("content_type")
            or getattr(content, "content_type", None)
            or guess_content_type(name)
            or self.options["default_content_type"]
        )

    def _object_meta(
        self, name: str, *, content: File | None = None, content_encoding: str | None = None
    ) -> ObjectMeta:
        extra = {k: v for k, v in self.options.get("object_parameters", {}).items() if k != "content_type"}
        return ObjectMeta(
            content_type=self.content_type(name, content),
            content_encoding=content_encoding,
            acl=self.options.get("default_acl"),
            extra=extra,
        )

    def _open(self, name: str, mode: str = "rb") -> File:
        """Open a file as a lazily fetched, buffered handle."""
        return S3File(name, mode, self)

    def object_name(self, name: str, content: File) -> str:  # noqa: ARG002
        """Return the name to store content under. Override to derive the name from the content itself.

        The default keeps the name it was given. This is the seam for things like normalizing an extension
        from the content's own type or deriving a content-addressed name: whatever it returns becomes both the
        object key and the name Django records on the model field, so the two can't drift apart.

        Note that Django resolves collisions before this runs, so a name produced here is not checked against
        the bucket — with file_overwrite off, returning the name of an existing object still overwrites it.
        """
        return name

    @override
    def save(self, name: str | None, content: IO[Any], max_length: int | None = None) -> str:
        """Store a file and return the name it got.

        With file_overwrite off, S3 itself is asked to refuse a name that is already taken. Django only checks that the
        name is free before the upload, so two saves at once could otherwise both pick it and one file would be lost.
        The refused one is saved under another name that still fits the maximum length.
        """
        wanted = name or getattr(content, "name", None)
        # A suffixed name is random, so being refused again and again means the store refuses every conditional write.
        retries_left = 3
        while True:
            try:
                return super().save(name, content, max_length)
            except ServiceError as exc:
                # The second is what S3 answers while another write to the same key is still in progress.
                is_refused = exc.code in {"PreconditionFailed", "ConditionalRequestConflict"}
                if not (is_refused and self._refuses_taken_names and wanted and retries_left):
                    raise
            retries_left -= 1
            # Not left to get_available_name(), which returns the same name while the other write is not visible yet.
            path = PurePosixPath(wanted)
            name = str(path.with_name(self.get_alternative_name(path.stem, path.suffix)))

    @property
    def _refuses_taken_names(self) -> bool:
        return not self.options.get("file_overwrite") and self.options["conditional_writes"]

    def _save(self, name: str, content: File) -> str:
        """Store a file, gzip-compressing it first when its content type is eligible."""
        content.seek(0)
        available_name = name
        name = self.object_name(name, content)
        content.seek(0)  # the hook is free to read the content, so don't make overrides rewind for us
        # A name that object_name() came up with may be meant to overwrite, as a content-addressed one is.
        must_be_new = self._refuses_taken_names and name == available_name
        body, content_encoding = content, None
        if self._should_gzip(self.content_type(name, content)):
            content_encoding = "gzip"
            body = ContentFile(
                gzip.compress(
                    content.read(),
                    mtime=0,  # keeps the compressed bytes reproducible run-to-run, so skip_unchanged can match by ETag
                )
            )
        meta = self._object_meta(name, content=content, content_encoding=content_encoding)
        if must_be_new:
            meta = replace(meta, extra={**meta.extra, "if_none_match": "*"})
        self._uploader.upload(self.bucket, self.key(name), content=body, size=body.size, meta=meta)
        return name

    def copy(self, source: str, destination: str) -> str:
        """Copy a stored file to another name inside the bucket and return the name it got, as save() does.

        The content never passes through this process, so moving a finished upload out of a temporary prefix costs a few
        requests whatever its size. The copy keeps the content type, other content headers, metadata and tags of the
        source. What S3 does not carry over, such as the ACL, storage class and encryption, comes from the storage's
        options, as on a save.
        """
        destination = self.get_available_name(destination)
        extra = {k: v for k, v in self.options.get("object_parameters", {}).items() if k != "content_type"}
        with TransferManager(
            self.client,
            target_part_size_bytes=self.options["multipart_chunksize"],
            multipart_upload_threshold_bytes=self.options["multipart_threshold"],
            max_concurrency=self.options["multipart_concurrency"],
        ) as manager:
            try:
                _ = manager.copy(
                    self.bucket,
                    self.key(source),
                    self.bucket,
                    self.key(destination),
                    acl=self.options.get("default_acl"),
                    **extra,  # type: ignore[arg-type]
                )
            except (NoSuchKey, NotFound) as exc:
                msg = f"File does not exist: {source}"
                raise FileNotFoundError(msg) from exc
        return destination

    @override
    def delete(self, name: str) -> None:
        """Delete an object, treating an already-missing one as success."""
        try:
            _ = self.client.delete_object(self.bucket, self.key(name))
        except (NoSuchKey, NotFound):
            return

    def delete_objects(self, names: list[str]) -> None:
        """Delete many objects with one bulk request per batch; missing keys are ignored."""
        for batch in batched(names, 1000):  # S3 DeleteObjects caps each request at 1000 keys
            objects: list[ObjectIdentifier] = [{"key": self.key(name)} for name in batch]
            result = self.client.delete_objects(self.bucket, {"objects": objects})
            errors = result.get("errors")
            if errors:
                failed = ", ".join(f"{error.get('key')} ({error.get('code')})" for error in errors)
                msg = f"Failed to delete objects: {failed}"
                raise OSError(msg)

    @override
    def exists(self, name: str) -> bool:
        """Report whether an object with this name is already stored."""
        try:
            _ = self._head(name)
        except FileNotFoundError:
            return False
        return True

    @override
    def size(self, name: str) -> int:
        """Return the stored size in bytes — the compressed size for gzipped objects."""
        return self._head(name).get("content_length", 0)

    @override
    def get_modified_time(self, name: str) -> datetime:
        """Return the last-modified time, made naive in the current zone when USE_TZ is off."""
        last_modified = self._head(name).get("last_modified")
        if last_modified is None:
            msg = f"No last-modified time available for: {name}"
            raise FileNotFoundError(msg)
        if settings.USE_TZ:
            return last_modified
        return timezone.make_naive(last_modified)

    @override
    def url(  # type: ignore[override]  # extends Django's Storage.url(name) with S3-specific presigning options
        self,
        name: str,
        *,
        expire: int | None = None,
        parameters: dict[str, str] | None = None,
        http_method: str = "GET",
    ) -> str:
        """Return a URL for an object.

        For a custom domain: a CloudFront-signed URL when a signing key is configured, otherwise a plain public URL.
        Otherwise: a presigned S3 URL, unless signing is turned off or the storage is anonymous. Pass expire to
        override the signed URL's lifetime, http_method to sign a HEAD or PUT instead of a GET, and parameters to add
        response overrides such as {"response_content_disposition": "attachment"} to a presigned GET, or upload
        headers such as {"content_type": "image/png"} to a presigned PUT. On a CloudFront-signed URL the response
        overrides are signed in too; the distribution must be configured to forward them to the S3 origin.
        """
        key = self.key(name)
        expires_in = expire if expire is not None else self.options["url_expire"]
        if self.options.get("custom_domain"):
            public = build_public_url(self.options, key)
            signer = self._cloudfront_signer
            if signer is not None and self.options.get("querystring_auth"):
                if parameters:
                    query = urlencode({param.replace("_", "-"): value for param, value in parameters.items()})
                    public = f"{public}?{query}"
                return signer.signed_url(public, expires_at=int(time.time()) + expires_in)
            return public
        # An anonymous storage has no keys to presign with, so its URLs are the public ones.
        if self.options.get("querystring_auth") and not self.options.get("anonymous"):
            return self._presigned(key, expires_in, parameters or {}, http_method)
        return build_public_url(self.options, key)

    def _presigned(self, key: str, expire: int, parameters: dict[str, str], http_method: str) -> str:
        method = http_method.upper()
        if method == "GET":
            return self.client.presigned_get_object(
                self.bucket,
                key,
                expire,
                **parameters,  # type: ignore[arg-type]
            )
        if method == "HEAD":
            return self.client.presigned_head_object(self.bucket, key, expire)
        if method == "PUT":
            return self.client.presigned_put_object(
                self.bucket,
                key,
                expire,
                **parameters,  # type: ignore[arg-type]
            )
        msg = f"Unsupported http_method for url(): {http_method!r} (only GET, HEAD and PUT are supported)."
        raise ValueError(msg)

    def presigned_post(
        self,
        name: str,
        *,
        expire: int | None = None,
        max_size: int | None = None,
        fields: "Mapping[str, str] | None" = None,
        conditions: "Sequence[PostCondition]" = (),
    ) -> PresignedPost:
        """Return an HTML form a browser can upload a file through straight to S3, without credentials."""
        if self.options.get("anonymous"):
            msg = "presigned_post() needs credentials to sign the policy with, and this storage is anonymous."
            raise ImproperlyConfigured(msg)
        overridden = {field.lower() for field in fields or {}} | {
            condition["field"].lower() for condition in conditions if condition["type"] != "content-length-range"
        }
        pinned: dict[str, str] = {}
        if "content-type" not in overridden:
            pinned["Content-Type"] = self.content_type(name)
        acl = self.options.get("default_acl")
        if acl and "acl" not in overridden:
            pinned["acl"] = acl
        policy: list[PostCondition] = list(conditions)
        if max_size is not None:
            policy.append({"type": "content-length-range", "min": 0, "max": max_size})
        return self.client.presign_post(
            self.bucket,
            self.key(name),
            expires_in=expire if expire is not None else self.options["url_expire"],
            fields={**pinned, **(fields or {})},
            conditions=policy,
        )

    @override
    def listdir(self, path: str) -> tuple[list[str], list[str]]:
        """List the immediate subdirectories and files under a path, following pagination."""
        prefix = self.key(path) if path else self.options.get("location", "").strip("/")
        if prefix and not prefix.endswith("/"):
            prefix += "/"

        directories: list[str] = []
        files: list[str] = []
        token: str | None = None
        while True:
            result = self.client.list_objects_v2(
                self.bucket,
                prefix=prefix,
                delimiter="/",
                continuation_token=token,
            )
            for common_prefix in result.get("common_prefixes", []):
                value = common_prefix.get("prefix")
                if value:
                    directories.append(value[len(prefix) :].rstrip("/"))
            for obj in result.get("contents", []):
                obj_key = obj.get("key")
                if obj_key and obj_key != prefix:
                    files.append(obj_key[len(prefix) :])
            if not result.get("is_truncated"):
                break
            token = result.get("next_continuation_token")
        return directories, files

    @override
    def get_available_name(self, name: str, max_length: int | None = None) -> str:
        """Reuse the given name when overwriting is enabled, otherwise fall back to Django's collision handling."""
        if self.options.get("file_overwrite"):
            return name
        return super().get_available_name(name, max_length)

    def _head(self, name: str) -> HeadObjectOutput:
        """Return an object's metadata, or raise FileNotFoundError when it is missing."""
        try:
            return self.client.head_object(self.bucket, self.key(name))
        except NotFound as exc:
            msg = f"File does not exist: {name}"
            raise FileNotFoundError(msg) from exc

    def _should_gzip(self, content_type: str | None) -> bool:
        return bool(
            self.options.get("gzip") and content_type and content_type in self.options.get("gzip_content_types", ()),
        )
