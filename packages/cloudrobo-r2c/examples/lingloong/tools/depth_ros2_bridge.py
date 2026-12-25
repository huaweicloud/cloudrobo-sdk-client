#!/usr/bin/env python3
"""ROS2 深度图 → 本地 UDP 深度桥（供 lingloong adapter 组装观测）。

订阅 ``/camera/head/depth/image_raw``（16UC1），按 fps 把 zlib 压缩的原始
uint16 深度图分片发到本地 UDP 端口（默认 127.0.0.1:16002）。adapter 侧接收
重组后得到 ``uint16 ndarray``，再经 ``ndarray_to_png`` 编码为 16 位 PNG 随
观测上行（``images.depth.head``）。

用系统 python3（有 rclpy）运行：
    source /opt/ros/humble/setup.bash && python3 depth_ros2_bridge.py 16002 5
"""
from __future__ import annotations

import socket
import struct
import sys
import threading
import time
import zlib

import numpy as np
import rclpy
from rclpy.node import Node
from rclpy.qos import qos_profile_sensor_data
from sensor_msgs.msg import Image

MAGIC = b"DPTH"
HDR = struct.Struct("!4sI H H H H Q")  # magic, seq, idx, cnt, h, w, stamp_ns
MAX_PAYLOAD = 1400 - HDR.size

STATE = {"frames": 0, "sent": 0}
LOCK = threading.Lock()
TARGET = {"port": 16002, "fps": 5.0}


class DepthNode(Node):
    def __init__(self, sock: socket.socket, target_port: int, fps: float) -> None:
        super().__init__("depth_ros2_bridge")
        self._sock = sock
        self._target = ("127.0.0.1", target_port)
        self._min_interval = 1.0 / max(0.5, fps)
        self._last = 0.0
        self._seq = 0
        self.create_subscription(
            Image, "/camera/head/depth/image_raw", self._on_msg, qos_profile_sensor_data
        )
        self.get_logger().info(
            f"subscribed /camera/head/depth/image_raw -> udp 127.0.0.1:{target_port} @{fps}fps"
        )

    def _on_msg(self, msg: Image) -> None:
        now = time.monotonic()
        if now - self._last < self._min_interval:
            return
        self._last = now
        h, w = int(msg.height), int(msg.width)
        try:
            data = np.frombuffer(bytes(msg.data), dtype=np.uint16)[: h * w]
            raw = data.reshape(h, w).tobytes()
        except Exception as exc:  # noqa: BLE001
            self.get_logger().warning(f"depth convert failed: {exc}")
            return
        payload = zlib.compress(raw, 3)
        stamp = int(msg.header.stamp.sec) * 1_000_000_000 + int(msg.header.stamp.nanosec)
        cnt = (len(payload) + MAX_PAYLOAD - 1) // MAX_PAYLOAD
        self._seq = (self._seq + 1) & 0xFFFFFFFF
        for idx in range(cnt):
            body = payload[idx * MAX_PAYLOAD : (idx + 1) * MAX_PAYLOAD]
            pkt = HDR.pack(MAGIC, self._seq, idx, cnt, h, w, stamp) + body
            try:
                self._sock.sendto(pkt, self._target)
            except OSError:
                pass
        with LOCK:
            STATE["frames"] += 1
            STATE["sent"] += cnt


def main() -> int:
    port = int(sys.argv[1]) if len(sys.argv) > 1 else 16002
    fps = float(sys.argv[2]) if len(sys.argv) > 2 else 5.0
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 8 << 20)
        rclpy.init()
        try:
            node = DepthNode(sock, port, fps)
            try:
                threading.Thread(target=rclpy.spin, args=(node,), daemon=True).start()
                print(f"[depth-bridge] running -> 127.0.0.1:{port} @{fps}fps", flush=True)
                try:
                    while rclpy.ok():
                        time.sleep(5)
                        with LOCK:
                            print(
                                f"[depth-bridge] frames={STATE['frames']} packets={STATE['sent']}",
                                flush=True,
                            )
                except KeyboardInterrupt:
                    print("[depth-bridge] interrupted; shutting down", flush=True)
            finally:
                node.destroy_node()
        finally:
            # rclpy.init() 与 shutdown() 成对（异常路径同样释放）
            rclpy.shutdown()
    finally:
        sock.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
