import sys
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from cloudrobo_r2c.robots import dummy_robot


def test_failed_camera_does_not_release_previous_one(monkeypatch):
    first = MagicMock()
    first.read.return_value = (True, SimpleNamespace(shape=(4, 4, 3)))
    cv2 = MagicMock()
    cv2.VideoCapture.side_effect = [first, RuntimeError("driver error")]
    monkeypatch.setitem(sys.modules, "cv2", cv2)

    robot = MagicMock()
    robot._camera_sources = {"cam0": 0, "cam1": 1}
    robot._camera_specs = {}
    cls = next(
        c for c in vars(dummy_robot).values() if isinstance(c, type) and "_open_cameras" in vars(c)
    )
    with pytest.raises(RuntimeError, match="driver error"):
        cls._open_cameras(robot)
    first.release.assert_not_called()
