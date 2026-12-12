"""Local observation/action evidence captured at the R2C device translator boundary."""

from __future__ import annotations

import base64
import json
import logging
import math
import os
import threading
import time
from collections import OrderedDict
from collections.abc import Mapping
from datetime import datetime
from hashlib import sha256
from html import escape
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import Any

from cloudrobo_r2c.translators.device_translator import ConfigurableDeviceTranslator

from .navigation import (
    FOLLOW_XY_MAX_AXIS,
    HALF_ANGLE_MIN_HEADING_NORM,
    WAYPOINT_ORIENTATION_TOLERANCE,
    WaypointFollower,
    waypoint_heading_norm_ok,
    waypoint_rows,
)
from .sensors import PoseSample
from .vln_adapter import _planar, normalize_vln_reply, validate_vln_action_timestamp

logger = logging.getLogger(__name__)

MIB = 1024 * 1024
MAX_IMAGE_BYTES = 4 * MIB
MAX_RECORD_BYTES = MIB
PAGE_PERIOD_S = 0.5
ODOM_WINDOW_MS = 1000
MODEL_RESET_READY = "model-reset.ready"
MODEL_RESET_REQUEST = "model-reset.request"
MAX_FLASH_SESSION_ID = (1 << 24) - 1


class _Journal:
    """Current JSONL plus three older segments, newest backup at .1."""

    def __init__(self, path: Path, limit: int) -> None:
        self.path, self.limit, self.size = path, limit, 0
        self.path.touch(exist_ok=False)

    def append(self, data: bytes) -> None:
        if self.size and self.size + len(data) > self.limit:
            for index in (3, 2, 1):
                src = self.path if index == 1 else Path(f"{self.path}.{index - 1}")
                if src.exists():
                    src.replace(f"{self.path}.{index}")
            self.size = 0
        with self.path.open("ab") as handle:
            handle.write(data)
        self.size += len(data)


