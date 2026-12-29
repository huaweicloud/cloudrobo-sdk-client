#!/usr/bin/env python3
"""ROS2 CompressedImage -> LCAM UDP bridge.

Bridges the robot ROS2 camera topics to the LCAM UDP protocol expected by
``linglong_h_sdk.CameraUdpPullClient`` (magic LCAM v1: REQUEST /
FRAME_CHUNK / DONE), so the R2C adapter can pull camera frames through the
SDK without installing rclpy inside its own virtualenv.

- Subscribes: /camera/head|left|right/image_raw/compressed (CompressedImage)
- Serves: UDP 127.0.0.1:16001 (loopback by default; pass --bind <host NIC IP> to serve other hosts);
  on REQUEST sends JPEG chunks for cam_id 0/1/2 + DONE
- Run with the system python3 (which has rclpy):
    source /opt/ros/humble/setup.bash && python3 lcam_ros2_bridge.py 16001
    # 仅当 R2C 适配器在另一台机器上拉流时才需要：--bind <本机网卡 IP>
"""
from __future__ import annotations

import argparse
import socket
import struct
import sys
import threading
import time

import rclpy
from rclpy.node import Node
from rclpy.qos import qos_profile_sensor_data
from sensor_msgs.msg import CompressedImage

# 默认只监听回环：相机帧不含鉴权，跨机拉流需显式 --bind 指定本机网卡 IP。
DEFAULT_BIND_ADDRESS = "127.0.0.1"

MAGIC = b"LCAM"
VERSION = 1
MSG_REQUEST = 0
MSG_CHUNK = 1
MSG_DONE = 2
REQ_STRUCT = struct.Struct("!4sBBHI")
CHUNK_STRUCT = struct.Struct("!4sBBBB I H H Q")
DONE_STRUCT = struct.Struct("!4sBBHI")
MAX_DATAGRAM = 1400
MAX_BODY = MAX_DATAGRAM - CHUNK_STRUCT.size

TOPICS = {
    0: "/camera/head/image_raw/compressed",
    1: "/camera/left/image_raw/compressed",
    2: "/camera/right/image_raw/compressed",
}

LOCK = threading.Lock()
CACHE: dict[int, tuple[bytes, int] | None] = {cid: None for cid in TOPICS}
STATS = {"frames": 0, "requests": 0, "served": 0}


class CamNode(Node):
    def __init__(self) -> None:
        super().__init__("lcam_ros2_bridge")
        for cid, topic in TOPICS.items():
            self.create_subscription(
                CompressedImage, topic, self._make_cb(cid), qos_profile_sensor_data
            )
            self.get_logger().info(f"subscribed {topic} -> cam_id {cid}")

    @staticmethod
    def _make_cb(cid: int):
        def _cb(msg: CompressedImage) -> None:
            stamp = msg.header.stamp
            stamp_ns = int(stamp.sec) * 1_000_000_000 + int(stamp.nanosec)
            with LOCK:
                CACHE[cid] = (bytes(msg.data), stamp_ns)
                STATS["frames"] += 1
        return _cb


def serve_udp(port: int, bind: str = DEFAULT_BIND_ADDRESS) -> None:
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        _serve_udp(sock, port, bind)
    finally:
        sock.close()


def _serve_udp(sock: socket.socket, port: int, bind: str = DEFAULT_BIND_ADDRESS) -> None:
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 4 << 20)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 8 << 20)
    sock.bind((bind, port))
    print(f"[lcam-bridge] udp listening on {bind}:{port}", flush=True)
    while True:
        try:
            data, addr = sock.recvfrom(2048)
        except OSError as exc:
            print(f"[lcam-bridge] recv error: {exc}", file=sys.stderr, flush=True)
            continue
        if len(data) < REQ_STRUCT.size:
            continue
        magic, ver, msg_type, _flags, req_id = REQ_STRUCT.unpack_from(data)
        if magic != MAGIC or ver != VERSION or msg_type != MSG_REQUEST:
            continue
        STATS["requests"] += 1
        with LOCK:
            snapshot = dict(CACHE)
        for cid, item in snapshot.items():
            if not item:
                continue
            jpg, stamp_ns = item
            total = (len(jpg) + MAX_BODY - 1) // MAX_BODY
            for idx in range(total):
                body = jpg[idx * MAX_BODY:(idx + 1) * MAX_BODY]
                head = CHUNK_STRUCT.pack(
                    MAGIC, VERSION, MSG_CHUNK, cid, 0, req_id, idx, total, stamp_ns
                )
                sock.sendto(head + body, addr)
            STATS["served"] += 1
        sock.sendto(DONE_STRUCT.pack(MAGIC, VERSION, MSG_DONE, 0, req_id), addr)


def main() -> int:
    parser = argparse.ArgumentParser(description="ROS2 CompressedImage -> LCAM UDP bridge")
    parser.add_argument("port", nargs="?", type=int, default=16001)
    parser.add_argument(
        "--bind",
        default=DEFAULT_BIND_ADDRESS,
        help=(
            "UDP bind address; defaults to loopback so only local clients can pull frames. "
            "Use an explicit host NIC address only when the SDK client runs on another host."
        ),
    )
    args = parser.parse_args()
    port = args.port
    rclpy.init()
    try:
        node = CamNode()
        try:
            threading.Thread(target=rclpy.spin, args=(node,), daemon=True).start()
            threading.Thread(
                target=serve_udp, args=(port, args.bind), daemon=True
            ).start()
            print("[lcam-bridge] running", flush=True)
            try:
                while rclpy.ok():
                    time.sleep(5)
                    with LOCK:
                        print(
                            f"[lcam-bridge] frames={STATS['frames']} requests={STATS['requests']} "
                            f"served={STATS['served']}",
                            flush=True,
                        )
            except KeyboardInterrupt:
                print("[lcam-bridge] interrupted; shutting down", flush=True)
        finally:
            node.destroy_node()
    finally:
        # rclpy.init() 与 shutdown() 成对（异常路径同样释放）
        rclpy.shutdown()
    return 0


if __name__ == "__main__":
    sys.exit(main())
