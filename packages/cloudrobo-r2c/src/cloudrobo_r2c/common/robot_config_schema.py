"""Pydantic schema for validating robot configuration YAML files.

Provides early, structured validation of ``--robot-config`` before the
configuration reaches downstream consumers.  Validation happens in two
layers:

1. **Structural** — Pydantic ``BaseModel`` checks required fields, types,
   and value ranges.
2. **Semantic** — ``field_validator`` verifies ``hardware.type`` against
   registered entry_points and known legacy types.
"""

from __future__ import annotations

from typing import Any, Optional

from pydantic import BaseModel, Field, field_validator


class _PermissiveModel(BaseModel):
    """Base that allows extra fields on every config section."""

    model_config = {"extra": "allow"}


# ── Runtime sub-sections ─────────────────────────────────────────────────────


class FusionConfig(_PermissiveModel):
    """Trajectory fusion configuration (under async_request.fusion)."""

    strategy: str = Field(
        default="replace",
        description="Fusion strategy: replace, weighted_average, nearest_neighbor",
    )
    window_size: int = Field(
        default=10, ge=0, description="Minimum number of steps to cross-fade"
    )
    max_catchup_ratio: float = Field(
        default=0.5,
        gt=0.0,
        lt=1.0,
        description=(
            "Max share of one new-plan step spent catching up a late chunk; the"
            " fade grows beyond window_size to respect it (weighted_average only)"
        ),
    )
    state_types: Optional[list[str]] = Field(
        default=None,
        description="Per-element physical semantics: joint_angle, position_xyz, euler, quaternion",
    )
    state_type_order: Optional[dict[str, str]] = Field(
        default=None,
        description="Element ordering: e.g. {euler: rpy, quaternion: wxyz}",
    )


class AsyncRequestConfig(_PermissiveModel):
    """Async request + fusion configuration."""

    enabled: bool = Field(default=False, description="Enable async request pipeline")
    publish_trigger_threshold: int = Field(
        default=0, ge=0, description="Queue depth threshold for preemptive publish"
    )
    fusion: FusionConfig = Field(
        default_factory=FusionConfig, description="Trajectory fusion sub-config"
    )


class HeartbeatConfig(_PermissiveModel):
    """Auto-heartbeat configuration."""

    enabled: bool = Field(default=True)
    interval_ms: int = Field(default=5000, ge=0)
    jitter_ms: int = Field(default=500, ge=0)
    status: str = Field(default="ONLINE")
    mode: str = Field(default="AUTO")


class KeyboardControlConfig(_PermissiveModel):
    """Keyboard shortcut configuration."""

    enabled: bool = Field(default=False)


# ── Runtime ──────────────────────────────────────────────────────────────────


class RuntimeConfig(_PermissiveModel):
    """Runtime / control-loop configuration."""

    publish_hz: float = Field(gt=0.0, description="Observation publish frequency (Hz)")
    max_duration_s: float = Field(
        ge=0.0,
        description="Maximum run duration in seconds; 0 = run forever",
    )
    dry_run: bool = Field(
        default=False,
        description="If true, observations are published but actions are not sent to hardware",
    )
    action_response_timeout_s: float = Field(
        gt=0.0,
        description="Maximum seconds to wait for an action before timing out",
    )
    action_response_timeout_initial_s: float = Field(
        default=3.0,
        gt=0.0,
        description="Initial timeout before backoff (seconds)",
    )
    action_response_timeout_backoff: float = Field(
        default=2.0,
        ge=1.0,
        description="Timeout backoff multiplier",
    )
    max_enqueue_actions_per_chunk: int = Field(
        default=-1,
        ge=-1,
        description="Max action steps to enqueue per chunk; -1 = unlimited",
    )
    enable_action_chunk_alignment: bool = Field(
        default=False,
        description="Align incoming chunks to last executed action",
    )
    skip_initial_observations: int = Field(
        default=1, ge=0, description="Number of initial observations to skip"
    )
    async_request: AsyncRequestConfig = Field(
        default_factory=AsyncRequestConfig,
        description="Async request pipeline configuration",
    )
    heartbeat: HeartbeatConfig = Field(
        default_factory=HeartbeatConfig,
        description="Auto-heartbeat configuration",
    )
    keyboard_control: KeyboardControlConfig = Field(
        default_factory=KeyboardControlConfig,
        description="Keyboard shortcut configuration",
    )


