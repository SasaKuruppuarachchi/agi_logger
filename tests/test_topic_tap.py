import time

import pytest

rclpy = pytest.importorskip("rclpy")
from rclpy.qos import QoSProfile, ReliabilityPolicy  # noqa: E402
from std_msgs.msg import String  # noqa: E402

from agi_logger.topic_tap import TopicTap  # noqa: E402


class Tap(TopicTap):
    def __init__(self, specs):
        super().__init__("tap_test", specs)
        self.got = []

    def on_messages(self, topic, batch):
        self.got += batch


@pytest.fixture
def make_tap():
    rclpy.init()
    node = rclpy.create_node("tap_test_pub")
    pub = node.create_publisher(String, "/tap_test", QoSProfile(depth=200, reliability=ReliabilityPolicy.BEST_EFFORT))
    taps = []

    def make(**spec):
        tap = Tap([dict(topic="/tap_test", **spec)])
        taps.append(tap)
        end = time.time() + 10
        while not pub.get_subscription_count() and time.time() < end:
            tap._next_discover = 0.0
            tap.poll()
            time.sleep(0.05)
        time.sleep(0.3)
        return tap, pub
    yield make
    for tap in taps:
        tap.destroy_node()
    node.destroy_node()
    rclpy.shutdown()


def publish(pub, n, dt=0.002):
    for i in range(n):
        pub.publish(String(data=str(i)))
        time.sleep(dt)


def test_late_reading_keeps_messages_and_their_times(make_tap):
    tap, pub = make_tap()
    publish(pub, 100, dt=0.005)
    time.sleep(0.5)  # nothing was read so far
    tap.poll()
    assert len(tap.got) == 100 and tap._overflow == {}
    stamps = [s for _, s in tap.got]
    assert stamps == sorted(stamps) and 0.4 < stamps[-1] - stamps[0] < 2.0  # send times, not the time of reading
    assert tap._timing["/tap_test"].max_lag > 0.5


def test_full_queue_is_reported(make_tap):
    tap, pub = make_tap(depth=20)
    publish(pub, 100)
    time.sleep(0.3)
    tap.poll()
    assert len(tap.got) == 20 and tap._overflow == {"/tap_test": 1}
