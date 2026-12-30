"""Subscribes to a list of topics as they appear and hands over every message with its send time.

rclpy's executor takes one message per topic per wake-up and drops the DDS send time before the callback. This
node has no executor: poll() drains every subscription. That costs less per message, lets the DDS queue
absorb a stall of this process (deep queues for small messages), and keeps the real time of each message.
A drain that returns a full queue means DDS has overwritten messages: counted as `overflow`.
"""
from __future__ import annotations

import time
from typing import Any, Dict, List, Tuple

from rclpy.node import Node
from rclpy.qos import DurabilityPolicy, HistoryPolicy, QoSProfile, ReliabilityPolicy
from rosidl_runtime_py.utilities import get_message

from .data_health import TopicTiming

POLL_S = 0.01
DEPTH_SMALL = 2000       # only holds what has not been read yet
DEPTH_LARGE = 50
LARGE_TYPES = {"sensor_msgs/msg/Image", "sensor_msgs/msg/CompressedImage", "sensor_msgs/msg/PointCloud2",
               "livox_ros_driver2/msg/CustomMsg", "nav_msgs/msg/Path", "nav_msgs/msg/OccupancyGrid",
               "visualization_msgs/msg/MarkerArray", "visualization_msgs/msg/Marker"}
MAX_STAMP_AGE_S = 60.0   # an older (or future) send time is another clock: use the arrival time


class TopicTap(Node):
    def __init__(self, name: str, specs: List[Dict[str, Any]]) -> None:
        super().__init__(name)
        self._specs = {s["topic"]: s for s in specs}
        self._subs: Dict[str, Any] = {}      # topic -> subscription (None: type not available here)
        self._types: Dict[str, str] = {}
        self._timing = {t: TopicTiming(s) for t, s in self._specs.items()}
        self._overflow: Dict[str, int] = {}
        self._next_discover = 0.0

    def on_messages(self, topic: str, batch: List[Tuple[bytes, float]]) -> None:
        """Override: [(serialized message, send time in s)], oldest first."""

    def poll(self) -> None:
        mono = time.monotonic()
        if mono >= self._next_discover:
            self._next_discover = mono + 1.0
            self._discover()
        for topic, sub in self._subs.items():
            if sub is not None:
                self._drain(topic, sub)

    def clock(self) -> Tuple[float, float]:
        now = time.time()
        return now, now - time.monotonic()

    def _drain(self, topic: str, sub: Any) -> None:
        take, msg_type = sub.handle.take_message, sub.msg_type
        raw = []
        with sub.handle:
            while len(raw) < sub.depth:
                item = take(msg_type, True)
                if item is None:
                    break
                raw.append(item)
        if not raw:
            return
        if len(raw) >= sub.depth:
            self._overflow[topic] = self._overflow.get(topic, 0) + 1
        now, offset = self.clock()
        timing, latched, batch = self._timing[topic], self._specs[topic].get("latched"), []
        for data, info in raw:
            stamp = info["source_timestamp"] * 1e-9
            lag = now - stamp
            if latched or not -0.001 <= lag <= MAX_STAMP_AGE_S:
                stamp = now
            elif lag > timing.max_lag:
                timing.max_lag = lag
            timing.add(stamp, offset)
            batch.append((data, stamp))
        self.on_messages(topic, batch)

    def _discover(self) -> None:
        graph = dict(self.get_topic_names_and_types())
        for topic, spec in self._specs.items():
            if topic in self._subs or not graph.get(topic):
                continue
            type_name = graph[topic][0]
            try:
                msg_cls = get_message(type_name)
            except (AttributeError, ModuleNotFoundError, ValueError) as exc:
                self.get_logger().warn(f"cannot subscribe to {topic} ({type_name}): {exc}")
                self._subs[topic] = None
                continue
            latched = bool(spec.get("latched"))
            depth = int(spec.get("depth", DEPTH_LARGE if latched or type_name in LARGE_TYPES else DEPTH_SMALL))
            qos = QoSProfile(
                reliability=ReliabilityPolicy.RELIABLE if latched else ReliabilityPolicy.BEST_EFFORT,
                durability=DurabilityPolicy.TRANSIENT_LOCAL if latched else DurabilityPolicy.VOLATILE,
                history=HistoryPolicy.KEEP_LAST, depth=depth)
            sub = self.create_subscription(msg_cls, topic, lambda _m: None, qos, raw=True)
            sub.depth = depth
            self._types[topic] = type_name
            self._subs[topic] = sub
            self.get_logger().info(f"subscribed to {topic} [{type_name}]")