# ── Hardware ─────────────────────────────────────────────────────────────────


class HardwareConfig(_PermissiveModel):
    """Hardware adapter selection and adapter-specific configuration."""

    type: str = Field(description="Hardware adapter type identifier")
    config: Optional[dict[str, Any]] = Field(
        default=None,
        description="Adapter-specific configuration dictionary",
    )

    @field_validator("type")
    @classmethod
    def _validate_hardware_type(cls, v: str) -> str:
        """Normalise to lowercase and verify the type is known."""
        normalised = v.strip().lower()
        if not normalised:
            raise ValueError("hardware.type must not be empty")

        from cloudrobo_r2c.robots.robot_factory import (
            AdapterRegistry,
            LEGACY_HARDWARE_TYPES,
        )

        entry_types = AdapterRegistry.available_types()
        all_known = set(entry_types) | set(LEGACY_HARDWARE_TYPES)
        if normalised not in all_known:
            raise ValueError(
                f"Unknown hardware.type: {normalised!r}. "
                f"Available: {', '.join(sorted(all_known))}"
            )
        return normalised


# ── Translator / Mappings ────────────────────────────────────────────────────


class TranslatorConfig(_PermissiveModel):
    """Device translator selection."""

    type: str = Field(min_length=1, description="Translator type identifier")


# ── Camera Streaming ─────────────────────────────────────────────────────────


class CameraStreamingConfig(_PermissiveModel):
    """LiveKit camera streaming configuration (top-level ``camera_streaming``).

    相机推流为可选能力：未配置本段（或 ``enabled: false``）时 SDK 不启动
    推流服务。相机设备仍由硬件适配器独占持有，推流侧仅通过
    ``ICameraFrameSource`` 读取共享帧槽，不直接打开设备。
    """

    enabled: bool = Field(
        default=True,
        description="Whether to start the camera streaming service",
    )
    camera_device_map: dict[str, str] = Field(
        default_factory=dict,
        description=(
            "Camera orientation → device identifier mapping, e.g. "
            "{front: video0, wrist: video3}. Values may be /dev/videoN "
            "names, RealSense serials, or ROS topic names."
        ),
    )
    default_width: int = Field(default=640, ge=16, description="Fallback width")
    default_height: int = Field(default=480, ge=16, description="Fallback height")
    default_fps: int = Field(default=20, ge=1, description="Fallback frame rate")
    max_bitrate: int = Field(
        default=300_000,
        ge=0,
        le=2_147_483_647,
        description="Per-track max bitrate in bps (LiveKit REMB)",
    )
    max_framerate: int = Field(
        default=20, ge=1, description="LiveKit TrackPublishOptions max framerate"
    )
    connect_timeout: float = Field(
        default=5.0, ge=0.0, description="wss connect timeout in seconds"
    )
    first_frame_timeout_s: float = Field(
        default=5.0,
        ge=0.0,
        description=(
            "Wait for the first frame before reporting CAMERA_START success; "
            "0 disables first-frame readiness checking"
        ),
    )
    start_connect_attempts: int = Field(
        default=2,
        ge=1,
        description=(
            "Initial CAMERA_START connection attempts, including attempts "
            "after RTC_TOKEN_RENEW rotates the SFU endpoint"
        ),
    )
    start_retry_backoff_s: float = Field(
        default=1.0,
        ge=0.0,
        description="Delay before retrying an initial CAMERA_START connection",
    )
    start_total_timeout_s: float = Field(
        default=20.0,
        ge=0.1,
        description="Overall timeout for the initial CAMERA_START connection",
    )
    dynacast: bool = Field(default=True, description="Enable LiveKit dynacast")
    jwt_renewal_min_window: int = Field(
        default=60, ge=0, description="Minimum JWT renewal window in seconds"
    )
    auto_stop_on_no_viewer: bool = Field(
        default=True,
        description="Stop streaming when cloud notifies no-viewer timeout",
    )
    rtc_stats_report_enabled: bool = Field(
        default=True,
        description=(
            "Publish measured per-camera outgoing bitrate to device/rtc_stats"
        ),
    )
    rtc_stats_report_interval_s: float = Field(
        default=5.0,
        ge=1.0,
        description="Per-camera RTC bitrate sampling/report interval in seconds",
    )
    reconnect_enabled: bool = Field(
        default=True,
        description=(
            "Rebuild the LiveKit connection after the built-in reconnect "
            "gives up (uses latest url/token, renewing when needed)"
        ),
    )
    reconnect_grace_s: float = Field(
        default=1.0,
        ge=0.0,
        description="Grace period after final disconnect before recovery",
    )
    reconnect_initial_backoff_s: float = Field(
        default=1.0,
        ge=0.0,
        description="Initial recovery retry backoff in seconds",
    )
    reconnect_max_backoff_s: float = Field(
        default=30.0,
        ge=0.0,
        description="Maximum recovery retry backoff in seconds",
    )
    reconnect_credential_timeout_s: float = Field(
        default=5.0,
        ge=0.0,
        description="Max wait for RTC_TOKEN_RENEW to provide fresh url/token",
    )
    reconnect_max_duration_s: float = Field(
        default=0.0,
        ge=0.0,
        description=(
            "Recovery attempt window in seconds; 0 means retry until "
            "success, CAMERA_STOP, CAMERA_START or cleanup"
        ),
    )


