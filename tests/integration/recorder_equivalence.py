#!/usr/bin/env python3
"""Does the flight recorder store everything a plain `ros2 bag record` would, also under stress?

Publishes 8 numbered topics at the diagnostic log's rates (1260 msg/s), records them with one recorder at a time
and counts what is missing in the file. Cases, with the recorder pinned to one core:
  idle    nothing else on that core
  stall   the recorder is stopped 6 times for 0.6 s (SIGSTOP), as a stuck disk or a CPU spike would do
  long    one 12 s stall: DDS gives up on a silent process after 10 s, so data MUST be lost and the recorder MUST say so
  <N>s    one stall of N seconds, e.g. 5s
  busy    the core is shared with 3 busy loops

  python3 tests/integration/recorder_equivalence.py [--repeat 3] [--cases idle,stall,long,busy] [--core 2]
      [--recorders ours,rosbag2] [--src <other agi_logger checkout>] [--json out.json]

PASS: the flight recorder loses nothing in idle and stall, and never loses data without reporting it.
"""
import argparse
import json
import os
import shutil
import signal
import statistics
import subprocess
import sys
import tempfile
import time
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
TOPICS = [("/a/livox_imu", "Imu", 200), ("/a/px4_imu", "Imu", 250), ("/a/sensor_combined", "Imu", 250),
          ("/a/odom", "Odometry", 200), ("/a/ev", "Odometry", 200), ("/a/vehicle_odometry", "Odometry", 100),
          ("/a/local_position", "Odometry", 50), ("/a/status", "Odometry", 10)]
RULES = {t: dict(topic=t, min_hz=hz * 0.8, max_gap_s=max(0.25, 4.0 / hz), required=True) for t, _, hz in TOPICS}


def publish(duration: float, out: Path) -> None:
    import rclpy
    from nav_msgs.msg import Odometry
    from rclpy.qos import QoSProfile, ReliabilityPolicy
    from sensor_msgs.msg import Imu
    rclpy.init()
    node = rclpy.create_node("equivalence_pub")
    qos = QoSProfile(depth=10, reliability=ReliabilityPolicy.BEST_EFFORT)
    classes = dict(Imu=Imu, Odometry=Odometry)
    pubs = [(node.create_publisher(classes[c], t, qos), classes[c](), hz, t) for t, c, hz in TOPICS]
    time.sleep(6.0)  # the recorders find the topics
    t0, counts = time.perf_counter(), [0] * len(pubs)
    while time.perf_counter() - t0 < duration:
        now = time.perf_counter() - t0
        for i, (pub, msg, hz, _) in enumerate(pubs):
            while counts[i] < now * hz:
                stamp = time.time_ns()
                msg.header.frame_id = str(counts[i])
                msg.header.stamp.sec, msg.header.stamp.nanosec = stamp // 10**9, stamp % 10**9
                pub.publish(msg)
                counts[i] += 1
        time.sleep(0.0005)
    out.write_text(json.dumps({p[3]: c for p, c in zip(pubs, counts)}))
    time.sleep(1.0)


def compare(bag: Path, published: dict) -> dict:
    import rosbag2_py
    from rclpy.serialization import deserialize_message
    from rosidl_runtime_py.utilities import get_message
    reader = rosbag2_py.SequentialReader()
    reader.open(rosbag2_py.StorageOptions(uri=str(bag), storage_id="mcap"), rosbag2_py.ConverterOptions("cdr", "cdr"))
    types = {t.name: get_message(t.type) for t in reader.get_all_topics_and_types()}
    seen, time_error = {}, 0.0
    while reader.has_next():
        topic, data, stamp = reader.read_next()
        if topic in published:
            header = deserialize_message(data, types[topic]).header
            seen.setdefault(topic, set()).add(int(header.frame_id))
            time_error = max(time_error, abs(stamp * 1e-9 - header.stamp.sec - header.stamp.nanosec * 1e-9))
    total = sum(published.values())
    return dict(published=total, lost=total - sum(len(s) for s in seen.values()), time_error_s=round(time_error, 4))


def cpu_seconds(pid: int) -> float:
    fields = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()
    return (int(fields[11]) + int(fields[12])) / os.sysconf("SC_CLK_TCK")


