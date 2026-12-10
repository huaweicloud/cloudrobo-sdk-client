"""Read-only front video and receive-time alignment of L1 odometry, IMU and images."""

from __future__ import annotations

import logging
import math
import os
import threading
import time
from collections import OrderedDict
from dataclasses import dataclass
from typing import Any, Mapping
from urllib.parse import urlsplit
from uuid import uuid4

from cloudrobo_r2c.core.internal.helpers import next_global_observation_id

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class CameraFrame:
    bgr: Any
    jpeg: bytes
    monotonic_s: float
    epoch_ms: int


@dataclass(frozen=True)
class PoseSample:
    pose: tuple[float, ...]  # metres and quaternion xyzw
    monotonic_s: float


class FrontCamera:
    """One background decoder for both R2C observations and the SDK video preview."""

    def __init__(self, url: str, width: int, hz: float) -> None:
        if not isinstance(url, str) or urlsplit(url).scheme not in {"rtsp", "rtsps"}:
            raise ValueError("front camera requires an RTSP URL")
        if type(width) is not int or not 32 <= width <= 4096:
            raise ValueError("front camera width must be 32–4096 pixels")
        if type(hz) not in (int, float) or not 0 < hz <= 60:
            raise ValueError("front camera rate must be in (0, 60] Hz")
        self.url = url
        self.width = width
        self.hz = hz
        self._lock = threading.Lock()
        self._frame: CameraFrame | None = None
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        import av
        import cv2

        self._stop.clear()
        self._thread = threading.Thread(
            target=self._read, args=(av, cv2), name="L1-front", daemon=True
        )
        self._thread.start()

    def close(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join()
            self._thread = None
        with self._lock:
            self._frame = None

    def latest(self) -> CameraFrame | None:
        with self._lock:
            return self._frame

    def _read(self, av: Any, cv2: Any) -> None:
        while not self._stop.is_set():
            try:
                with av.open(
                    self.url,
                    options={"rtsp_transport": "tcp", "flags": "low_delay"},
                    timeout=(2.0, 1.0),
                ) as stream:
                    next_sample = 0.0
                    for decoded in stream.decode(video=0):
                        if self._stop.is_set():
                            return
                        received = time.monotonic()
                        if received < next_sample:
                            continue
                        epoch_ms = time.time_ns() // 1_000_000
                        next_sample = received + 1.0 / self.hz
                        width = min(self.width, decoded.width)
                        height = max(1, round(width * decoded.height / decoded.width))
                        bgr = decoded.reformat(
                            width=width, height=height, format="bgr24"
                        ).to_ndarray()
                        # Q25 VLN uses short-edge resize and a centre crop. Preserve
                        # the wide BGR array for the operator's LiveKit preview.
                        side = 224
                        scale = side / min(width, height)
                        model_frame = cv2.resize(bgr, (int(width * scale), int(height * scale)))
                        top, left = (
                            (model_frame.shape[0] - side) // 2,
                            (model_frame.shape[1] - side) // 2,
                        )
                        cropped = model_frame[top : top + side, left : left + side]
                        ok, data = cv2.imencode(".jpg", cropped, [cv2.IMWRITE_JPEG_QUALITY, 90])
                        if ok:
                            frame = CameraFrame(bgr, data.tobytes(), received, epoch_ms)
                            with self._lock:
                                self._frame = frame
            except (av.FFmpegError, ValueError, IndexError, OSError, cv2.error) as exc:
                if not self._stop.is_set():
                    # Some FFmpeg errors contain the URL, which can include credentials.
                    log.warning("Front camera unavailable (%s); reconnecting", type(exc).__name__)
            with self._lock:
                self._frame = None
            self._stop.wait(1.0)


class NavigationSensors:
    """Assemble complete observations and retain their exact reference poses for cloud replies."""

    def __init__(self, config: Mapping[str, Any]) -> None:
        url = config.get("rtsp_url") or os.environ.get("GENISOM_L1_RTSP_URL")
        if not url:
            raise ValueError(
                "Set navigation_sensors.rtsp_url or GENISOM_L1_RTSP_URL for the front camera"
            )
        self.camera = FrontCamera(url, config.get("image_width", 640), config.get("camera_hz", 10))
        self.max_age = config.get("max_age_s", 0.5)
        self.max_skew = config.get("max_skew_s", 0.15)
        if not all(
            type(v) in (int, float) and math.isfinite(v) for v in (self.max_age, self.max_skew)
        ):
            raise ValueError("sensor age and skew must be finite seconds")
        if not 0 < self.max_skew <= self.max_age:
            raise ValueError("sensor skew must be positive and at most the maximum age")
        self._references: OrderedDict[int, PoseSample] = OrderedDict()
        self._references_lock = threading.Lock()
        self._new_model_session()
        self.task_id = config.get("task_id", 10)
        if (
            type(self.task_id) is not int
            or not -(2**31) <= self.task_id < 2**31
            or abs(self.task_id) > 2**24
        ):
            raise ValueError(
                "VLN task_id must be an exactly representable integer in the FLOAT32 metadata channel"
            )

    def _new_model_session(self) -> None:
        token = uuid4()
        self.env_id = str(token)
        # The deployed Flash signature requires a numeric session id. Every
        # integer in this range round-trips exactly through protobuf float.
        self.flash_session_id = 1 + token.int % (2**24 - 1)
        self.flash_method = 0

    def start(self) -> None:
        self._new_model_session()
        self.camera.start()

    def close(self) -> None:
        self.camera.close()
        with self._references_lock:
            self._references.clear()

    def current_pose(self, state: Mapping[str, Any], now: float | None = None) -> PoseSample | None:
        now = time.monotonic() if now is None else now
        if not state.get("connected"):
            # A new UDP session may restart the robot's odometry frame.
            with self._references_lock:
                self._references.clear()
            return None
        stamps = [state.get("odom_rx_mono"), state.get("imu_rx_mono")]
        if not self._aligned(stamps, now):
            return None
        position, quat = state.get("position"), state.get("quaternion_xyzw")
        if not (
            isinstance(position, list)
            and len(position) == 3
            and isinstance(quat, list)
            and len(quat) == 4
        ):
            return None
        if not all(type(v) in (int, float) and math.isfinite(v) for v in position + quat):
            return None
        norm = math.hypot(*quat)
        if not 0.95 <= norm <= 1.05:
            return None
        return PoseSample((*position, *(v / norm for v in quat)), min(stamps))

    def _aligned(self, stamps: list[Any], now: float) -> bool:
        return (
            all(
                type(stamp) in (int, float) and 0 <= now - stamp <= self.max_age for stamp in stamps
            )
            and max(stamps) - min(stamps) <= self.max_skew
        )

    def frame(self) -> CameraFrame | None:
        frame = self.camera.latest()
        if frame is not None and 0 <= time.monotonic() - frame.monotonic_s <= self.max_age:
            return frame
        return None

    def observation_fields(self, state: Mapping[str, Any]) -> dict[str, Any]:
        frame = self.camera.latest()
        now = time.monotonic()
        pose = self.current_pose(state, now)
        if pose is None or frame is None:
            return {}
        stamps = [frame.monotonic_s, state["odom_rx_mono"], state["imu_rx_mono"]]
        if not self._aligned(stamps, now):
            return {}
        if any(type(state.get(key)) is not int for key in ("odom_rx_ms", "imu_rx_ms")):
            return {}
        observation_id = next_global_observation_id()
        with self._references_lock:
            self._references[observation_id] = PoseSample(pose.pose, min(stamps))
            if len(self._references) > 64:
                self._references.popitem(last=False)
        return dict(
            vln_observation_id=observation_id,
            front_jpeg=frame.jpeg,
            odom_pose=list(pose.pose),
            front_rx_ms=frame.epoch_ms,
            odom_rx_ms=state["odom_rx_ms"],
            imu_rx_ms=state["imu_rx_ms"],
            env_id=self.env_id,
            task_id=self.task_id,
            robot_pos_world=list(pose.pose[:2]),
            flash_call_position=[self.flash_method, self.flash_session_id, self.task_id],
        )

    def reference(self, observation_id: int) -> PoseSample | None:
        if type(observation_id) is not int:
            return None
        with self._references_lock:
            return self._references.get(observation_id)