class DeviceToR2CConfig(_PermissiveModel):
    """Upstream mapping: device observations → R2C Observations."""

    mappings: list[Any] = Field(
        min_length=1,
        description="List of mapping rules (source_path, source_paths, default, etc.)",
    )
    task: Optional[str] = Field(default=None, description="Task description")
    image_encoding: Optional[str] = Field(
        default=None,
        description="Image encoding for transport: jpeg, png, raw",
    )


class R2CToDeviceConfig(_PermissiveModel):
    """Downstream mapping: R2C Actions → device commands."""

    mappings: list[Any] = Field(
        min_length=1,
        description="List of mapping rules (target, source, source_index, etc.)",
    )


class TeleopToDeviceConfig(_PermissiveModel):
    """Downstream mapping: TeleopFrame → device commands (plan B, optional).

    Same rule shape as :class:`R2CToDeviceConfig`; the section is optional —
    without it the teleop payload passes through unchanged and no device
    command is produced.
    """

    mappings: list[Any] = Field(
        min_length=1,
        description="List of mapping rules (target, source, source_index, etc.)",
    )


# ── Top-level ────────────────────────────────────────────────────────────────


class RobotConfig(_PermissiveModel):
    """Top-level robot configuration schema.

    Validates the five core sections.  Extra top-level keys (e.g.
    ``schema_version``) are allowed.
    """

    runtime: RuntimeConfig
    hardware: HardwareConfig
    translator: TranslatorConfig
    device_to_r2c: DeviceToR2CConfig
    r2c_to_device: R2CToDeviceConfig
    teleop_to_device: Optional[TeleopToDeviceConfig] = Field(
        default=None,
        description=(
            "Optional teleop mapping (TeleopFrame -> device command, plan B); "
            "when absent the teleop payload passes through unchanged"
        ),
    )
    camera_streaming: Optional[CameraStreamingConfig] = Field(
        default=None,
        description=(
            "Optional LiveKit camera streaming config; when absent, "
            "camera streaming service is not started"
        ),
    )
