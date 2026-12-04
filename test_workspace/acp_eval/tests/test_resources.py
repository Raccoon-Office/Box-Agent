import errno
from types import SimpleNamespace

import pytest

import acp_eval.resources as resources
from acp_eval.resources import InsufficientDiskSpace, MetadataReserve, require_disk_space


def test_disk_probe_checks_existing_filesystem_before_output_creation(tmp_path, monkeypatch):
    probed = []
    def low_space(path):
        probed.append(path)
        return SimpleNamespace(free=100)
    monkeypatch.setattr(resources, "disk_usage", low_space)
    with pytest.raises(InsufficientDiskSpace) as caught:
        require_disk_space(tmp_path / "new" / "output", 100, reserve_bytes=1)
    assert caught.value.errno == errno.ENOSPC
    assert caught.value.details["required_bytes"] == 101
    assert probed == [tmp_path]
    assert not (tmp_path / "new").exists()


@pytest.mark.parametrize("value", [-1, True, 1.5])
def test_disk_minimum_rejects_invalid_values(tmp_path, value):
    with pytest.raises(ValueError):
        require_disk_space(tmp_path, value)


@pytest.mark.parametrize("value", [-1, True, 1.5])
def test_metadata_reserve_rejects_invalid_size_before_creating_files(tmp_path, value):
    with pytest.raises(ValueError):
        MetadataReserve(tmp_path, size=value)
    assert list(tmp_path.iterdir()) == []


def test_metadata_reserve_releases_its_open_file_even_after_failure(tmp_path):
    reserve = MetadataReserve(tmp_path, size=4096)
    assert not reserve._file.closed
    assert reserve._file.seek(0, 2) == 4096
    with pytest.raises(RuntimeError):
        with reserve:
            raise RuntimeError("capture failed")
    assert reserve._file.closed
    reserve.release()  # idempotent at both early release and outer cleanup
    assert list(tmp_path.iterdir()) == []
