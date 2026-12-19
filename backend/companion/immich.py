"""Typed, API-only Immich integration boundary."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Mapping
from contextlib import asynccontextmanager, suppress
from dataclasses import dataclass
from datetime import datetime
from json import JSONDecodeError, JSONDecoder
from time import perf_counter
from typing import Any, Literal
from uuid import UUID

import httpx
from pydantic import BaseModel, ConfigDict, Field, field_validator

from companion.config import Settings
from companion.sync_schema import SyncCapabilities, SyncEvent
from companion.sync_telemetry import current_sync_telemetry

TRANSIENT_STATUS_CODES = {429, 500, 502, 503, 504}
SUPPORTED_IMMICH_MAJOR = 3
SUPPORTED_IMMICH_MINORS = frozenset({2})
SUPPORTED_IMMICH_API_VERSION = "3.2.x"


class ImmichApiError(RuntimeError):
    """Safe error raised for a failed Immich API operation."""

    def __init__(self, operation: str, status_code: int | None = None) -> None:
        detail = f"Immich operation {operation!r} failed"
        if status_code is not None:
            detail += f" with HTTP {status_code}"
        super().__init__(detail + ".")
        self.operation = operation
        self.status_code = status_code


@dataclass(frozen=True, slots=True)
class ImmichMediaStream:
    """Metadata and bounded chunks for one live media response."""

    chunks: AsyncIterator[bytes]
    status_code: int
    media_type: str
    content_length: int | None
    etag: str | None
    cache_control: str | None
    content_range: str | None
    accept_ranges: str | None
    last_modified: str | None


# Backwards-compatible name for integrity-service test doubles and callers.
ImmichOriginalStream = ImmichMediaStream


class ImmichModel(BaseModel):
    """Base model that tolerates compatible fields added by Immich."""

    model_config = ConfigDict(extra="allow", populate_by_name=True)


class ImmichServerVersion(ImmichModel):
    """Version response exposed by the pinned Immich server API."""

    major: int = Field(ge=0)
    minor: int = Field(ge=0)
    patch: int = Field(ge=0)
    prerelease: int | None = Field(default=None, ge=0)

    @property
    def label(self) -> str:
        """Return a safe human-readable version label."""

        suffix = f"-prerelease.{self.prerelease}" if self.prerelease is not None else ""
        return f"{self.major}.{self.minor}.{self.patch}{suffix}"

    @property
    def is_compatible(self) -> bool:
        """Return whether this server matches the supported stable API line."""

        return (
            self.major == SUPPORTED_IMMICH_MAJOR
            and self.minor in SUPPORTED_IMMICH_MINORS
            and self.prerelease is None
        )


class ImmichCompatibilityReport(BaseModel):
    """Safe compatibility information suitable for the companion status API."""

    status: Literal["compatible", "incompatible", "unknown"]
    server_version: ImmichServerVersion | None = None
    supported_api_version: str = SUPPORTED_IMMICH_API_VERSION
    detail: str


class ImmichAsset(ImmichModel):
    """Asset fields used by companion sync, search, cards, and details."""

    id: UUID
    owner_id: UUID | None = Field(default=None, alias="ownerId")
    library_id: UUID | None = Field(default=None, alias="libraryId")
    asset_type: str = Field(alias="type")
    original_file_name: str = Field(alias="originalFileName")
    original_path: str | None = Field(default=None, alias="originalPath")
    original_mime_type: str | None = Field(default=None, alias="originalMimeType")
    checksum: str | None = None
    width: int | None = None
    height: int | None = None
    duration: int | None = None
    thumbhash: str | None = None
    file_created_at: datetime = Field(alias="fileCreatedAt")
    file_modified_at: datetime = Field(alias="fileModifiedAt")
    local_date_time: datetime | None = Field(default=None, alias="localDateTime")
    created_at: datetime | None = Field(default=None, alias="createdAt")
    updated_at: datetime | None = Field(default=None, alias="updatedAt")
    is_favorite: bool = Field(default=False, alias="isFavorite")
    is_archived: bool = Field(default=False, alias="isArchived")
    is_trashed: bool = Field(default=False, alias="isTrashed")
    is_offline: bool = Field(default=False, alias="isOffline")
    is_edited: bool = Field(default=False, alias="isEdited")
    has_metadata: bool = Field(default=False, alias="hasMetadata")
    visibility: str | None = None
    live_photo_video_id: str | None = Field(default=None, alias="livePhotoVideoId")
    exif_info: dict[str, Any] | None = Field(default=None, alias="exifInfo")
    people: list[dict[str, Any]] = Field(default_factory=list)
    tags: list[dict[str, Any]] = Field(default_factory=list)
    stack: dict[str, Any] | None = None
    @property
    def includes_tags(self) -> bool:
        """Whether the response explicitly included the tags relationship."""

        return "tags" in self.model_fields_set

    @property
    def file_size_bytes(self) -> int | None:
        """Return the exact original size when Immich included that metadata."""

        value = (self.exif_info or {}).get("fileSizeInByte")
        return value if isinstance(value, int) and value >= 0 else None


class ImmichLibrary(ImmichModel):
    """Compact Immich library descriptor used by policy selectors."""

    id: UUID
    name: str
    library_type: str | None = Field(default=None, alias="type")
    asset_count: int | None = Field(default=None, alias="assetCount")


class ImmichAlbum(ImmichModel):
    """Album metadata plus membership resolved through supported Immich APIs."""

    id: UUID
    album_name: str = Field(alias="albumName")
    description: str = ""
    album_thumbnail_asset_id: UUID | None = Field(default=None, alias="albumThumbnailAssetId")
    asset_count: int = Field(default=0, alias="assetCount")
    created_at: datetime = Field(alias="createdAt")
    updated_at: datetime = Field(alias="updatedAt")
    asset_ids: list[UUID] = Field(default_factory=list, exclude=True)

    @field_validator("description", mode="before")
    @classmethod
    def normalize_null_description(cls, value: object) -> object:
        """Normalize the nullable wire value to Companion's string domain."""

        return "" if value is None else value


