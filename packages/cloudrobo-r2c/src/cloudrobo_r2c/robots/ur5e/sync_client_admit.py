"""UR5e control-loop hooks for minimal inference and episode reset."""

from __future__ import annotations

import logging
from typing import Any

from cloudrobo_r2c.sync_client import SyncRobotClient
from cloudrobo_r2c.robots.ur5e.device_translator_admit import MinimalInferDeviceTranslator

logger = logging.getLogger(__name__)


class MinimalInferSyncRobotClient(SyncRobotClient):
    @classmethod
    def from_config(cls, **kwargs: Any) -> "MinimalInferSyncRobotClient":
        client = super().from_config(**kwargs)
        if kwargs.get("translator_class") is None:
            client.translator = MinimalInferDeviceTranslator.from_config(
                kwargs["robot_config"]
            )
        return client

    def stop(self, timeout: float = 2.0) -> None:
        # Graceful stop clears running before the main thread calls stop().
        # The base class then skips joining the worker and restoring stdin.
        if not self.running and self._stop_requested.is_set():
            if self._control_thread is not None and self._control_thread.is_alive():
                self._control_thread.join(timeout=timeout)
            self._control_thread = None
            if self._keyboard_controller is not None:
                self._keyboard_controller.stop()
                self._keyboard_controller = None
        super().stop(timeout=timeout)

    def _publish_latest_observation(self) -> None:
        try:
            super()._publish_latest_observation()
        finally:
            self._after_hardware_tick()

    def _apply_one_action_step(self) -> bool:
        try:
            return super()._apply_one_action_step()
        finally:
            self._after_hardware_tick()

    def _after_hardware_tick(self) -> None:
        if not self._stop_if_inference_complete():
            self._consume_hardware_episode_reset()

    def _stop_if_inference_complete(self) -> bool:
        check = getattr(self.hardware_adapter, "inference_complete", None)
        if not callable(check):
            return False
        try:
            complete = check()
        except Exception:
            logger.exception("Failed to read hardware inference completion state")
            return False
        if not complete:
            return False
        with self._action_state_lock:
            self._paused.set()
            self._drain_action_queue()
            self._awaiting_action.clear()
        logger.info("Hardware inference deployment completed; action queue cleared")
        self._request_graceful_stop()
        return True

    def _consume_hardware_episode_reset(self) -> bool:
        consume = getattr(self.hardware_adapter, "consume_episode_reset", None)
        if not callable(consume) or not consume():
            return False
        with self._action_state_lock:
            self._drain_action_queue()
            self._awaiting_action.clear()
            self._latest_observation_id = -1
            self._actions_consumed_since_publish = 0
        self._last_executed_chunk_action = None
        logger.info("Hardware episode reset; stale actions cleared")
        return True
