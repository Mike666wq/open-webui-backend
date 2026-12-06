"""Keep runtime tests from carrying a database session into the next test.

The provider catalog refresh runs as a fire-and-forget task. If a test's event
loop closes while such a task is still suspended inside a session, that session's
pooled connection is never returned; on SQLite the leftover connection can keep
the file locked and the *next* test fails with "database is locked".

Draining those tasks at the end of each test is isolation, not a retry: the task
finishes on the loop that created it, in the order the application would run it.
"""

from __future__ import annotations

import unittest

DRAIN_TIMEOUT = 10.0


def _wrap_async_tear_down(cls) -> None:
    # The hook is installed even when the class has no asyncTearDown of its own:
    # an empty teardown is exactly where a pending background task needs draining.
    original = cls.__dict__.get('asyncTearDown')
    if getattr(original, '_drains_provider_tasks', False):
        return

    async def asyncTearDown(self):  # noqa: N802 - unittest hook name
        from open_webui.utils.providers import drain_catalog_refresh_tasks

        try:
            await drain_catalog_refresh_tasks(DRAIN_TIMEOUT)
        finally:
            if original is not None:
                await original(self)

    asyncTearDown._drains_provider_tasks = True
    cls.asyncTearDown = asyncTearDown


def install(suite: unittest.TestSuite) -> None:
    """Wrap asyncTearDown on every IsolatedAsyncioTestCase class in the suite."""
    seen = set()
    stack = [suite]
    while stack:
        item = stack.pop()
        if isinstance(item, unittest.TestSuite):
            stack.extend(item)
            continue
        cls = type(item)
        if cls in seen:
            continue
        seen.add(cls)
        if issubclass(cls, unittest.IsolatedAsyncioTestCase):
            _wrap_async_tear_down(cls)


class PoolAwareResult(unittest.TextTestResult):
    """Record tests that leave pooled database connections checked out."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        from open_webui.internal.db import async_engine

        self._async_engine = async_engine
        self.leaked = []

    def _check(self, test):
        leaked = self._async_engine.pool.checkedout()
        if leaked:
            self.leaked.append((test.id(), leaked))

    def addSuccess(self, test):
        super().addSuccess(test)
        self._check(test)

    def addError(self, test, err):
        super().addError(test, err)
        self._check(test)

    def addFailure(self, test, err):
        super().addFailure(test, err)
        self._check(test)

    def addExpectedFailure(self, test, err):
        super().addExpectedFailure(test, err)
        self._check(test)

    def addUnexpectedSuccess(self, test):
        super().addUnexpectedSuccess(test)
        self._check(test)
