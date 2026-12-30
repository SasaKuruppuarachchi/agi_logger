import subprocess
import sys
import time
from pathlib import Path
import pytest

from agi_logger import logging_manager
from agi_logger.logging_manager import RecorderManager, RecordingState


def test_build_command_basic(tmp_path):
    config = {
        "agi_logger": {
            "logger": {
                "bag_path": str(tmp_path / "bags"),
                "topics": ["/tf", "/clock"],
                "duration": 2,
                "mcap": True,
                "compress": True,
                "max_bag_size": 1.5,
                "override_qos": False,
            }
        }
    }
    cfg_path = tmp_path / "configs.yaml"
    manager = RecorderManager(config, cfg_path)
    cmd = manager._build_command(str(tmp_path / "bags" / "test_bag"))

    assert cmd[0:3] == ["ros2", "bag", "record"]
    assert "-o" in cmd
    assert "-d" in cmd
    assert cmd[cmd.index("-d") + 1] == "120"  # 2 minutes = 120 seconds
    assert "--storage" in cmd
    assert cmd[cmd.index("--storage") + 1] == "mcap"
    assert "--compression-mode" in cmd
    assert "--max-bag-size" in cmd
    assert "--max-cache-size" in cmd
    assert "/tf" in cmd
    assert "/clock" in cmd


def test_build_command_comma_separated_topics(tmp_path):
    config = {
        "agi_logger": {
            "logger": {
                "bag_path": str(tmp_path / "bags"),
                "topics": "/drone0/imu, /drone0/lidar",
                "duration": 0,
                "mcap": False,
            }
        }
    }
    cfg_path = tmp_path / "configs.yaml"
    manager = RecorderManager(config, cfg_path)
    cmd = manager._build_command(str(tmp_path / "bags" / "test_bag"))

    assert "/drone0/imu" in cmd
    assert "/drone0/lidar" in cmd
    assert "-d" not in cmd  # duration 0 means unlimited


def test_write_metadata(tmp_path):
    bag_dir = tmp_path / "sample_bag_2026"
    bag_dir.mkdir(parents=True)

    config = {
        "agi_logger": {
            "logger": {
                "bag_path": str(tmp_path),
                "topics": ["/clock", "/tf"],
                "mcap": True,
                "compress": False,
            }
        }
    }
    cfg_path = tmp_path / "configs.yaml"
    manager = RecorderManager(config, cfg_path)

    state = RecordingState(
        pid=1234,
        bag_name="sample_bag_2026",
        bag_path=str(bag_dir),
        start_time=100.0,
        command=["ros2", "bag", "record"],
    )
    manager._write_metadata(state)

    meta_file = bag_dir / "metadata.txt"
    assert meta_file.exists()
    content = meta_file.read_text()
    assert "bag_name: sample_bag_2026" in content
    assert "storage: MCAP" in content
    assert "/clock" in content


@pytest.fixture
def fake_recorder(tmp_path, monkeypatch):
    """RecorderManager whose "ros2 bag record" is a small Python program."""
    monkeypatch.setattr(logging_manager, "STATE_DIR", tmp_path / "state")
    monkeypatch.setattr(logging_manager, "STATE_FILE", tmp_path / "state" / "recording_state.json")
    config = {"agi_logger": {"logger": {"bag_path": str(tmp_path / "bags"), "topics": ["/x"]}}}

    def make(program):
        manager = RecorderManager(config, tmp_path / "configs.yaml")
        manager._build_command = lambda path: [sys.executable, "-c", program, path]
        return manager
    return make


def test_stop_returns_as_soon_as_the_recorder_exits(fake_recorder):
    manager = fake_recorder("import signal,sys,time; print('opened the bag', flush=True);"
                            "signal.signal(signal.SIGINT, lambda *a: sys.exit(0)); time.sleep(60)")
    state = manager.start_recording(foreground=False)
    assert manager.is_recording()
    t = time.time()
    manager.stop_recording()
    assert time.time() - t < 3.0  # was 30 s: the exited child stayed a zombie
    assert not manager.is_recording()
    assert "opened the bag" in (Path(state.bag_path) / "recorder.log").read_text()


def test_recorder_that_dies_is_noticed(fake_recorder):
    manager = fake_recorder("import time; time.sleep(1)")
    manager.start_recording(foreground=False)
    time.sleep(1.5)
    assert not manager.is_recording()


def test_failed_start_says_why(fake_recorder):
    manager = fake_recorder("import sys; sys.exit('no such storage plugin')")
    with pytest.raises(RuntimeError, match="no such storage plugin"):
        manager.start_recording(foreground=False)


def test_pid_alive_sees_through_a_foreign_zombie():
    """`agi-logger record stop` is not the parent of the recorder it stops."""
    from agi_logger.system_monitor import pid_alive
    parent = subprocess.Popen([sys.executable, "-c", "import subprocess,time; p=subprocess.Popen(['true']);"
                               "print(p.pid, flush=True); time.sleep(30)"], stdout=subprocess.PIPE, text=True)
    try:
        child = int(parent.stdout.readline())
        time.sleep(0.5)
        assert pid_alive(parent.pid) and not pid_alive(child)
    finally:
        parent.kill()
        parent.communicate()
    assert not pid_alive(parent.pid)
