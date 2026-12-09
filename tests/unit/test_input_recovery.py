from types import SimpleNamespace

from data_collect_dag.input_recovery import InputClocks, expired_windows, lagging_inputs


SYNC = {"reference_key": "camera", "wait_timeout_ms": 400, "max_main_gap_ms": 150,
        "rules": {"lidar": {"reference_key": "camera", "min_offset_ms": -50, "max_offset_ms": 50},
                  "corner": {"reference_key": "lidar", "min_offset_ms": -20, "max_offset_ms": 20}}}


def frame(milliseconds):
    return SimpleNamespace(meta=SimpleNamespace(source_timestamp_ns=int(milliseconds*1e6)))


def detect(clocks, snapshot=None, now=1.0):
    return lagging_inputs(clocks, snapshot or {}, SYNC, "speed", "pose", 500, now)


def test_topics_join_one_clock_epoch_without_repeated_global_reset():
    clocks = InputClocks()
    for key in ("camera", "lidar", "speed", "pose"):
        assert clocks.update(key, 200, 0) == (False, True)
    assert clocks.update("speed", 100, 1) == (True, True)
    assert clocks.update("camera", 210, 1) == (False, False)
    for key in ("pose", "camera", "lidar"):
        assert clocks.update(key, 100, 1) == (False, True)
    assert clocks.epoch == 1
    assert clocks.heads["speed"].timestamp_ns == 100
    assert clocks.update("camera", 50, 2) == (True, True)


def test_reconnect_does_not_wait_for_a_rollback_on_new_connection():
    clocks = InputClocks()
    clocks.update("camera", 200, 0)
    clocks.update("speed", 200, 0)
    clocks.update("speed", 100, 1)
    clocks.reconnect(["camera"])
    assert clocks.heads["camera"].timestamp_ns is None
    assert clocks.update("camera", 90, 2) == (False, True)
    assert clocks.epoch == 1


def test_expiry_requires_history_strictly_beyond_inclusive_window():
    selected = {"camera": frame(100), "lidar": frame(150)}
    assert expired_windows({"lidar": [frame(150)], "corner": [frame(170)]}, selected, SYNC) == []
    assert expired_windows({"lidar": [frame(151)], "corner": [frame(171)]}, selected, SYNC) == ["lidar", "corner"]
    assert expired_windows({}, selected, SYNC) == []
    assert expired_windows({"corner": [frame(500)]}, {"camera": frame(100)}, SYNC) == []


def test_lag_detection_uses_latest_heads_and_cumulative_bounds():
    clocks = InputClocks()
    for key, ms in (("camera", 100), ("lidar", 50), ("corner", 30), ("speed", 100)):
        clocks.update(key, int(ms*1e6), 1)
    assert detect(clocks)[0] == set()
    clocks.update("camera", int(200*1e6), 1)
    assert detect(clocks)[0] == {"lidar", "corner"}
    clocks.update("lidar", int(200*1e6), 1)
    clocks.update("corner", int(200*1e6), 1)
    assert detect(clocks)[0] == set()
    topics, details = detect(clocks, {"lidar": [frame(300)]})
    assert topics == {"camera"}
    assert details["reason"] == "reference_history_expired"


def test_missing_or_stale_streams_do_not_prove_transport_backlog():
    clocks = InputClocks()
    clocks.update("lidar", 0, 0)
    clocks.update("camera", 1000_000_000, 1)
    assert detect(clocks)[0] == set()
    assert detect(clocks, now=3)[0] == set()


def test_delayed_first_reference_from_previous_loop_is_identified_by_control_streams():
    clocks = InputClocks()
    for key, ms in (("camera", 30000), ("speed", 1000), ("pose", 1010)):
        clocks.update(key, int(ms*1e6), 1)
    topics, details = detect(clocks)
    assert topics == {"camera"}
    assert details["reason"] == "reference_ahead_of_control_clock"


def test_fresh_stream_waiting_for_epoch_change_can_be_reconnected():
    clocks = InputClocks()
    clocks.update("camera", 100, 0)
    clocks.update("speed", 100, 0)
    clocks.update("speed", 50, 1)
    clocks.update("camera", 110, 1)
    topics, details = detect(clocks)
    assert topics == {"camera"}
    assert details["reason"] == "epoch_unaligned"


def test_lag_detection_without_speed_still_recovers_media_and_epochs():
    clocks = InputClocks()
    for key, ms in (('camera', 100), ('lidar', 100), ('corner', 100), ('pose', 100)):
        clocks.update(key, int(ms*1e6), 1)
    assert lagging_inputs(clocks, {}, SYNC, None, 'pose', 500, 1)[0] == set()
    clocks.update('camera', 200_000_000, 1)
    assert lagging_inputs(clocks, {}, SYNC, None, 'pose', 500, 1)[0] == {'lidar', 'corner'}
    clocks.update('pose', 50_000_000, 1)
    assert lagging_inputs(clocks, {}, SYNC, None, 'pose', 500, 1)[0] == {'camera', 'lidar', 'corner'}
