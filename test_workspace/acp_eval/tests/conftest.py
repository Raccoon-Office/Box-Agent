"""Keep disk-admission tests independent of the developer machine's free space."""

from types import SimpleNamespace

import pytest

import acp_eval.resources as resources


@pytest.fixture(autouse=True)
def adequate_test_disk_space(monkeypatch):
    # These tests launch tiny fake ACP servers; resource-failure tests override
    # this probe explicitly instead of filling the host disk.
    monkeypatch.setattr(resources, "disk_usage", lambda _: SimpleNamespace(free=100 * 1024**3))