class ImmichStackAsset(BaseModel):
    """Only the embedded asset fields needed by stack sync and actions."""

    model_config = ConfigDict(extra="ignore", populate_by_name=True)

    id: UUID
    asset_type: str = Field(alias="type")
    original_file_name: str = Field(alias="originalFileName")
    original_mime_type: str | None = Field(default=None, alias="originalMimeType")
    width: int | None = None
    height: int | None = None
    file_created_at: datetime = Field(alias="fileCreatedAt")
    is_trashed: bool = Field(default=False, alias="isTrashed")


class ImmichStack(ImmichModel):
    """Stack metadata used to enrich every synchronized member."""

    model_config = ConfigDict(extra="ignore", populate_by_name=True)

    id: UUID
    primary_asset_id: UUID = Field(alias="primaryAssetId")
    assets: list[ImmichStackAsset]


class ImmichTag(ImmichModel):
    """Tag metadata plus memberships resolved through supported Immich APIs."""

    id: UUID
    name: str
    value: str
    color: str | None = None
    parent_id: UUID | None = Field(default=None, alias="parentId")
    asset_count: int = Field(default=0, alias="assetCount")
    asset_ids: list[UUID] = Field(default_factory=list, exclude=True)


class ImmichAssetSearchPage(ImmichModel):
    """Asset portion of an Immich metadata search response."""

    count: int
    # Immich 4 omits this deprecated field; pagination uses nextCursor.
    total: int | None = None
    items: list[ImmichAsset]
    next_cursor: str | None = Field(default=None, alias="nextCursor")
    request_cursor: str | None = Field(default=None, exclude=True)


class ImmichSearchResponse(ImmichModel):
    """Typed metadata search response wrapper."""

    assets: ImmichAssetSearchPage


class ImmichDuplicateGroup(ImmichModel):
    """One duplicate candidate group discovered by Immich."""

    duplicate_id: UUID = Field(alias="duplicateId")
    assets: list[ImmichAsset]


class ImmichDuplicateResolution(ImmichModel):
    """One reviewed duplicate mutation sent to Immich."""

    duplicate_id: UUID
    keep_asset_ids: list[UUID]
    trash_asset_ids: list[UUID]


@dataclass(frozen=True, slots=True)
class ImmichMedia:
    """Binary media returned by Immich with safe response metadata."""

    content: bytes
    media_type: str
    etag: str | None
    cache_control: str | None


async def _iter_json_array(response: httpx.Response) -> AsyncIterator[dict[str, Any]]:
    """Incrementally decode a top-level JSON array without retaining prior items."""

    decoder = JSONDecoder()
    buffer = ""
    position = 0
    array_started = False
    array_finished = False
    expect_value = True
    allow_end = True

    async for chunk in response.aiter_text():
        buffer += chunk
        while True:
            while position < len(buffer) and buffer[position].isspace():
                position += 1
            if not array_started:
                if position >= len(buffer):
                    break
                if buffer[position] != "[":
                    raise JSONDecodeError("Expected a top-level JSON array", buffer, position)
                array_started = True
                position += 1
                continue

            while position < len(buffer) and buffer[position].isspace():
                position += 1
            if position >= len(buffer):
                break

            if not expect_value:
                if buffer[position] == ",":
                    position += 1
                    expect_value = True
                    allow_end = False
                    continue
                if buffer[position] == "]":
                    array_finished = True
                    position += 1
                    break
                raise JSONDecodeError("Expected a comma or array end", buffer, position)

            if buffer[position] == "]":
                if not allow_end:
                    raise JSONDecodeError("Trailing comma in JSON array", buffer, position)
                array_finished = True
                position += 1
                break

            try:
                payload, end = decoder.raw_decode(buffer, position)
            except JSONDecodeError:
                if position:
                    buffer = buffer[position:]
                    position = 0
                break
            if not isinstance(payload, dict):
                raise JSONDecodeError("Expected an object in JSON array", buffer, position)
            position = end
            expect_value = False
            allow_end = True
            yield payload

            if position >= 65536:
                buffer = buffer[position:]
                position = 0

        if array_finished:
            break

    while position < len(buffer) and buffer[position].isspace():
        position += 1
    if not array_started or not array_finished or position != len(buffer):
        raise JSONDecodeError("Incomplete or malformed top-level JSON array", buffer, position)