def run_case(recorder: str, case: str, a: argparse.Namespace) -> dict:
    import yaml
    work = Path(tempfile.mkdtemp(prefix="agi_logger_eq_"))
    bag = work / "bag"
    if recorder == "ours":
        cfg = work / "cfg.yaml"
        cfg.write_text(yaml.safe_dump(dict(agi_logger=dict(flight_session=dict(profiles=dict(
            eq=dict(topics=list(RULES.values()))))))))
        cmd = [sys.executable, "-m", "agi_logger.flight_recorder", "--out", str(bag), "--profile", "eq", "--config", str(cfg)]
    else:
        cmd = ["nice", "-n", "10", sys.executable, shutil.which("ros2"), "bag", "record", "-s", "mcap", "-o", str(bag),
               *RULES]
    pin = ["taskset", "-c", str(a.core)]
    pub = subprocess.Popen([sys.executable, __file__, "--publish", str(a.duration), str(work / "pub.json")])
    hogs = [subprocess.Popen(pin + [sys.executable, "-c", "while True: pass"]) for _ in range(3 if case == "busy" else 0)]
    rec = subprocess.Popen(pin + cmd, cwd=str(a.src), env=dict(os.environ, PYTHONPATH=f"{a.src}:{os.environ.get('PYTHONPATH', '')}"),
                           stdout=open(work / "log", "w"), stderr=subprocess.STDOUT)
    try:
        time.sleep(10.0)
        single = [float(case[:-1])] if case[:-1].replace(".", "").isdigit() else []
        for pause in {"stall": [0.6] * 6, "long": [12.0]}.get(case, single):
            rec.send_signal(signal.SIGSTOP)
            time.sleep(pause)
            rec.send_signal(signal.SIGCONT)
            time.sleep(3.0)
        pub.wait()
        cpu = cpu_seconds(rec.pid)
    finally:
        rec.send_signal(signal.SIGINT)
        for p in hogs:
            p.kill()
        rec.wait(timeout=60)
    res = dict(recorder=recorder, case=case, cpu_s=round(cpu, 1), **compare(bag, json.loads((work / "pub.json").read_text())))
    res["lost_pct"] = round(100.0 * res["lost"] / res["published"], 2)
    if recorder == "ours":
        stats = json.loads((work / "recorder_eq_stats.json").read_text())
        res["dropped"] = sum(t["dropped"] for t in stats["topics"].values())
        try:
            from agi_logger.data_health import evaluate, verdict
            if any("timing" in t for t in stats["topics"].values()):
                stats.pop("started")  # the test publisher starts after and stops before the recorder
                for t in stats["topics"].values():
                    t["timing"]["violations"] = [v for v in t["timing"]["violations"] if not v.get("until_end")]
                v = verdict(evaluate("eq", list(RULES.values()), stats, []))
                res["verdict"], res["problems"] = v["status"], [p["text"] for p in v["problems"]]
                res["overflow"] = sum(t["overflow"] for t in stats["topics"].values())
        except ImportError:
            pass
    shutil.rmtree(work)
    return res


def main() -> int:
    if len(sys.argv) > 1 and sys.argv[1] == "--publish":
        publish(float(sys.argv[2]), Path(sys.argv[3]))
        return 0
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--repeat", type=int, default=1)
    ap.add_argument("--duration", type=float, default=40.0)
    ap.add_argument("--cases", default="idle,stall,long,busy")
    ap.add_argument("--recorders", default="ours,rosbag2")
    ap.add_argument("--core", type=int, default=2)
    ap.add_argument("--src", type=Path, default=REPO)
    ap.add_argument("--json", type=Path)
    a = ap.parse_args()
    sys.path.insert(0, str(REPO))
    os.environ.update(ROS_DOMAIN_ID="89", ROS_LOCALHOST_ONLY="1")
    results = []
    for _ in range(a.repeat):
        for case in a.cases.split(","):
            for recorder in a.recorders.split(","):
                r = run_case(recorder, case, a)
                results.append(r)
                print(json.dumps(r), flush=True)
    print(f"\n{'recorder':<10}{'case':<7}{'lost % (median, max)':>22}{'CPU s':>8}{'time error s':>14}  verdict")
    ok = True
    for recorder in a.recorders.split(","):
        for case in a.cases.split(","):
            rs = [r for r in results if r["recorder"] == recorder and r["case"] == case]
            lost = [r["lost_pct"] for r in rs]
            print(f"{recorder:<10}{case:<7}{statistics.median(lost):>13.2f},{max(lost):>7.2f}"
                  f"{statistics.median(r['cpu_s'] for r in rs):>8.1f}{max(r['time_error_s'] for r in rs):>14.3f}  "
                  f"{', '.join(r.get('verdict', '-') for r in rs)}")
            if recorder == "ours":
                ok &= all(r["lost"] == 0 for r in rs) if case in ("idle", "stall") else True
                ok &= all(r["lost"] == 0 or r.get("verdict") == "bad" for r in rs)
    if a.json:
        a.json.write_text(json.dumps(results, indent=1))
    print("PASS" if ok else "FAIL")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
