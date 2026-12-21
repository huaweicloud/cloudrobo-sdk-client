"""CameraManager: camera streaming lifecycle orchestration.

编排相机推流全生命周期：能力枚举上报、CAMERA_START/CAMERA_STOP 命令执行、
JWT 续签、自动关流响应、命令结果与告警上报（复用 EventManager → event topic）。

相机设备由硬件适配器独占持有（单一采集进程），本管理器通过
``ICameraFrameSource`` 读取共享帧槽，不直接打开设备。
"""

from __future__ import annotations

import asyncio
import logging
import threading
import time
from typing import Any, Dict, List, Optional

from cloudrobo_r2c.camera.camera_capture import CameraCapture
from cloudrobo_r2c.camera.command_handler import CommandHandler
from cloudrobo_r2c.camera.enums import (
    CommandType,
    ErrorCode,
    EventSeverity,
)
from cloudrobo_r2c.camera.jwt_renewal import (
    JwtRenewalManager,
    extract_jti,
    publish_token_renew_request,
)
from cloudrobo_r2c.camera.models import (
    build_alarm_clear_event,
    build_alarm_event,
    build_command_result_event,
)
from cloudrobo_r2c.camera.stream_publisher import (
    CameraBitrateSample,
    INT32_MAX,
    StreamPublisher,
    disconnect_reason_name,
    endpoint_key,
    redact_url,
)
from cloudrobo_r2c.core.interfaces import ICameraFrameSource
from cloudrobo_r2c.common.models import (
    CameraCapability,
    CameraCommand,
    RtcStatsReport,
    VideoRtcStats,
)

logger = logging.getLogger(__name__)

try:
    from cloudrobo_r2c.client.event_manager import event_manager
except Exception:  # pragma: no cover
    event_manager = None


class _StartSuperseded(Exception):
    """Raised when a newer START/STOP generation replaced this START."""


