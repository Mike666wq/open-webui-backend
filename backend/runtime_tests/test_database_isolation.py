"""Guards against the cross-test SQLite lock that a leaked session causes.

A provider catalog refresh runs as a background task. If a test's event loop
closes while that task is still suspended inside a database session, the pooled
connection is never returned; on SQLite the leftover connection keeps the file
locked and an unrelated test later fails with "database is locked".
"""

import asyncio
import unittest

from open_webui.internal.db import apply_sqlite_pragmas
from open_webui.utils import providers


class CatalogRefreshDrainTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        providers._catalog_refresh_tasks.clear()

    async def asyncTearDown(self):
        await providers.drain_catalog_refresh_tasks()
        providers._catalog_refresh_tasks.clear()

    async def test_drain_waits_for_an_in_flight_refresh(self):
        started = asyncio.Event()
        release = asyncio.Event()

        async def refresh(*args):
            started.set()
            await release.wait()

        task = asyncio.create_task(refresh())
        providers._catalog_refresh_tasks[('connection', 'user')] = task
        await started.wait()
        release.set()

        await providers.drain_catalog_refresh_tasks()

        self.assertTrue(task.done())
        self.assertEqual(providers._catalog_refresh_tasks, {})

    async def test_drain_cancels_nothing_and_tolerates_a_failing_refresh(self):
        async def refresh(*args):
            raise RuntimeError('synthetic refresh failure')

        task = asyncio.create_task(refresh())
        providers._catalog_refresh_tasks[('connection', 'user')] = task

        # The refresh's own error is not the drain's to raise.
        await providers.drain_catalog_refresh_tasks()

        self.assertTrue(task.done())
        self.assertFalse(task.cancelled())
        # Retrieve the failure so it is not reported as an unhandled task error.
        with self.assertRaises(RuntimeError):
            task.result()

    async def test_scheduler_coalesces_one_refresh_per_connection(self):
        calls = []

        async def refresh(*args):
            calls.append(args)

        original = providers._refresh_catalog_background
        providers._refresh_catalog_background = refresh
        try:
            connection = type('Connection', (), {'id': 'c1'})()
            user = type('User', (), {'id': 'u1'})()
            await providers._schedule_catalog_refresh(connection, user, 'stamp')
            await providers._schedule_catalog_refresh(connection, user, 'stamp')
            await providers.drain_catalog_refresh_tasks()
        finally:
            providers._refresh_catalog_background = original

        self.assertEqual(len(calls), 1)


class SqlitePragmaTests(unittest.TestCase):
    """The pragma helper is reusable by engines built outside internal.db."""

    def test_helper_sets_a_busy_timeout_on_a_raw_connection(self):
        import sqlite3

        connection = sqlite3.connect(':memory:')
        try:
            apply_sqlite_pragmas(connection)
            self.assertGreater(connection.execute('PRAGMA busy_timeout').fetchone()[0], 0)
        finally:
            connection.close()

    def test_the_migration_engine_applies_the_same_pragmas(self):
        # The migration engine is built separately from the application engine;
        # without this wiring its writes fail instantly under a held lock.
        from pathlib import Path

        source = (
            Path(__file__).resolve().parents[1] / 'open_webui' / 'migrations' / 'env.py'
        ).read_text()
        self.assertIn('apply_sqlite_pragmas', source)
        self.assertIn("listen(live_connectable, 'connect'", source)