class ImmichApiClient:
    """Centralize authentication, retries, typed parsing, and media access."""

    def __init__(
        self,
        settings: Settings,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self._settings = settings
        self._transport = transport
        self._http_client: httpx.AsyncClient | None = None
        self._adaptive_throttling = settings.sync_adaptive_throttling
        self._adaptive_not_before = 0.0

    def configure_adaptive_throttling(self, enabled: bool) -> None:
        """Apply the live sync retry-cooldown policy to shared metadata requests."""

        self._adaptive_throttling = enabled
        if not enabled:
            self._adaptive_not_before = 0.0

    async def _wait_for_adaptive_cooldown(self) -> None:
        if not self._adaptive_throttling:
            return
        remaining = self._adaptive_not_before - asyncio.get_running_loop().time()
        if remaining > 0:
            telemetry = current_sync_telemetry()
            if telemetry is not None:
                telemetry.wait(remaining)
            await asyncio.sleep(remaining)

    def _client(self) -> httpx.AsyncClient:
        if not self._settings.immich_configured:
            raise ImmichApiError("configuration")

        assert self._settings.immich_url is not None
        api_key = self._settings.resolve_immich_api_key()
        assert api_key is not None
        if self._http_client is None:
            self._http_client = httpx.AsyncClient(
                base_url=str(self._settings.immich_url).rstrip("/"),
                headers={"x-api-key": api_key},
                timeout=self._settings.immich_timeout_seconds,
                transport=self._transport,
                follow_redirects=False,
            )
        return self._http_client

    async def aclose(self) -> None:
        """Close the shared connection pool at application shutdown."""

        if self._http_client is not None:
            await self._http_client.aclose()
            self._http_client = None

    async def _request(
        self,
        method: str,
        path: str,
        *,
        operation: str,
        **kwargs: Any,
    ) -> httpx.Response:
        attempts = self._settings.immich_retry_attempts
        for attempt in range(attempts):
            await self._wait_for_adaptive_cooldown()
            response: httpx.Response | None = None
            try:
                telemetry = current_sync_telemetry()
                if telemetry is not None:
                    telemetry.api_request()
                response = await self._client().request(method, path, **kwargs)
            except httpx.RequestError as error:
                if attempt + 1 >= attempts:
                    raise ImmichApiError(operation) from error
            else:
                if response.status_code not in TRANSIENT_STATUS_CODES:
                    try:
                        response.raise_for_status()
                    except httpx.HTTPStatusError as error:
                        raise ImmichApiError(operation, response.status_code) from error
                    return response
                if attempt + 1 >= attempts:
                    raise ImmichApiError(operation, response.status_code)

            backoff = self._settings.immich_retry_backoff_seconds * (2**attempt)
            telemetry = current_sync_telemetry()
            if telemetry is not None:
                telemetry.api_retry(
                    rate_limited=response is not None and response.status_code == 429
                )
            if self._adaptive_throttling and response is not None:
                retry_after = response.headers.get("retry-after")
                if retry_after is not None:
                    with suppress(ValueError):
                        backoff = max(backoff, float(retry_after))
                self._adaptive_not_before = max(
                    self._adaptive_not_before,
                    asyncio.get_running_loop().time() + backoff,
                )
            if backoff:
                if telemetry is not None:
                    telemetry.wait(backoff)
                await asyncio.sleep(backoff)

        raise ImmichApiError(operation)

    async def check(self) -> dict[str, Any]:
        """Check connectivity without exposing credentials or internal URLs."""

        if not self._settings.immich_configured:
            return {
                "status": "not_configured",
                "configured": False,
                "detail": "Set IMMICH_URL and IMMICH_API_KEY to enable connectivity checks.",
            }

        started = perf_counter()
        try:
            await self._request("GET", "/api/server/ping", operation="ping")
        except ImmichApiError as error:
            detail = (
                f"Immich returned HTTP {error.status_code}."
                if error.status_code is not None
                else "Immich request failed."
            )
            return {"status": "error", "configured": True, "detail": detail}

        return {
            "status": "ok",
            "configured": True,
            "latency_ms": round((perf_counter() - started) * 1000, 1),
        }

    async def get_server_version(self) -> ImmichServerVersion:
        """Retrieve and validate the server version through the API boundary."""

        response = await self._request(
            "GET", "/api/server/version", operation="get server version"
        )
        return ImmichServerVersion.model_validate(response.json())

    async def compatibility_report(self) -> ImmichCompatibilityReport:
        """Report compatibility without exposing remote URLs or request details."""

        if not self._settings.immich_configured:
            return ImmichCompatibilityReport(
                status="unknown",
                detail="Immich is not configured.",
            )

        try:
            server_version = await self.get_server_version()
        except ImmichApiError as error:
            detail = (
                "Immich does not expose the server-version endpoint."
                if error.status_code in {404, 405, 501}
                else "Immich server version could not be determined."
            )
            return ImmichCompatibilityReport(status="unknown", detail=detail)

        if server_version.is_compatible:
            return ImmichCompatibilityReport(
                status="compatible",
                server_version=server_version,
                detail=(
                    f"Immich {server_version.label} is within the supported "
                    f"{SUPPORTED_IMMICH_API_VERSION} API range."
                ),
            )
        return ImmichCompatibilityReport(
            status="incompatible",
            server_version=server_version,
            detail=(
                f"Immich {server_version.label} is outside the supported "
                f"{SUPPORTED_IMMICH_API_VERSION} API range."
            ),
        )

    async def sync_capabilities(self) -> SyncCapabilities:
        """Probe optional change-stream support without assuming it exists."""

        try:
            response = await self._request(
                "GET", "/api/sync/capabilities", operation="sync capabilities"
            )
        except ImmichApiError as error:
            if error.status_code in {404, 405, 501}:
                return SyncCapabilities()
            raise
        payload = response.json()
        return SyncCapabilities(
            stream=bool(payload.get("stream", False)),
            acknowledgements=bool(payload.get("acknowledgements", False)),
            bounded_updates=bool(payload.get("boundedUpdates", True)),
        )

    async def iter_sync_events(self, cursor: str | None = None) -> AsyncIterator[SyncEvent]:
        """Read optional newline-delimited events; unsupported streams fail safely."""

        response = await self._request(
            "GET",
            "/api/sync/stream",
            operation="sync stream",
            params={"cursor": cursor} if cursor else None,
        )
        for line in response.text.splitlines():
            if line.strip():
                yield SyncEvent.model_validate_json(line)

    async def acknowledge_sync_event(self, event_id: str) -> None:
        """Acknowledge one event only after its local checkpoint is durable."""

        await self._request(
            "POST",
            "/api/sync/ack",
            operation="sync event acknowledgement",
            json={"id": event_id},
        )

    async def search_assets_page(
        self,
        *,
        size: int = 250,
        cursor: str | None = None,
        filter: Mapping[str, Any] | None = None,
        album_ids: list[UUID] | None = None,
        tag_ids: list[UUID] | None = None,
        trashed: bool | None = None,
        updated_after: datetime | None = None,
        updated_before: datetime | None = None,
        with_exif: bool = False,
    ) -> ImmichAssetSearchPage:
        """Retrieve one Immich 3.2 structured-search page."""

        search_filter: dict[str, Any] = dict(filter or {})
        search_filter.setdefault("trashedAt", {"ne": None} if trashed else {"eq": None})
        if album_ids:
            search_filter["albumIds"] = {"any": [str(album_id) for album_id in album_ids]}
        if tag_ids:
            search_filter["tagIds"] = {"any": [str(tag_id) for tag_id in tag_ids]}
        if updated_after or updated_before:
            search_filter["updatedAt"] = {
                **({"gt": updated_after.isoformat()} if updated_after else {}),
                **({"lt": updated_before.isoformat()} if updated_before else {}),
            }
        payload: dict[str, Any] = {
            "size": size,
            "filter": search_filter,
            "orderBy": {"field": "fileCreatedAt", "direction": "asc"},
            "withExif": with_exif,
            "withPeople": False,
            # Immich hides stack children when this is false. Keep the complete
            # inventory here; stack relationships are still synchronized by
            # the separate stack stage and stripped before asset persistence.
            "withStacked": True,
        }
        if cursor is not None:
            payload["cursor"] = cursor
        response = await self._request(
            "POST",
            "/api/search/metadata",
            operation="search assets",
            json=payload,
        )
        page = ImmichSearchResponse.model_validate(response.json()).assets
        return page.model_copy(update={"request_cursor": cursor})

    async def iter_assets(
        self,
        *,
        page_size: int = 250,
        updated_after: datetime | None = None,
        updated_before: datetime | None = None,
        start_page: int = 1,
    ) -> AsyncIterator[ImmichAsset]:
        """Yield active lightweight assets while guarding against repeated page tokens."""

        async for _, page in self.iter_asset_pages(
            page_size=page_size,
            updated_after=updated_after,
            updated_before=updated_before,
            start_page=start_page,
        ):
            for asset in page.items:
                yield asset

    async def iter_asset_pages(
        self,
        *,
        page_size: int = 250,
        updated_after: datetime | None = None,
        updated_before: datetime | None = None,
        start_page: int = 1,
        start_cursor: str | None = None,
        with_exif: bool = False,
    ) -> AsyncIterator[tuple[int, ImmichAssetSearchPage]]:
        """Yield bounded active-asset pages with their durable page number."""

        page_number = start_page if start_cursor is not None else 1
        cursor = start_cursor
        seen_tokens: set[str] = set()
        while True:
            page = await self.search_assets_page(
                size=page_size,
                cursor=cursor,
                updated_after=updated_after,
                updated_before=updated_before,
                with_exif=with_exif,
            )
            if page_number >= start_page:
                yield page_number, page

            token = page.next_cursor
            if token is None:
                return
            if token in seen_tokens:
                raise ImmichApiError("search assets pagination")
            seen_tokens.add(token)
            cursor = token
            page_number += 1

    async def iter_trashed_assets(self, *, page_size: int = 1000) -> AsyncIterator[ImmichAsset]:
        """Yield the complete live Immich trash and reject leaked active results."""

        cursor: str | None = None
        seen_tokens: set[str] = set()
        while True:
            page = await self.search_assets_page(size=page_size, cursor=cursor, trashed=True)
            for asset in page.items:
                if asset.is_trashed:
                    yield asset

            token = page.next_cursor
            if token is None:
                return
            if token in seen_tokens:
                raise ImmichApiError("search trashed assets pagination")
            seen_tokens.add(token)
            cursor = token

    async def count_assets(
        self,
        *,
        updated_after: datetime | None = None,
        updated_before: datetime | None = None,
    ) -> int | None:
        """Return an authoritative active-library total when the scope supports it."""

        if updated_after is not None or updated_before is not None:
            # Immich statistics cannot represent an update window. Metadata
            # search `total` is page-sized on supported live versions, so an
            # indeterminate incremental total is more truthful than a false one.
            return None
        response = await self._request(
            "GET",
            "/api/assets/statistics",
            operation="count active assets",
            params={"isTrashed": "false"},
        )
        payload = response.json()
        return int(payload["total"])

    async def get_asset(self, asset_id: UUID) -> ImmichAsset:
        """Retrieve live details for one Immich asset."""

        response = await self._request(
            "GET",
            f"/api/assets/{asset_id}",
            operation="get asset",
        )
        return ImmichAsset.model_validate(response.json())

    async def list_duplicate_groups(self) -> list[ImmichDuplicateGroup]:
        """Return the authenticated user's live Immich duplicate groups."""

        response = await self._request(
            "GET",
            "/api/duplicates",
            operation="list duplicate groups",
        )
        return [ImmichDuplicateGroup.model_validate(item) for item in response.json()]

    async def resolve_duplicate_groups(
        self,
        resolutions: list[ImmichDuplicateResolution],
    ) -> list[dict[str, Any]]:
        """Merge metadata and trash reviewed copies through Immich's API."""

        if not resolutions:
            return []
        response = await self._request(
            "POST",
            "/api/duplicates/resolve",
            operation="resolve duplicate groups",
            json={
                "groups": [
                    {
                        "duplicateId": str(item.duplicate_id),
                        "keepAssetIds": [str(asset_id) for asset_id in item.keep_asset_ids],
                        "trashAssetIds": [str(asset_id) for asset_id in item.trash_asset_ids],
                    }
                    for item in resolutions
                ]
            },
        )
        payload = response.json()
        if not isinstance(payload, list):
            raise ImmichApiError("resolve duplicate groups")
        return [item for item in payload if isinstance(item, dict)]

    async def get_thumbnail(
        self,
        asset_id: UUID,
        *,
        size: Literal["thumbnail", "preview", "fullsize"] = "thumbnail",
    ) -> ImmichMedia:
        """Retrieve safe thumbnail or preview bytes for browser proxying."""

        response = await self._request(
            "GET",
            f"/api/assets/{asset_id}/thumbnail",
            operation="get asset thumbnail",
            params={"size": size},
        )
        return ImmichMedia(
            content=response.content,
            media_type=response.headers.get("content-type", "application/octet-stream"),
            etag=response.headers.get("etag"),
            cache_control=response.headers.get("cache-control"),
        )

    async def get_original(self, asset_id: UUID) -> ImmichMedia:
        """Retrieve the original/full-size asset for the bounded viewer proxy."""

        response = await self._request(
            "GET",
            f"/api/assets/{asset_id}/original",
            operation="get original asset",
        )
        return ImmichMedia(
            content=response.content,
            media_type=response.headers.get("content-type", "application/octet-stream"),
            etag=response.headers.get("etag"),
            cache_control=response.headers.get("cache-control"),
        )

    @asynccontextmanager
    async def stream_asset_media(
        self,
        asset_id: UUID,
        *,
        kind: Literal["original", "video_playback", "preview", "fullsize"],
        request_headers: Mapping[str, str] | None = None,
        chunk_size: int = 1024 * 1024,
    ) -> AsyncIterator[ImmichMediaStream]:
        """Stream original or compatible video media through the shared HTTP pool."""

        attempts = self._settings.immich_retry_attempts
        response: httpx.Response | None = None
        paths = {
            "original": f"/api/assets/{asset_id}/original",
            "video_playback": f"/api/assets/{asset_id}/video/playback",
            "preview": f"/api/assets/{asset_id}/thumbnail?size=preview",
            "fullsize": f"/api/assets/{asset_id}/thumbnail?size=fullsize",
        }
        operations = {
            "original": "stream original asset",
            "video_playback": "stream video playback",
            "preview": "stream asset preview",
            "fullsize": "stream asset full-size image",
        }
        path = paths[kind]
        operation = operations[kind]
        for attempt in range(attempts):
            try:
                request = self._client().build_request(
                    "GET",
                    path,
                    headers=dict(request_headers or {}),
                )
                response = await self._client().send(request, stream=True)
            except httpx.RequestError as error:
                if attempt + 1 >= attempts:
                    raise ImmichApiError(operation) from error
            else:
                if response.status_code not in TRANSIENT_STATUS_CODES:
                    try:
                        response.raise_for_status()
                    except httpx.HTTPStatusError as error:
                        await response.aclose()
                        raise ImmichApiError(operation, response.status_code) from error
                    break
                status_code = response.status_code
                await response.aclose()
                response = None
                if attempt + 1 >= attempts:
                    raise ImmichApiError(operation, status_code)

            backoff = self._settings.immich_retry_backoff_seconds * (2**attempt)
            if backoff:
                await asyncio.sleep(backoff)

        if response is None:
            raise ImmichApiError(operation)

        content_length: int | None = None
        raw_content_length = response.headers.get("content-length")
        if raw_content_length is not None:
            try:
                parsed_length = int(raw_content_length)
            except ValueError:
                pass
            else:
                content_length = parsed_length if parsed_length >= 0 else None

        try:
            yield ImmichMediaStream(
                chunks=response.aiter_bytes(chunk_size),
                status_code=response.status_code,
                media_type=response.headers.get("content-type", "application/octet-stream"),
                content_length=content_length,
                etag=response.headers.get("etag"),
                cache_control=response.headers.get("cache-control"),
                content_range=response.headers.get("content-range"),
                accept_ranges=response.headers.get("accept-ranges"),
                last_modified=response.headers.get("last-modified"),
            )
        except httpx.RequestError as error:
            raise ImmichApiError(operation) from error
        finally:
            await response.aclose()

    async def get_bounded_preview(self, asset_id: UUID, *, max_bytes: int) -> bytes:
        """Read a generated preview with a hard body limit for background indexing."""

        if max_bytes < 1:
            raise ValueError("max_bytes must be positive")
        async with self.stream_asset_media(
            asset_id, kind="preview", chunk_size=min(max_bytes, 1024 * 1024)
        ) as preview:
            if preview.content_length is not None and preview.content_length > max_bytes:
                raise ImmichApiError("asset preview exceeds similarity size limit")
            chunks: list[bytes] = []
            total = 0
            async for chunk in preview.chunks:
                total += len(chunk)
                if total > max_bytes:
                    raise ImmichApiError("asset preview exceeds similarity size limit")
                chunks.append(chunk)
            return b"".join(chunks)

    async def get_bounded_fullsize(self, asset_id: UUID, *, max_bytes: int) -> bytes:
        """Read Immich's optional full-size generated image with a hard body cap."""

        if max_bytes < 1:
            raise ValueError("max_bytes must be positive")
        async with self.stream_asset_media(
            asset_id, kind="fullsize", chunk_size=min(max_bytes, 1024 * 1024)
        ) as media:
            if media.content_length is not None and media.content_length > max_bytes:
                raise ImmichApiError("asset full-size image exceeds similarity size limit")
            chunks: list[bytes] = []
            total = 0
            async for chunk in media.chunks:
                total += len(chunk)
                if total > max_bytes:
                    raise ImmichApiError("asset full-size image exceeds similarity size limit")
                chunks.append(chunk)
            return b"".join(chunks)

    async def get_original_prefix(self, asset_id: UUID, *, max_bytes: int) -> bytes:
        """Read only a bounded original prefix for encoded metadata inspection."""

        if max_bytes < 1:
            raise ValueError("max_bytes must be positive")
        async with self.stream_asset_media(
            asset_id,
            kind="original",
            request_headers={"range": f"bytes=0-{max_bytes - 1}"},
            chunk_size=min(max_bytes, 256 * 1024),
        ) as media:
            chunks: list[bytes] = []
            total = 0
            async for chunk in media.chunks:
                remaining = max_bytes - total
                if remaining <= 0:
                    break
                chunks.append(chunk[:remaining])
                total += min(len(chunk), remaining)
                if total >= max_bytes:
                    break
            return b"".join(chunks)

    @asynccontextmanager
    async def stream_original(
        self,
        asset_id: UUID,
        *,
        chunk_size: int = 1024 * 1024,
    ) -> AsyncIterator[ImmichMediaStream]:
        """Stream an original without buffering it in Companion memory."""

        async with self.stream_asset_media(
            asset_id,
            kind="original",
            chunk_size=chunk_size,
        ) as media:
            yield media

    @asynccontextmanager
    async def stream_video_playback(
        self,
        asset_id: UUID,
        *,
        range_header: str | None = None,
        if_range_header: str | None = None,
        chunk_size: int = 1024 * 1024,
    ) -> AsyncIterator[ImmichMediaStream]:
        """Stream Immich's browser-compatible video, preserving safe range headers."""

        headers = {
            key: value
            for key, value in {
                "range": range_header,
                "if-range": if_range_header,
            }.items()
            if value
        }
        async with self.stream_asset_media(
            asset_id,
            kind="video_playback",
            request_headers=headers,
            chunk_size=chunk_size,
        ) as media:
            yield media

    async def remove_assets_from_album(self, album_id: UUID, asset_ids: list[UUID]) -> None:
        """Remove current members from one album through the supported API."""

        await self._request(
            "DELETE",
            f"/api/albums/{album_id}/assets",
            operation="remove assets from album",
            json={"ids": [str(asset_id) for asset_id in asset_ids]},
        )

    async def add_assets_to_album(self, album_id: UUID, asset_ids: list[UUID]) -> None:
        """Add missing members to one album through the supported API."""

        await self._request(
            "PUT",
            f"/api/albums/{album_id}/assets",
            operation="add assets to album",
            json={"ids": [str(asset_id) for asset_id in asset_ids]},
        )

    async def remove_assets_from_tag(self, tag_id: UUID, asset_ids: list[UUID]) -> None:
        """Remove current members from one tag through the supported API."""

        await self._request(
            "DELETE",
            f"/api/tags/{tag_id}/assets",
            operation="remove assets from tag",
            json={"ids": [str(asset_id) for asset_id in asset_ids]},
        )

    async def add_assets_to_tag(self, tag_id: UUID, asset_ids: list[UUID]) -> None:
        """Add missing members to one tag through the supported API."""

        await self._request(
            "PUT",
            f"/api/tags/{tag_id}/assets",
            operation="add assets to tag",
            json={"ids": [str(asset_id) for asset_id in asset_ids]},
        )

    async def add_tags_to_asset(self, asset_id: UUID, tag_ids: list[UUID]) -> None:
        """Apply a tag set in one Immich transaction to avoid per-tag metadata races."""

        if not tag_ids:
            return
        response = await self._request(
            "PUT", "/api/tags/assets", operation="add tags to asset",
            json={"assetIds": [str(asset_id)], "tagIds": [str(tag_id) for tag_id in tag_ids]},
        )
        expected = {str(tag_id) for tag_id in tag_ids}
        if response.json().get("count") != len(expected):
            # v3 counts changed relationships; v4 counts changed assets.
            # An idempotent request can also report zero on either version.
            asset = await self.get_asset(asset_id)
            present = {str(tag["id"]) for tag in asset.tags if "id" in tag}
            if not expected.issubset(present):
                raise RuntimeError("Immich did not apply every Booru tag")

    async def set_assets_archived(self, asset_ids: list[UUID], archived: bool) -> None:
        """Set archive visibility for a batch through Immich."""

        await self._request(
            "PATCH",
            "/api/assets",
            operation="archive assets" if archived else "unarchive assets",
            json={
                "ids": [str(asset_id) for asset_id in asset_ids],
                "visibility": "archive" if archived else "timeline",
            },
        )

    async def set_assets_favorite(self, asset_ids: list[UUID], favorite: bool) -> None:
        """Set favorite state for a batch through Immich."""

        await self._request(
            "PATCH",
            "/api/assets",
            operation="favorite assets" if favorite else "unfavorite assets",
            json={
                "ids": [str(asset_id) for asset_id in asset_ids],
                "isFavorite": favorite,
            },
        )

    async def trash_assets(self, asset_ids: list[UUID]) -> None:
        """Move a batch to trash without permanent deletion."""

        await self._request(
            "DELETE",
            "/api/assets",
            operation="trash assets",
            json={"ids": [str(asset_id) for asset_id in asset_ids], "force": False},
        )

    async def restore_assets(self, asset_ids: list[UUID]) -> None:
        """Restore a batch from trash through Immich."""

        await self._request(
            "POST",
            "/api/trash/restore/assets",
            operation="restore assets",
            json={"ids": [str(asset_id) for asset_id in asset_ids]},
        )

    async def permanently_delete_assets(self, asset_ids: list[UUID]) -> None:
        """Permanently delete a reviewed batch of assets through Immich."""

        await self._request(
            "DELETE",
            "/api/assets",
            operation="permanently delete assets",
            json={"ids": [str(asset_id) for asset_id in asset_ids], "force": True},
        )

    async def empty_trash(self) -> int:
        """Ask Immich to permanently empty the current API user's trash."""

        response = await self._request(
            "POST",
            "/api/trash/empty",
            operation="empty trash",
        )
        if not response.content:
            return 0
        payload = response.json()
        return int(payload.get("count", 0)) if isinstance(payload, dict) else 0

    async def list_album_catalog(self) -> list[ImmichAlbum]:
        """Fetch the compact album catalog before any media traversal."""

        response = await self._request("GET", "/api/albums", operation="list albums")
        return [ImmichAlbum.model_validate(payload) for payload in response.json()]

    async def get_album(self, album_id: UUID) -> ImmichAlbum:
        """Fetch one album through Immich's supported API."""

        response = await self._request(
            "GET",
            f"/api/albums/{album_id}",
            operation="get album",
            params={"withoutAssets": True},
        )
        return ImmichAlbum.model_validate(response.json())

    async def list_libraries(self) -> list[ImmichLibrary]:
        """Fetch libraries through Immich for user-facing policy selection."""

        response = await self._request("GET", "/api/libraries", operation="list libraries")
        return [ImmichLibrary.model_validate(payload) for payload in response.json()]

    async def create_album(self, name: str, description: str = "") -> ImmichAlbum:
        response = await self._request(
            "POST", "/api/albums", operation="create album",
            json={"albumName": name, "description": description, "assetIds": []},
        )
        return ImmichAlbum.model_validate(response.json())

    async def update_album(self, album_id: UUID, *, name: str | None = None,
                           description: str | None = None) -> ImmichAlbum:
        payload: dict[str, Any] = {}
        if name is not None:
            payload["albumName"] = name
        if description is not None:
            payload["description"] = description
        response = await self._request(
            "PATCH", f"/api/albums/{album_id}", operation="update album", json=payload,
        )
        return ImmichAlbum.model_validate(response.json())

    async def delete_album(self, album_id: UUID) -> None:
        await self._request("DELETE", f"/api/albums/{album_id}", operation="delete album")

    async def list_albums_for_asset(self, asset_id: UUID) -> list[ImmichAlbum]:
        """Retrieve the albums containing one asset through the supported API."""

        response = await self._request(
            "GET",
            "/api/albums",
            operation="list albums for asset",
            params={"assetId": str(asset_id)},
        )
        return [ImmichAlbum.model_validate(payload) for payload in response.json()]

    async def iter_album_asset_ids(
        self,
        album_id: UUID,
        *,
        page_size: int = 1000,
        start_page: int = 1,
    ) -> AsyncIterator[list[UUID]]:
        """Yield bounded album-membership pages through metadata search."""

        page_number = 1
        cursor: str | None = None
        seen_tokens: set[str] = set()
        while True:
            page = await self.search_assets_page(
                size=page_size,
                cursor=cursor,
                album_ids=[album_id],
            )
            if page_number >= start_page:
                yield [asset.id for asset in page.items]
            if page.next_cursor is None:
                return
            if page.next_cursor in seen_tokens:
                raise ImmichApiError("album membership pagination")
            seen_tokens.add(page.next_cursor)
            cursor = page.next_cursor
            page_number += 1

    async def list_albums(self, assets: list[ImmichAsset]) -> list[ImmichAlbum]:
        """Compatibility helper returning catalogs with resolved memberships."""

        albums = await self.list_album_catalog()
        synchronized_ids = {asset.id for asset in assets}
        resolved: list[ImmichAlbum] = []
        for album in albums:
            asset_ids: list[UUID] = []
            async for page_ids in self.iter_album_asset_ids(album.id):
                asset_ids.extend(asset_id for asset_id in page_ids if asset_id in synchronized_ids)
            resolved.append(album.model_copy(update={"asset_ids": asset_ids}))
        return resolved

    async def list_stacks(self) -> list[ImmichStack]:
        """Compatibility helper that materializes the streamed stack traversal."""

        return [stack async for stack in self.iter_stacks()]

    async def iter_stacks(self) -> AsyncIterator[ImmichStack]:
        """Stream stacks one at a time from Immich's unpaginated array response."""

        attempts = self._settings.immich_retry_attempts
        for attempt in range(attempts):
            yielded = False
            try:
                async with self._client().stream("GET", "/api/stacks") as response:
                    if response.status_code in TRANSIENT_STATUS_CODES:
                        if attempt + 1 >= attempts:
                            raise ImmichApiError("list stacks", response.status_code)
                    else:
                        try:
                            response.raise_for_status()
                        except httpx.HTTPStatusError as error:
                            raise ImmichApiError("list stacks", response.status_code) from error
                        async for payload in _iter_json_array(response):
                            yielded = True
                            yield ImmichStack.model_validate(payload)
                        return
            except (httpx.RequestError, JSONDecodeError) as error:
                if yielded or attempt + 1 >= attempts:
                    raise ImmichApiError("list stacks") from error

            backoff = self._settings.immich_retry_backoff_seconds * (2**attempt)
            if backoff:
                await asyncio.sleep(backoff)

        raise ImmichApiError("list stacks")

    async def create_stack(self, asset_ids: list[UUID]) -> None:
        """Create one Immich stack from the selected assets."""

        await self._request(
            "POST",
            "/api/stacks",
            json={"assetIds": [str(asset_id) for asset_id in asset_ids]},
            operation="create stack",
        )

    async def remove_asset_from_stack(self, stack_id: UUID, asset_id: UUID) -> None:
        """Remove one asset from a stack through Immich's stack API."""

        await self._request(
            "DELETE",
            f"/api/stacks/{stack_id}/assets/{asset_id}",
            operation="remove asset from stack",
        )

    async def update_stack_primary(self, stack_id: UUID, asset_id: UUID) -> None:
        """Promote an existing member before removing a stack primary."""

        await self._request(
            "PATCH",
            f"/api/stacks/{stack_id}",
            json={"primaryAssetId": str(asset_id)},
            operation="update stack primary",
        )

    async def delete_stack(self, stack_id: UUID) -> None:
        """Remove an entire stack while preserving its assets."""

        await self._request(
            "DELETE",
            f"/api/stacks/{stack_id}",
            operation="remove stack",
        )

    async def list_tag_catalog(self) -> list[ImmichTag]:
        """Fetch the compact tag catalog before any media traversal."""

        response = await self._request("GET", "/api/tags", operation="list tags")
        return [ImmichTag.model_validate(payload) for payload in response.json()]

    async def create_tag(self, name: str, color: str | None = None,
                         parent_id: UUID | None = None) -> ImmichTag:
        payload: dict[str, Any] = {"name": name}
        if color is not None:
            payload["color"] = color
        if parent_id is not None:
            payload["parentId"] = str(parent_id)
        response = await self._request("POST", "/api/tags", operation="create tag", json=payload)
        return ImmichTag.model_validate(response.json())

    async def update_tag(self, tag_id: UUID, *, color: str | None = None) -> ImmichTag:
        payload: dict[str, Any] = {}
        if color is not None:
            payload["color"] = color
        response = await self._request(
            "PATCH", f"/api/tags/{tag_id}", operation="update tag", json=payload,
        )
        return ImmichTag.model_validate(response.json())

    async def delete_tag(self, tag_id: UUID) -> None:
        await self._request("DELETE", f"/api/tags/{tag_id}", operation="delete tag")

    async def iter_tag_asset_ids(
        self,
        tag_id: UUID,
        *,
        page_size: int = 1000,
        start_page: int = 1,
    ) -> AsyncIterator[list[UUID]]:
        """Yield bounded tag-membership pages through metadata search."""

        page_number = 1
        cursor: str | None = None
        seen_tokens: set[str] = set()
        while True:
            page = await self.search_assets_page(
                size=page_size,
                cursor=cursor,
                tag_ids=[tag_id],
            )
            if page_number >= start_page:
                yield [asset.id for asset in page.items]
            if page.next_cursor is None:
                return
            if page.next_cursor in seen_tokens:
                raise ImmichApiError("tag membership pagination")
            seen_tokens.add(page.next_cursor)
            cursor = page.next_cursor
            page_number += 1

    async def list_tags(self, assets: list[ImmichAsset]) -> list[ImmichTag]:
        """Compatibility helper returning catalogs with resolved memberships."""

        tags = await self.list_tag_catalog()
        synchronized_ids = {asset.id for asset in assets}
        resolved: list[ImmichTag] = []
        for tag in tags:
            asset_ids: list[UUID] = []
            async for page_ids in self.iter_tag_asset_ids(tag.id):
                asset_ids.extend(asset_id for asset_id in page_ids if asset_id in synchronized_ids)
            resolved.append(tag.model_copy(update={"asset_ids": asset_ids}))
        return resolved

    def public_asset_url(self, asset_id: UUID) -> str | None:
        """Build an optional browser-facing link without exposing the API key."""

        if self._settings.immich_public_url is None:
            return None
        return f"{str(self._settings.immich_public_url).rstrip('/')}/photos/{asset_id}"


# Backward-compatible name retained for existing imports while the API client expands.
ImmichHealthClient = ImmichApiClient
