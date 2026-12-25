"""Exercise Companion with a fresh real Immich server and synthetic media only."""

from __future__ import annotations

import asyncio
import io
import os
import time
from unittest.mock import AsyncMock
from uuid import UUID

import httpx
from PIL import Image
from sqlalchemy import select

from companion.asset_repository import AssetRepository
from companion.booru_service import BooruService
from companion.config import Settings
from companion.database import DatabaseManager
from companion.immich import ImmichApiClient, ImmichApiError
from companion.migrate import run_migrations
from companion.models import BooruTaggedAssetRecord, TagAssetRecord
from companion.test_bootstrap import create_api_key, login, wait_for_immich


class ObservedImmichClient(ImmichApiClient):
    """Observe real responses; do not replace the transport or server behavior."""

    def __init__(self, settings):
        super().__init__(settings)
        self.calls = []
        self.bulk_counts = []

    async def _request(self, method, path, **kwargs):
        response = await super()._request(method, path, **kwargs)
        self.calls.append((method, path))
        if method == "PUT" and path == "/api/tags/assets":
            self.bulk_counts.append(response.json()["count"])
        return response


def port(name):
    value = int(os.environ[name])
    assert 1024 <= value <= 65535, f"Invalid ephemeral port: {name}"
    return value


def setup():
    version = os.environ["IMMICH_CI_VERSION"]
    assert version in {"3.2.0", "4.0.1"}
    url = f"http://127.0.0.1:{port('IMMICH_CI_PORT')}"
    password = os.environ["COMPANION_DB_PASSWORD"]
    db_port = port("COMPANION_CI_DB_PORT")
    db_url = f"postgresql://companion:{password}@127.0.0.1:{db_port}/immich_companion"
    with httpx.Client(base_url=url, timeout=20, trust_env=False) as client:
        wait_for_immich(client)
        response = client.get("/api/server/version")
        response.raise_for_status()
        reported = response.json()
        assert ".".join(str(reported[key]) for key in ("major", "minor", "patch")) == version
        token = login(
            client, "regression@example.invalid", os.environ["IMMICH_CI_ADMIN_PASSWORD"],
            "Disposable Regression",
        )
        key = create_api_key(client, token)
        headers = {"x-api-key": key}
        stats = client.get("/api/assets/statistics", headers=headers)
        stats.raise_for_status()
        assert stats.json()["total"] == 0, "Refusing to seed a non-empty library"
        ids = []
        for index in range(7):
            image = Image.new("RGB", (64, 48), (index * 29, 50, 100))
            data = io.BytesIO()
            image.save(data, format="PNG")
            timestamp = f"2025-01-15T12:00:0{index}.000Z"
            filename = f"synthetic-{index}.png"
            response = client.post(
                "/api/assets", headers=headers,
                data={"fileCreatedAt": timestamp, "fileModifiedAt": timestamp,
                      "filename": filename},
                files={"assetData": (filename, data.getvalue(), "image/png")},
            )
            response.raise_for_status()
            payload = response.json()
            assert payload["status"] == "created", payload
            ids.append(UUID(payload["id"]))
        assert len(set(ids)) == 7
    settings = Settings(
        companion_env="test", immich_url=url, immich_api_key=key,
        companion_database_url=db_url, immich_timeout_seconds=20,
    )
    run_migrations(settings)
    return version, settings, ids


async def tag_ids(client, asset_id):
    asset = await client.get_asset(asset_id)
    assert asset.includes_tags
    return {UUID(str(tag["id"])) for tag in asset.tags}


async def cached_ids(database, asset_id):
    async with database.sessions() as session:
        return set((await session.scalars(
            select(TagAssetRecord.tag_id).where(TagAssetRecord.asset_id == asset_id)
        )).all())


