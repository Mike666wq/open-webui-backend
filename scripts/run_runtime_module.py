"""Run one runtime_tests module through the same harness as the provider suite."""

import os
import secrets
import sys
import tempfile
import unittest
from pathlib import Path

from dev_backend import REPO_ROOT, configuration
from runtime_db_isolation import install as install_db_isolation

pattern = sys.argv[1] if len(sys.argv) > 1 else 'test_*.py'
only = sys.argv[2] if len(sys.argv) > 2 else None

with tempfile.TemporaryDirectory(prefix='owui-runtime-one-') as temporary:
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
            'GLOBAL_LOG_LEVEL': 'WARNING',
        }
    )
    (root / 'data').mkdir()
    (root / 'static').mkdir()
    os.environ.clear()
    os.environ.update(env)
    sys.path.insert(0, str(REPO_ROOT / 'backend'))

    loader = unittest.defaultTestLoader
    if only:
        suite = loader.loadTestsFromNames([only])
    else:
        suite = loader.discover(str(REPO_ROOT / 'backend' / 'runtime_tests'), pattern=pattern)
    install_db_isolation(suite)
    result = unittest.TextTestRunner(verbosity=2).run(suite)
    raise SystemExit(0 if result.wasSuccessful() else 1)
