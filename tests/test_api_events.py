"""EventBus: seq numbering, ring bound/gap, topic filters, rate limits, waiting."""
import threading
import time

from glados_pycromanager.api.events import EventBus, matches, parse_topics, publish


def test_publish_assigns_increasing_seq_and_since_filters():
    bus = EventBus()
    assert bus.publish("mda", "started") == 1
    assert bus.publish("frame", "live", {"counter": 1}) == 2
    assert bus.publish("mda", "finished", {"success": True}) == 3
    events, gap, upto = bus.since(0)
    assert [e["seq"] for e in events] == [1, 2, 3] and not gap and upto == 3
    events, _, _ = bus.since(1, ["mda"])
    assert [e["type"] for e in events] == ["finished"]


def test_topic_matching_rules():
    ev = {"topic": "recipe", "type": "node"}
    assert matches(ev, None) and matches(ev, ["*"])
    assert matches(ev, ["recipe"]) and matches(ev, ["recipe.node"])
    assert not matches(ev, ["recipe.run_finished"]) and not matches(ev, ["rec"])
    assert parse_topics("a, b,,") == ["a", "b"] and parse_topics("") is None


def test_ring_bound_reports_a_gap():
    bus = EventBus(maxlen=5)
    for i in range(12):
        bus.publish("x", "y", {"i": i})
    events, gap, upto = bus.since(2)
    assert gap and len(events) == 5 and upto == 12
    _, gap, _ = bus.since(7)
    assert not gap


def test_resume_seq_skips_filtered_events_so_they_never_read_as_a_gap():
    bus = EventBus(maxlen=3)
    seq = 0
    for _ in range(10):
        bus.publish("frame", "live")
        events, gap, seq = bus.since(seq, ["mda"])
        assert not events and not gap


def test_rate_limit_per_key():
    bus = EventBus(rate_limits_hz={"frame": 10.0, "rt.result": 1000.0})
    assert bus.publish("frame", "live") is not None
    assert bus.publish("frame", "live") is None  # within 100 ms
    assert bus.publish("frame", "mda") is not None  # a different type is its own key
    assert bus.publish("rt", "result", rate_key="A") is not None
    assert bus.publish("rt", "result", rate_key="B") is not None
    assert bus.dropped_by_rate_limit == 1


def test_wait_since_wakes_on_a_matching_event_from_another_thread():
    bus = EventBus()
    threading.Timer(0.1, lambda: bus.publish("frame", "live")).start()
    threading.Timer(0.2, lambda: bus.publish("mda", "finished")).start()
    t0 = time.monotonic()
    events, gap, upto = bus.wait_since(0, 5.0, ["mda.finished"])
    assert [e["type"] for e in events] == ["finished"] and upto == 2
    assert time.monotonic() - t0 < 2.0


def test_wait_since_times_out_empty():
    bus = EventBus()
    t0 = time.monotonic()
    events, gap, upto = bus.wait_since(0, 0.2)
    assert events == [] and not gap and upto == 0
    assert 0.15 < time.monotonic() - t0 < 2.0


def test_module_publish_is_a_noop_without_a_bus():
    class SD:
        api_events = None

    publish(SD(), "x", "y", a=1)  # must not raise
    sd = SD()
    sd.api_events = EventBus()
    publish(sd, "x", "y", a=1)
    assert sd.api_events.since(0)[0][0]["data"] == {"a": 1}
