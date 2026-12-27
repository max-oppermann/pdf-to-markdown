from __future__ import annotations

import os

import onnxruntime
import pytest

SECONDS = "converter/seconds"  # in the cache of pytest


def pytest_addoption(parser: pytest.Parser) -> None:
    parser.addoption(
        "--accept",
        action="store_true",
        help="Store what the converter makes of the books in tests/books as correct.",
    )


def pytest_configure(config: pytest.Config) -> None:
    """Divide the processor between the tests that run at the same time.

    Otherwise each of them reads scans with all cores, and all take twice as long. What
    is read does not depend on it.
    """
    workers = int(os.environ.get("PYTEST_XDIST_WORKER_COUNT", 1))
    if workers == 1:
        return
    threads = max(1, (os.cpu_count() or 1) // workers)
    start = onnxruntime.InferenceSession.__init__

    def start_with_few_threads(self, model, sess_options=None, *args, **options):
        sess_options = sess_options or onnxruntime.SessionOptions()
        sess_options.intra_op_num_threads = threads
        start(self, model, sess_options, *args, **options)

    onnxruntime.InferenceSession.__init__ = start_with_few_threads


def pytest_terminal_summary(terminalreporter, config: pytest.Config) -> None:
    """Remember how long each test took."""
    reports = [
        r for name in ("passed", "failed") for r in terminalreporter.getreports(name)
    ]
    seconds = config.cache.get(SECONDS, {})
    seconds |= {r.nodeid: round(r.duration, 1) for r in reports if r.when == "call"}
    config.cache.set(SECONDS, seconds)


def pytest_collection_modifyitems(
    config: pytest.Config, items: list[pytest.Item]
) -> None:
    """Start with the tests that were the slowest last time, one for each worker.

    Each worker gets a part of the list, and takes tests from the others when it is done,
    but never the one that comes next. So the quickest ones follow the slow ones.
    """
    workers = int(os.environ.get("PYTEST_XDIST_WORKER_COUNT", 1))
    if workers == 1:
        return
    seconds = config.cache.get(SECONDS, {})
    items.sort(key=lambda item: seconds.get(item.nodeid, 0))
    slowest = items[-workers:]
    del items[-workers:]
    parts = [[slow, *items[n::workers]] for n, slow in enumerate(slowest)]
    items[:] = [item for part in parts for item in part]
