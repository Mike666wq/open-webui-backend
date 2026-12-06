#!/usr/bin/env python3
"""Run provider runtime tests with disposable storage and synthetic credentials."""

import os
import secrets
import sys
import tempfile
import unittest
from pathlib import Path

from dev_backend import REPO_ROOT, configuration
from runtime_db_isolation import PoolAwareResult
from runtime_db_isolation import install as install_db_isolation


def main():
    with tempfile.TemporaryDirectory(prefix='owui-provider-runtime-') as temporary:
        root = Path(temporary)
        env = configuration(REPO_ROOT, 8081, dict(os.environ))
        env.update(
            {
                'DATA_DIR': str(root / 'data'),
                'STATIC_DIR': str(root / 'static'),
                'DATABASE_URL': f'sqlite:///{root / "data" / "webui.db"}',
                'WEBUI_SECRET_KEY': secrets.token_urlsafe(48),
                'WEBUI_SECRET_KEY_FILE': str(root / 'secret'),
                'FRONTEND_BUILD_DIR': str(root / 'absent'),
                'PROVIDER_TEST_RUNTIME': '1',
            }
        )
        (root / 'data').mkdir()
        (root / 'static').mkdir()
        os.environ.clear()
        os.environ.update(env)
        sys.path.insert(0, str(REPO_ROOT / 'backend'))
        suite = unittest.defaultTestLoader.discover(str(REPO_ROOT / 'backend' / 'runtime_tests'))
        install_db_isolation(suite)

        from open_webui.internal.db import async_engine

        result = unittest.TextTestRunner(verbosity=2, resultclass=PoolAwareResult).run(suite)

        # A pooled connection still checked out when the suite ends is a leaked
        # session: on SQLite it keeps the file locked for whatever runs next,
        # which surfaces as an unrelated "database is locked" failure. A count
        # that drops back to zero is just a response still finishing, so those
        # are reported per test without failing the run.
        for test_id, count in result.leaked:
            print(f'note: {test_id} still held {count} pooled connection(s) at teardown', file=sys.stderr)
        leftover = async_engine.pool.checkedout()
        if leftover:
            print(f'ERROR: {leftover} pooled database connection(s) never returned', file=sys.stderr)
        if not result.wasSuccessful() or leftover:
            raise SystemExit(1)


if __name__ == '__main__':
    main()
