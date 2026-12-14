"""Kunwei six-axis force/torque sensor driver used by the UR5e adapter.

The driver is kept inside the R2C SDK so the robot client has no runtime
dependency on the separate training/inference project.
"""

from __future__ import annotations

import struct
import threading
import time
from typing import Any, Callable, Optional

import numpy as np


class KunweiController:
    """Read software-tared ``[Fx, Fy, Fz, Mx, My, Mz]`` samples."""

    def __init__(
        self,
        port: str = "/dev/serial/by-id/usb-FTDI_FT232R_USB_UART_BG027ZLK-if00-port0",
        baudrate: int = 460800,
        mode: str = "poll",
        unit: str = "kgf",
        timeout: float = 0.1,
        zero_samples: int = 200,
        serial_factory: Optional[Callable[..., Any]] = None,
    ):
        if mode not in ("poll", "stream") or unit not in ("kgf", "N"):
            raise ValueError("Kunwei mode must be poll/stream and unit kgf/N")
        if not np.isfinite(timeout) or timeout <= 0 or zero_samples < 1:
            raise ValueError("timeout and zero_samples must be positive")
        self.port = port
        self.baudrate = int(baudrate)
        self.mode = mode
        self.scale = 9.80665 if unit == "kgf" else 1.0
        self.timeout = float(timeout)
        self.zero_samples = int(zero_samples)
        self.ft_zeros = np.zeros(6, dtype=np.float32)
        self.last_timestamp = None
        self._buffer = bytearray()
        self._lock = threading.RLock()
        self._serial_factory = serial_factory
        self.ser = None
        self.connect()

    def connect(self, ip_address=None):
        del ip_address
        with self._lock:
            if self.ser is not None:
                return
            factory = self._serial_factory
            if factory is None:
                import serial

                factory = serial.Serial
            self.ser = factory(
                port=self.port,
                baudrate=self.baudrate,
                bytesize=8,
                parity="N",
                stopbits=1,
                timeout=min(self.timeout, 0.01),
                write_timeout=self.timeout,
            )
            try:
                self.ser.reset_input_buffer()
                self._buffer.clear()
                self.ser.write(b"\x49\xaa\r\n" if self.mode == "poll" else b"\x48\xaa\r\n")
                if self.mode == "poll":
                    time.sleep(0.002)
            except Exception:
                self.ser.close()
                self.ser = None
                raise

    open = connect

    def _extract_frame(self):
        while len(self._buffer) >= 2:
            if self._buffer[0] not in (0x48, 0x49) or self._buffer[1] != 0xAA:
                del self._buffer[0]
                continue
            if len(self._buffer) < 28:
                return None
            if self._buffer[26:28] != b"\r\n":
                del self._buffer[0]
                continue
            values = np.array(struct.unpack("<6f", self._buffer[2:26]), dtype=np.float64)
            del self._buffer[:28]
            values *= self.scale
            if not np.all(np.isfinite(values)):
                raise ValueError("Kunwei returned non-finite force/torque values")
            return values.astype(np.float32)
        return None

    def get_data(self, is_raw=False):
        with self._lock:
            if self.ser is None:
                raise ConnectionError("Kunwei sensor is closed")
            if self.mode == "poll":
                self.ser.reset_input_buffer()
                self._buffer.clear()
                self.ser.write(b"\x49\xaa\r\n")
            deadline = time.monotonic() + self.timeout
            received_bytes = 0
            while time.monotonic() < deadline:
                chunk = self.ser.read(max(1, min(self.ser.in_waiting, 4096)))
                received_bytes += len(chunk)
                self._buffer.extend(chunk)
                latest = None
                while True:
                    values = self._extract_frame()
                    if values is None:
                        break
                    latest = values
                if latest is not None:
                    if self.mode == "stream" and self.ser.in_waiting:
                        continue
                    self.last_timestamp = time.monotonic()
                    return latest if is_raw else latest - self.ft_zeros

            available = min(self.ser.in_waiting, 4096)
            if available:
                self._buffer.extend(self.ser.read(available))
                latest = None
                while True:
                    values = self._extract_frame()
                    if values is None:
                        break
                    latest = values
                if latest is not None:
                    self.last_timestamp = time.monotonic()
                    return latest if is_raw else latest - self.ft_zeros

            raise TimeoutError(
                f"No valid Kunwei 28-byte frame on {self.port} within {self.timeout}s "
                f"(received={received_bytes} bytes, buffered={len(self._buffer)})"
            )

    def zero_sensor(self):
        with self._lock:
            samples = [self.get_data(is_raw=True) for _ in range(self.zero_samples)]
            self.ft_zeros = np.mean(samples, axis=0, dtype=np.float64).astype(np.float32)
            return self.ft_zeros.copy()

    def close(self):
        with self._lock:
            if self.ser is not None:
                try:
                    self.ser.write(b"\x43\xaa\r\n")
                finally:
                    self.ser.close()
                    self.ser = None
                    self._buffer.clear()

    disconnect = close


__all__ = ["KunweiController"]
