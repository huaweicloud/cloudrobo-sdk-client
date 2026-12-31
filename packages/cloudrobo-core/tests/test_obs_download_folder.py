import os
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from cloudrobo_core.sdk.obs_client import OBSClient


def _client(*keys):
    obs = OBSClient.__new__(OBSClient)
    obs.bucket_name = "bucket"
    obs.list_objects = MagicMock(return_value=[{"key": k, "size": 1} for k in keys])

    def fake_download(**kwargs):
        with open(kwargs["downloadFile"], "w") as f:
            f.write(kwargs["objectKey"])
        return SimpleNamespace(status=200)

    obs.client = MagicMock()
    obs.client.downloadFile.side_effect = fake_download
    return obs


@pytest.mark.parametrize("show_progress", [False, True])
@pytest.mark.parametrize(
    "key", ["data/../../evil.txt", "data/sub/../../evil.txt", "data/../out-x/evil.txt"]
)
def test_escaping_key_is_skipped_and_reported(tmp_path, key, show_progress):
    dest = tmp_path / "root" / "out"
    dest.mkdir(parents=True)
    obs = _client("data/a.txt", key, "data/sub/b.txt")
    assert obs.download_folder("data/", str(dest), show_progress=show_progress) is False
    written = {str(p.relative_to(tmp_path)) for p in tmp_path.rglob("*") if p.is_file()}
    assert written == {
        os.path.join("root", "out", "a.txt"),
        os.path.join("root", "out", "sub", "b.txt"),
    }


def test_regular_keys_are_unchanged(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    obs = _client(
        "data/", "data/a..b.txt", "data/..hidden", "data/sub/", "data/sub/./c.txt", "data//d.txt"
    )
    assert obs.download_folder("data/", "out") is True
    files = {
        p.relative_to(tmp_path / "out").as_posix()
        for p in (tmp_path / "out").rglob("*")
        if p.is_file()
    }
    assert files == {"a..b.txt", "..hidden", "sub/c.txt", "d.txt"}


def test_user_symlink_inside_folder_still_works(tmp_path):
    (tmp_path / "real").mkdir()
    (tmp_path / "out").mkdir()
    (tmp_path / "out" / "link").symlink_to(tmp_path / "real", target_is_directory=True)
    assert _client("data/link/a.txt").download_folder("data/", str(tmp_path / "out")) is True
    assert (tmp_path / "real" / "a.txt").exists()
