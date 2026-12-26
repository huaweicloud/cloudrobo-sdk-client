"""LiveKit WebRTC stream publisher (camera push side).

基于 livekit-rtc Python SDK：连接 LiveKit Room（1 个 wss 连接），逐路
发布相机 VideoSource/LocalVideoTrack，管理 Track 生命周期与 Room 事件
回调（断连/重连/被服务端移除）。

房间断开时把 LiveKit 提供的真实 ``DisconnectReason`` 名称传给上层
（CameraManager），由上层按原因上报对应告警。LiveKit 的
``PARTICIPANT_REMOVED`` 仅表示服务端调用了 RemoveParticipant，并不等价于
码率超限；不能据此推断 ``BITRATE_EXCEEDED``。
"""

from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass
from typing import Dict, List, Optional
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from cloudrobo_r2c.camera.enums import ErrorCode

logger = logging.getLogger(__name__)

INT32_MAX = 2_147_483_647

try:
    from livekit import rtc
    from livekit.rtc._proto.participant_pb2 import DisconnectReason
except Exception:  # pragma: no cover - dependency optional until streaming enabled
    rtc = None
    DisconnectReason = None

# ConnectionState 枚举 → 可读名（livekit.rtc._proto.room_pb2.ConnectionState）
_CONN_STATE_NAMES = {
    0: "DISCONNECTED",
    1: "CONNECTED",
    2: "RECONNECTING",
}

# CandidatePairStats.state 枚举 → 可读名（stats_pb2）
_PAIR_STATE_NAMES = {
    0: "FROZEN",
    1: "WAITING",
    2: "IN_PROGRESS",
    3: "FAILED",
    4: "SUCCEEDED",
}

# IceCandidateStats.candidate_type 枚举 → 可读名（stats_pb2）
_CAND_TYPE_NAMES = {
    0: "host",
    1: "srflx",
    2: "prflx",
    3: "relay",
}

# 媒体（PeerConnection）连接建立超时诊断窗口：livekit-rtc 默认
# wait_pc_connection 超时 15s，这里覆盖该窗口（含重试裕量）。
_ICE_POLL_INTERVAL_S = 2.0
_ICE_POLL_MAX_ATTEMPTS = 8

# URL 查询参数中的凭据字段：日志中必须脱敏（wss URL 常带 access_token）。
_SENSITIVE_QUERY_KEYS = frozenset({"access_token", "token", "jwt"})


@dataclass(frozen=True)
class CameraBitrateSample:
    """One camera track's measured outbound RTP statistics."""

    camera_id: str
    bitrate_bps: float
    target_bitrate_bps: float
    fps: float
    bytes_sent: int
    track_sid: str
    measured: bool


def redact_url(url: str) -> str:
    """脱敏 URL 查询参数中的 token，供日志输出使用。"""
    if not url:
        return url
    try:
        parts = urlsplit(url)
        if not parts.query:
            return url
        query = [
            (k, "REDACTED" if k.lower() in _SENSITIVE_QUERY_KEYS else v)
            for k, v in parse_qsl(parts.query, keep_blank_values=True)
        ]
        return urlunsplit(
            (parts.scheme, parts.netloc, parts.path, urlencode(query), parts.fragment)
        )
    except Exception:
        return "<unparsable-url>"


def endpoint_key(url: str) -> str:
    """返回忽略 query 的接入端点（用于判断服务端是否轮换了 LiveKit 节点）。"""
    try:
        parts = urlsplit(url)
        return f"{parts.scheme}://{parts.netloc}{parts.path}"
    except Exception:
        return url


def disconnect_reason_name(reason) -> str:
    """把 LiveKit ``DisconnectReason`` 枚举值规范化为协议名称。

    livekit-rtc 的 ``disconnected`` 事件只提供枚举值，不携带额外文字原因。
    字符串输入原样标准化，便于上层或未来协议扩展显式传入
    ``BITRATE_EXCEEDED`` 等真实原因。
    """
    if isinstance(reason, str):
        reason = reason.strip()
        if reason.startswith("DisconnectReason."):
            reason = reason.split(".", 1)[1]
        return reason.upper() if reason else "UNKNOWN_REASON"
    if reason is None:
        return "UNKNOWN_REASON"
    if DisconnectReason is not None:
        try:
            return str(DisconnectReason.Name(reason))
        except Exception as exc:
            # 未知枚举值/非整型输入时回退到原始值。这里位于 Room 断连事件
            # 回调链路中，不能因枚举解析失败而中断后续告警上报，因此仍然
            # 捕获宽异常；但必须记录原因，避免静默抑制异常（G.ERR.07）。
            logger.debug(
                "DisconnectReason.Name(%r) failed (%s: %s); falling back to str()",
                reason,
                type(exc).__name__,
                exc,
                exc_info=True,
            )
    return str(reason)


