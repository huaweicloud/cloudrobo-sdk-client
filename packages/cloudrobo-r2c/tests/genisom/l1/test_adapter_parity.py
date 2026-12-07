"""Offline regression checks for the OEM command and input contract."""

import time
import unittest

from cloudrobo_r2c.robots.genisom.l1.adapter import (
    OEM_COMMANDS,
    RESTRICTED_COMMANDS,
    GenisomL1Adapter,
)
from cloudrobo_r2c.robots.genisom.l1.backend import SimBackend
from cloudrobo_r2c.robots.genisom.l1.udp_backend import COMMANDS


class Recorder(SimBackend):
    def __init__(self) -> None:
        super().__init__()
        self.calls: list[tuple] = []

    def request(self, op, **fields):
        self.calls.append((op, fields))
        return super().request(op, **fields)


class AdapterParityTests(unittest.TestCase):
    def start(self, **options):
        adapter = GenisomL1Adapter({"backend": "sim", "allow_motion": True, **options})
        recorder = Recorder()
        adapter.backend = recorder
        adapter.connect()
        self.addCleanup(adapter.disconnect)
        return adapter, recorder

    @staticmethod
    def send(adapter, **action):
        adapter.send_action({**action, "timestamp": time.time_ns() // 1_000_000})

    def test_python_and_native_names_match(self):
        names = COMMANDS.keys()
        self.assertEqual(len(names), 26)
        self.assertEqual(set(names), OEM_COMMANDS)

    def test_all_oem_names_route_only_when_explicitly_armed(self):
        for name in sorted(OEM_COMMANDS):
            with self.subTest(name=name):
                adapter, recorder = self.start(allow_special=True)
                if name == "sdk_control_right":
                    self.send(adapter, primitive=name)
                    self.assertEqual(recorder.calls, [("arm", {})])
                    continue
                with self.assertRaisesRegex(RuntimeError, "not armed"):
                    self.send(adapter, primitive=name)
                self.send(adapter, primitive="arm")
                self.send(adapter, primitive=name)
                self.assertEqual(recorder.calls, [("arm", {}), ("oem_command", {"name": name})])

    def test_special_and_full_input_require_separate_opt_in(self):
        adapter, recorder = self.start()
        self.send(adapter, primitive="arm")
        for name in RESTRICTED_COMMANDS:
            with self.assertRaisesRegex(RuntimeError, "special actions are disabled"):
                self.send(adapter, primitive=name)
        with self.assertRaisesRegex(RuntimeError, "full remote input is disabled"):
            self.send(adapter, remote=[0] * 18 + [0.25])
        self.assertEqual(recorder.calls, [("arm", {})])

    def test_full_input_preserves_oem_vector_and_rejects_nonbinary_buttons(self):
        adapter, recorder = self.start(allow_full_input=True)
        self.send(adapter, primitive="arm")
        axes = [0.1, 0.2, -0.4, 0.3]
        buttons = [0] * 13 + [1]
        with self.assertRaisesRegex(ValueError, "0 or 1"):
            self.send(adapter, remote=axes + [0] * 13 + [0.5, 0.25])
        self.send(adapter, remote=axes + buttons + [0.25])
        self.assertEqual(
            recorder.calls[-1],
            (
                "remote_input",
                {
                    "axes": axes,
                    "buttons": buttons,
                    "duration_s": 0.25,
                },
            ),
        )

    def test_remote_cutoff_limits_a_lease_and_rejects_an_expired_update(self):
        adapter, recorder = self.start(allow_full_input=True)
        self.send(adapter, primitive="arm")
        remote = [0.5] + [0] * 17 + [0.25]
        with self.assertRaisesRegex(ValueError, "expired"):
            self.send(adapter, remote=remote, deadline_monotonic_ns=str(time.monotonic_ns() - 1))
        self.assertEqual(recorder.calls, [("arm", {})])
        deadline = time.monotonic_ns() + 120_000_000
        self.send(adapter, remote=remote, deadline_monotonic_ns=str(deadline))
        self.assertEqual(recorder.calls[-1][1]["deadline_monotonic_ns"], deadline)
        self.assertLessEqual(recorder.deadline, deadline / 1_000_000_000)


if __name__ == "__main__":
    unittest.main()
