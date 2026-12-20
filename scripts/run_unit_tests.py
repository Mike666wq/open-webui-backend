"""Run the unit-test layers exactly as the backend CI jobs do.

``checks`` runs on a bare interpreter that has no application dependencies, so
it covers every test module that does not import the app. ``runtime`` runs the
modules that do (FastAPI / SQLAlchemy / typer) inside the pinned backend image.
Every module under ``tests/`` belongs to exactly one layer.

As of upstream 0.13.5 almost every module in ``tests/`` is dependency-free: the
fork's application-level chat tests were deleted with the write path upstream
replaced, and that coverage now lives in the script suites that the
``resource-lifecycle`` job runs (``test_resource_lifecycle`` and friends). The
``runtime`` layer holds the modules that do import the app — see
``RUNTIME_MODULES`` — so they have an explicit home instead of silently
breaking ``checks``.

A layer fails on any error, including an import error, and on any skipped test:
a missing dependency must never be hidden as a skip. If a new test module needs
application dependencies and is not listed below, ``checks`` fails on import
until it is listed — the split can only be widened deliberately.

Usage:
    python scripts/run_unit_tests.py --layer checks -v
    python scripts/run_unit_tests.py --layer runtime -v
"""

from __future__ import annotations

import argparse
import sys
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
TESTS_DIR = REPO_ROOT / 'tests'
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))
# RUNTIME_MODULES are bare module names, so they must resolve from tests/.
if str(TESTS_DIR) not in sys.path:
    sys.path.insert(0, str(TESTS_DIR))

# Modules that import the application (and therefore need the runtime image).
RUNTIME_MODULES: tuple[str, ...] = (
    'test_hybrid_search_paths',
    'test_knowledge_base_delete',
    'test_knowledge_directory_delete',
    'test_knowledge_documents',
    'test_knowledge_file_limits',
    'test_lifespan_workers',
    'test_missing_rebase_routes',
    'test_orphan_recycle_entries',
    'test_recycle_knowledge_file_purge',
    'test_recycle_task_retry',
    'test_service_dispatch',
    'test_unified_model_connections',
    'test_workbench_api',
)


def _short(module: str) -> str:
    return module.rsplit('.', 1)[-1]


def _is_runtime(test: unittest.suite.TestSuite | unittest.TestCase) -> bool:
    if isinstance(test, unittest.suite.TestSuite):
        return any(_is_runtime(child) for child in test)
    identifier = test.id()
    if type(test).__name__ == '_FailedTest':
        # Discovery still imports every module; a module that could not be
        # imported is reported here, and it belongs to whichever layer owns it.
        identifier = identifier.rsplit('.', 1)[-1]
    return any(
        identifier == _short(module) or identifier.startswith(_short(module) + '.')
        for module in RUNTIME_MODULES
    )


def _drop_runtime(test):
    return unittest.suite.TestSuite() if _is_runtime(test) else test


def build_suite(layer: str) -> unittest.TestSuite:
    loader = unittest.TestLoader()
    if layer == 'runtime':
        # loadTestsFromNames raises for a missing module: a renamed file cannot
        # silently reduce the covered set.
        return loader.loadTestsFromNames(RUNTIME_MODULES)

    discovered = loader.discover(str(TESTS_DIR), top_level_dir=str(TESTS_DIR))
    checked = unittest.TestSuite()
    for test in discovered:
        if not _is_runtime(test):
            checked.addTest(test)
    return checked


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--layer', choices=('checks', 'runtime'), required=True)
    parser.add_argument('-v', '--verbose', action='count', default=0)
    args = parser.parse_args()

    suite = build_suite(args.layer)
    runner = unittest.TextTestRunner(verbosity=2 if args.verbose else 1)
    result = runner.run(suite)

    print(
        f'UNIT_LAYER layer={args.layer} tests={result.testsRun} '
        f'failures={len(result.failures)} errors={len(result.errors)} '
        f'skipped={len(result.skipped)}',
        flush=True,
    )
    if result.skipped:
        for test, reason in result.skipped:
            print(f'skipped unexpectedly: {test.id()} ({reason})', file=sys.stderr)
        return 1
    return 0 if result.wasSuccessful() else 1


if __name__ == '__main__':
    raise SystemExit(main())