class StreamPublisher:
    """LiveKit WebRTC 推流管理器。

    Args:
        max_framerate: TrackPublishOptions 最大帧率。
        max_bitrate: TrackPublishOptions 最大码率（配合 SFU max_bitrate REMB）。
        on_kicked: 被服务端移除回调（参数: camera_ids 列表、原因名称）。
        on_disconnected: 其它断连回调（参数: camera_ids 列表、原因名称）。
        on_reconnected: 重连成功回调（参数: camera_ids 列表）。
    """

    def __init__(
        self,
        max_framerate: int = 20,
        max_bitrate: int = 300_000,
        connect_timeout: float = 5.0,
        on_kicked=None,
        on_disconnected=None,
        on_reconnected=None,
        clock=None,
    ):
        if rtc is None:
            raise RuntimeError(
                "livekit-rtc is not installed; camera streaming unavailable"
            )
        self._room: Optional[rtc.Room] = None
        # 当前连接使用的 wss URL（不含 query 的端点在 endpoint_key 中比较）
        self._url: str = ""
        self._sources: Dict[str, rtc.VideoSource] = {}
        self._tracks: Dict[str, rtc.LocalVideoTrack] = {}
        self._publications: Dict[str, rtc.LocalTrackPublication] = {}
        self._max_framerate = max_framerate
        self._max_bitrate = min(max(int(max_bitrate), 0), INT32_MAX)
        self._connect_timeout = max(float(connect_timeout), 0.1)
        self._on_kicked = on_kicked
        self._on_disconnected_cb = on_disconnected
        self._on_reconnected_cb = on_reconnected
        self._clock = clock or time.monotonic
        self._connected = False
        # 本地主动断开标记：disconnect() 时置位，抑制 SDK 同步触发的
        # "disconnected" 回调上报（避免 CAMERA_STOP 误报 wss 断连告警）
        self._local_disconnect = False
        # 该 publisher 已被上层丢弃（disconnect 后不再复用）：此后忽略
        # 旧 Room 可能延迟投递的 reconnected/disconnected 事件，避免旧
        # 连接回调干扰新建的重连/推流流程。
        self._closed = False
        # ICE 诊断状态
        self._conn_state: Optional[int] = None
        self._ice_poll_task: Optional[asyncio.Task] = None
        # camera_id -> (monotonic sample time, cumulative RTP bytes)
        self._bitrate_baselines: Dict[str, tuple] = {}

    @property
    def connected(self) -> bool:
        return self._connected

    @property
    def current_url(self) -> str:
        """当前连接使用的 wss URL（未连接时为上一次连接值）。"""
        return self._url

    async def connect(self, url: str, token: str, room: str) -> None:
        """连接 LiveKit Room 并注册事件回调。"""
        self._room = rtc.Room()

        self._register_room_events()

        # ICE 诊断：连接前记录目标地址，供后续候选比对
        logger.info(
            "LiveKit connect begin: url=%s room=%s", redact_url(url), room,
        )
        # 在媒体建立窗口内启动周期 ICE 诊断轮询（连接成功后自动 dump 并停止）
        self._start_ice_poll()

        try:
            await self._room.connect(
                url,
                token,
                rtc.RoomOptions(
                    auto_subscribe=False,  # 推流端不需要订阅
                    dynacast=True,  # 无订阅者时自动降码率
                    connect_timeout=self._connect_timeout,
                ),
            )
        except Exception:
            # 连接失败（信令或媒体超时）→ 停止 ICE 诊断轮询并上报
            self._cancel_ice_poll()
            raise
        self._connected = True
        self._url = url
        logger.info("LiveKit Room connected: room=%s", room)
        # 连接成功 → 立即 dump 一次 ICE 候选对（含本地/远端地址）
        await self._dump_ice_diagnostics("connected")

    def _register_room_events(self) -> None:
        if self._room is None:
            return
        self._room.on("disconnected", self._on_disconnected)
        self._room.on("reconnecting", self._on_reconnecting)
        self._room.on("reconnected", self._on_reconnected)
        self._room.on("connection_state_changed", self._on_connection_state_changed)
        self._room.on("local_track_published", self._on_local_track_published)
        self._room.on("local_track_unpublished", self._on_local_track_unpublished)

    async def create_and_publish_track(
        self,
        camera_id: str,
        width: int = 640,
        height: int = 480,
    ) -> None:
        """为指定相机创建 VideoSource + LocalVideoTrack 并发布。

        幂等/可重入：该相机 track 已存在（发布中或残留未清理）时直接返回，
        不重复创建 VideoSource/Track，避免旧资源被覆盖泄漏。

        Args:
            camera_id: 相机方位标识。
            width: 推流目标宽度（与 VideoSource 分辨率一致）。
            height: 推流目标高度（与 VideoSource 分辨率一致）。
        """
        if self._room is None:
            raise RuntimeError("Room not connected")
        if camera_id in self._tracks or camera_id in self._publications:
            logger.debug(
                "Track already exists for camera %s, skip re-publish",
                camera_id,
            )
            return

        source = rtc.VideoSource(width, height)
        track = rtc.LocalVideoTrack.create_video_track(
            name=f"camera-{camera_id}",
            source=source,
        )
        options = self._build_publish_options()
        publication = await self._room.local_participant.publish_track(track, options)

        self._sources[camera_id] = source
        self._tracks[camera_id] = track
        self._publications[camera_id] = publication
        logger.info(
            "Published camera track: camera=%s sid=%s %dx%d "
            "simulcast=false max_bitrate=%d max_framerate=%d",
            camera_id,
            publication.sid,
            width,
            height,
            self._max_bitrate,
            self._max_framerate,
        )

    def _build_publish_options(self) -> "rtc.TrackPublishOptions":
        """构建单层视频编码的 TrackPublishOptions。

        必须显式设置 ``simulcast=False``：livekit-ffi 在 ``simulcast``
        字段缺省时会回退到 Rust 侧默认值 True，自动追加 low/mid 两层
        simulcast 编码。此时 ``video_encoding.max_bitrate`` 只约束最高层，
        整路码率上限变成各层 ``max_bitrate`` 之和（例如 640x480 下
        300kbps 配置实际可到 300k + 225k = 525kbps），配置看起来不生效。

        关闭 simulcast 后只有一个 RTP encoding，``max_bitrate`` /
        ``max_framerate`` 即为该路视频的整体上限。
        """
        return rtc.TrackPublishOptions(
            source=rtc.TrackSource.SOURCE_CAMERA,
            simulcast=False,
            video_encoding=rtc.VideoEncoding(
                max_framerate=float(self._max_framerate),
                max_bitrate=int(self._max_bitrate),
            ),
        )

    def reset_local_tracks(self, camera_ids: List[str]) -> None:
        """清理指定相机的本地 track/source/publication 记录（不操作 Room）。

        用于被服务端移除后清理残留发布记录（Room 已被服务端移除，无需
        再向 SDK 发起 unpublish）；仅从本地字典移除，避免后续复用失效资源。
        """
        for cid in camera_ids:
            self._sources.pop(cid, None)
            self._tracks.pop(cid, None)
            self._publications.pop(cid, None)
            self._bitrate_baselines.pop(cid, None)

    @property
    def has_tracks(self) -> bool:
        """是否仍有本地 track/source 记录。"""
        return bool(self._tracks or self._sources or self._publications)

    def video_source(self, camera_id: str) -> rtc.VideoSource:
        """返回指定相机已发布的 VideoSource（供 CameraCapture 推帧）。"""
        if camera_id not in self._sources:
            raise KeyError(f"No published VideoSource for camera {camera_id}")
        return self._sources[camera_id]

    async def unpublish_track(self, camera_id: str) -> None:
        """取消发布指定相机的 Track 并释放本地资源。"""
        if self._room is None:
            return
        track = self._tracks.pop(camera_id, None)
        source = self._sources.pop(camera_id, None)
        publication = self._publications.pop(camera_id, None)
        self._bitrate_baselines.pop(camera_id, None)

        if track is not None:
            try:
                await self._room.local_participant.unpublish_track(track.sid)
            except Exception:
                logger.warning(
                    "Failed to unpublish track for camera %s",
                    camera_id,
                    exc_info=True,
                )
        if source is not None:
            try:
                await source.aclose()
            except Exception:
                logger.debug("video source close failed", exc_info=True)

        logger.info("Unpublished camera track: camera=%s", camera_id)

    async def disconnect(self) -> None:
        """断开 Room 并清理本地资源。

        先置位 ``_local_disconnect``：livekit ``Room.disconnect()`` 会同步
        emit ``disconnected`` 事件，此时回调应被抑制（主动停止推流不是断连
        故障），不应上报告警。
        """
        self._cancel_ice_poll()
        self._local_disconnect = True
        self._closed = True
        if self._room is not None:
            try:
                await self._room.disconnect()
            except Exception:
                logger.debug("room disconnect failed", exc_info=True)
        for source in list(self._sources.values()):
            try:
                await source.aclose()
            except Exception:
                logger.debug("video source close failed during disconnect",
                             exc_info=True)
        self._sources.clear()
        self._tracks.clear()
        self._publications.clear()
        self._bitrate_baselines.clear()
        self._connected = False
        self._room = None
        self._local_disconnect = False

    # ── Room 事件回调 ────────────────────────────────────────────────────────

    def _on_disconnected(self, reason) -> None:
        """Room 断连回调。

        本地主动断开（CAMERA_STOP 路径的 disconnect()）会同步触发本回调，
        此时 ``_local_disconnect`` 为 True，直接返回不上报——停止推流不是
        断连故障。
        """
        if self._local_disconnect or self._closed:
            logger.debug(
                "LiveKit Room disconnected (local/closed, reason=%s)", reason,
            )
            self._connected = False
            self._cancel_ice_poll()
            return
        self._connected = False
        self._cancel_ice_poll()
        reason_name = disconnect_reason_name(reason)
        logger.warning("LiveKit Room disconnected, reason=%s", reason_name)

        # PARTICIPANT_REMOVED 是服务端主动移除（RemoveParticipant），不自动
        # 重连；具体告警类型由上层按真实原因区分，不能固定为码率超限。
        if reason_name == "PARTICIPANT_REMOVED":
            camera_ids = list(self._sources.keys())
            logger.warning(
                "Removed by LiveKit server (PARTICIPANT_REMOVED), cameras=%s",
                camera_ids,
            )
            if self._on_kicked is not None:
                self._on_kicked(camera_ids, reason_name)
        elif self._on_disconnected_cb is not None:
            # 其它断连（网络故障、服务端关闭等）同样携带真实原因，由上层
            # 决定告警类型及是否进入自愈。
            self._on_disconnected_cb(
                list(self._sources.keys()),
                reason_name,
            )

    def _on_reconnecting(self) -> None:
        logger.info("LiveKit Room reconnecting...")

    def _on_reconnected(self) -> None:
        """Room 重连成功，SDK 自动重新 publish Track。"""
        if self._local_disconnect or self._closed:
            # 旧 Room 的延迟事件：上层已丢弃该 publisher，忽略
            logger.debug("LiveKit Room reconnected after local close; ignored")
            return
        self._connected = True
        logger.info("LiveKit Room reconnected, tracks auto-republished")
        if self._on_reconnected_cb is not None:
            # 重连成功 → 通知上层消除 wss 断连告警
            self._on_reconnected_cb(list(self._sources.keys()))

    def _on_connection_state_changed(self, state) -> None:
        """连接状态机变化 → 打点 + 在"媒体建立窗口"内轮询 ICE 诊断。"""
        state_name = _CONN_STATE_NAMES.get(int(state), f"UNKNOWN({state})")
        prev = _CONN_STATE_NAMES.get(
            int(self._conn_state) if self._conn_state is not None else -1,
            f"UNKNOWN({self._conn_state})",
        )
        self._conn_state = int(state)
        logger.info(
            "LiveKit connection state: %s -> %s", prev, state_name,
        )

        # 媒体（PeerConnection）建立前/建立中：由 connect() 启动的周期 ICE
        # 诊断轮询持续运行，覆盖 wait_pc_connection 超时窗口。媒体建立
        # （CONN_CONNECTED）后轮询自停；彻底断开才取消轮询。
        if state_name == "DISCONNECTED":
            self._cancel_ice_poll()

    def _start_ice_poll(self) -> None:
        """启动周期 ICE 诊断轮询（每 2s，最多 8 次，覆盖 15s 超时窗口）。"""
        if self._room is None or self._ice_poll_task is not None:
            return
        loop = asyncio.get_event_loop()
        self._ice_poll_task = loop.create_task(self._ice_poll_loop())

    async def _ice_poll_loop(self) -> None:
        """周期拉取 RTC stats 并打印候选对状态；媒体连接建立后停止。"""
        try:
            for attempt in range(1, _ICE_POLL_MAX_ATTEMPTS + 1):
                if self._room is None:
                    break
                await self._dump_ice_diagnostics(f"poll#{attempt}")
                # 媒体（PeerConnection）建立 → 成功路径已在 connect() 中
                # dump 过候选对，这里停止轮询即可
                if self._conn_state == 1:  # CONN_CONNECTED
                    break
                await asyncio.sleep(_ICE_POLL_INTERVAL_S)
        except asyncio.CancelledError:
            logger.debug("ICE diagnostics poll cancelled")
        finally:
            self._ice_poll_task = None

    def _cancel_ice_poll(self) -> None:
        if self._ice_poll_task is not None:
            self._ice_poll_task.cancel()
            self._ice_poll_task = None

    async def _dump_ice_diagnostics(self, reason: str) -> None:
        """拉取 Room RTC stats，打印候选对状态与本地/远端候选地址。

        用于排查 ``wait_pc_connection timed out``（信令通、媒体不通）类问题：
        - 远端候选地址 = SFU 通告的 ICE 候选（node_ip:port），可核对
          是否与预期 EIP/端口一致、是否可达；
        - 候选对状态（SUCCEEDED/FAILED/IN_PROGRESS）直接指示媒体路径成败。
        """
        if self._room is None or not self._room.isconnected():
            logger.debug(
                "ICE diagnostics skipped (%s): room not connected (wss only)",
                reason,
            )
            return
        try:
            stats = await self._room.get_rtc_stats()
        except Exception as e:
            logger.warning(
                "ICE diagnostics get_rtc_stats failed (%s): %s",
                reason, type(e).__name__,
            )
            return

        pair_summaries = self._summarize_candidate_pairs(stats)
        if not pair_summaries:
            logger.debug(
                "ICE diagnostics (%s): no candidate pair stats yet "
                "(media connection still gathering/connecting)",
                reason,
            )
            return

        for line in pair_summaries:
            logger.info("ICE diagnostics (%s): %s", reason, line)

    @staticmethod
    def _summarize_candidate_pairs(stats) -> List[str]:
        """从 RtcStats 提取候选对摘要（本地/远端地址、状态、提名）。

        注意：``livekit.proto.RtcStats`` 的 candidate_pair / local_candidate /
        remote_candidate 同属一个 oneof（``stats``），一个 RtcStats 条目
        只承载其中一种。因此必须跨 ``publisher_stats`` + ``subscriber_stats``
        全部条目聚合：先收集候选对与候选地址，再按 id 匹配。
        """
        if stats is None:
            return []

        try:
            pairs = list(stats.publisher_stats) + list(stats.subscriber_stats)
        except Exception:
            return []

        pair_msgs = []
        cand_by_id: Dict[str, tuple] = {}

        for rtc_stats in pairs:
            try:
                which = rtc_stats.WhichOneof("stats")
            except Exception:
                which = None
            try:
                if which == "candidate_pair":
                    cps = rtc_stats.candidate_pair.candidate_pair
                    pair_msgs.append(
                        (cps.local_candidate_id,
                         cps.remote_candidate_id,
                         int(cps.state),
                         bool(cps.nominated),
                         int(cps.packets_sent or 0),
                         int(cps.packets_received or 0),
                         )
                    )
                elif which in ("local_candidate", "remote_candidate"):
                    c = getattr(rtc_stats, which).candidate
                    cand_by_id[getattr(rtc_stats, which).rtc.id] = (
                        c.address,
                        int(c.port),
                        c.protocol,
                        int(c.candidate_type),
                    )
            except Exception:
                logger.debug("rtc stats entry parse skipped", exc_info=True)
                continue

        lines: List[str] = []
        for local_id, remote_id, state, nominated, p_sent, p_recv in pair_msgs:
            local = StreamPublisher._candidate_summary(cand_by_id, local_id)
            remote = StreamPublisher._candidate_summary(cand_by_id, remote_id)
            lines.append(
                "candidate pair state=%s nominated=%s sent=%d recv=%d "
                "local=%s remote=%s" % (
                    _PAIR_STATE_NAMES.get(state, f"UNKNOWN({state})"),
                    nominated, p_sent, p_recv,
                    local, remote,
                )
            )
        return lines

    @staticmethod
    def _candidate_summary(cand_by_id: Dict[str, tuple], cid: str) -> str:
        """候选 ID → "address:port/protocol(type)" 摘要。"""
        if not cid:
            return "(none)"
        info = cand_by_id.get(cid)
        if info is None:
            # 该轮 stats 快照中未带此候选数据（可能在其他 transport 快照）
            return f"id={cid[:24]}"
        address, port, protocol, ctype = info
        return "%s:%d/%s(%s)" % (
            address, port, protocol,
            _CAND_TYPE_NAMES.get(ctype, f"t{ctype}"),
        )

    def _on_local_track_published(self, publication, track) -> None:
        logger.info("Track published: %s (sid=%s)", publication.name, publication.sid)

    def _on_local_track_unpublished(self, publication) -> None:
        """Track 取消发布（可能是服务端 MutePublishedTrack 触发）。"""
        logger.info("Track unpublished: %s", publication.name)

    async def sample_camera_bitrates(self) -> Dict[str, CameraBitrateSample]:
        """Sample measured outgoing bitrate for every local camera track."""
        if self._room is None or not self._room.isconnected():
            return {}
        stats = await self._room.get_rtc_stats()
        try:
            rtc_stats = list(stats.publisher_stats)
        except Exception:
            return {}

        media_source_tracks: Dict[str, str] = {}
        outbound_stats = []
        for item in rtc_stats:
            try:
                which = item.WhichOneof("stats")
            except Exception:
                # 单个统计项结构异常时跳过，避免影响其他相机的码率采样。
                continue
            if which == "media_source":
                media_source_tracks[item.media_source.rtc.id] = (
                    item.media_source.source.track_identifier
                )
            elif which == "outbound_rtp":
                outbound_stats.append(item.outbound_rtp)

        aliases = self._track_aliases()
        sampled_at = self._clock()
        samples: Dict[str, CameraBitrateSample] = {}
        for camera_id in self._publications:
            publication = self._publications[camera_id]
            samples[camera_id] = CameraBitrateSample(
                camera_id=camera_id,
                bitrate_bps=0.0,
                target_bitrate_bps=0.0,
                fps=0.0,
                bytes_sent=0,
                track_sid=str(getattr(publication, "sid", "") or ""),
                measured=False,
            )

        outbound_by_camera: Dict[str, list] = {}
        for outbound in outbound_stats:
            try:
                media_source_id = outbound.outbound.media_source_id
                track_identifier = media_source_tracks.get(media_source_id, "")
                camera_id = aliases.get(track_identifier)
                if camera_id is None and len(samples) == 1:
                    camera_id = next(iter(samples))
                if camera_id is None or camera_id not in samples:
                    continue
                outbound_by_camera.setdefault(camera_id, []).append(outbound)
            except Exception:
                logger.debug(
                    "Failed to parse outbound RTC stats for camera bitrate",
                    exc_info=True,
                )

        for camera_id, camera_outbounds in outbound_by_camera.items():
            bytes_sent = sum(
                int(outbound.sent.bytes_sent or 0)
                for outbound in camera_outbounds
            )
            previous = self._bitrate_baselines.get(camera_id)
            self._bitrate_baselines[camera_id] = (sampled_at, bytes_sent)
            measured = False
            bitrate_bps = 0.0
            if previous is not None:
                elapsed = sampled_at - previous[0]
                delta = bytes_sent - previous[1]
                if elapsed > 0 and delta >= 0:
                    measured = True
                    bitrate_bps = (delta * 8.0) / elapsed

            publication = self._publications.get(camera_id)
            samples[camera_id] = CameraBitrateSample(
                camera_id=camera_id,
                bitrate_bps=bitrate_bps,
                target_bitrate_bps=max(
                    float(outbound.outbound.target_bitrate or 0.0)
                    for outbound in camera_outbounds
                ),
                fps=max(
                    float(outbound.outbound.frames_per_second or 0.0)
                    for outbound in camera_outbounds
                ),
                bytes_sent=bytes_sent,
                track_sid=str(getattr(publication, "sid", "") or ""),
                measured=measured,
            )

        active_cameras = set(samples)
        for stale_camera in set(self._bitrate_baselines) - active_cameras:
            self._bitrate_baselines.pop(stale_camera, None)
        return samples

    def _track_aliases(self) -> Dict[str, str]:
        """Map LiveKit track identifiers/SIDs to cloud camera IDs."""
        aliases: Dict[str, str] = {}
        for camera_id in self._publications:
            values = {
                camera_id,
                f"camera-{camera_id}",
            }
            track = self._tracks.get(camera_id)
            publication = self._publications.get(camera_id)
            for obj in (track, publication):
                for attr in ("sid", "name"):
                    value = getattr(obj, attr, None)
                    if value:
                        values.add(str(value))
            for value in values:
                aliases[value] = camera_id
        return aliases