class CameraManager:
    """相机推流生命周期管理。

    Args:
        session: R2CSession（transport / project_id / device_id / event 上报）。
        frame_source: 硬件适配器实现的共享帧槽；None 时推流不可用。
        camera_streaming_cfg: 相机推流配置（CameraStreamingConfig 或 dict）。
    """

    def __init__(
        self,
        session: Any,
        frame_source: Optional[ICameraFrameSource] = None,
        camera_streaming_cfg: Optional[Any] = None,
        device_id_override: Optional[str] = None,
    ):
        self._session = session
        self._frame_source = frame_source
        self._cfg = self._normalize_cfg(camera_streaming_cfg)
        # 能力上报里的 device_id：云端按平台 robot_id 入库，bundle 模式下
        # 主 session 的 device_id 是本地占位（如 "local"），必须用云身份覆盖，
        # 否则云端把能力记到未知设备、界面显示 cameras 为空。
        self._device_id_override = (
            str(device_id_override) if device_id_override else None
        )

        self._publisher: Optional[StreamPublisher] = None
        self._captures: Dict[str, CameraCapture] = {}
        self._command_handler: Optional[CommandHandler] = None
        self._jwt_renewal: Optional[JwtRenewalManager] = None
        self._current_jwt: Optional[str] = None
        self._current_url: Optional[str] = None
        self._current_room: Optional[str] = None
        # 本次推流会话的 camera_id（CAMERA_START 原值，用于续签/恢复请求）
        self._current_camera_id: str = "all"
        # 最新凭据的 JWT 有效期 / 续签窗口（RTC_TOKEN_RENEW 会刷新）
        self._current_expires_in: int = 0
        self._current_renewal_before: int = 0
        # 云端命令生命周期代次：每次 START/STOP 都递增。异步 START/STOP
        # 在每次可能改变共享状态的 await 后校验代次，确保晚执行的旧命令
        # 不会覆盖后到达的新命令。
        self._control_generation: int = 0
        self._desired_state: str = "stopped"
        self._desired_identity: Optional[tuple] = None
        self._current_command_id: str = ""
        # 凭据版本号：RTC_TOKEN_RENEW 更新 url/token 时递增。断连自愈
        # 协程据此判断是否已收到服务端轮换后的新接入信息。
        self._credential_seq: int = 0
        # 断连自愈（wss 永久断连后由 CameraManager 主动重建连接）
        self._recovering: bool = False
        self._recovery_generation: int = 0
        self._recovery_cancel = threading.Event()
        self._active_cameras: set = set()
        # 当前连接已经上报、等待恢复后解除的断连告警
        # {(alarm_type, camera_ids)}。按真实原因分别登记，重连成功时逐项清除。
        self._active_disconnect_alarms: set = set()
        # 启动/停止进行中的相机（TOCTOU 竞态防护：STOP 到达时相机可能
        # 尚未进入 _active_cameras 但已在启动中，不能直接判定 NOT_ACTIVE）
        self._pending_cameras: set = set()
        # 每个 pending 相机所属的启动代次。旧启动协程退出时只能清理
        # 自己登记的 pending，不能清掉新 START 已经接管的相机。
        self._pending_generations: Dict[str, int] = {}
        # 已收到 STOP 但相机仍处于启动中的集合：异步启动协程启动每个
        # 相机前检查该集合，命中则放弃启动——保证"启动期间到达的 STOP"
        # 不会被 START 协程后启动的相机漏掉（无论两协程谁先获锁）。
        self._stop_requested: set = set()
        self._lock = threading.Lock()
        # 序列化异步推流操作的互斥锁：并发 CAMERA_START/STOP 命令不会
        # 在事件循环上交错执行，避免重复创建 publisher/track 或重复断开
        self._async_lock: Optional[asyncio.Lock] = None
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._loop_thread: Optional[threading.Thread] = None
        self._loop_ready: Optional[threading.Event] = None
        self._initialized = False
        # 能力周期重发：云端订阅者可能晚于首次上报建立订阅（转发链路
        # 不带 retained 语义），周期重发保证云端最终能拿到相机列表。
        # 配置 camera_streaming.capability_republish_interval_s（秒，<=0 关闭）。
        self._cap_republish_interval_s = float(
            self._cfg_get("capability_republish_interval_s", 30) or 0
        )
        self._cap_stop = threading.Event()
        self._cap_thread: Optional[threading.Thread] = None
        self._rtc_stats_task: Optional[asyncio.Task] = None

    # ── 配置 ────────────────────────────────────────────────────────────────

    @staticmethod
    def _normalize_cfg(cfg: Optional[Any]) -> Dict[str, Any]:
        """将 CameraStreamingConfig / dict / dataclass 归一化为普通 dict。

        仅处理已知输入类型（dict / pydantic BaseModel / dataclass），其余
        返回空 dict。不静默抑制异常——``model_dump`` / ``asdict`` 的真实
        异常会向上传播（G.ERR.07：避免抑制或忽略异常）。
        """
        if cfg is None:
            return {}
        if isinstance(cfg, dict):
            return dict(cfg)

        # pydantic BaseModel（v1/v2）
        from pydantic import BaseModel

        if isinstance(cfg, BaseModel):
            try:
                dump = cfg.model_dump()
            except AttributeError:
                # pydantic v1 无 model_dump() → 用 dict(cfg)（v1 官方转换 API）
                return dict(cfg)
            return dump if isinstance(dump, dict) else {}

        # dataclass
        from dataclasses import asdict, is_dataclass

        if is_dataclass(cfg):
            return asdict(cfg)

        return {}

    def _cfg_get(self, key: str, default: Any) -> Any:
        return self._cfg.get(key, default)

    @property
    def camera_device_map(self) -> Dict[str, str]:
        return dict(self._cfg_get("camera_device_map", {}) or {})

    @property
    def camera_source_map(self) -> Dict[str, str]:
        """云端 camera_id → 适配器帧槽 key 的翻译映射。

        可选。用于解耦云端 camera_id 命名约定（1 路 front / 2 路 front,
        wrist / 3 路 front, left_wrist, right_wrist / 4 路 left_front,
        right_front, left_wrist, right_wrist）与适配器自身帧槽 key（如
        LeRobot ``robot.cameras`` 的 cam_high 等不可改的 key）。

        缺省（未配置）时帧槽 key = camera_id（向后兼容）。
        """
        return dict(self._cfg_get("camera_source_map", {}) or {})

    def frame_slot_key(self, camera_id: str) -> str:
        """把云端 camera_id 翻译为适配器帧槽 key。"""
        return self.camera_source_map.get(camera_id, camera_id)

    def camera_id_from_slot(self, slot_key: str) -> str:
        """反向：适配器帧槽 key → 云端 camera_id（用于能力枚举去重）。"""
        source_map = self.camera_source_map
        if not source_map:
            return slot_key
        for camera_id, slot in source_map.items():
            if slot == slot_key:
                return camera_id
        return slot_key

    @property
    def default_width(self) -> int:
        return int(self._cfg_get("default_width", 640))

    @property
    def default_height(self) -> int:
        return int(self._cfg_get("default_height", 480))

    @property
    def default_fps(self) -> int:
        return int(self._cfg_get("default_fps", 20))

    @property
    def max_bitrate(self) -> int:
        try:
            return min(
                max(int(self._cfg_get("max_bitrate", 300_000)), 0),
                INT32_MAX,
            )
        except (TypeError, ValueError):
            return 300_000

    @property
    def max_framerate(self) -> int:
        return int(self._cfg_get("max_framerate", 20))

    @property
    def connect_timeout(self) -> float:
        try:
            return max(float(self._cfg_get("connect_timeout", 5.0)), 0.1)
        except (TypeError, ValueError):
            return 5.0

    @property
    def first_frame_timeout_s(self) -> float:
        try:
            return max(float(self._cfg_get("first_frame_timeout_s", 5.0)), 0.0)
        except (TypeError, ValueError):
            return 5.0

    @property
    def start_connect_attempts(self) -> int:
        try:
            return max(int(self._cfg_get("start_connect_attempts", 2)), 1)
        except (TypeError, ValueError):
            return 2

    @property
    def start_retry_backoff_s(self) -> float:
        try:
            return max(float(self._cfg_get("start_retry_backoff_s", 1.0)), 0.0)
        except (TypeError, ValueError):
            return 1.0

    @property
    def start_total_timeout_s(self) -> float:
        try:
            return max(float(self._cfg_get("start_total_timeout_s", 20.0)), 0.1)
        except (TypeError, ValueError):
            return 20.0

    @property
    def rtc_stats_report_enabled(self) -> bool:
        return bool(self._cfg_get("rtc_stats_report_enabled", True))

    @property
    def rtc_stats_report_interval_s(self) -> float:
        try:
            return max(
                float(self._cfg_get("rtc_stats_report_interval_s", 5.0)),
                1.0,
            )
        except (TypeError, ValueError):
            return 5.0

    # ── 断连自愈配置 ────────────────────────────────────────────────────────

    @property
    def reconnect_enabled(self) -> bool:
        return bool(self._cfg_get("reconnect_enabled", True))

    @property
    def reconnect_grace_s(self) -> float:
        """wss 最终断连后的宽限期：等待 LiveKit 内建重连收尾。"""
        try:
            return max(float(self._cfg_get("reconnect_grace_s", 1.0)), 0.0)
        except (TypeError, ValueError):
            return 1.0

    @property
    def reconnect_initial_backoff_s(self) -> float:
        try:
            return max(
                float(self._cfg_get("reconnect_initial_backoff_s", 1.0)), 0.05
            )
        except (TypeError, ValueError):
            return 1.0

    @property
    def reconnect_max_backoff_s(self) -> float:
        try:
            return max(
                float(self._cfg_get("reconnect_max_backoff_s", 30.0)),
                self.reconnect_initial_backoff_s,
            )
        except (TypeError, ValueError):
            return 30.0

    @property
    def reconnect_credential_timeout_s(self) -> float:
        """等待 RTC_TOKEN_RENEW 返回新 url/token 的超时。"""
        try:
            return max(
                float(self._cfg_get("reconnect_credential_timeout_s", 5.0)), 0.0
            )
        except (TypeError, ValueError):
            return 5.0

    @property
    def reconnect_max_duration_s(self) -> float:
        """自愈总时长上限；0 表示持续重试直到成功/STOP/清理。"""
        try:
            return max(float(self._cfg_get("reconnect_max_duration_s", 0.0)), 0.0)
        except (TypeError, ValueError):
            return 0.0

    @property
    def camera_codec(self) -> str:
        """能力上报的视频编码（须与 LiveKit 实际推流编码一致，默认 vp8）。"""
        return str(self._cfg_get("codec", "vp8") or "vp8")

    @property
    def camera_overrides(self) -> Dict[str, Dict[str, int]]:
        """每路相机独立推流配置：{camera_id: {width, height, fps}}。"""
        raw = self._cfg_get("camera_overrides", {}) or {}
        result: Dict[str, Dict[str, int]] = {}
        for cid, ov in raw.items():
            if isinstance(ov, dict):
                entry: Dict[str, int] = {}
                for k in ("width", "height", "fps"):
                    if k in ov and ov[k] is not None:
                        entry[k] = int(ov[k])
                result[str(cid)] = entry
        return result

    def _camera_width(self, camera_id: str) -> int:
        """返回指定相机的推流宽度（camera_overrides → default_width）。"""
        ov = self.camera_overrides.get(camera_id, {})
        return int(ov.get("width", self.default_width))

    def _camera_height(self, camera_id: str) -> int:
        """返回指定相机的推流高度（camera_overrides → default_height）。"""
        ov = self.camera_overrides.get(camera_id, {})
        return int(ov.get("height", self.default_height))

    def _camera_fps(self, camera_id: str) -> int:
        """返回指定相机的推流帧率（camera_overrides → default_fps）。

        ``max_framerate`` 是全局帧率上限：单路覆盖值只能低于它，
        避免采集端持续产出超过编码上限的无效帧。
        """
        ov = self.camera_overrides.get(camera_id, {})
        fps = int(ov.get("fps", self.default_fps))
        return max(1, min(fps, self.max_framerate))

    # ── 初始化 ──────────────────────────────────────────────────────────────

    def initialize(self) -> None:
        """初始化相机推流服务（能力枚举、上报、订阅命令）。"""
        # 0. 确保 EventManager 已绑定 session（复用现有 event_manager 单例）
        if event_manager is not None and not event_manager.configured:
            try:
                event_manager.configure(self._session)
            except Exception:
                logger.debug("event_manager.configure failed", exc_info=True)

        # 0.5 检查共享帧槽可用性
        if self._frame_source is None:
            logger.warning(
                "Hardware adapter does not implement ICameraFrameSource; "
                "camera streaming will be unavailable"
            )
            # 帧槽不可用 → 不上报能力、不订阅命令。
            # 否则云端会收到"有相机能力"的上报，但实际 CAMERA_START 时
            # _start_camera_capture 会因 frame_source is None 而失败。
            return

        # 1. 枚举本地相机（基于配置映射 + 帧槽实际帧尺寸，不打开设备）
        capabilities = CameraCapture.enumerate_cameras(
            camera_device_map=self.camera_device_map,
            frame_source=self._frame_source,
            default_width=self.default_width,
            default_height=self.default_height,
            default_fps=self.default_fps,
            camera_overrides=self.camera_overrides,
            camera_source_map=self.camera_source_map,
            codec=self.camera_codec,
        )
        logger.info(
            "Enumerated %d cameras: %s",
            len(capabilities),
            [c.camera_id for c in capabilities],
        )

        # 2. 上报相机能力信息
        if capabilities:
            self.publish_camera_capabilities(capabilities)

        # 3. 订阅 job/command topic
        self._command_handler = CommandHandler(self._session)
        self._command_handler.set_dispatcher(self)
        self._command_handler.subscribe()

        self._initialized = True
        logger.info("Camera streaming service initialized")
        self._start_capability_republish(capabilities)

    def _start_capability_republish(self, capabilities: List[Any]) -> None:
        """周期重发相机能力（云端晚订阅时仍能收到；<=0 秒关闭）。"""
        interval = self._cap_republish_interval_s
        if interval <= 0 or not capabilities:
            return
        self._cap_stop.clear()

        def _loop() -> None:
            while not self._cap_stop.wait(interval):
                try:
                    caps = CameraCapture.enumerate_cameras(
                        camera_device_map=self.camera_device_map,
                        frame_source=self._frame_source,
                        default_width=self.default_width,
                        default_height=self.default_height,
                        default_fps=self.default_fps,
                        camera_overrides=self.camera_overrides,
                        camera_source_map=self.camera_source_map,
                        codec=self.camera_codec,
                    )
                    if caps:
                        self.publish_camera_capabilities(caps)
                except Exception:
                    logger.warning(
                        "camera capability re-publish failed", exc_info=True
                    )

        self._cap_thread = threading.Thread(
            target=_loop, name="camera-capability-republish", daemon=True
        )
        self._cap_thread.start()
        logger.info(
            "camera capability re-publish started (interval=%.0fs)", interval
        )

    def publish_camera_capabilities(
        self, cameras: List[CameraCapability]
    ) -> None:
        """上报相机能力信息（protobuf 序列化）。"""
        from cloudrobo_r2c.common.models import CameraCapabilityReport

        topic = (
            f"{self._session.project_id}/{self._session.device_id}/"
            f"device/camera_capability"
        )
        report = CameraCapabilityReport(
            device_id=self._device_id_override or self._session.device_id,
            cameras=cameras,
            timestamp=self._now_ms(),
        )
        try:
            self._session.transport.publish(topic, report.serialize())
            logger.info(
                "Published camera capabilities: %d cameras",
                len(cameras),
            )
            logger.debug(
                "camera_capability TX: topic=%s payload=%s",
                topic,
                report.to_dict(),
            )
        except Exception:
            logger.warning(
                "Failed to publish camera capabilities",
                exc_info=True,
            )

    # ── 断连自愈（取消信号） ────────────────────────────────────────────────

    def _cancel_recovery_locked(self) -> None:
        """取消进行中的断连自愈（调用方需持有 ``_lock``）。

        通过递增 generation + 置位取消事件让自愈协程在每个等待点退出；
        协程自身的 ``finally`` 会将 ``_recovering`` 复位。
        """
        self._recovery_generation += 1
        self._recovery_cancel.set()

    def _cache_credentials_locked(
        self,
        payload: CameraCommand,
        *,
        replace: bool = False,
    ) -> None:
        """缓存 CAMERA_START 携带的最新接入凭据（调用方需持有 ``_lock``）。

        服务端可能在任意 CAMERA_START 中轮换 wss URL/token，因此即使本次
        指令最终按幂等返回 ALREADY_ACTIVE，也必须更新缓存，保证后续断连
        自愈使用最新 URL。
        """
        if replace:
            self._current_jwt = payload.token or None
            self._current_url = payload.url or None
            self._current_room = payload.room or None
            self._current_expires_in = int(payload.expires_in or 0)
            self._current_renewal_before = int(payload.renewal_before or 0)
            return
        if payload.token:
            self._current_jwt = payload.token
        if payload.url:
            self._current_url = payload.url
        if payload.room:
            self._current_room = payload.room
        if payload.expires_in:
            self._current_expires_in = int(payload.expires_in)
        if payload.renewal_before:
            self._current_renewal_before = int(payload.renewal_before)

    def _is_control_current_locked(self, generation: int) -> bool:
        """Return whether *generation* is still the latest cloud intent."""
        return generation == self._control_generation

    def _is_control_current(self, generation: Optional[int]) -> bool:
        if generation is None:
            return True
        with self._lock:
            return self._is_control_current_locked(generation)

    def _mark_pending_locked(self, camera_ids: List[str], generation: int) -> None:
        for camera_id in camera_ids:
            self._pending_cameras.add(camera_id)
            self._pending_generations[camera_id] = generation

    def _clear_pending_locked(self, camera_id: str, generation: int) -> None:
        if self._pending_generations.get(camera_id) != generation:
            return
        self._pending_cameras.discard(camera_id)
        self._pending_generations.pop(camera_id, None)

    # ── CAMERA_START ────────────────────────────────────────────────────────

    @staticmethod
    def _command_identity(payload: CameraCommand) -> tuple:
        """Identify the requested stream session without exposing credentials."""
        return (
            payload.camera_id,
            endpoint_key(payload.url) if payload.url else "",
            payload.room,
        )

    def start_streaming(self, payload: CameraCommand) -> None:
        """处理 CAMERA_START 命令。

        幂等/可重入保证（同一相机重复收到 CAMERA_START 不重复推流）：
        - 已激活（_active_cameras）或启动中（_pending_cameras）的相机
          直接返回 ALREADY_ACTIVE，不重复创建 publisher/track；
        - ``all`` 语义：仅当没有任何相机激活/启动中时整组启动；否则视为
          幂等命中（避免重复建立第二个 Room 连接）。

        断连自愈：wss 永久断连后 LiveKit 不会自动恢复，但 _active_cameras
        仍保留（_on_wss_disconnected 仅上报告警）。此时若继续按幂等命中
        返回 ALREADY_ACTIVE，服务端重发 CAMERA_START 将永远无法重建推流。
        因此幂等判定必须校验 publisher 的真实连接状态：publisher 已断开时
        清除残留 active 标记并继续走启动流程，由 _do_start_streaming 重建
        publisher 与 track。
        """
        with self._lock:
            # 每次 CAMERA_START 都可能携带轮换后的 url/token：先更新缓存，
            # 即使本次按幂等返回 ALREADY_ACTIVE，后续断连自愈也能用最新凭据。
            self._cache_credentials_locked(payload, replace=True)
            # publisher 真实存活才算“已在推流”；断连后 _active_cameras
            # 只是残留记录，不能据此短路 CAMERA_START。
            stream_live = (
                self._publisher is not None and self._publisher.connected
            )
            identity = self._command_identity(payload)
            same_desired = (
                self._desired_state == "running"
                and self._desired_identity == identity
            )
            if stream_live and payload.url and self._publisher is not None:
                live_url = getattr(self._publisher, "current_url", "")
                if live_url and endpoint_key(live_url) != endpoint_key(payload.url):
                    logger.warning(
                        "CAMERA_START carries a rotated wss endpoint while "
                        "streaming; keeping the current connection and caching "
                        "the new endpoint for the next reconnect "
                        "(live=%s new=%s)",
                        redact_url(live_url),
                        redact_url(payload.url),
                    )

            requested = self._enumerate_available_cameras()
            if payload.camera_id != "all":
                requested = [
                    camera_id
                    for camera_id in requested
                    if camera_id == payload.camera_id
                ]
                if not requested:
                    self._report_event(
                        "CAMERA_START", payload.camera_id, "failed",
                        error_code=ErrorCode.CAMERA_NOT_FOUND,
                        error_msg="no available cameras from device map",
                        command_id=payload.command_id,
                    )
                    return
            elif not requested:
                self._report_event(
                    "CAMERA_START", "all", "failed",
                    error_code=ErrorCode.CAMERA_NOT_FOUND,
                    error_msg="no available cameras from device map",
                    command_id=payload.command_id,
                )
                return

            if not stream_live and self._active_cameras:
                logger.warning(
                    "CAMERA_START(%s): publisher disconnected; clearing "
                    "stale active cameras %s and rebuilding stream",
                    payload.camera_id,
                    sorted(self._active_cameras),
                )
                self._active_cameras.clear()

            # 同一意图仍在启动中时不重复创建启动协程。STOP 会先修改
            # _desired_state，因此 STOP 后再次 START 不会命中这里。
            pending_requested = self._pending_cameras.intersection(requested)
            if (
                same_desired
                and pending_requested
                and len(pending_requested) == len(requested)
                and not self._recovering
            ):
                self._report_event(
                    "CAMERA_START", payload.camera_id, "success",
                    error_code=ErrorCode.ALREADY_ACTIVE,
                    command_id=payload.command_id,
                )
                return

            missing = [
                camera_id
                for camera_id in requested
                if camera_id not in self._active_cameras
            ]
            if same_desired and stream_live and not missing and not self._recovering:
                self._report_event(
                    "CAMERA_START", payload.camera_id, "success",
                    error_code=ErrorCode.ALREADY_ACTIVE,
                    command_id=payload.command_id,
                )
                return

            live_url = (
                getattr(self._publisher, "current_url", "")
                if self._publisher is not None
                else ""
            )
            endpoint_changed_while_pending = bool(
                stream_live
                and self._pending_cameras
                and payload.url
                and live_url
                and endpoint_key(live_url) != endpoint_key(payload.url)
            )
            rebuild = (
                not stream_live
                or endpoint_changed_while_pending
                or self._recovering
            )

            self._control_generation += 1
            generation = self._control_generation
            self._desired_state = "running"
            self._desired_identity = identity
            self._current_command_id = payload.command_id
            if rebuild:
                targets = list(requested)
                if endpoint_changed_while_pending:
                    logger.warning(
                        "CAMERA_START(%s): superseding pending stream on %s "
                        "with rotated endpoint %s",
                        payload.camera_id,
                        redact_url(live_url),
                        redact_url(payload.url),
                    )
                    self._active_cameras.clear()
            else:
                targets = missing

            if not targets:
                # 健康连接保持不断；但上面的代次更新已经使排队中的旧 STOP
                # 失效，避免“START 返回 ALREADY_ACTIVE 后 STOP 再关流”。
                self._report_event(
                    "CAMERA_START", payload.camera_id, "success",
                    error_code=ErrorCode.ALREADY_ACTIVE,
                    command_id=payload.command_id,
                )
                return

            # 新推流会话：记录会话 camera_id（用于续签/自愈请求），并取消
            # 正在进行的断连自愈（新 CAMERA_START 凭据优先）
            self._current_camera_id = payload.camera_id
            self._cancel_recovery_locked()
            self._mark_pending_locked(targets, generation)

        try:
            self._ensure_loop()
            asyncio.run_coroutine_threadsafe(
                self._do_start_streaming(
                    payload,
                    targets,
                    generation=generation,
                    rebuild=rebuild,
                ),
                self._loop,
            )
        except Exception as e:
            # 调度失败（事件循环不可用等）→ 必须清除 pending 标记，否则
            # 后续 CAMERA_START 会永久命中“启动中”幂等分支返回
            # ALREADY_ACTIVE，推流再也无法启动。
            logger.error(
                "CAMERA_START scheduling failed: %s", e, exc_info=True
            )
            with self._lock:
                for camera_id in targets:
                    self._clear_pending_locked(camera_id, generation)
                self._stop_requested.difference_update(targets)
                if self._is_control_current_locked(generation):
                    self._desired_state = "stopped"
            self._report_event(
                "CAMERA_START", payload.camera_id, "failed",
                error_code=ErrorCode.CAMERA_START_FAILED,
                error_msg=f"failed to schedule start: {e}",
                command_id=payload.command_id,
            )

    async def _teardown_publisher(self, *, clear_active: bool) -> None:
        """停止取帧器并断开当前 publisher（调用方需持有 ``_async_lock``）。

        旧 publisher 的 VideoSource 会随 disconnect() 关闭，绑定其上的
        取帧器必须一并停止；否则重建后 ``_start_camera_capture()`` 命中
        旧 capture 直接返回，新 VideoSource 永远收不到帧（黑屏/无帧）。

        Args:
            clear_active: True 时清除 ``_active_cameras``（新 CAMERA_START
                会重新枚举目标相机）；断连自愈传 False，保留期望恢复集合，
                使 CAMERA_STOP 在恢复期间仍能拿到目标。
        """
        for cid, capture in list(self._captures.items()):
            try:
                capture.stop()
            except Exception:
                logger.debug(
                    "capture stop failed for %s during publisher teardown",
                    cid,
                    exc_info=True,
                )
        self._captures.clear()
        if clear_active:
            with self._lock:
                if self._active_cameras:
                    logger.warning(
                        "Discarding stale active cameras %s while rebuilding "
                        "disconnected publisher",
                        sorted(self._active_cameras),
                    )
                    self._active_cameras.clear()
        if self._publisher is not None:
            try:
                await self._publisher.disconnect()
            except Exception:
                logger.debug("stale publisher disconnect failed", exc_info=True)
            self._publisher = None

    async def _create_publisher(self, url: str, token: str, room: str) -> None:
        """创建并连接新的 StreamPublisher（调用方需持有 ``_async_lock``）。"""
        self._publisher = StreamPublisher(
            max_framerate=self.max_framerate,
            max_bitrate=self.max_bitrate,
            connect_timeout=self.connect_timeout,
            on_kicked=self._on_kicked,
            on_disconnected=self._on_wss_disconnected,
            on_reconnected=self._on_wss_reconnected,
        )
        await self._publisher.connect(url=url, token=token, room=room)

    async def _wait_for_control_credential_update(
        self,
        prev_seq: int,
        generation: int,
        timeout_s: float,
    ) -> bool:
        """Wait for RTC_TOKEN_RENEW while the START generation is still current."""
        deadline = time.monotonic() + max(timeout_s, 0.0)
        while self._is_control_current(generation):
            with self._lock:
                if self._credential_seq != prev_seq:
                    return True
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return False
            await asyncio.sleep(min(0.1, remaining))
        return False

    async def _connect_start_publisher(
        self,
        payload: CameraCommand,
        generation: int,
    ) -> None:
        """Connect during START, retrying once with renewed URL/token if needed."""
        deadline = time.monotonic() + self.start_total_timeout_s
        attempts = self.start_connect_attempts
        last_error: Optional[Exception] = None

        for attempt in range(1, attempts + 1):
            if not self._is_control_current(generation):
                raise _StartSuperseded("CAMERA_START was superseded")

            with self._lock:
                (
                    url,
                    token,
                    room,
                    _,
                    _,
                    seq,
                ) = (
                    self._current_url,
                    self._current_jwt,
                    self._current_room,
                    self._current_expires_in,
                    self._current_renewal_before,
                    self._credential_seq,
                )
            if not url or not token or not room:
                raise RuntimeError(
                    "CAMERA_START requires complete url/token/room credentials"
                )

            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            try:
                await asyncio.wait_for(
                    self._create_publisher(url, token, room),
                    timeout=min(self.connect_timeout, remaining),
                )
                return
            except Exception as exc:
                last_error = exc
                logger.warning(
                    "CAMERA_START connect attempt %d/%d failed: %s "
                    "(url=%s room=%s)",
                    attempt,
                    attempts,
                    str(exc).replace(url, redact_url(url)),
                    redact_url(url),
                    room,
                )
                await self._teardown_publisher(clear_active=True)
                if attempt >= attempts or not self._is_control_current(generation):
                    break

                self._request_latest_credentials(payload.camera_id)
                remaining = deadline - time.monotonic()
                credential_timeout = min(
                    self.reconnect_credential_timeout_s,
                    max(remaining, 0.0),
                )
                if not await self._wait_for_control_credential_update(
                    seq,
                    generation,
                    credential_timeout,
                ):
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        break
                    await asyncio.sleep(
                        min(self.start_retry_backoff_s, remaining)
                    )

        if last_error is not None:
            raise last_error
        raise TimeoutError("CAMERA_START connect deadline exceeded")

    async def _wait_for_first_frame(
        self,
        capture: Optional[CameraCapture],
    ) -> None:
        """Confirm the capture thread produced a frame before reporting success."""
        timeout_s = self.first_frame_timeout_s
        if (
            timeout_s <= 0
            or capture is None
            or not hasattr(capture, "wait_for_first_frame")
        ):
            return
        ready = await asyncio.to_thread(
            capture.wait_for_first_frame,
            timeout_s,
        )
        if not ready:
            raise TimeoutError(
                f"camera produced no first frame within {timeout_s:.1f}s"
            )

    def _ensure_rtc_stats_reporter(self) -> None:
        """Start the RTC stats reporter when running in the camera event loop."""
        if (
            not self.rtc_stats_report_enabled
            or self._loop is None
            or (
                self._rtc_stats_task is not None
                and not self._rtc_stats_task.done()
            )
        ):
            return
        self._rtc_stats_task = self._loop.create_task(self._rtc_stats_loop())

    def _cancel_rtc_stats_reporter(self) -> None:
        task = self._rtc_stats_task
        self._rtc_stats_task = None
        if task is not None and not task.done():
            task.cancel()

    async def _rtc_stats_loop(self) -> None:
        """Periodically publish measured bitrate for every active camera."""
        interval_s = self.rtc_stats_report_interval_s
        try:
            while True:
                await asyncio.sleep(interval_s)
                with self._lock:
                    active = bool(self._active_cameras)
                    publisher = self._publisher
                    room = self._current_room or ""
                if not active:
                    return
                if publisher is None or not publisher.connected:
                    continue
                try:
                    samples = await publisher.sample_camera_bitrates()
                except Exception:
                    logger.warning(
                        "Failed to sample camera RTC bitrate",
                        exc_info=True,
                    )
                    continue
                measured_samples = {
                    camera_id: sample
                    for camera_id, sample in samples.items()
                    if sample.measured
                }
                if measured_samples:
                    self._publish_rtc_stats_report(measured_samples, room)
        finally:
            if self._rtc_stats_task is asyncio.current_task():
                self._rtc_stats_task = None

    def _publish_rtc_stats_report(
        self,
        samples: Dict[str, CameraBitrateSample],
        room: str,
    ) -> None:
        """Publish per-camera measured bitrate to device/rtc_stats."""
        if self._session is None:
            return
        report = RtcStatsReport(
            device_id=self._device_id_override or self._session.device_id,
            room=room,
            videos=[
                VideoRtcStats(
                    camera_id=sample.camera_id,
                    bitrate_bps=sample.bitrate_bps,
                    target_bitrate_bps=sample.target_bitrate_bps,
                    fps=sample.fps,
                    bytes_sent=sample.bytes_sent,
                    track_sid=sample.track_sid,
                    measured=sample.measured,
                )
                for sample in sorted(
                    samples.values(),
                    key=lambda item: item.camera_id,
                )
            ],
            timestamp=self._now_ms(),
        )
        topic = (
            f"{self._session.project_id}/{self._session.device_id}/"
            "device/rtc_stats"
        )
        try:
            self._session.transport.publish(topic, report.serialize())
            logger.debug(
                "camera rtc_stats TX: topic=%s payload=%s",
                topic,
                report.to_dict(),
            )
        except Exception:
            logger.warning("Failed to publish camera rtc_stats", exc_info=True)

    def _stop_jwt_renewal(self) -> None:
        """停止当前 JWT 续签定时器（重连/停流时旧 token 已失效）。"""
        if self._jwt_renewal is not None:
            try:
                self._jwt_renewal.stop()
            except Exception:
                logger.debug("jwt renewal stop failed", exc_info=True)
            self._jwt_renewal = None

    def _start_jwt_renewal(
        self,
        token: str,
        expires_in: int,
        renewal_before: int,
        camera_id: str,
    ) -> None:
        """按给定 token 启动 JWT 续签定时器（已存在则跳过）。"""
        if self._jwt_renewal is not None or not token:
            return
        self._jwt_renewal = JwtRenewalManager(
            session=self._session,
            on_token_renewed=self._on_token_renewed,
            on_renew_failed=self._on_renew_failed,
            on_renew_succeeded=self._on_renew_succeeded,
        )
        self._jwt_renewal.start(
            jwt=token,
            expires_in=expires_in,
            renewal_before=renewal_before,
            camera_id=camera_id,
        )

    async def _do_start_streaming(
        self,
        payload: CameraCommand,
        target_cameras: List[str],
        generation: Optional[int] = None,
        rebuild: Optional[bool] = None,
    ) -> None:
        """异步执行推流启动（经 _async_lock 序列化，不可重入交错）。"""
        async with self._get_async_lock():
            if generation is None:
                with self._lock:
                    self._cache_credentials_locked(payload, replace=True)
                    generation = self._control_generation
                if rebuild is None:
                    rebuild = not (
                        self._publisher is not None and self._publisher.connected
                    )
            rebuilt = False
            started_any = False
            try:
                if not self._is_control_current(generation):
                    return
                with self._lock:
                    for camera_id in target_cameras:
                        if (
                            camera_id in self._pending_cameras
                            and camera_id not in self._pending_generations
                        ):
                            # Compatibility for direct callers/tests created
                            # before per-camera generation tracking.
                            self._pending_generations[camera_id] = generation
                # 1. 连接 LiveKit Room（1 个 wss 连接，N 个 Track）
                if rebuild or not self._publisher or not self._publisher.connected:
                    rebuilt = True
                    # 旧 publisher 已失效（wss 永久断连/被服务端移除残留）→ 释放
                    # 残留资源并重建。CAMERA_START 会重新枚举目标相机，
                    # 因此清除残留 active 标记。
                    await self._teardown_publisher(clear_active=True)
                    # 旧 JWT 续签定时器绑定的是旧 Room 的 token；重建后按本次
                    # CAMERA_START 携带的新 token 重新启动（步骤 3 会创建）。
                    self._stop_jwt_renewal()
                    await self._connect_start_publisher(
                        payload,
                        generation,
                    )
                if not self._is_control_current(generation):
                    if rebuilt:
                        await self._teardown_publisher(clear_active=True)
                    return

                # 2. 逐路启动相机采集 + publish Track
                for camera_id in target_cameras:
                    if not self._is_control_current(generation):
                        break
                    with self._lock:
                        if camera_id in self._stop_requested:
                            # 启动期间收到过 STOP → 放弃启动（保持未激活），
                            # 停止意图由随后执行的 _do_stop_streaming 处理。
                            self._clear_pending_locked(camera_id, generation)
                            self._stop_requested.discard(camera_id)
                            self._report_event(
                                "CAMERA_START", camera_id, "failed",
                                error_code=ErrorCode.NOT_ACTIVE,
                                error_msg="cancelled by CAMERA_STOP during start",
                                command_id=payload.command_id,
                            )
                            continue
                    try:
                        await self._publisher.create_and_publish_track(
                            camera_id,
                            width=self._camera_width(camera_id),
                            height=self._camera_height(camera_id),
                        )
                        if not self._is_control_current(generation):
                            await self._rollback_start(camera_id)
                            break
                        capture = self._start_camera_capture(camera_id)
                        await self._wait_for_first_frame(capture)
                        if not self._is_control_current(generation):
                            await self._rollback_start(camera_id)
                            break

                        with self._lock:
                            self._active_cameras.add(camera_id)
                            self._clear_pending_locked(camera_id, generation)
                        started_any = True

                        self._report_event(
                            "CAMERA_START",
                            camera_id,
                            "success",
                            command_id=payload.command_id,
                        )
                    except Exception as e:
                        # 单路启动失败 → 回滚已创建的资源 + 清除 pending 标记
                        await self._rollback_start(camera_id)
                        with self._lock:
                            self._clear_pending_locked(camera_id, generation)
                        if self._is_control_current(generation):
                            self._report_event(
                                "CAMERA_START", camera_id, "failed",
                                error_code=self._classify_error(e),
                                error_msg=str(e),
                                command_id=payload.command_id,
                            )

                if not self._is_control_current(generation):
                    if rebuilt:
                        await self._teardown_publisher(clear_active=True)
                    return

                # 断连后通过 CAMERA_START 成功重建连接 → 按实际告警类型逐项消除
                if rebuilt and started_any:
                    self._clear_disconnect_alarms()

                # 3. 启动 JWT 续签定时器（使用凭据缓存中的最新 token：可能
                # 已被并发到达的 RTC_TOKEN_RENEW 刷新）
                if self._active_cameras:
                    self._ensure_rtc_stats_reporter()
                    (
                        _,
                        latest_token,
                        _,
                        latest_expires,
                        latest_renewal,
                        _,
                    ) = self._snapshot_credentials()
                    if (
                        self._jwt_renewal is not None
                        and latest_token
                        and self._jwt_renewal.current_jwt != latest_token
                    ):
                        self._stop_jwt_renewal()
                    self._start_jwt_renewal(
                        latest_token or payload.token,
                        latest_expires or payload.expires_in,
                        latest_renewal or payload.renewal_before,
                        payload.camera_id,
                    )

            except Exception as e:
                if isinstance(e, _StartSuperseded):
                    if rebuilt:
                        await self._teardown_publisher(clear_active=True)
                    return
                logger.error(
                    "CAMERA_START failed: %s",
                    str(e).replace(payload.url, redact_url(payload.url)),
                )
                # 连接级失败（Room connect 失败等）→ 全部目标相机回滚 + 清 pending
                for cid in target_cameras:
                    try:
                        await self._rollback_start(cid)
                    except Exception:
                        logger.debug("rollback failed for %s", cid, exc_info=True)
                with self._lock:
                    for camera_id in target_cameras:
                        self._clear_pending_locked(camera_id, generation)
                    # 连接级失败 → 全部目标相机均未启动，清除其停止意图
                    # 标记，避免残留导致后续重新 START 被误判放弃
                    self._stop_requested.difference_update(target_cameras)
                if rebuilt:
                    await self._teardown_publisher(clear_active=True)
                if self._is_control_current(generation):
                    self._report_event(
                        "CAMERA_START", payload.camera_id, "failed",
                        error_code=self._classify_error(e),
                        error_msg=str(e),
                        command_id=payload.command_id,
                    )
            finally:
                if generation is not None:
                    with self._lock:
                        for camera_id in target_cameras:
                            if camera_id not in self._active_cameras:
                                self._clear_pending_locked(
                                    camera_id,
                                    generation,
                                )

    async def _rollback_start(self, camera_id: str) -> None:
        """回滚单路相机启动：停止取帧器、unpublish track、清理状态。

        仅清理本次启动创建的资源（幂等：不存在则跳过）。
        """
        capture = self._captures.pop(camera_id, None)
        if capture is not None:
            try:
                capture.stop()
            except Exception:
                logger.debug("capture stop failed during rollback", exc_info=True)
        if self._publisher is not None:
            try:
                await self._publisher.unpublish_track(camera_id)
            except Exception:
                logger.debug("track unpublish failed during rollback", exc_info=True)
        with self._lock:
            self._active_cameras.discard(camera_id)

    def _start_camera_capture(self, camera_id: str) -> CameraCapture:
        """创建取帧器并启动取帧循环（不打开设备，从帧槽读帧）。"""
        if self._frame_source is None:
            raise RuntimeError(
                "Hardware adapter does not implement ICameraFrameSource; "
                f"cannot stream camera {camera_id}"
            )
        if camera_id in self._captures:
            return self._captures[camera_id]
        source = self._publisher.video_source(camera_id)
        capture = CameraCapture(
            camera_id=camera_id,
            source=source,
            frame_source=self._frame_source,
            width=self._camera_width(camera_id),
            height=self._camera_height(camera_id),
            fps=self._camera_fps(camera_id),
            on_frame_stall=self._on_frame_stall,
            on_frame_recovered=self._on_frame_recovered,
            frame_slot_key=self.frame_slot_key(camera_id),
        )
        capture.start()
        self._captures[camera_id] = capture
        return capture

    def _enumerate_available_cameras(self) -> List[str]:
        """枚举可用的相机 ID 列表（基于配置映射，不打开设备）。"""
        caps = CameraCapture.enumerate_cameras(
            camera_device_map=self.camera_device_map,
            frame_source=self._frame_source,
            default_width=self.default_width,
            default_height=self.default_height,
            default_fps=self.default_fps,
            max_framerate=self.max_framerate,
            camera_overrides=self.camera_overrides,
            camera_source_map=self.camera_source_map,
            codec=self.camera_codec,
        )
        return [c.camera_id for c in caps]

    def _get_async_lock(self) -> asyncio.Lock:
        """返回序列化异步推流操作的锁（绑定事件循环，惰性创建）。"""
        if self._async_lock is None or self._async_lock._loop is not self._loop:
            self._async_lock = asyncio.Lock()
        return self._async_lock

    # ── CAMERA_STOP ─────────────────────────────────────────────────────────

    def stop_streaming(self, payload: CameraCommand) -> None:
        """处理 CAMERA_STOP 命令。

        幂等/可重入保证：目标相机不在推流（且不在启动中）时返回 NOT_ACTIVE；
        若相机正在启动中（_pending_cameras），则等待异步启动完成后由
        ``_do_stop_streaming`` 停止——避免 CAMERA_STOP 被 START 竞态遗漏。
        """
        with self._lock:
            # STOP 优先级高于断连自愈：取消进行中的重连
            self._cancel_recovery_locked()
            self._control_generation += 1
            generation = self._control_generation
            self._current_command_id = payload.command_id
            if payload.camera_id == "all":
                self._desired_state = "stopped"
                self._desired_identity = None
                if (
                    not self._active_cameras
                    and not self._pending_cameras
                    and self._publisher is None
                ):
                    self._report_event(
                        "CAMERA_STOP", "all", "success",
                        error_code=ErrorCode.NOT_ACTIVE,
                        command_id=payload.command_id,
                    )
                    return
                target_cameras = list(self._active_cameras | self._pending_cameras)
                # 启动中的相机标记停止意图（START 协程启动前会放弃启动）
                self._stop_requested.update(self._pending_cameras)
            else:
                if payload.camera_id not in self._active_cameras:
                    if payload.camera_id not in self._pending_cameras:
                        # 既未激活也未启动中 → 幂等命中
                        self._report_event(
                            "CAMERA_STOP", payload.camera_id, "success",
                            error_code=ErrorCode.NOT_ACTIVE,
                            command_id=payload.command_id,
                        )
                        return
                    # 启动中：延迟停止。先标记停止意图（_stop_requested），
                    # 异步启动协程在启动每个相机前检查该集合；若 START 协程
                    # 先获得异步锁，则启动完成后本协程再停止。
                    self._stop_requested.add(payload.camera_id)
                    target_cameras = [payload.camera_id]
                else:
                    target_cameras = [payload.camera_id]
                remaining = (
                    self._active_cameras | self._pending_cameras
                ) - set(target_cameras)
                if not remaining:
                    self._desired_state = "stopped"
                    self._desired_identity = None

        self._ensure_loop()
        asyncio.run_coroutine_threadsafe(
            self._do_stop_streaming(
                payload.camera_id,
                target_cameras,
                generation=generation,
                command_id=payload.command_id,
            ),
            self._loop,
        )

    async def _do_stop_streaming(
        self,
        camera_id: str,
        targets: List[str],
        generation: Optional[int] = None,
        command_id: str = "",
    ) -> None:
        """异步停止推流（经 _async_lock 序列化）。

        注意：只停止推流侧取帧，**不释放相机设备**——设备归硬件
        适配器所有，推理侧继续使用。
        """
        async with self._get_async_lock():
            if not self._is_control_current(generation):
                logger.debug(
                    "Ignoring stale CAMERA_STOP generation=%s current=%s",
                    generation,
                    self._control_generation,
                )
                return
            for cid in targets:
                if not self._is_control_current(generation):
                    return
                # 停止取帧循环（不释放设备）
                capture = self._captures.pop(cid, None)
                if capture is not None:
                    capture.stop()

                with self._lock:
                    if not self._is_control_current_locked(generation):
                        return
                    self._active_cameras.discard(cid)
                    # 清理启动标记（含"启动中即收到 STOP"的延迟停止场景）。
                    # 注意：_stop_requested 仅在相机**确实已启动**（capture
                    # 存在）时清理；若相机尚未启动（capture 为 None，START
                    # 协程尚未执行），保留该标记供 START 协程启动前检查放弃
                    # ——防止 STOP 协程先获锁清掉标记后 START 又错误启动。
                    self._pending_cameras.discard(cid)
                    self._pending_generations.pop(cid, None)
                    if capture is not None:
                        self._stop_requested.discard(cid)

                self._report_event(
                    "CAMERA_STOP",
                    cid,
                    "success",
                    command_id=command_id,
                )

            # 所有相机都停止（且无新启动中）→ 断开 Room + 停止 JWT 续签
            with self._lock:
                if not self._is_control_current_locked(generation):
                    return
                all_stopped = not self._active_cameras and not self._pending_cameras

            if self._publisher is not None:
                if all_stopped:
                    # 整房间停推：直接断开 Room（隐式 unpublish 全部 track），
                    # 避免逐 track unpublish 的异步 SDP renegotiation 与随后
                    # disconnect 关闭 PeerConnection 竞争（livekit 报
                    # "Failed to set local offer sdp: Called in wrong state:
                    # closed"）。
                    await self._publisher.disconnect()
                    if self._is_control_current(generation):
                        self._publisher = None
                else:
                    # 部分停推：Room 继续保留，只 unpublish 停掉的 track
                    for cid in targets:
                        await self._publisher.unpublish_track(cid)

            if all_stopped and self._is_control_current(generation):
                self._cancel_rtc_stats_reporter()
                if self._jwt_renewal is not None:
                    self._jwt_renewal.stop()
                    self._jwt_renewal = None
                with self._lock:
                    if not self._is_control_current_locked(generation):
                        return
                    self._current_jwt = None
                    self._current_url = None
                    self._current_room = None
                    self._current_camera_id = "all"
                    self._current_expires_in = 0
                    self._current_renewal_before = 0
                # 推流结束 → 清除全部激活告警（断连/帧源/续签/服务端移除）
                self._clear_disconnect_alarms()
                self._clear_alarm("FRAME_SOURCE_STALL")
                self._clear_alarm("JWT_RENEW_FAILED")

    # ── 断连自愈（wss 永久断连 / 接入 URL 轮换） ────────────────────────────

    def _schedule_recovery(self, reason: str) -> None:
        """wss 最终断连后调度应用层自愈（LiveKit 内建重连已放弃）。

        仅在有相机处于推流状态时调度；被服务端移除（PARTICIPANT_REMOVED）
        不走本路径（等待服务端重新下发 CAMERA_START）。
        """
        if not self.reconnect_enabled:
            logger.info(
                "camera reconnect disabled; waiting for CAMERA_START (reason=%s)",
                reason,
            )
            return
        with self._lock:
            if not self._active_cameras:
                return
            if self._publisher is not None and self._publisher.connected:
                return
            if self._recovering:
                logger.debug(
                    "camera recovery already running; ignore reason=%s", reason
                )
                return
            self._recovering = True
            self._recovery_generation += 1
            generation = self._recovery_generation
            self._recovery_cancel.clear()
        try:
            self._ensure_loop()
            asyncio.run_coroutine_threadsafe(
                self._do_recover_streaming(generation),
                self._loop,
            )
            logger.warning(
                "Scheduled camera stream recovery (generation=%d, reason=%s)",
                generation,
                reason,
            )
        except Exception:
            with self._lock:
                self._recovering = False
            logger.error("Failed to schedule camera stream recovery", exc_info=True)

    def _is_recovery_cancelled(self, generation: int) -> bool:
        with self._lock:
            return (
                generation != self._recovery_generation
                or self._recovery_cancel.is_set()
            )

    async def _sleep_cancellable(self, delay: float, generation: int) -> bool:
        """可被 STOP/CAMERA_START 打断的 sleep（0.2s 粒度检查取消信号）。"""
        deadline = time.monotonic() + max(delay, 0.0)
        while True:
            if self._is_recovery_cancelled(generation):
                return False
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return True
            await asyncio.sleep(min(0.2, remaining))

    def _snapshot_credentials(self):
        """返回 (url, token, room, expires_in, renewal_before, credential_seq)。"""
        with self._lock:
            return (
                self._current_url,
                self._current_jwt,
                self._current_room,
                int(self._current_expires_in),
                int(self._current_renewal_before),
                self._credential_seq,
            )

    def _request_latest_credentials(self, camera_id: str) -> bool:
        """主动请求续签，获取服务端最新的 url/token。

        续签响应由 ``on_token_renewed`` 更新凭据并递增 ``_credential_seq``；
        调用方通过 ``_wait_for_credential_update`` 等待。
        """
        with self._lock:
            jwt = self._current_jwt
        jti = extract_jti(jwt) if jwt else None
        if not jti or self._session is None:
            logger.warning(
                "Cannot request fresh camera credentials "
                "(jti=%s, session=%s)",
                bool(jti),
                self._session is not None,
            )
            return False
        return publish_token_renew_request(self._session, jti, camera_id)

    async def _wait_for_credential_update(
        self,
        prev_seq: int,
        generation: int,
        timeout_s: float,
    ) -> bool:
        """等待 RTC_TOKEN_RENEW 带来新的 url/token（含 URL 轮换）。"""
        deadline = time.monotonic() + max(timeout_s, 0.0)
        while True:
            if self._is_recovery_cancelled(generation):
                return False
            with self._lock:
                if self._credential_seq != prev_seq:
                    return True
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return False
            await asyncio.sleep(min(0.2, remaining))

    async def _publish_recovered_tracks(
        self,
        targets: List[str],
        generation: int,
    ) -> List[str]:
        """在新 publisher 上恢复 target 相机的 Track 与取帧器。"""
        started: List[str] = []
        for camera_id in targets:
            if self._is_recovery_cancelled(generation):
                break
            try:
                await self._publisher.create_and_publish_track(
                    camera_id,
                    width=self._camera_width(camera_id),
                    height=self._camera_height(camera_id),
                )
                capture = self._start_camera_capture(camera_id)
                await self._wait_for_first_frame(capture)
                with self._lock:
                    self._active_cameras.add(camera_id)
                    self._pending_cameras.discard(camera_id)
                    self._pending_generations.pop(camera_id, None)
                    self._stop_requested.discard(camera_id)
                started.append(camera_id)
                logger.info("Recovered camera track: camera=%s", camera_id)
            except Exception:
                logger.warning(
                    "Failed to recover camera track: camera=%s",
                    camera_id,
                    exc_info=True,
                )
                await self._rollback_start(camera_id)
                with self._lock:
                    self._active_cameras.discard(camera_id)
                    self._pending_cameras.discard(camera_id)
                    self._pending_generations.pop(camera_id, None)
        return started

    async def _do_recover_streaming(self, generation: int) -> None:
        """断连自愈：用最新 URL/Token 重建 Room 并恢复全部相机 Track。

        流程：
        1. 宽限期等待 LiveKit 内建重连收尾（避免与 reconnected 竞态）；
        2. 先用缓存的最新凭据尝试（短时断连 / URL 未轮换可直接恢复）；
        3. 失败后主动发 token_renew_request，等待 RTC_TOKEN_RENEW 返回
           服务端轮换后的 url+token，收到后立即用新凭据重试；
        4. 指数退避重试，直到成功 / CAMERA_STOP / CAMERA_START / 清理。

        说明：LiveKit 内建重连始终复用 ``Room.connect`` 时的旧 URL，无法
        感知服务端轮换；因此永久断连后必须由本流程显式使用最新 URL 重建。
        """
        try:
            if not await self._sleep_cancellable(
                self.reconnect_grace_s, generation
            ):
                return
            async with self._get_async_lock():
                with self._lock:
                    targets = sorted(self._active_cameras)
                    camera_id = self._current_camera_id or "all"
                if not targets:
                    return
                if self._publisher is not None and self._publisher.connected:
                    return
                if self._is_recovery_cancelled(generation):
                    return
                # 旧 publisher 不可用：停掉旧 capture（绑定旧 VideoSource），
                # 断开旧 Room；保留 _active_cameras 作为“期望恢复集合”。
                await self._teardown_publisher(clear_active=False)
                self._stop_jwt_renewal()

                attempt = 0
                backoff = self.reconnect_initial_backoff_s
                started_at = time.monotonic()
                recovered = False
                while not self._is_recovery_cancelled(generation):
                    max_duration = self.reconnect_max_duration_s
                    if (
                        max_duration > 0
                        and time.monotonic() - started_at >= max_duration
                    ):
                        logger.error(
                            "Camera stream recovery timed out after %.0fs",
                            max_duration,
                        )
                        break
                    (
                        url,
                        token,
                        room,
                        expires_in,
                        renewal_before,
                        seq,
                    ) = self._snapshot_credentials()
                    if not url or not token:
                        logger.warning(
                            "No cached camera credentials; requesting renewal"
                        )
                        self._request_latest_credentials(camera_id)
                        if not await self._wait_for_credential_update(
                            seq,
                            generation,
                            self.reconnect_credential_timeout_s,
                        ):
                            if not await self._sleep_cancellable(
                                backoff, generation
                            ):
                                break
                            backoff = min(
                                backoff * 2, self.reconnect_max_backoff_s
                            )
                        continue
                    attempt += 1
                    try:
                        logger.info(
                            "Camera recovery attempt %d: url=%s room=%s",
                            attempt,
                            redact_url(url),
                            room,
                        )
                        await self._create_publisher(url, token, room)
                        started = await self._publish_recovered_tracks(
                            targets, generation
                        )
                        if not started:
                            raise RuntimeError(
                                "no camera tracks could be published"
                            )
                        # 连接期间可能又收到 RTC_TOKEN_RENEW（URL/token 轮换）
                        # → 续签定时器使用最新 token，避免用已黑名单的旧 jti。
                        (
                            _,
                            latest_token,
                            _,
                            latest_expires,
                            latest_renewal,
                            _,
                        ) = self._snapshot_credentials()
                        self._start_jwt_renewal(
                            latest_token or token,
                            latest_expires or expires_in,
                            latest_renewal or renewal_before,
                            camera_id,
                        )
                        self._clear_disconnect_alarms()
                        logger.info(
                            "Camera stream recovered: %d/%d tracks "
                            "(attempt=%d, url=%s)",
                            len(started),
                            len(targets),
                            attempt,
                            redact_url(url),
                        )
                        self._ensure_rtc_stats_reporter()
                        recovered = True
                        return
                    # asyncio.CancelledError 继承 BaseException，不会被
                    # except Exception 捕获；任务取消会原样向上传播，不在此
                    # 当作可重试的恢复失败处理，因此无需单独的 CancelledError
                    # 分支。
                    except Exception as exc:
                        logger.warning(
                            "Camera recovery attempt %d failed: %s",
                            attempt,
                            str(exc).replace(url, redact_url(url)),
                        )
                        try:
                            await self._teardown_publisher(clear_active=False)
                        except Exception:
                            logger.debug(
                                "recovery cleanup failed", exc_info=True
                            )
                    # 旧 URL/Token 可能已失效（服务端轮换）→ 请求最新凭据
                    self._request_latest_credentials(camera_id)
                    got_new_credentials = await self._wait_for_credential_update(
                        seq,
                        generation,
                        self.reconnect_credential_timeout_s,
                    )
                    if got_new_credentials:
                        backoff = self.reconnect_initial_backoff_s
                        continue
                    if not await self._sleep_cancellable(
                        backoff, generation
                    ):
                        break
                    backoff = min(
                        backoff * 2, self.reconnect_max_backoff_s
                    )

                if not recovered and not self._is_recovery_cancelled(generation):
                    # 不可恢复：清空期望状态，等待服务端重新下发 CAMERA_START
                    with self._lock:
                        self._active_cameras.clear()
                        self._pending_cameras.clear()
                        self._pending_generations.clear()
                        self._stop_requested.clear()
                    logger.error(
                        "Camera stream recovery gave up; "
                        "waiting for CAMERA_START"
                    )
        finally:
            with self._lock:
                self._recovering = False

    # ── 自动关流 ────────────────────────────────────────────────────────────

    def on_auto_stop_notification(self) -> None:
        """收到云端自动关流通知（无订阅者超时）。"""
        logger.info(
            "Received auto-stop notification from cloud (no viewer timeout)"
        )
        with self._lock:
            # 取消进行中的断连自愈
            self._cancel_recovery_locked()
            self._control_generation += 1
            generation = self._control_generation
            self._desired_state = "stopped"
            self._desired_identity = None
            targets = list(self._active_cameras | self._pending_cameras)
            # 启动中的相机标记停止意图（START 协程启动前会检查并放弃）
            self._stop_requested.update(self._pending_cameras)
        if not targets and self._publisher is None:
            return
        self._ensure_loop()
        asyncio.run_coroutine_threadsafe(
            self._do_stop_streaming(
                "all",
                targets,
                generation=generation,
            ),
            self._loop,
        )

    # ── JWT 续签 ────────────────────────────────────────────────────────────

    def on_token_renewed(self, cmd: CameraCommand) -> None:
        """接收 RTC_TOKEN_RENEW 命令，更新最新 token/url 缓存（预加载不重连）。

        服务端可能同时轮换接入 URL：``cmd.url`` 非空时更新 ``_current_url``，
        后续断连自愈会使用这里保存的最新 URL 重建 LiveKit 连接。凭据版本号
        ``_credential_seq`` 递增，用于唤醒正在等待新凭据的自愈协程。
        """
        changed = bool(cmd.token or cmd.url)
        with self._lock:
            if cmd.token:
                self._current_jwt = cmd.token
            if cmd.url:
                self._current_url = cmd.url
            if cmd.room:
                self._current_room = cmd.room
            if cmd.expires_in:
                self._current_expires_in = int(cmd.expires_in)
            if cmd.renewal_before:
                self._current_renewal_before = int(cmd.renewal_before)
            if changed:
                self._credential_seq += 1

        if cmd.token and self._jwt_renewal is not None:
            self._jwt_renewal.on_token_renewed(
                cmd.token, cmd.expires_in, cmd.renewal_before
            )
        elif cmd.token:
            logger.info(
                "RTC_TOKEN_RENEW received (no renewal manager active); "
                "JWT preloaded"
            )
        if cmd.url:
            logger.info(
                "RTC_TOKEN_RENEW preloaded rotated wss url: %s",
                redact_url(cmd.url),
            )

    def _on_token_renewed(self, new_jwt: str, expires_in: int, renewal_before: int) -> None:
        """JWT 续签成功后的缓存更新回调。"""
        with self._lock:
            self._current_jwt = new_jwt
        logger.debug("JWT renewed and preloaded (no reconnect)")

    @property
    def current_jwt(self) -> Optional[str]:
        with self._lock:
            return self._current_jwt

    @property
    def active_cameras(self) -> List[str]:
        with self._lock:
            return sorted(self._active_cameras)

    @property
    def initialized(self) -> bool:
        return self._initialized

    # ── 推流生命周期告警 ────────────────────────────────────────────────────
    # 告警类型（abstract 命名，激活/消除成对使用）：
    #   WSS_CONNECT_FAILED — 未知/传输类断连，重连成功后消除
    #   <DisconnectReason> — 按 LiveKit 实际断连原因上报并分别消除，
    #                        例如 PARTICIPANT_REMOVED / DUPLICATE_IDENTITY /
    #                        SERVER_SHUTDOWN / ROOM_DELETED / CONNECTION_TIMEOUT
    #   BITRATE_EXCEEDED   — 仅当上游明确给出码率超限原因时上报
    #   FRAME_SOURCE_STALL — 帧源持续无帧，帧恢复后消除
    #   JWT_RENEW_FAILED  — JWT 续签失败，续签成功后消除

    @staticmethod
    def _disconnect_alarm_type(reason: Any) -> str:
        """把真实断连原因映射为告警类型，未知原因回退为 wss 断连告警。"""
        reason_name = disconnect_reason_name(reason)
        if reason_name == ErrorCode.BITRATE_EXCEEDED.value:
            return ErrorCode.BITRATE_EXCEEDED.value
        if reason_name in {"", "UNKNOWN_REASON", "CLIENT_INITIATED"}:
            return ErrorCode.WSS_CONNECT_FAILED.value
        # 兼容 livekit-rtc 新增的严格枚举名；非法/数值型未知值统一兜底。
        if not reason_name.isidentifier():
            return ErrorCode.WSS_CONNECT_FAILED.value
        return reason_name

    def _remember_disconnect_alarm(
        self,
        alarm_type: str,
        camera_ids: List[str],
    ) -> None:
        """登记已激活断连告警，恢复后按原始告警类型和相机集合消除。"""
        camera_id = ",".join(sorted(camera_ids))
        with self._lock:
            self._active_disconnect_alarms.add((str(alarm_type), camera_id))

    def _clear_disconnect_alarms(self) -> None:
        """清除当前连接已上报的全部断连告警（按真实原因分别消除）。"""
        with self._lock:
            active = sorted(self._active_disconnect_alarms)
            self._active_disconnect_alarms.clear()
        for alarm_type, camera_id in active:
            self._clear_alarm(alarm_type, camera_id=camera_id)

    def _on_kicked(
        self,
        camera_ids: List[str],
        reason: Any = "PARTICIPANT_REMOVED",
    ) -> None:
        """被服务端移除后的按原因告警 + 状态清理。

        通过 EventManager 上报两类 EventMessage：
        1. 命令结果（type="event"）：每路相机一条与真实原因一致的 failed 结果
        2. 告警（type="alarm"）：一条与真实原因一致的告警（激活中）

        同时清理推流状态（captures/active/pending），使后续 CAMERA_START
        能够重新推流，避免幂等检查误判 ALREADY_ACTIVE。

        注意：本回调在 livekit FFI 回调线程执行。EventManager.publish 线程
        安全；涉及 asyncio 状态（_captures/_publisher）的清理调度到事件循环
        线程执行，避免字典并发读写。
        """
        reason_name = disconnect_reason_name(reason)
        alarm_type = self._disconnect_alarm_type(reason_name)
        if reason_name == ErrorCode.BITRATE_EXCEEDED.value:
            message = "Removed by server due to bitrate exceeded"
            error_message = "Push bitrate exceeded max_bitrate limit, removed by server"
        else:
            message = f"Removed by LiveKit server (reason={reason_name})"
            error_message = message

        if event_manager is not None:
            for cid in camera_ids:
                self._report_event(
                    "CAMERA_START", cid, "failed",
                    error_code=alarm_type,
                    error_msg=error_message,
                )
            self._report_alarm(
                alarm_type,
                camera_id=",".join(camera_ids),
                message=message,
                severity=EventSeverity.MAJOR,
            )
        self._remember_disconnect_alarm(alarm_type, camera_ids)

        # 同步清除 active/pending 标记（受 _lock 保护，可安全在任意线程执行）
        with self._lock:
            # 被服务端移除不应触发自愈（等待服务端重新下发 CAMERA_START）
            self._cancel_recovery_locked()
            self._control_generation += 1
            self._desired_state = "stopped"
            self._desired_identity = None
            for cid in camera_ids:
                self._active_cameras.discard(cid)
                self._pending_cameras.discard(cid)
                self._pending_generations.pop(cid, None)
                self._stop_requested.discard(cid)

        # 取帧器与 publisher 状态属于 asyncio 线程 → 调度到事件循环清理
        if self._loop is not None:
            try:
                asyncio.run_coroutine_threadsafe(
                    self._cleanup_kicked(camera_ids),
                    self._loop,
                )
            except Exception:
                logger.debug("removed cleanup scheduling failed", exc_info=True)
        else:
            # 事件循环尚未启动（理论不发生，被移除必然已连接）
            for cid in camera_ids:
                capture = self._captures.pop(cid, None)
                if capture is not None:
                    try:
                        capture.stop()
                    except Exception:
                        logger.debug(
                            "capture stop failed after removal",
                            exc_info=True,
                        )

    async def _cleanup_kicked(self, camera_ids: List[str]) -> None:
        """在事件循环线程中清理被移除相机的取帧器与 publisher 残留。"""
        async with self._get_async_lock():
            for cid in camera_ids:
                capture = self._captures.pop(cid, None)
                if capture is not None:
                    try:
                        capture.stop()
                    except Exception:
                        logger.debug("capture stop failed after kick", exc_info=True)

            # 该 Room 已被服务端移除：残留 track/source 全部失效，且
            # publisher 内部已置 connected=False。仅清空本地发布记录，
            # 不重复 disconnect（SDK 已断），允许后续 START 重建连接。
            if self._publisher is not None:
                self._publisher.reset_local_tracks(camera_ids)
                if not self._publisher.has_tracks:
                    self._publisher = None

    # -- wss 断连 / 重连 --

    def _on_wss_disconnected(
        self,
        camera_ids: List[str],
        reason: Any = "UNKNOWN_REASON",
    ) -> None:
        """Room 断连 → 按真实原因激活告警并调度自愈。

        注意：livekit ``disconnect()`` 会同步 emit ``disconnected`` 事件
        （CLIENT_INITIATED），本回调仅在**非本地主动断开**（如 CAMERA_STOP
        路径由 publisher 标记跳过）时上报告警，避免停止推流时误报断连。
        """
        reason_name = disconnect_reason_name(reason)
        alarm_type = self._disconnect_alarm_type(reason_name)
        logger.warning(
            "LiveKit disconnected, raising alarm: cameras=%s reason=%s",
            camera_ids,
            reason_name,
        )
        self._remember_disconnect_alarm(alarm_type, camera_ids)
        self._report_alarm(
            alarm_type,
            camera_id=",".join(sorted(camera_ids)),
            message=f"LiveKit connection lost (reason={reason_name}), attempting auto-reconnect",
            severity=EventSeverity.MAJOR,
        )
        # LiveKit 内建重连已放弃：启动应用层自愈（使用最新 URL/Token）
        self._schedule_recovery("wss-disconnected")

    def _on_wss_reconnected(self, camera_ids: List[str]) -> None:
        """wss 重连成功 → 消除断连告警，并取消可能并发启动的自愈。"""
        logger.info(
            "LiveKit reconnected, clearing disconnect alarms: cameras=%s",
            camera_ids,
        )
        with self._lock:
            # 内建重连已成功，避免应用层自愈随后拆掉健康连接
            self._cancel_recovery_locked()
        self._clear_disconnect_alarms()

    # -- 帧源 stall / 恢复 --

    def _on_frame_stall(self, camera_id: str) -> None:
        """帧源持续无帧 → 激活帧源告警。"""
        logger.warning("frame source stall, raising alarm: camera=%s", camera_id)
        self._report_alarm(
            "FRAME_SOURCE_STALL",
            camera_id=camera_id,
            message="Camera frame source stalled (no frames for a while)",
            severity=EventSeverity.MAJOR,
        )

    def _on_frame_recovered(self, camera_id: str) -> None:
        """帧源恢复 → 消除帧源告警。"""
        logger.info("frame source recovered, clearing alarm: camera=%s", camera_id)
        self._clear_alarm("FRAME_SOURCE_STALL", camera_id=camera_id)

    # -- JWT 续签失败 / 成功 --

    def _on_renew_failed(self) -> None:
        """JWT 续签请求失败 → 激活续签告警。"""
        logger.warning("JWT renewal failed, raising alarm")
        self._report_alarm(
            "JWT_RENEW_FAILED",
            camera_id=",".join(sorted(self._active_cameras)),
            message="JWT renewal request failed, will retry",
            severity=EventSeverity.MINOR,
        )

    def _on_renew_succeeded(self) -> None:
        """JWT 续签成功 → 消除续签告警。"""
        logger.info("JWT renewal succeeded, clearing alarm")
        self._clear_alarm(
            "JWT_RENEW_FAILED",
            camera_id=",".join(sorted(self._active_cameras)),
        )

    # ── 事件上报 ────────────────────────────────────────────────────────────

    def _report_event(
        self,
        command: str,
        camera_id: str,
        status: str,
        error_code: str = "",
        error_msg: str = "",
        command_id: str = "",
    ) -> None:
        """通过 EventManager 上报命令执行结果（复用现有 event topic）。"""
        if event_manager is None:
            logger.debug(
                "event_manager unavailable; skip event report "
                "(command=%s camera=%s)",
                command,
                camera_id,
            )
            return
        event = build_command_result_event(
            command=command,
            camera_id=camera_id,
            status=status,
            error_code=error_code,
            error_msg=error_msg,
            command_id=command_id,
        )
        event_manager.publish(event)

    def _report_alarm(
        self,
        alarm_type: str,
        camera_id: str = "",
        message: str = "",
        severity: str = EventSeverity.MAJOR,
    ) -> None:
        """通过 EventManager 上报告警（复用现有 event topic）。

        告警（type="alarm"，ends_at=0）自动进入 EventManager 激活告警
        登记簿；异常恢复后由 :meth:`_clear_alarm` 上报消除事件出册。
        """
        if event_manager is None:
            return
        event = build_alarm_event(
            alarm_type=alarm_type,
            camera_id=camera_id,
            message=message,
            severity=severity,
        )
        event_manager.publish(event)

    def _clear_alarm(self, alarm_type: str, camera_id: str = "") -> None:
        """通过 EventManager 上报告警消除事件（ends_at>0 → 登记簿出册）。

        与 :meth:`_report_alarm` 配对使用：异常恢复（重连成功、帧恢复、
        续签成功、重新推流成功）后清除对应激活告警。
        """
        if event_manager is None:
            return
        event = build_alarm_clear_event(
            alarm_type=alarm_type,
            camera_id=camera_id,
        )
        event_manager.publish(event)

    # ── 错误分类 ────────────────────────────────────────────────────────────

    @staticmethod
    def _classify_error(e: Exception) -> str:
        """根据异常类型分类错误码。"""
        text = str(e).lower()
        if "frame source" in text or "icameraframesource" in text:
            return ErrorCode.RESOURCE_INSUFFICIENT
        if "camera" in text and ("not found" in text or "no available" in text):
            return ErrorCode.CAMERA_NOT_FOUND
        if "connect" in text or "wss" in text or "room" in text:
            return ErrorCode.WSS_CONNECT_FAILED
        if "timeout" in text:
            return ErrorCode.PUBLISH_TIMEOUT
        if "resolution" in text or "format" in text:
            return ErrorCode.RESOLUTION_NOT_SUPPORTED
        if "memory" in text or "resource" in text or "insufficient" in text:
            return ErrorCode.RESOURCE_INSUFFICIENT
        if "encoder" in text or "encode" in text:
            return ErrorCode.ENCODER_INIT_FAILED
        return ErrorCode.INTERNAL_ERROR

    # ── 异步循环 ────────────────────────────────────────────────────────────

    def _ensure_loop(self) -> None:
        """确保存在独立 asyncio 事件循环（供 LiveKit 异步 API 使用）。

        线程启动后等待循环创建完成（_loop_ready 事件），避免调用方
        立即 run_coroutine_threadsafe 时循环尚未就绪的竞态。
        """
        if self._loop is not None:
            return
        self._loop_ready = threading.Event()
        self._loop_thread = threading.Thread(
            target=self._run_async_loop,
            name="r2c-sdk-camera-asyncio",
            daemon=True,
        )
        self._loop_thread.start()
        self._loop_ready.wait(timeout=5.0)
        if self._loop is None:
            raise RuntimeError("Camera streaming asyncio loop failed to start")

    def _run_async_loop(self) -> None:
        self._loop = asyncio.new_event_loop()
        asyncio.set_event_loop(self._loop)
        try:
            self._loop_ready.set()
            self._loop.run_forever()
        finally:
            # run_forever 返回（loop.stop 后）循环已退出运行态。
            # asyncio.all_tasks(loop) 在 Python 3.10 要求循环正在运行，
            # 这里在循环仍运行期间由 cleanup 先行取消任务（见 cleanup），
            # 退出后仅做关闭清理。
            try:
                self._loop.close()
            except Exception:
                logger.debug("event loop close failed", exc_info=True)
            self._loop = None

    def _cancel_pending_tasks(self) -> None:
        """在事件循环线程内取消全部未完成任务（要求循环处于运行态）。"""
        try:
            for task in asyncio.all_tasks(self._loop):
                task.cancel()
        except Exception:
            logger.debug("pending task cancel failed", exc_info=True)

    @staticmethod
    def _now_ms() -> int:
        return int(time.time() * 1000)

    # ── 清理 ────────────────────────────────────────────────────────────────

    def cleanup(self) -> None:
        """停机清理：停止推流、停止续签、释放异步循环。"""
        logger.info("CameraManager cleanup started")
        self._cap_stop.set()
        with self._lock:
            # 停机：取消断连自愈，避免与停止流程并发重建连接
            self._cancel_recovery_locked()
            self._recovering = False
            targets = list(self._active_cameras | self._pending_cameras)

        if targets or self._publisher is not None:
            if self._loop is not None:
                try:
                    asyncio.run_coroutine_threadsafe(
                        self._do_stop_streaming("all", targets),
                        self._loop,
                    ).result(timeout=5.0)
                except Exception:
                    logger.warning(
                        "CameraManager stop-streaming failed during cleanup",
                        exc_info=True,
                    )
            else:
                # 异步循环从未启动（未实际推流过）：直接同步清理状态
                for cid in targets:
                    capture = self._captures.pop(cid, None)
                    if capture is not None:
                        try:
                            capture.stop()
                        except Exception:
                            logger.debug("capture stop failed", exc_info=True)
                self._active_cameras.clear()
                self._pending_cameras.clear()
                self._pending_generations.clear()
                self._stop_requested.clear()
                self._publisher = None

        # 兜底清空全部状态标记（异步循环分支也可能残留 _stop_requested）
        with self._lock:
            self._stop_requested.clear()
            self._recovering = False

        if self._jwt_renewal is not None:
            try:
                self._jwt_renewal.stop()
            except Exception:
                logger.debug("jwt renewal stop failed during cleanup", exc_info=True)
            self._jwt_renewal = None

        if self._loop is not None:
            try:
                # 在循环仍运行期间取消未完成任务，再停止循环：
                # asyncio.all_tasks 要求循环处于运行态，必须由 call_soon
                # 调度到循环线程执行（cleanup 调用时循环未必在运行）。
                self._loop.call_soon_threadsafe(self._cancel_rtc_stats_reporter)
                self._loop.call_soon_threadsafe(self._cancel_pending_tasks)
                self._loop.call_soon_threadsafe(self._loop.stop)
            except Exception:
                logger.debug("event loop stop failed during cleanup", exc_info=True)
        self._loop_ready = None
        self._async_lock = None
        self._initialized = False
        logger.info("CameraManager cleanup completed")
