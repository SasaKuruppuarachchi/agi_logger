from agi_logger.data_health import TopicTiming, evaluate, is_required, topic_specs, verdict

SPEC = dict(topic="/odom", min_hz=50, max_gap_s=0.5, required=True)


def feed(stamps, offset=0.0, spec=SPEC):
    t = TopicTiming(spec)
    for s in stamps:
        t.add(s, offset)
    return t


def stats_for(timing, now, written=0, **extra):
    st = dict(written=written, dropped=0, overflow=0, timing=timing.snapshot(now, 0.0))
    st.update(extra)
    return dict(final=True, started=100.0, topics={"/odom": st})


def steady(t0, t1, hz=100):
    return [t0 + i / hz for i in range(int((t1 - t0) * hz))]


def test_steady_topic_is_good():
    t = feed(steady(100, 130))
    v = verdict(evaluate("flight", [SPEC], stats_for(t, 130.0, written=600), [], {"/odom": 600}))
    assert v == dict(status="good", problems=[])
    assert abs(t.snapshot(130.0, 0.0)["hz"] - 100) < 0.5


def test_gap_is_reported_once_with_its_time():
    t = feed(steady(100, 110) + steady(111.2, 120))
    p = evaluate("flight", [SPEC], stats_for(t, 120.0), [])
    assert [x["severity"] for x in p] == ["bad"] and "longest 1.2" in p[0]["text"]
    assert abs(p[0]["start"] - 109.99) < 1e-6


def test_topic_that_dies_in_flight_counts_until_the_end():
    p = evaluate("flight", [SPEC], stats_for(feed(steady(100, 110)), 125.0), [])
    assert "silent until the end" in p[0]["text"] and "15.0" in p[0]["text"]


def test_low_rate():
    p = evaluate("flight", [SPEC], stats_for(feed(steady(100, 130, hz=20)), 130.0), [])
    assert len(p) == 1 and "rate down to 20 Hz" in p[0]["text"]


def test_clock_step_is_not_a_gap():
    t = TopicTiming(SPEC)
    for s in steady(100, 110):
        t.add(s, 5.0)
    for s in steady(110, 120):
        t.add(s + 1000.0, 1005.0)   # the wall clock jumped, the publisher did not pause
    for s in steady(120, 130):
        t.add(s - 50.0, -45.0)      # and back
    snap = t.snapshot(80.0, -45.0)
    assert snap["n_violations"] == 0 and snap["worst_gap_s"] < 0.05


def test_missing_topic_optional_required_and_by_process():
    empty = dict(final=True, started=100.0, topics={})
    assert evaluate("f", [dict(SPEC, required=False)], empty, []) == []
    assert evaluate("f", [SPEC], empty, [])[0]["text"] == "never received"
    by_proc = dict(SPEC, required="*/agiptive_liom *")
    assert evaluate("f", [by_proc], empty, ["/x/agipix_tf_node -a"]) == []
    assert evaluate("f", [by_proc], empty, ["/x/agiptive_liom --ros-args"])[0]["severity"] == "bad"
    assert is_required(dict(topic="/a"), []) is False


def test_optional_topic_only_warns():
    t = feed(steady(100, 110) + steady(112, 120))
    v = verdict(evaluate("f", [dict(SPEC, required=False)], stats_for(t, 120.0), []))
    assert v["status"] == "warning"


def test_lost_messages_and_unfinished_recorder_are_bad():
    t = feed(steady(100, 130))
    texts = [p["text"] for p in evaluate("f", [SPEC], stats_for(t, 130.0, written=600, overflow=1, dropped=3), [], {"/odom": 590})]
    assert any("fell behind" in x for x in texts) and any("dropped 3" in x for x in texts) and any("590 of 600" in x for x in texts)
    st = stats_for(t, 130.0, written=600)
    st["final"] = False
    p = evaluate("f", [SPEC], st, [], {"/odom": 0})
    assert len(p) == 1 and "did not finish" in p[0]["text"]
    assert evaluate("f", [SPEC], {}, [])[0]["severity"] == "bad"


def test_old_statistics_are_not_judged():
    old = dict(final=True, topics={"/odom": dict(written=5, throttled=0, dropped=0)})
    assert evaluate("f", [SPEC], old, [], {"/odom": 5}) == []


def test_shipped_rules_parse():
    from agi_logger.config import load_raw_config
    for profile in load_raw_config()["agi_logger"]["flight_session"]["profiles"].values():
        for spec in topic_specs(profile, "drone7"):
            TopicTiming(spec)
            assert "{ns}" not in spec["topic"]
