"""Pytest fixtures shared by the test-suite."""

from __future__ import annotations

import logging
from collections.abc import Iterator

import pytest


@pytest.fixture
def preserve_logging(capsys: pytest.CaptureFixture[str]) -> Iterator[None]:
    """Restore the root logger and noisy third-party levels after a test.

    Tests that call ``setup_logging`` or ``main`` are isolated from the rest of
    the suite so pytest's own log capture keeps working everywhere.  Depending
    on ``capsys`` guarantees this fixture is torn down (detaching the console
    handler) before the captured stdout stream is closed.
    """
    root = logging.getLogger()
    saved_handlers = list(root.handlers)
    saved_root_level = root.level
    noisy_names = ("discord", "aiohttp", "curl_cffi", "charset_normalizer", "scheduler")
    saved_levels = {name: logging.getLogger(name).level for name in noisy_names}
    try:
        yield
    finally:
        for handler in list(root.handlers):
            root.removeHandler(handler)
        for handler in saved_handlers:
            root.addHandler(handler)
        root.setLevel(saved_root_level)
        for name, level in saved_levels.items():
            logging.getLogger(name).setLevel(level)
