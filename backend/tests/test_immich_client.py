"""Contract tests for the centralized Immich API boundary."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from uuid import UUID

import httpx
import pytest

from companion.config import Settings
from companion.immich import (
    ImmichApiClient,
    ImmichApiError,
    ImmichAsset,
    ImmichDuplicateResolution,
)

ASSET_ONE = UUID("11111111-1111-4111-8111-111111111111")
ASSET_TWO = UUID("22222222-2222-4222-8222-222222222222")
ALBUM_ONE = UUID("44444444-4444-4444-8444-444444444444")


def settings(**overrides: object) -> Settings:
    values: dict[str, object] = {
        "immich_url": "http://immich.test",
        "immich_public_url": "https://photos.example.test/base/",
        "immich_api_key": "private-test-key",
        "immich_retry_attempts": 3,
        "immich_retry_backoff_seconds": 0,
    }
    values.update(overrides)
    return Settings(**values)


def asset_payload(asset_id: UUID, filename: str) -> dict[str, object]:
    return {
        "id": str(asset_id),
        "ownerId": "33333333-3333-4333-8333-333333333333",
        "type": "IMAGE",
        "originalFileName": filename,
        "originalPath": f"upload/library/{filename}",
        "originalMimeType": "image/jpeg",
        "checksum": "base64-checksum",
        "width": 2048,
        "height": 1365,
        "fileCreatedAt": "2026-08-20T12:00:00Z",
        "fileModifiedAt": "2026-08-20T12:00:00Z",
        "localDateTime": "2026-08-20T08:00:00-04:00",
        "createdAt": "2026-08-20T12:01:00Z",
        "updatedAt": "2026-08-20T12:02:00Z",
        "isFavorite": False,
        "isArchived": False,
        "isTrashed": False,
        "isOffline": False,
        "isEdited": False,
        "hasMetadata": True,
        "visibility": "timeline",
        "thumbhash": "hash",
        "duration": None,
        "exifInfo": {"fileSizeInByte": 4096, "make": "Test Camera"},
        "people": [],
        "tags": [],
    }


def album_payload(album_id: UUID = ALBUM_ONE) -> dict[str, object]:
    return {
        "id": str(album_id),
        "albumName": "Family",
        "description": "Summer archive",
        "albumThumbnailAssetId": str(ASSET_ONE),
        "assetCount": 14,
        "createdAt": "2026-08-20T12:01:00Z",
        "updatedAt": "2026-08-20T12:02:00Z",
    }


@pytest.mark.asyncio
async def test_bounded_similarity_preview_uses_generated_media_and_rejects_large_bodies() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == f"/api/assets/{ASSET_ONE}/thumbnail"
        assert request.url.params["size"] == "preview"
        return httpx.Response(200, content=b"preview bytes")

    client = ImmichApiClient(settings(), transport=httpx.MockTransport(handler))
    assert await client.get_bounded_preview(ASSET_ONE, max_bytes=13) == b"preview bytes"
    with pytest.raises(ImmichApiError, match="size limit"):
        await client.get_bounded_preview(ASSET_ONE, max_bytes=7)
    await client.aclose()


@pytest.mark.asyncio
async def test_bounded_fullsize_uses_optional_generated_media_and_rejects_large_bodies() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == f"/api/assets/{ASSET_ONE}/thumbnail"
        assert request.url.params["size"] == "fullsize"
        return httpx.Response(200, content=b"transcoded JPEG")

    client = ImmichApiClient(settings(), transport=httpx.MockTransport(handler))
    assert await client.get_bounded_fullsize(ASSET_ONE, max_bytes=15) == b"transcoded JPEG"
    with pytest.raises(ImmichApiError, match="size limit"):
        await client.get_bounded_fullsize(ASSET_ONE, max_bytes=5)
    await client.aclose()


@pytest.mark.asyncio
async def test_original_prefix_uses_range_and_never_buffers_beyond_limit() -> None:
    body = b"0123456789abcdef"

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == f"/api/assets/{ASSET_ONE}/original"
        assert request.headers["range"] == "bytes=0-7"
        # Deliberately ignore the Range request to prove the client still caps reads.
        return httpx.Response(200, content=body)

    client = ImmichApiClient(settings(), transport=httpx.MockTransport(handler))
    assert await client.get_original_prefix(ASSET_ONE, max_bytes=8) == b"01234567"
    await client.aclose()


@pytest.mark.asyncio
async def test_get_album_is_typed_and_uses_the_supported_api() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.headers["x-api-key"] == "private-test-key"
        assert request.url.path == f"/api/albums/{ALBUM_ONE}"
        assert request.url.params["withoutAssets"] == "true"
        return httpx.Response(200, json=album_payload())

    client = ImmichApiClient(settings(), transport=httpx.MockTransport(handler))
    album = await client.get_album(ALBUM_ONE)

    assert album.id == ALBUM_ONE
    assert album.album_name == "Family"
    assert album.album_thumbnail_asset_id == ASSET_ONE
    assert album.asset_count == 14


@pytest.mark.asyncio
async def test_album_null_description_is_normalized_at_immich_boundary() -> None:
    def handler(_request: httpx.Request) -> httpx.Response:
        payload = album_payload()
        payload["description"] = None
        payload["additive32Field"] = {"future": True}
        return httpx.Response(200, json=payload)

    client = ImmichApiClient(settings(), transport=httpx.MockTransport(handler))
    album = await client.get_album(ALBUM_ONE)

    assert album.description == ""
    assert album.model_extra == {"additive32Field": {"future": True}}


@pytest.mark.asyncio
async def test_album_and_tag_updates_use_patch_endpoints() -> None:
    tag_id = UUID("66666666-6666-4666-8666-666666666666")
    requests: list[tuple[str, str, dict[str, object]]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        requests.append((request.method, request.url.path, body))
        if request.url.path.startswith("/api/albums/"):
            payload = album_payload()
            payload.update(
                {
                    "albumName": body.get("albumName", "Family"),
                    "description": body.get("description", ""),
                }
            )
            return httpx.Response(200, json=payload)
        return httpx.Response(
            200,
            json={
                "id": str(tag_id),
                "name": "Review",
                "value": "Review",
                "color": body.get("color"),
            },
        )

    client = ImmichApiClient(settings(), transport=httpx.MockTransport(handler))
    await client.update_album(ALBUM_ONE, name="Updated", description="Archive")
    await client.update_tag(tag_id, color="#334455")

    assert requests == [
        ("PATCH", f"/api/albums/{ALBUM_ONE}", {"albumName": "Updated", "description": "Archive"}),
        ("PATCH", f"/api/tags/{tag_id}", {"color": "#334455"}),
    ]


@pytest.mark.asyncio
async def test_metadata_search_is_typed_authenticated_and_paginated() -> None:
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        assert request.headers["x-api-key"] == "private-test-key"
        assert request.url.path == "/api/search/metadata"
        body = json.loads(request.content)
        assert body["withExif"] is False
        assert body["withPeople"] is False
        assert body["withStacked"] is True
        assert body["filter"] == {"trashedAt": {"eq": None}}
        assert body["orderBy"] == {"field": "fileCreatedAt", "direction": "asc"}
        assert "page" not in body and "withDeleted" not in body
        page = 2 if body.get("cursor") == "opaque-next" else 1
        item = asset_payload(ASSET_ONE if page == 1 else ASSET_TWO, f"page-{page}.jpg")
        return httpx.Response(
            200,
            json={
                "assets": {
                    "count": 1,
                    "total": 2,
                    "facets": [],
                    "items": [item],
                    "nextCursor": "opaque-next" if page == 1 else None,
                },
                "albums": {"total": 0, "count": 0, "items": [], "facets": []},
            },
        )

    client = ImmichApiClient(settings(), transport=httpx.MockTransport(handler))
    assets = [asset async for asset in client.iter_assets(page_size=25)]

    assert [asset.id for asset in assets] == [ASSET_ONE, ASSET_TWO]
    assert assets[0].original_file_name == "page-1.jpg"
    assert len(requests) == 2


@pytest.mark.asyncio
async def test_structured_search_preserves_or_and_relation_match_operators() -> None:
    requested_filter = {
        "albumIds": {"any": [str(ALBUM_ONE)]},
        "or": [
            {"tagIds": {"all": [str(ASSET_ONE), str(ASSET_TWO)]}},
            {"personIds": {"none": [str(ASSET_TWO)]}},
        ],
    }

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        assert body["filter"] == {
            **requested_filter,
            "trashedAt": {"eq": None},
        }
        assert "page" not in body and "tagIds" not in body
        return httpx.Response(200, json={"assets": {"count": 0, "total": 0, "items": []}})

    client = ImmichApiClient(settings(), transport=httpx.MockTransport(handler))
    result = await client.search_assets_page(filter=requested_filter)

    assert result.items == []


@pytest.mark.asyncio
async def test_resume_replays_cursor_pages_before_saved_page() -> None:
    cursors: list[str | None] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        cursor = body.get("cursor")
        cursors.append(cursor)
        next_cursor = {
            None: "cursor-two",
            "cursor-two": "cursor-three",
            "cursor-three": None,
        }[cursor]
        return httpx.Response(
            200,
            json={"assets": {"count": 0, "total": 0, "items": [], "nextCursor": next_cursor}},
        )

    client = ImmichApiClient(settings(), transport=httpx.MockTransport(handler))
    pages = [number async for number, _ in client.iter_asset_pages(start_page=3)]

    assert pages == [3]
    assert cursors == [None, "cursor-two", "cursor-three"]


@pytest.mark.asyncio
async def test_resume_uses_saved_cursor_without_replaying_prior_pages() -> None:
    seen: list[str | None] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        seen.append(body.get("cursor"))
        return httpx.Response(
            200,
            json={"assets": {"count": 0, "total": 0, "items": [], "nextCursor": None}},
        )

    client = ImmichApiClient(settings(), transport=httpx.MockTransport(handler))
    pages = [
        number async for number, _ in client.iter_asset_pages(start_page=3, start_cursor="saved")
    ]

    assert pages == [3]
    assert seen == ["saved"]


@pytest.mark.asyncio
async def test_on_demand_metadata_traversal_can_request_file_sizes() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        assert body["withExif"] is True
        return httpx.Response(
            200,
            json={
                "assets": {
                    "count": 1,
                    "total": 1,
                    "items": [asset_payload(ASSET_ONE, "sized.jpg")],
                    "nextCursor": None,
                }
            },
        )

    client = ImmichApiClient(settings(), transport=httpx.MockTransport(handler))
    pages = [page async for _, page in client.iter_asset_pages(with_exif=True)]

    assert pages[0].items[0].file_size_bytes == 4096


@pytest.mark.asyncio
async def test_full_asset_count_uses_statistics_and_window_count_is_indeterminate() -> None:
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        assert request.url.path == "/api/assets/statistics"
        assert request.url.params["isTrashed"] == "false"
        return httpx.Response(200, json={"total": 64, "images": 60, "videos": 4})

    client = ImmichApiClient(settings(), transport=httpx.MockTransport(handler))

    assert await client.count_assets() == 64
    assert await client.count_assets(updated_after=datetime.now(UTC)) is None
    assert len(requests) == 1


@pytest.mark.asyncio
async def test_trashed_assets_use_structured_filter_and_drop_active_leaks() -> None:
    payloads: list[dict[str, object]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        payloads.append(body)
        page = 2 if body.get("cursor") == "opaque-trash" else 1
        active = asset_payload(ASSET_ONE, "active.jpg")
        trashed = asset_payload(ASSET_TWO, "trashed.jpg")
        trashed["isTrashed"] = True
        return httpx.Response(
            200,
            json={
                "assets": {
                    "count": 2 if page == 1 else 1,
                    "total": 2 if page == 1 else 1,
                    "items": [active, trashed] if page == 1 else [trashed],
                    "nextCursor": "opaque-trash" if page == 1 else None,
                }
            },
        )

    client = ImmichApiClient(settings(), transport=httpx.MockTransport(handler))
    assets = [asset async for asset in client.iter_trashed_assets(page_size=48)]

    assert [asset.id for asset in assets] == [ASSET_TWO, ASSET_TWO]
    assert payloads == [
        {
            "size": 48,
            "filter": {"trashedAt": {"ne": None}},
            "orderBy": {"field": "fileCreatedAt", "direction": "asc"},
            "withExif": False,
            "withPeople": False,
            "withStacked": True,
        },
        {
            "size": 48,
            "cursor": "opaque-trash",
            "filter": {"trashedAt": {"ne": None}},
            "orderBy": {"field": "fileCreatedAt", "direction": "asc"},
            "withExif": False,
            "withPeople": False,
            "withStacked": True,
        },
    ]


@pytest.mark.asyncio
async def test_incremental_metadata_window_is_bounded_in_request_payload() -> None:
    lower = datetime(2026, 8, 26, 11, 55, tzinfo=UTC)
    upper = datetime(2026, 8, 26, 12, 0, tzinfo=UTC)

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        assert body["filter"]["updatedAt"] == {"gt": lower.isoformat(), "lt": upper.isoformat()}
        return httpx.Response(
            200,
            json={
                "assets": {
                    "count": 0,
                    "total": 0,
                    "items": [],
                    "nextCursor": None,
                }
            },
        )

    client = ImmichApiClient(settings(), transport=httpx.MockTransport(handler))
    assets = [
        asset
        async for asset in client.iter_assets(
            updated_after=lower,
            updated_before=upper,
        )
    ]

    assert assets == []


@pytest.mark.asyncio
async def test_optional_sync_stream_is_typed_and_acknowledged() -> None:
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if request.url.path == "/api/sync/capabilities":
            return httpx.Response(200, json={"stream": True, "acknowledgements": True})
        if request.url.path == "/api/sync/stream":
            return httpx.Response(
                200,
                text='{"id":"evt-1","kind":"asset_deleted","entity_id":"' + str(ASSET_ONE) + '"}\n',
            )
        assert request.url.path == "/api/sync/ack"
        assert json.loads(request.content) == {"id": "evt-1"}
        return httpx.Response(204)

    client = ImmichApiClient(settings(), transport=httpx.MockTransport(handler))
    capabilities = await client.sync_capabilities()
    events = [event async for event in client.iter_sync_events("cursor-1")]
    await client.acknowledge_sync_event(events[0].id)

    assert capabilities.stream is True
    assert events[0].kind == "asset_deleted"
    assert requests[1].url.params["cursor"] == "cursor-1"


@pytest.mark.parametrize("minor", [2])
@pytest.mark.asyncio
async def test_server_version_is_typed_and_reports_supported_api_line(minor: int) -> None:
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        assert request.headers["x-api-key"] == "private-test-key"
        assert request.url.path == "/api/server/version"
        return httpx.Response(
            200,
            json={"major": 3, "minor": minor, "patch": 4, "prerelease": None},
        )

    client = ImmichApiClient(settings(), transport=httpx.MockTransport(handler))
    version = await client.get_server_version()
    report = await client.compatibility_report()

    assert version.label == f"3.{minor}.4"
    assert version.is_compatible is True
    assert report.status == "compatible"
    assert report.server_version is not None
    assert report.server_version.patch == 4
    assert len(requests) == 2


@pytest.mark.parametrize(
    ("version_payload", "label"),
    [
        ({"major": 3, "minor": 3, "patch": 0, "prerelease": None}, "3.3.0"),
        ({"major": 3, "minor": 1, "patch": 9, "prerelease": None}, "3.1.9"),
        ({"major": 3, "minor": 1, "patch": 9, "prerelease": 2}, "3.1.9-prerelease.2"),
        ({"major": 3, "minor": 2, "patch": 0, "prerelease": 1}, "3.2.0-prerelease.1"),
        ({"major": 4, "minor": 0, "patch": 0, "prerelease": None}, "4.0.0"),
    ],
)
@pytest.mark.asyncio
async def test_server_version_report_marks_other_api_lines_incompatible(
    version_payload: dict[str, int | None],
    label: str,
) -> None:
    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json=version_payload,
        )

    client = ImmichApiClient(settings(), transport=httpx.MockTransport(handler))
    report = await client.compatibility_report()

    assert report.status == "incompatible"
    assert report.server_version is not None
    assert report.server_version.label == label
    assert report.supported_api_version == "3.2.x"


@pytest.mark.asyncio
async def test_server_version_report_is_unknown_when_endpoint_is_unavailable() -> None:
    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(404, json={"message": "Not found"})

    client = ImmichApiClient(settings(), transport=httpx.MockTransport(handler))
    report = await client.compatibility_report()

    assert report.status == "unknown"
    assert report.server_version is None
    assert "does not expose" in report.detail


@pytest.mark.asyncio
async def test_transient_retries_are_bounded_and_secrets_are_redacted() -> None:
    attempts = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        return httpx.Response(503, json={"message": "try later"})

    client = ImmichApiClient(settings(), transport=httpx.MockTransport(handler))

    with pytest.raises(ImmichApiError) as raised:
        await client.search_assets_page()

    assert attempts == 3
    assert raised.value.status_code == 503
    assert "private-test-key" not in str(raised.value)
    assert "immich.test" not in str(raised.value)


@pytest.mark.asyncio
async def test_detail_and_thumbnail_contracts_preserve_safe_media_metadata() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == f"/api/assets/{ASSET_ONE}":
            return httpx.Response(200, json=asset_payload(ASSET_ONE, "detail.jpg"))
        if request.url.path == f"/api/assets/{ASSET_ONE}/thumbnail":
            assert request.url.params["size"] == "preview"
            return httpx.Response(
                200,
                content=b"preview-bytes",
                headers={
                    "content-type": "image/webp",
                    "etag": '"preview-etag"',
                    "cache-control": "private, max-age=60",
                },
            )
        assert request.url.path == f"/api/assets/{ASSET_ONE}/original"
        return httpx.Response(
            200,
            content=b"original-bytes",
            headers={"content-type": "image/jpeg"},
        )

    client = ImmichApiClient(settings(), transport=httpx.MockTransport(handler))
    detail = await client.get_asset(ASSET_ONE)
    media = await client.get_thumbnail(ASSET_ONE, size="preview")
    original = await client.get_original(ASSET_ONE)

    assert detail.original_file_name == "detail.jpg"
    assert media.content == b"preview-bytes"
    assert media.media_type == "image/webp"
    assert media.etag == '"preview-etag"'
    assert original.content == b"original-bytes"
    assert original.media_type == "image/jpeg"
    assert (
        client.public_asset_url(ASSET_ONE) == f"https://photos.example.test/base/photos/{ASSET_ONE}"
    )


@pytest.mark.asyncio
async def test_asset_detail_tracks_tag_field_presence_and_album_membership_endpoint() -> None:
    album_id = UUID("44444444-4444-4444-8444-444444444444")

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == f"/api/assets/{ASSET_ONE}":
            payload = asset_payload(ASSET_ONE, "detail.jpg")
            payload["tags"] = [{"id": str(UUID("66666666-6666-4666-8666-666666666666"))}]
            return httpx.Response(200, json=payload)
        assert request.url.path == "/api/albums"
        assert request.url.params["assetId"] == str(ASSET_ONE)
        return httpx.Response(
            200,
            json=[
                {
                    "id": str(album_id),
                    "albumName": "Review",
                    "assetCount": 1,
                    "createdAt": "2026-08-20T12:00:00Z",
                    "updatedAt": "2026-08-20T12:00:00Z",
                }
            ],
        )

    client = ImmichApiClient(settings(), transport=httpx.MockTransport(handler))
    detail = await client.get_asset(ASSET_ONE)
    albums = await client.list_albums_for_asset(ASSET_ONE)

    assert detail.includes_tags is True
    assert albums[0].id == album_id


@pytest.mark.asyncio
async def test_requests_reuse_one_http_client_connection_pool() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == f"/api/assets/{ASSET_ONE}"
        return httpx.Response(200, json=asset_payload(ASSET_ONE, "detail.jpg"))

    client = ImmichApiClient(settings(), transport=httpx.MockTransport(handler))

    await client.get_asset(ASSET_ONE)
    shared_client = client._http_client
    await client.get_asset(ASSET_ONE)

    assert shared_client is not None
    assert client._http_client is shared_client
    await client.aclose()
    assert client._http_client is None


@pytest.mark.asyncio
async def test_album_memberships_use_paged_metadata_search() -> None:
    album_id = UUID("44444444-4444-4444-8444-444444444444")

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            assert request.url.path == "/api/albums"
            return httpx.Response(
                200,
                json=[
                    {
                        "id": str(album_id),
                        "albumName": "Overlap A",
                        "description": "Test album",
                        "albumThumbnailAssetId": str(ASSET_ONE),
                        "assetCount": 1,
                        "createdAt": "2026-08-20T12:00:00Z",
                        "updatedAt": "2026-08-20T12:00:00Z",
                    }
                ],
            )
        body = json.loads(request.content)
        assert body["filter"]["albumIds"] == {"any": [str(album_id)]}
        assert body["size"] == 1000
        return httpx.Response(
            200,
            json={
                "assets": {
                    "count": 1,
                    "total": 1,
                    "items": [asset_payload(ASSET_ONE, "album-member.png")],
                    "nextCursor": None,
                }
            },
        )

    client = ImmichApiClient(settings(), transport=httpx.MockTransport(handler))
    asset = ImmichAsset.model_validate(asset_payload(ASSET_ONE, "album-member.png"))
    albums = await client.list_albums([asset])

    assert len(albums) == 1
    assert albums[0].album_name == "Overlap A"
    assert albums[0].asset_ids == [ASSET_ONE]


@pytest.mark.asyncio
async def test_stack_contract_includes_all_typed_members() -> None:
    stack_id = UUID("55555555-5555-4555-8555-555555555555")
    content = json.dumps(
        [
            {
                "id": str(stack_id),
                "primaryAssetId": str(ASSET_ONE),
                "assets": [
                    asset_payload(ASSET_ONE, "stack-primary.png"),
                    asset_payload(ASSET_TWO, "stack-child.png"),
                ],
            }
        ]
    ).encode()

    class ChunkedStream(httpx.AsyncByteStream):
        async def __aiter__(self):
            for index in range(0, len(content), 37):
                yield content[index : index + 37]

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == f"/api/assets/{ASSET_ONE}":
            return httpx.Response(200, json=asset_payload(ASSET_ONE, "before-stacks.png"))
        assert request.url.path == "/api/stacks"
        return httpx.Response(200, stream=ChunkedStream())

    client = ImmichApiClient(settings(), transport=httpx.MockTransport(handler))
    await client.get_asset(ASSET_ONE)
    stacks = await client.list_stacks()

    assert len(stacks) == 1
    assert stacks[0].primary_asset_id == ASSET_ONE
    assert [asset.id for asset in stacks[0].assets] == [ASSET_ONE, ASSET_TWO]
    assert stacks[0].assets[0].model_extra is None


@pytest.mark.asyncio
async def test_original_stream_is_chunked_and_reuses_the_shared_client() -> None:
    payload = b"0123456789"

    class OriginalStream(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield payload[:3]
            yield payload[3:]

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == f"/api/assets/{ASSET_ONE}":
            return httpx.Response(200, json=asset_payload(ASSET_ONE, "streamed.jpg"))
        assert request.url.path == f"/api/assets/{ASSET_ONE}/original"
        return httpx.Response(
            200,
            stream=OriginalStream(),
            headers={"content-type": "image/jpeg", "content-length": str(len(payload))},
        )

    client = ImmichApiClient(settings(), transport=httpx.MockTransport(handler))

    async with client.stream_original(ASSET_ONE, chunk_size=4) as original:
        chunks = [chunk async for chunk in original.chunks]
        shared_client = client._http_client

    assert b"".join(chunks) == payload
    assert all(len(chunk) <= 4 for chunk in chunks)
    assert original.status_code == 200
    assert original.content_length == len(payload)
    assert original.media_type == "image/jpeg"
    assert shared_client is not None
    await client.get_asset(ASSET_ONE)
    assert client._http_client is shared_client


@pytest.mark.asyncio
async def test_video_playback_stream_forwards_range_and_preserves_partial_metadata() -> None:
    payload = b"video-range"

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == f"/api/assets/{ASSET_ONE}/video/playback"
        assert request.headers["range"] == "bytes=10-20"
        assert request.headers["if-range"] == '"video-etag"'
        return httpx.Response(
            206,
            content=payload,
            headers={
                "content-type": "video/mp4",
                "content-length": str(len(payload)),
                "content-range": "bytes 10-20/100",
                "accept-ranges": "bytes",
                "etag": '"video-etag"',
                "cache-control": "private, max-age=600",
            },
        )

    client = ImmichApiClient(settings(), transport=httpx.MockTransport(handler))

    async with client.stream_video_playback(
        ASSET_ONE,
        range_header="bytes=10-20",
        if_range_header='"video-etag"',
    ) as media:
        chunks = [chunk async for chunk in media.chunks]

    assert b"".join(chunks) == payload
    assert media.status_code == 206
    assert media.media_type == "video/mp4"
    assert media.content_range == "bytes 10-20/100"
    assert media.accept_ranges == "bytes"
    assert media.etag == '"video-etag"'
    assert media.cache_control == "private, max-age=600"


@pytest.mark.asyncio
async def test_stack_mutations_use_supported_stack_routes() -> None:
    stack_id = UUID("55555555-5555-4555-8555-555555555555")
    requests: list[tuple[str, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append((request.method, request.url.path))
        return httpx.Response(204)

    client = ImmichApiClient(settings(), transport=httpx.MockTransport(handler))
    await client.remove_asset_from_stack(stack_id, ASSET_TWO)
    await client.update_stack_primary(stack_id, ASSET_ONE)
    await client.delete_stack(stack_id)

    assert requests == [
        ("DELETE", f"/api/stacks/{stack_id}/assets/{ASSET_TWO}"),
        ("PATCH", f"/api/stacks/{stack_id}"),
        ("DELETE", f"/api/stacks/{stack_id}"),
    ]


@pytest.mark.asyncio
async def test_tag_memberships_use_paged_metadata_search() -> None:
    tag_id = UUID("66666666-6666-4666-8666-666666666666")

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            assert request.url.path == "/api/tags"
            return httpx.Response(
                200,
                json=[
                    {
                        "id": str(tag_id),
                        "name": "Review",
                        "value": "Review",
                        "color": "#d97706",
                    }
                ],
            )
        body = json.loads(request.content)
        assert body["filter"]["tagIds"] == {"any": [str(tag_id)]}
        assert body["size"] == 1000
        return httpx.Response(
            200,
            json={
                "assets": {
                    "count": 1,
                    "total": 1,
                    "items": [asset_payload(ASSET_ONE, "tagged.png")],
                    "nextCursor": None,
                }
            },
        )

    client = ImmichApiClient(settings(), transport=httpx.MockTransport(handler))
    asset = ImmichAsset.model_validate(asset_payload(ASSET_ONE, "tagged.png"))
    tags = await client.list_tags([asset])

    assert len(tags) == 1
    assert tags[0].name == "Review"
    assert tags[0].asset_ids == [ASSET_ONE]


@pytest.mark.asyncio
async def test_bulk_mutations_use_supported_immich_endpoints() -> None:
    album_id = UUID("44444444-4444-4444-8444-444444444444")
    tag_id = UUID("66666666-6666-4666-8666-666666666666")
    requests: list[tuple[str, str, dict[str, object]]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content) if request.content else {}
        requests.append((request.method, request.url.path, body))
        return httpx.Response(
            200,
            json={"count": 2} if request.url.path == "/api/trash/empty" else {},
        )

    client = ImmichApiClient(settings(), transport=httpx.MockTransport(handler))
    await client.remove_assets_from_album(album_id, [ASSET_ONE])
    await client.add_assets_to_album(album_id, [ASSET_ONE])
    await client.remove_assets_from_tag(tag_id, [ASSET_TWO])
    await client.add_assets_to_tag(tag_id, [ASSET_TWO])
    await client.set_assets_archived([ASSET_ONE], True)
    await client.set_assets_archived([ASSET_ONE], False)
    await client.set_assets_favorite([ASSET_TWO], True)
    await client.set_assets_favorite([ASSET_TWO], False)
    await client.trash_assets([ASSET_ONE])
    await client.restore_assets([ASSET_ONE])
    await client.permanently_delete_assets([ASSET_TWO])
    assert await client.empty_trash() == 2

    assert requests == [
        ("DELETE", f"/api/albums/{album_id}/assets", {"ids": [str(ASSET_ONE)]}),
        ("PUT", f"/api/albums/{album_id}/assets", {"ids": [str(ASSET_ONE)]}),
        ("DELETE", f"/api/tags/{tag_id}/assets", {"ids": [str(ASSET_TWO)]}),
        ("PUT", f"/api/tags/{tag_id}/assets", {"ids": [str(ASSET_TWO)]}),
        ("PATCH", "/api/assets", {"ids": [str(ASSET_ONE)], "visibility": "archive"}),
        ("PATCH", "/api/assets", {"ids": [str(ASSET_ONE)], "visibility": "timeline"}),
        ("PATCH", "/api/assets", {"ids": [str(ASSET_TWO)], "isFavorite": True}),
        ("PATCH", "/api/assets", {"ids": [str(ASSET_TWO)], "isFavorite": False}),
        ("DELETE", "/api/assets", {"ids": [str(ASSET_ONE)], "force": False}),
        ("POST", "/api/trash/restore/assets", {"ids": [str(ASSET_ONE)]}),
        ("DELETE", "/api/assets", {"ids": [str(ASSET_TWO)], "force": True}),
        ("POST", "/api/trash/empty", {}),
    ]


@pytest.mark.asyncio
async def test_empty_trash_accepts_success_without_response_body() -> None:
    client = ImmichApiClient(
        settings(),
        transport=httpx.MockTransport(lambda _request: httpx.Response(204)),
    )

    assert await client.empty_trash() == 0


@pytest.mark.asyncio
async def test_duplicate_groups_and_resolution_use_immich_api_contract() -> None:
    duplicate_id = UUID("77777777-7777-4777-8777-777777777777")
    requests: list[tuple[str, str, dict[str, object] | None]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content) if request.content else None
        requests.append((request.method, request.url.path, body))
        if request.method == "GET":
            return httpx.Response(
                200,
                json=[
                    {
                        "duplicateId": str(duplicate_id),
                        "assets": [
                            asset_payload(ASSET_ONE, "keeper.jpg"),
                            asset_payload(ASSET_TWO, "duplicate.jpg"),
                        ],
                    }
                ],
            )
        return httpx.Response(200, json=[{"success": True}])

    client = ImmichApiClient(settings(), transport=httpx.MockTransport(handler))
    groups = await client.list_duplicate_groups()
    response = await client.resolve_duplicate_groups(
        [
            ImmichDuplicateResolution(
                duplicate_id=duplicate_id,
                keep_asset_ids=[ASSET_ONE],
                trash_asset_ids=[ASSET_TWO],
            )
        ]
    )

    assert groups[0].duplicate_id == duplicate_id
    assert [item.id for item in groups[0].assets] == [ASSET_ONE, ASSET_TWO]
    assert response == [{"success": True}]
    assert requests == [
        ("GET", "/api/duplicates", None),
        (
            "POST",
            "/api/duplicates/resolve",
            {
                "groups": [
                    {
                        "duplicateId": str(duplicate_id),
                        "keepAssetIds": [str(ASSET_ONE)],
                        "trashAssetIds": [str(ASSET_TWO)],
                    }
                ]
            },
        ),
    ]


@pytest.mark.asyncio
async def test_library_catalog_is_typed_and_uses_immich_api() -> None:
    library_id = UUID("aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa")

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/api/libraries"
        return httpx.Response(
            200,
            json=[
                {
                    "id": str(library_id),
                    "name": "External photos",
                    "type": "EXTERNAL",
                    "assetCount": 25000,
                }
            ],
        )

    client = ImmichApiClient(settings(), transport=httpx.MockTransport(handler))

    libraries = await client.list_libraries()

    assert libraries[0].id == library_id
    assert libraries[0].name == "External photos"
    assert libraries[0].asset_count == 25000


@pytest.mark.asyncio
async def test_cursor_search_accepts_immich_4_pages_without_total() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.method == "POST"
        assert request.url.path == "/api/search/metadata"
        payload = json.loads(request.content)
        assert "page" not in payload
        if payload.get("cursor") is None:
            return httpx.Response(200, json={"assets": {
                "count": 1,
                "items": [asset_payload(ASSET_ONE, "one.jpg")],
                "nextCursor": "next",
            }})
        assert payload["cursor"] == "next"
        return httpx.Response(200, json={"assets": {
            "count": 1,
            "items": [asset_payload(ASSET_TWO, "two.jpg")],
            "nextCursor": None,
        }})

    client = ImmichApiClient(settings(), transport=httpx.MockTransport(handler))
    try:
        pages = [page async for _, page in client.iter_asset_pages(page_size=1)]
    finally:
        await client.aclose()

    assert [page.items[0].id for page in pages] == [ASSET_ONE, ASSET_TWO]
    assert all(page.total is None for page in pages)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("reported_count", "persisted", "succeeds", "expects_readback"),
    [
        (2, 2, True, False),  # Immich 3 counts tag relationships.
        (1, 2, True, True),  # Immich 4 counts updated assets.
        (0, 2, True, True),  # Idempotent request, tags already present.
        (1, 1, False, True),  # A partial write remains an error.
        (0, 0, False, True),  # No tags persisted: do not report success.
    ],
)
async def test_bulk_tag_count_falls_back_to_membership(
    reported_count: int, persisted: int, succeeds: bool, expects_readback: bool,
) -> None:
    tag_ids = [UUID("11111111-0000-4000-8000-000000000001"),
               UUID("11111111-0000-4000-8000-000000000002")]
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.method)
        if request.method == "PUT":
            assert request.url.path == "/api/tags/assets"
            assert json.loads(request.content) == {
                "assetIds": [str(ASSET_ONE)], "tagIds": [str(tag_id) for tag_id in tag_ids],
            }
            return httpx.Response(200, json={"count": reported_count})
        assert request.method == "GET"
        assert request.url.path == f"/api/assets/{ASSET_ONE}"
        asset = asset_payload(ASSET_ONE, "one.jpg")
        asset["tags"] = [{"id": str(tag_id)} for tag_id in tag_ids[:persisted]]
        return httpx.Response(200, json=asset)

    client = ImmichApiClient(settings(), transport=httpx.MockTransport(handler))
    try:
        if succeeds:
            await client.add_tags_to_asset(ASSET_ONE, tag_ids)
        else:
            with pytest.raises(RuntimeError, match="Immich did not apply every Booru tag"):
                await client.add_tags_to_asset(ASSET_ONE, tag_ids)
    finally:
        await client.aclose()

    assert calls == (["PUT", "GET"] if expects_readback else ["PUT"])
