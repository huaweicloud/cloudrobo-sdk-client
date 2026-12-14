"""DH gripper startup helper for the UR5e admission adapter."""

import math
import time

from cloudrobo_r2c.robots.ur5e.dh_gripper import DHGripper as _BaseDHGripper


class DHGripper(_BaseDHGripper):
    def grip_and_wait(
        self,
        position_m: float,
        *,
        speed_pct: float = 30.0,
        force_pct: float = 30.0,
        timeout_s: float = 5.0,
        poll_interval_s: float = 0.05,
        require_object: bool = False,
    ) -> dict:
        """Move to a target and wait for the DH controller to stop.

        The controller reports ``0=moving``, ``1=reached`` and
        ``2=grasped``.  ``require_object=True`` mirrors the legacy
        ``ddpg_client`` startup behaviour and treats ``reached`` without an
        object as a failure.
        """
        position_m = float(position_m)
        timeout_s = float(timeout_s)
        poll_interval_s = float(poll_interval_s)
        if not math.isfinite(position_m) or not 0.0 <= position_m <= self.max_width:
            raise ValueError(
                f"position_m must be within [0, {self.max_width}], got {position_m}"
            )
        if not math.isfinite(timeout_s) or timeout_s <= 0:
            raise ValueError("timeout_s must be positive and finite")
        if not math.isfinite(poll_interval_s) or poll_interval_s < 0:
            raise ValueError("poll_interval_s must be non-negative and finite")

        self.set_force(force_pct)
        self.set_speed(speed_pct)
        self.set_position(position_m)

        deadline = time.monotonic() + timeout_s
        terminal_state_grace_deadline = time.monotonic() + min(0.2, timeout_s)
        saw_moving = False
        while time.monotonic() < deadline:
            state = self.get_grip_state()
            if state == 2:
                return self.get_state()
            if state == 3:
                raise RuntimeError("DH gripper reported a dropped object")
            if state == 0:
                saw_moving = True
            elif state == 1:
                if not require_object:
                    return self.get_state()
                # The controller may briefly report the previous terminal
                # state immediately after a new command.  Give it a short
                # grace period before treating state=1 as "no object".
                if saw_moving or time.monotonic() >= terminal_state_grace_deadline:
                    raise RuntimeError(
                        "DH gripper reached target without detecting an object"
                    )
            if poll_interval_s:
                time.sleep(poll_interval_s)

        raise TimeoutError(
            f"DH gripper did not reach target within {timeout_s:.3f}s"
        )