async def run(version, settings, ids):
    client = ObservedImmichClient(settings)
    database = DatabaseManager(settings)
    repository = AssetRepository(database)
    try:
        assert await client.count_assets() == len(ids)
        pages = [(number, page) async for number, page in client.iter_asset_pages(page_size=2)]
        observed = [asset.id for _, page in pages for asset in page.items]
        assert len(observed) == len(ids) and set(observed) == set(ids)
        assert [len(page.items) for _, page in pages if page.items] == [2, 2, 2, 1]
        assert pages[-1][1].next_cursor is None
        first = pages[0][1]
        assert first.next_cursor
        if version == "4.0.1":
            assert all(page.total is None for _, page in pages)
        resumed = [
            asset.id
            async for _, page in client.iter_asset_pages(
                page_size=2, start_page=2, start_cursor=first.next_cursor,
            )
            for asset in page.items
        ]
        assert resumed == observed[2:], "Cursor resume lost or repeated assets"
        print(f"{version}: cursor traversal and resume covered {len(observed)} assets")

        manual = await client.create_tag("regression-manual")
        await client.add_assets_to_tag(manual.id, ids[:3])
        members = [
            member
            async for page in client.iter_tag_asset_ids(manual.id, page_size=2)
            for member in page
        ]
        assert len(members) == 3 and set(members) == set(ids[:3])
        second = await client.create_tag("regression-direct-a")
        third = await client.create_tag("regression-direct-b")
        expected = {second.id, third.id}
        for replay in (False, True):
            start = len(client.calls)
            await client.add_tags_to_asset(ids[3], list(expected))
            count = client.bulk_counts[-1]
            if not replay:
                assert count == (1 if version == "4.0.1" else 2), count
            if count != len(expected):
                assert ("GET", f"/api/assets/{ids[3]}") in client.calls[start:]
            assert await tag_ids(client, ids[3]) == expected
        print(f"{version}: real bulk count responses {client.bulk_counts}; membership verified")

        target = ids[0]
        deadline = time.monotonic() + 120
        while True:
            try:
                media = await client.get_thumbnail(target)
                with Image.open(io.BytesIO(media.content)) as image:
                    image.verify()
                break
            except (ImmichApiError, OSError):
                if time.monotonic() >= deadline:
                    raise
                await asyncio.sleep(2)

        asset = await client.get_asset(target)
        await repository.refresh_asset_tag_snapshot(asset, await client.list_tag_catalog())
        assert await cached_ids(database, target) == {manual.id}
        service = BooruService(database, client, settings, repository)

        async def predict(content, *_args):
            with Image.open(io.BytesIO(content)) as image:
                image.verify()
            return ["regression-manual", "regression-shape", "regression-color"]

        inference = AsyncMock(side_effect=predict)
        service.engine.predict = inference
        result = await service.tag([target])
        assert result.counters == {"completed": 1, "failed": 0, "skipped": 0}, result
        run_id = UUID(result.summary["run_id"])
        catalog = {tag.name: tag.id for tag in await client.list_tag_catalog()}
        added = {catalog[name] for name in ("regression-shape", "regression-color", "auto:processed")}
        assert await tag_ids(client, target) == added | {manual.id}
        assert await cached_ids(database, target) == added | {manual.id}
        async with database.sessions() as session:
            record = await session.get(BooruTaggedAssetRecord, target)
            assert record.run_id == run_id
            assert {UUID(value) for value in record.added_tag_ids} == added
        skipped = await service.tag([target])
        assert skipped.counters == {"completed": 0, "failed": 0, "skipped": 1}
        assert inference.await_count == 1
        assert await service.undo(run_id) == {"assets": 1, "tags": 3}
        assert await tag_ids(client, target) == {manual.id}
        assert await cached_ids(database, target) == {manual.id}
        assert await tag_ids(client, ids[1]) == {manual.id}
        assert await service.undo(run_id) == {"assets": 0, "tags": 0}
        async with database.sessions() as session:
            assert await session.get(BooruTaggedAssetRecord, target) is None
        print(f"{version}: real Booru tag/skip/undo and PostgreSQL cache verified")
    finally:
        await client.aclose()
        await database.dispose()


if __name__ == "__main__":
    asyncio.run(run(*setup()))
