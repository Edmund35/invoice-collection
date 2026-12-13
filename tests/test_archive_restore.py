import asyncio
import tempfile
import unittest
from pathlib import Path

import httpx
from fastapi import FastAPI
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.database import Base, get_db
from app.models import CollectionGroup, CollectionItem, Invoice
from app.routers.collections import router


class ArchiveRestoreTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        # 独立数据库供回归验证使用，避免触及用户的票据和分组。
        database = Path(tempfile.mkdtemp(prefix="invoice-archive-regression-")) / "test.db"
        self.engine = create_async_engine(f"sqlite+aiosqlite:///{database}")
        self.sessions = async_sessionmaker(self.engine, expire_on_commit=False)
        async with self.engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
        async with self.sessions() as session:
            session.add_all([
                Invoice(id=index, filename=f"test-{index}.pdf", file_path=f"test-{index}.pdf")
                for index in range(1, 4)
            ])
            await session.commit()

        async def test_session():
            async with self.sessions() as session:
                yield session

        app = FastAPI()
        app.include_router(router)
        app.dependency_overrides[get_db] = test_session
        self.client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test")

    async def asyncTearDown(self):
        await self.client.aclose()
        await self.engine.dispose()

    def entry(self, **changes):
        entry = {
            "entry_id": "old-browser-entry",
            "invoice_ids": [1, 2],
            "category_id": "travel",
            "group_id": 1,
            "group_name": "杭州差旅",
        }
        entry.update(changes)
        return entry

    async def restore(self, *entries):
        return await self.client.post("/api/collections/archive/restore", json={"entries": list(entries)})

    async def test_legacy_entry_finds_original_invoices_after_group_id_changes(self):
        async with self.sessions() as session:
            session.add(CollectionGroup(id=10, name="杭州差旅", category_id="travel", group_type="travel_loop",
                                        start_date="2026-11-02", end_date="2026-11-04"))
            session.add_all([CollectionItem(invoice_id=index, category_id="travel", group_id=10) for index in [1, 2]])
            await session.commit()
        response = await self.restore(self.entry())
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["data"]["entries"][0]["group_id"], 10)
        async with self.sessions() as session:
            self.assertEqual(await session.scalar(select(func.count()).select_from(CollectionGroup)), 1)
            group = await session.get(CollectionGroup, 10)
            self.assertEqual(group.group_type, "travel_loop")
            self.assertEqual(group.start_date, "2026-11-02")

    async def test_missing_group_is_recreated_and_retry_reuses_it(self):
        entry = self.entry(group_type="travel_loop", description="归档快照", start_date="2026-11-02", end_date="2026-11-04")
        first = await self.restore(entry)
        second = await self.restore(entry)
        self.assertEqual(first.status_code, 200)
        self.assertEqual(first.json()["data"], second.json()["data"])
        async with self.sessions() as session:
            self.assertEqual(await session.scalar(select(func.count()).select_from(CollectionGroup)), 1)
            group = await session.scalar(select(CollectionGroup))
            self.assertEqual(group.end_date, "2026-11-04")
            self.assertEqual(group.description, "归档快照")

    async def test_reused_group_id_does_not_merge_unrelated_invoices(self):
        async with self.sessions() as session:
            session.add(CollectionGroup(id=1, name="杭州差旅", category_id="travel", group_type="manual"))
            session.add(CollectionItem(invoice_id=3, category_id="travel", group_id=1))
            await session.commit()
        response = await self.restore(self.entry())
        self.assertEqual(response.status_code, 200)
        self.assertNotEqual(response.json()["data"]["entries"][0]["group_id"], 1)
        async with self.sessions() as session:
            item = await session.scalar(select(CollectionItem).where(CollectionItem.invoice_id == 3))
            self.assertEqual(item.group_id, 1)

    async def test_ungrouped_entry_returns_to_original_category(self):
        response = await self.restore(self.entry(group_id=None, category_id="material"))
        self.assertEqual(response.status_code, 200)
        async with self.sessions() as session:
            items = list((await session.execute(select(CollectionItem))).scalars())
            self.assertEqual(len(items), 2)
            self.assertTrue(all(item.category_id == "material" and item.group_id is None for item in items))
            self.assertEqual(await session.scalar(select(func.count()).select_from(CollectionGroup)), 0)

    async def test_failed_batch_rolls_back_previous_entries(self):
        response = await self.restore(self.entry(), self.entry(entry_id="bad", invoice_ids=[3], category_id="missing"))
        self.assertEqual(response.status_code, 400)
        async with self.sessions() as session:
            self.assertEqual(await session.scalar(select(func.count()).select_from(CollectionGroup)), 0)
            self.assertEqual(await session.scalar(select(func.count()).select_from(CollectionItem)), 0)

    async def test_missing_invoices_are_handled_without_empty_groups(self):
        partial = await self.restore(self.entry(invoice_ids=[1, 99]))
        self.assertEqual(partial.status_code, 200)
        self.assertEqual(partial.json()["data"]["entries"][0]["invoice_count"], 1)
        missing = await self.restore(self.entry(invoice_ids=[98, 99]))
        self.assertEqual(missing.status_code, 404)
        async with self.sessions() as session:
            self.assertEqual(await session.scalar(select(func.count()).select_from(CollectionGroup)), 1)

    async def test_concurrent_retries_create_one_group(self):
        first, second = await asyncio.gather(self.restore(self.entry()), self.restore(self.entry()))
        self.assertEqual(first.status_code, 200)
        self.assertEqual(second.status_code, 200)
        self.assertEqual(first.json()["data"], second.json()["data"])
        async with self.sessions() as session:
            self.assertEqual(await session.scalar(select(func.count()).select_from(CollectionGroup)), 1)

    async def test_regular_move_still_rejects_missing_groups(self):
        response = await self.client.patch("/api/collections/move/batch", json={
            "invoice_ids": [1], "target_category_id": "travel", "target_group_id": 99,
        })
        self.assertEqual(response.status_code, 404)


if __name__ == "__main__":
    unittest.main()