def _record_bytes(row: dict) -> bytes:
    data = json.dumps(row, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode()
    if len(data) > MAX_RECORD_BYTES:
        # Keep a verifiable identifier even for malformed, exceptionally large replies.
        summary = {
            k: row[k]
            for k in ("event", "id", "timestamp_ms", "source", "dry_run", "image")
            if k in row
        }
        summary.update(oversize_bytes=len(data), sha256=sha256(data).hexdigest())
        data = json.dumps(summary, ensure_ascii=False, separators=(",", ":")).encode()
    return data + b"\n"


class _ImageWindow:
    def __init__(self, count: int, budget: int) -> None:
        self.count, self.budget, self.size = count, budget, 0
        self.ids: OrderedDict[int, int] = OrderedDict()

    def keep(self, obs_id: int, size: int) -> list[int]:
        self.size -= self.ids.pop(obs_id, 0)
        self.ids[obs_id] = size
        self.size += size
        expired = []
        while len(self.ids) > self.count or self.size > self.budget:
            old_id, old_size = self.ids.popitem(last=False)
            self.size -= old_size
            expired.append(old_id)
        return expired


def _atomic_write(path: Path, data: bytes) -> None:
    with NamedTemporaryFile(dir=path.parent, delete=False) as tmp:
        try:
            tmp.write(data)
            tmp.close()
            os.replace(tmp.name, path)
        finally:
            Path(tmp.name).unlink(missing_ok=True)


def write_status(directory: str | Path, text: str) -> None:
    """Update the operator-facing session status, including after the client exits."""
    script = "document.getElementById('session').textContent=" + json.dumps(str(text)) + ";"
    _atomic_write(Path(directory) / "status.js", script.encode())


def queue_model_reset(directory: Path) -> None:
    """Ask an active preview to prepare a fresh model handshake."""
    if not (directory / MODEL_RESET_READY).is_file():
        raise ValueError("会话未就绪。请选择已收到观测的 CloudRobo 空运行目录")
    try:
        (directory / MODEL_RESET_REQUEST).touch(mode=0o600, exist_ok=False)
    except FileExistsError as error:
        raise ValueError("已收到一个换题请求，请查看该会话的预览页") from error


def _plain(value: Any) -> Any:
    """Render nested evidence values as JSON-safe primitives (single return point)."""
    if isinstance(value, Mapping):
        result: Any = {str(k): _plain(v) for k, v in value.items()}
    elif isinstance(value, (list, tuple)):
        result = [_plain(v) for v in value]
    elif isinstance(value, (bytes, bytearray, memoryview)):
        result = {"base64": base64.b64encode(value).decode("ascii")}
    elif hasattr(value, "ext_decode"):
        entry = {"dtype": value.dtype, "shape": list(value.shape), "mime_type": value.mime_type}
        try:
            entry["value"] = _plain(value.ext_decode())
        except Exception as exc:
            entry["decode_error"] = str(exc)
            entry["data"] = _plain(value.data)
        result = entry
    elif hasattr(value, "tolist"):
        result = _plain(value.tolist())
    elif isinstance(value, float) and not math.isfinite(value):
        result = str(value)
    else:
        result = value
    return result


def _clock(stamp: int) -> str:
    return datetime.fromtimestamp(stamp / 1000).astimezone().isoformat(timespec="milliseconds")


def _path_plot(values: Any) -> str:
    if values is None:
        return "<p>此动作没有提供 VLN 路点。</p>"
    try:
        rows = waypoint_rows(values)
        if not all(type(v) in (float, int) and math.isfinite(v) for row in rows for v in row):
            raise ValueError("invalid waypoint")
    except (ValueError, TypeError, OverflowError):
        return "<p>路点格式无效，无法绘图。</p>"
    span = max(0.1, *(abs(v) for row in rows for v in row[:2]))
    points = [(150 + x / span * 117, 150 - y / span * 117) for x, y, *_ in rows]
    polyline = " ".join(f"{x:.2f},{y:.2f}" for x, y in [(150, 150), *points])
    dots = "".join(
        f'<circle cx="{x:.2f}" cy="{y:.2f}" r="3.5"><title>路点 {i}</title></circle>'
        for i, (x, y) in enumerate(points, 1)
    )
    table = []
    for i, (x, y, a, b) in enumerate(rows, 1):
        norm = math.hypot(a, b)
        full_check = "容差内" if waypoint_heading_norm_ok(norm, "full_angle") else "超出容差"
        half_check = "有效" if waypoint_heading_norm_ok(norm, "half_angle") else "接近零或非有限"
        table.append(
            f"<tr><th scope='row'>{i}</th><td>{x:.5f}</td><td>{y:.5f}</td>"
            f"<td>{a:.5f}</td><td>{b:.5f}</td><td>{norm:.5f}</td>"
            f"<td>{full_check}</td><td>{half_check}</td></tr>"
        )
    return (
        '<svg viewBox="0 0 300 300" role="img" aria-label="8 个航路点的前两列原始值">'
        '<path d="M150 18v264M18 150h264" stroke="#b9c6cc" fill="none"/>'
        '<g fill="#3f505a" font-size="10"><text x="157" y="16">+ 第 2 列</text>'
        '<text x="247" y="145">+ 第 1 列</text><text x="154" y="165">0</text></g>'
        f'<polyline points="{polyline}" fill="none" stroke="#16688c" stroke-width="2"/>'
        f'<g fill="#16688c">{dots}</g><circle cx="150" cy="150" r="3" fill="#ad5c22"/></svg>'
        f"<p>前两列原始值，刻度 ±{span:.2f}。物理方向和单位以当前模型的输出约定为准。</p>"
        "<details open><summary>航点逐行核对</summary>"
        f"<p>全角检查模长是否在 {1 - WAYPOINT_ORIENTATION_TOLERANCE:.2f}–"
        f"{1 + WAYPOINT_ORIENTATION_TOLERANCE:.2f}。半角检查模长是否有限"
        f"且至少为 {HALF_ANGLE_MIN_HEADING_NORM:g}。</p>"
        "<table><thead><tr><th>编号</th><th>第 1 列</th><th>第 2 列</th><th>第 3 列</th>"
        "<th>第 4 列</th><th>向量长度</th><th>全角模长</th><th>半角模长</th></tr></thead><tbody>"
        + "".join(table)
        + "</tbody></table></details>"
    )


def _replay_verdict(values: Any, paired: Mapping, received_ms: Any, action_stamp: Any) -> str:
    if values is None:
        return "<p>此回复无导航航点。</p>"
    pose = paired.get("odom_pose")
    observed_ms = (paired.get("sensor_rx_ms") or {}).get("front_rx_ms")
    if not (
        isinstance(pose, list)
        and len(pose) == 7
        and all(type(v) in (float, int) and math.isfinite(v) for v in pose)
        and type(observed_ms) is int
        and type(received_ms) is int
    ):
        return "<p>记录缺少配对的相机接收时间或里程位姿。</p>"
    try:
        sent_ms = validate_vln_action_timestamp(action_stamp, received_ms)
    except ValueError:
        freshness = "动作时间戳未通过时效校验。"
    else:
        freshness = (
            f"动作时间戳通过时效校验。端侧接收与动作时间戳相差约 {received_ms - sent_ms} ms。"
        )
    norm = math.hypot(*pose[3:])
    if not 0.95 <= norm <= 1.05:
        return "<p>记录的里程计四元数未通过校验。</p>"
    unit_pose = (*pose[:3], *(v / norm for v in pose[3:]))
    base = _planar(PoseSample(unit_pose, 0.0))
    results = []
    for encoding in ("full_angle", "half_angle"):
        try:
            WaypointFollower(yaw_encoding=encoding).submit(
                values, base, observed_at=0.0, now=(received_ms - observed_ms) / 1000
            )
        except ValueError as error:
            result = "拒绝 · " + escape(str(error))
        else:
            result = "通过本地航点校验"
        results.append(f"<li><code>{encoding}</code> · {result}</li>")
    return (
        f"<p>{freshness}</p><p>使用图像接收时间与里程位姿离线复算航点：</p><ul>"
        + "".join(results)
        + "</ul>"
    )


def _xy_preview(obs_id, mapped, paired, received_ms, action_ms) -> dict:
    if paired is None or paired.get("id") != obs_id:
        return {"status": "unpaired"}
    if action_ms is None:
        return {"status": "rejected", "reason": "Expired VLN action timestamp"}
    if mapped.get("flash_reset_ack") is True:
        return {"status": "reset"}
    if mapped.get("primitive") == "stop":
        return {"status": "cloud_stop"}
    values = mapped.get("vln_action")
    if values is None:
        return {"status": "no_path"}

    pose = paired.get("odom_pose")
    sensor_times = paired["sensor_rx_ms"]
    stamps = [sensor_times.get(key) for key in ("front_rx_ms", "odom_rx_ms", "imu_rx_ms")]
    if not (
        isinstance(pose, list)
        and len(pose) == 7
        and all(type(v) in (float, int) and math.isfinite(v) for v in pose)
        and all(type(t) is int and 0 < t <= received_ms for t in stamps)
    ):
        return {"status": "rejected", "reason": "Missing aligned camera, odometry or IMU reference"}
    norm = math.hypot(*pose[3:])
    if not 0.95 <= norm <= 1.05:
        return {"status": "rejected", "reason": "Invalid odometry quaternion"}

    reference_age_ms = received_ms - min(stamps)
    now = reference_age_ms / 1000
    base = _planar(PoseSample((*pose[:3], *(v / norm for v in pose[3:])), 0.0))
    follower = WaypointFollower(
        yaw_encoding="half_angle", max_axis=FOLLOW_XY_MAX_AXIS, follow_xy=True
    )
    try:
        rows = waypoint_rows(values)
        follower.submit(rows, base, observed_at=0.0, now=now)
    except (ValueError, TypeError, OverflowError) as exc:
        return {"status": "rejected", "reason": str(exc)}
    if all(value == 0 for row in rows for value in row):
        return {"status": "zero_path"}
    if mapped.get("flash_infer_ok") is False:
        return {"status": "no_path", "reason": "Flash returned a nonzero inference status"}
    axes = follower.step(base, pose_at=now, now=now, armed=True)
    return {
        "status": axes.status,
        "reference_age_ms": reference_age_ms,
        "action_age_ms": received_ms - action_ms,
        "point": axes.waypoint_index + 1 if axes.waypoint_index is not None else None,
        "axes": [axes.forward, axes.lateral, axes.yaw],
    }


def review_actions(actions: Path, output: Path, ids: list[int]) -> None:
    """Render selected records from one session without opening a transport or camera."""
    if actions.resolve() == output.resolve():
        raise ValueError("复盘输出必须使用另一个文件")
    wanted = set(ids)
    found = {}
    with actions.open(encoding="utf-8") as source:
        for line in source:
            if not line.endswith("\n"):
                break  # A live journal can end with a partial record.
            row = json.loads(line)
            obs_id = row.get("id")
            if type(obs_id) is int and obs_id in wanted:
                if obs_id in found:
                    raise ValueError(f"日志含重复动作编号 {obs_id}，请限定到单段日志")
                found[obs_id] = row
    if missing := wanted - found.keys():
        raise ValueError("这份日志找不到动作编号 " + ", ".join(str(i) for i in sorted(missing)))

    panels = []
    for obs_id in dict.fromkeys(ids):
        row = found[obs_id]
        paired = row.get("observation") or {}
        matched = paired.get("id") == obs_id
        status = (paired.get("status") or {}) if matched else {}
        mapped = row.get("mapped") or {}
        values = mapped.get("vln_action")
        primitive = mapped.get("primitive", "无")
        timestamp = row.get("timestamp_ms")
        dispatch = escape(str(row.get("hardware_dispatch", "未记录")))
        recorded = _clock(timestamp) if type(timestamp) is int else "时间未记录"
        pairing = "观测编号匹配" if matched else "未找到同编号观测"
        flash_reply = ""
        if "flash_reset_ack" in mapped:
            method = escape(str(paired.get("flash_call_method", "未记录") if matched else "未配对"))
            reply = escape(str(mapped.get("flash_reply_positions", "未记录")))
            ack = "有" if mapped["flash_reset_ack"] is True else "无"
            flash_reply = f"<p>观测方法 <code>{method}</code> · Flash 回执 <code>{reply}</code> · 报文含复位成功字段 {ack}</p>"
        panels.append(
            f"<section><h2>观测 #{obs_id}</h2><p>{recorded} · {pairing}</p>"
            f"<p>端侧状态 <code>{dispatch}</code> · 固件模式 <code>{escape(str(status.get('mode', '未记录')))}</code>"
            f" · 动作使能 <code>{escape(str(status.get('armed', '未记录')))}</code>"
            f" · 端侧映射的离散动作 <code>{escape(str(primitive))}</code></p>"
            + flash_reply
            + _path_plot(values)
            + _replay_verdict(
                values,
                paired if matched else {},
                timestamp,
                (row.get("raw") or {}).get("timestamp"),
            )
            + "</section>"
        )
    markup = """<!doctype html><html lang="zh-CN"><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>L1 · R2C 动作回包复盘</title><style>
body{margin:0;color:#192f45;background:#f3f6f8;font:16px/1.55 system-ui,sans-serif}
main{max-width:70rem;margin:auto;padding:1.8rem 1rem}
h1,h2,p{margin:0 0 .65rem}
section{background:white;border:1px solid #d4dfe8;border-radius:.45rem;margin:1.1rem 0;padding:1rem;overflow:auto}
svg{display:block;width:min(18rem,100%);margin:0 auto .75rem}
summary{cursor:pointer;font-weight:600}table{width:100%;border-collapse:collapse;margin:.65rem 0}
th,td{text-align:right;border-bottom:1px solid #d4dfe8;padding:.25rem .4rem;white-space:nowrap}
thead th{background:#eef4f8}code{overflow-wrap:anywhere}
</style><main><h1>L1 · R2C 动作回包复盘</h1>
<p>读取端侧动作日志。复盘只运行导航校验。高度、姿态和位移以现场观察和实际回读为准。</p>"""
    _atomic_write(output, (markup + "".join(panels) + "</main></html>").encode("utf-8"))


class EvidenceTranslator(ConfigurableDeviceTranslator):
    """Capture the actual mapped objects before transport or actuator dispatch."""

    def __init__(self, config: Mapping[str, Any]) -> None:
        super().__init__(config)
        evidence = config["evidence"]
        self.directory = Path(evidence["directory"])
        self.source = str(evidence["source"])
        self.dry_run = bool(config["runtime"]["dry_run"])
        self._follow_xy_preview = self.dry_run and evidence.get("follow_xy") is True
        self.events = self.directory / "events.jsonl"
        self._events_log = _Journal(self.events, 16 * MIB)
        self._action_log = _Journal(self.directory / "actions.jsonl", 32 * MIB)
        (self.directory / "frames").mkdir()
        self._recent_images = _ImageWindow(128, 16 * MIB)
        self._sample_images = _ImageWindow(4320, 64 * MIB)
        self._action_images = _ImageWindow(12000, 256 * MIB)
        self._first_image = self._first_action_image = None
        self._recent_rows: OrderedDict[int, dict] = OrderedDict()
        self._last_sample = self._last_event = self._last_page = -math.inf
        self._last_observation_event = None
        self._page_timer = None
        self._sensor_flash_session = None
        self._flash_session = None
        self._flash_method = 0
        self._local_model_reset = self.dry_run and evidence.get("local_model_reset") is True
        self._model_reset_pending = False
        self._lock = threading.Lock()
        self._latest: dict | None = None
        self._action: dict | None = None
        self._reason = ""
        self._observations = 0
        self._actions = 0
        self._still_start: int | None = None
        self._last_odom: int | None = None
        self._still_samples = 0
        self._motion_feedback = "等待有效机身速度"
        self._odom_origin = None
        self._last_pose_ms = None
        write_status(self.directory, "端侧译码器已启动，等待或记录观测")
        self._page()

    def _log(self, event: str, *, timestamp_ms: int | None = None, **fields) -> dict:
        stamp = time.time_ns() // 1_000_000 if timestamp_ms is None else timestamp_ms
        row = dict(
            event=event, timestamp_ms=stamp, source=self.source, dry_run=self.dry_run, **fields
        )
        now = time.monotonic()
        if (
            event.startswith("action_")
            or now - self._last_event >= 1.0
            or event != self._last_observation_event
        ):
            self._events_log.append(_record_bytes(row))
            if not event.startswith("action_"):
                self._last_event = now
                self._last_observation_event = event
        return row

    def _trim_images(self, obsolete: list[int]) -> None:
        for obs_id in obsolete:
            if obs_id not in (self._first_image, self._first_action_image) and all(
                obs_id not in window.ids
                for window in (self._recent_images, self._sample_images, self._action_images)
            ):
                (self.directory / "frames" / f"{obs_id}.jpg").unlink(missing_ok=True)

    def _save_frame(self, obs_id: int, jpeg: bytes) -> str | None:
        if len(jpeg) > MAX_IMAGE_BYTES:
            return None
        path = f"frames/{obs_id}.jpg"
        _atomic_write(self.directory / path, jpeg)
        now = time.monotonic()
        if self._first_image is None:
            self._first_image = obs_id
        obsolete = self._recent_images.keep(obs_id, len(jpeg))
        if now - self._last_sample >= 5:
            obsolete += self._sample_images.keep(obs_id, len(jpeg))
            self._last_sample = now
        self._trim_images(obsolete)
        return path

    def device_to_r2c(self, raw_device_observation):
        raw = dict(raw_device_observation)
        if "flash_call_position" in raw:
            method, session, task_id = raw["flash_call_position"]
            with self._lock:
                if session != self._sensor_flash_session:
                    self._sensor_flash_session = session
                    self._flash_session, self._flash_method = session, 0
                    self._model_reset_pending = False
                if self._local_model_reset:
                    self._prepare_model_reset()
                    method = self._flash_method
                # In SDK dry-run send_action is skipped. Advance the sensor
                # request only after a matched, explicitly named reset reply.
                raw["flash_call_position"] = [
                    max(method, self._flash_method),
                    self._flash_session,
                    task_id,
                ]
        status = json.loads(raw.get("status_json", "{}"))
        status["dry_run"] = self.dry_run
        raw["status_json"] = json.dumps(
            status, ensure_ascii=False, allow_nan=False, separators=(",", ":")
        )
        observation = super().device_to_r2c(raw)
        with self._lock:
            odom_ms = raw.get("odom_rx_ms", status.get("odom_rx_ms"))
            clock_break = (
                type(odom_ms) is int
                and odom_ms > 0
                and self._last_pose_ms is not None
                and not 0 <= odom_ms - self._last_pose_ms <= ODOM_WINDOW_MS
            )
            if status.get("connected") is not True or clock_break:
                self._odom_origin = self._last_pose_ms = None
            if observation is None:
                missing = self._obs_mapper.check_completeness(raw).get("required", [])
                self._reason = "缺少或未对齐 " + "、".join(missing)
                self._log("observation_skipped", reason=self._reason)
            else:
                image_path = None
                jpeg = observation.images.color.get("front")
                if jpeg is not None:
                    image_path = self._save_frame(observation.id, jpeg)
                sensor_ts = {
                    key: raw[key]
                    for key in ("front_rx_ms", "odom_rx_ms", "imu_rx_ms")
                    if key in raw
                }
                self._motion_state(status, odom_ms)
                pose = list(observation.localization.odom_pose)
                relative = None
                if jpeg and status.get("connected") is True:
                    imu_ms = sensor_ts.get("imu_rx_ms", status.get("imu_rx_ms"))
                    relative = self._relative_odom(observation.id, pose, odom_ms, imu_ms)
                displacement = (
                    math.hypot(relative["forward_m"], relative["left_m"]) if relative else None
                )
                self._latest = self._log(
                    "observation_assembled",
                    id=observation.id,
                    observation_timestamp_ms=observation.timestamp,
                    task=observation.task,
                    image=image_path,
                    sensor_rx_ms=sensor_ts,
                    odom_pose=_plain(pose),
                    planar_displacement_m=displacement,
                    odom_relative=relative,
                    flash_call_method=raw.get("flash_call_position", [None])[0],
                    flash_session_id=self._flash_session,
                    extensions=_plain(observation.extensions),
                    status=status,
                    motion_feedback=self._motion_feedback,
                )
                self._recent_rows[observation.id] = self._latest
                if len(self._recent_rows) > 128:
                    self._recent_rows.popitem(last=False)
                if self._observations == 0:
                    _atomic_write(
                        self.directory / "first-observation.json", _record_bytes(self._latest)
                    )
                if self._local_model_reset and self._latest["flash_call_method"] is not None:
                    (self.directory / MODEL_RESET_READY).touch(mode=0o600, exist_ok=True)
                self._observations += 1
                self._reason = ""
            self._refresh_page(force=self._observations == 1 and observation is not None)
        return observation

    def _prepare_model_reset(self) -> None:
        try:
            (self.directory / MODEL_RESET_REQUEST).unlink()
        except FileNotFoundError:
            return
        # This is the FLOAT32 model session field. Keep it exactly representable,
        # and keep it distinct for successive tasks over this device connection.
        self._flash_session = self._flash_session % MAX_FLASH_SESSION_ID + 1
        self._flash_method = 0
        self._model_reset_pending = True
        self._log(
            "flash_model_reset_prepared", flash_session_id=self._flash_session, flash_call_method=0
        )

    def _relative_odom(self, obs_id: int, pose: list, stamp: Any, imu_ms: Any) -> dict | None:
        """Measure from the first valid sample in this continuous odometry segment."""
        now_ms = time.time_ns() // 1_000_000
        if not all(
            type(t) is int and t > 0 and 0 <= now_ms - t <= ODOM_WINDOW_MS for t in (stamp, imu_ms)
        ):
            return None
        if stamp == self._last_pose_ms or len(pose) != 7 or not all(math.isfinite(v) for v in pose):
            return None
        norm = math.hypot(*pose[3:])
        if not 0.95 <= norm <= 1.05:  # Same tolerance as the L1 navigation sensor.
            return None
        unit_pose = (*pose[:3], *(v / norm for v in pose[3:]))
        received_at = time.monotonic() - (now_ms - min(stamp, imu_ms)) / 1000
        current = _planar(PoseSample(unit_pose, received_at))
        if self._odom_origin is None:
            self._odom_origin = (obs_id, current)
        self._last_pose_ms = stamp
        reference_id, origin = self._odom_origin
        dx, dy = current.x - origin.x, current.y - origin.y
        c, s = math.cos(origin.yaw), math.sin(origin.yaw)
        angle = current.yaw - origin.yaw
        return dict(
            reference_observation_id=reference_id,
            forward_m=c * dx + s * dy,
            left_m=-s * dx + c * dy,
            yaw_delta_deg=math.degrees(math.atan2(math.sin(angle), math.cos(angle))),
        )

    def _motion_state(self, status: Mapping, stamp: Any) -> None:
        velocity = status.get("body_velocity")
        if not (
            status.get("connected") is True
            and type(stamp) is int
            and isinstance(velocity, list)
            and len(velocity) == 3
            and all(type(v) in (int, float) and math.isfinite(v) for v in velocity)
        ):
            self._still_start, self._last_odom, self._still_samples = None, None, 0
            self._motion_feedback = "缺少有效机身速度"
            return
        speed = math.hypot(*velocity)
        if speed > 0.02 or (
            self._last_odom is not None and not 0 <= stamp - self._last_odom <= 1000
        ):
            self._still_start, self._still_samples = None, 0
        if speed <= 0.02 and stamp != self._last_odom:
            if self._still_start is None:
                self._still_start = stamp
            self._still_samples += 1
        self._last_odom = stamp
        still = (
            self._still_samples >= 3
            and self._still_start is not None
            and stamp - self._still_start >= 200
        )
        suffix = "，连续低速，停稳需现场确认" if still else ""
        self._motion_feedback = f"机身速度 {speed:.3f} m/s{suffix}"

    def r2c_to_device(self, action_step):
        # The SDK decodes extensions in place. Preserve a copy of the wire-level fields.
        raw = _plain(action_step)
        step = dict(action_step, extensions=dict(action_step.get("extensions", {})))
        try:
            command = super().r2c_to_device(step)
            if "stand_wire_value" in command and command["stand_wire_value"] not in (0, 1):
                raise ValueError("云端动作与单步站立协议不符")
            if "flash_reply_names" in command or "flash_joint_names" in command:
                command = normalize_vln_reply(command)
        except Exception as exc:
            with self._lock:
                self._record_action("action_rejected", raw, {}, str(exc))
            raise
        with self._lock:
            if command.get("flash_reset_ack") is True:
                previous = self._recent_rows.get(step.get("id"))
                if (
                    previous
                    and previous.get("flash_call_method") == 0
                    and previous.get("flash_session_id") == self._flash_session
                    and 0 <= time.time_ns() // 1_000_000 - previous["timestamp_ms"] < 3000
                ):
                    self._flash_method = 1
                    if self._model_reset_pending:
                        self._model_reset_pending = False
                        self._log(
                            "flash_model_reset_ack",
                            id=step.get("id"),
                            flash_session_id=self._flash_session,
                            flash_call_method=1,
                        )
            self._record_action("action_mapped", raw, _plain(command), "")
        return command

    def _record_action(self, event: str, raw: dict, mapped: dict, error: str) -> None:
        obs_id = raw.get("id")
        image_path = f"frames/{obs_id}.jpg" if type(obs_id) is int and obs_id >= 0 else None
        if image_path is not None and not (self.directory / image_path).is_file():
            image_path = None
        if image_path:
            if self._first_action_image is None:
                self._first_action_image = obs_id
            size = (self.directory / image_path).stat().st_size
            self._trim_images(self._action_images.keep(obs_id, size))
        dispatch = "skipped_dry_run" if self.dry_run else "requires_hardware_feedback"
        if event == "action_rejected":
            dispatch = "skipped_mapping_error"
        received_ms = time.time_ns() // 1_000_000
        try:
            action_ms = validate_vln_action_timestamp(raw.get("timestamp"), received_ms)
        except ValueError:
            action_ms = None  # Preserve the original value under raw.timestamp.
        observation = self._recent_rows.get(obs_id) if type(obs_id) is int else None
        extra = {}
        if self._follow_xy_preview:
            preview = (
                _xy_preview(obs_id, mapped, observation, received_ms, action_ms)
                if event == "action_mapped"
                else {"status": "mapping_rejected"}
            )
            extra["xy_preview"] = preview
            logger.info("VLN XY_PREVIEW id=%s status=%s %s", obs_id, preview["status"], preview)
        self._action = self._log(
            event,
            timestamp_ms=received_ms,
            id=obs_id,
            action_timestamp_ms=action_ms,
            raw=raw,
            mapped=mapped,
            error=error,
            image=image_path,
            hardware_dispatch=dispatch,
            **extra,
        )
        self._action["observation"] = observation
        paired = _record_bytes(self._action)
        self._action_log.append(paired)
        if self._actions == 0:
            _atomic_write(self.directory / "first-action.json", paired)
        self._actions += 1
        self._refresh_page(force=self._actions == 1)

    def _refresh_page(self, *, force: bool) -> None:
        remaining = self._last_page + PAGE_PERIOD_S - time.monotonic()
        if force or remaining <= 0:
            if self._page_timer:
                self._page_timer.cancel()
                self._page_timer = None
            self._page()
        elif self._page_timer is None:
            self._page_timer = threading.Timer(remaining, self._flush_page)
            # Flush the final event even if the CLI returns before the interval ends.
            self._page_timer.daemon = False
            self._page_timer.start()

    def _flush_page(self) -> None:
        with self._lock:
            if self._page_timer is not threading.current_thread():
                return
            self._page_timer = None
            try:
                self._page()
            except FileNotFoundError:
                if self.directory.exists():
                    raise

    @staticmethod
    def _image(row: dict | None, alt: str) -> str:
        if not row or not row.get("image"):
            return "<p>无对应相机帧。</p>"
        return f'<img src="{escape(row["image"], quote=True)}" alt="{alt}">'

    @staticmethod
    def _odom_text(relative: dict | None) -> str:
        if relative is None:
            return "<p>本条观测无有效的相对里程测量。</p>"
        return (
            f"<p>起始观测 #{relative['reference_observation_id']} · 按起点机身坐标估算</p>"
            f"<p>前进 {relative['forward_m']:+.3f} m · 左移 {relative['left_m']:+.3f} m · "
            f"偏航 {relative['yaw_delta_deg']:+.1f}°（左转为正，最短角差 ±180°）</p>"
        )

    def _page(self) -> None:
        self._last_page = time.monotonic()
        latest, action = self._latest, self._action
        near = "<p>等待首条完整观测。</p>"
        if latest:
            fmt_pose = ", ".join(
                f"{value:.4f}" if isinstance(value, (int, float)) else escape(str(value))
                for value in latest["odom_pose"]
            )
            displacement = latest["planar_displacement_m"]
            offset = (
                ""
                if displacement is None
                else f"<p>距本段起点的平面净位移 {displacement:.3f} m</p>"
            )
            sample_label = "本次缺少同步数据。上次已组包的观测" if self._reason else "观测"
            near = (
                f"<p>{sample_label} #{latest['id']} · {_clock(latest['timestamp_ms'])}</p>"
                + self._image(latest, "最近一次组包的模型前视图")
                + f"<p>里程位姿 [x, y, z, qx, qy, qz, qw]</p><pre>{fmt_pose or '未映射位姿'}</pre>"
                + offset
                + self._odom_text(latest["odom_relative"])
                + f"<p>观测任务 · {escape(latest['task'])}</p>"
                + f"<p>{escape(self._motion_feedback)} · 动作使能 {escape(str(latest['status'].get('armed')))}</p>"
            )
            status = latest["status"]
            if self._local_model_reset:
                phase = (
                    "已收到复位回执，可提交 /infer"
                    if latest["flash_call_method"] == 1
                    else "已收到复位回执，等待方法 1 观测"
                    if self._flash_method == 1
                    else "等待配对回执，请提交 /reset"
                )
                session = escape(str(latest["flash_session_id"]))
                near += f"<p>Flash 模型会话 {session} · {phase} · 观测方法 {latest['flash_call_method']}</p>"
            if "stand_phase" in status:
                phase = {
                    "waiting": "等待云端站立指令",
                    "acquiring": "等待原厂控制权反馈",
                    "standing": "已发送站立，等待原厂反馈",
                    "confirmed": "原厂已回报站立类模式和静止里程计",
                    "aborted": "本次已中止",
                }.get(status["stand_phase"], "未知状态")
                ready = "可以接收" if status.get("stand_ready") == [1.0] else "未就绪或已经处理"
                near += (
                    f"<p>单次站立 · {phase} · {ready} · 原厂模式 {escape(str(status.get('control_mode')))}</p>"
                    f"<p>命令对应观测 {escape(str(status.get('stand_action_id') or '待接收'))}</p>"
                )
        reply = "<p>等待回复到达端侧译码器。</p>"
        if action:
            command = action["mapped"]
            summary = json.dumps(command, ensure_ascii=False, separators=(", ", ": "))
            if len(summary) > 4096:
                summary = summary[:4096] + "…（界面节选）"
            result = (
                "译码失败，已丢弃" if action["event"] == "action_rejected" else "已完成端侧动作映射"
            )
            dispatch = {
                "skipped_dry_run": "dry_run 已跳过硬件调用",
                "skipped_mapping_error": "未进入硬件调用",
                "requires_hardware_feedback": "执行结果需结合后续硬件回读",
            }[action["hardware_dispatch"]]
            paired = action["observation"]
            reply = (
                f"<p>回复对应观测 #{escape(str(action['id']))} · {result} · {dispatch}</p>"
                + self._image(action, "本条回复对应的模型前视图")
                + self._odom_text(paired["odom_relative"] if paired else None)
                + _path_plot(command.get("vln_action"))
                + f"<pre>{escape(action['error'] or summary)}</pre>"
            )
            if preview := action.get("xy_preview"):
                preview_text = json.dumps(preview, ensure_ascii=False, separators=(", ", ": "))
                reply = f"<p>XY 空运行复算</p><pre>{escape(preview_text)}</pre>" + reply
        archives = " ".join(
            f'<a href="{name}.{i}">{title} {i}</a>'
            for name, title in (("events.jsonl", "历史事件"), ("actions.jsonl", "历史动作"))
            for i in (1, 2, 3)
            if (self.directory / f"{name}.{i}").is_file()
        )
        markup = f"""<!doctype html><html lang="zh-CN"><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1"><meta http-equiv="refresh" content="2">
<title>L1 联调记录</title><style>
*{{box-sizing:border-box}}body{{margin:0;background:#f4f6f5;color:#19333b;font:16px/1.5 system-ui,sans-serif}}
main{{max-width:1040px;margin:auto;padding:24px}}header,section{{background:white;padding:18px 22px;border:1px solid #d1dadb;border-radius:6px}}
h1,h2{{margin:0 0 8px}}h2{{font-size:1.2rem}}p{{margin:.5em 0}}.cols{{display:grid;grid-template-columns:1fr 1fr;gap:12px;margin-top:12px}}
img,svg{{display:block;max-width:100%;max-height:225px;margin:.6em 0}}pre{{white-space:pre-wrap;overflow-wrap:anywhere;max-height:13em;overflow:auto;font-size:.9rem}}
details{{overflow-x:auto}}summary{{cursor:pointer}}table{{width:100%;border-collapse:collapse;font-size:.8rem}}
td,th{{padding:.25em .35em;text-align:right;border-bottom:1px solid #d1dadb;white-space:nowrap}}
.cols>section{{min-width:0}}
@media(max-width:680px){{.cols{{grid-template-columns:1fr}}main{{padding:10px}}}}
</style><main><header><h1>L1 联调记录</h1><p>{escape(self.source)} · <span id="session">等待会话状态</span></p>
<p>本机组包 {self._observations} 次 · 端侧译码器收到 {self._actions} 个动作步骤 · <a href="events.jsonl">事件</a> · <a href="actions.jsonl">动作与对应观测</a> {archives}</p>
<p>普通观测每秒留一条。照片保留首帧、近期帧、每五秒抽样和动作对应帧，达到容量上限后轮替。日志各保留当前文件及三份历史。</p>
<p>组包发生在 SDK 发布前。云端接收和真机执行分别以云侧日志、端侧反馈验收。</p></header>
<div class="cols"><section><h2>最近观测</h2>{near}<p>{escape(self._reason)}</p></section>
<section><h2>动作与对应观测</h2>{reply}</section></div></main><script src="status.js"></script></html>"""
        _atomic_write(self.directory / "index.html", markup.encode())
