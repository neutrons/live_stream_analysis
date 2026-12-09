"""Receiving HistogramEventPayload messages over ZeroMQ and relaying them to INTERSECT.

A remote producer (e.g. the FPGA host) publishes each histogram as the JSON of a
HistogramEventPayload. `analyze --zmq-histogram-stream ENDPOINT` subscribes to it and
re-emits every message as the `histogram_updated` INTERSECT event, in place of
histogramming ADARA events itself.
"""

from __future__ import annotations

import logging
from pathlib import Path

import pytest

zmq = pytest.importorskip("zmq")

from live_stream_analysis.intersect import zmq_subscriber  # noqa: E402
from live_stream_analysis.intersect.data_models import HistogramEventPayload  # noqa: E402
from live_stream_analysis.intersect.zmq_subscriber import (  # noqa: E402
    ZmqHistogramSubscriber,
    parse_histogram_message,
    relay_zmq_histograms,
)
from live_stream_analysis.main import build_parser, main  # noqa: E402


def _payload(**overrides) -> HistogramEventPayload:
    values = {
        "q": [0.01, 0.03],
        "intensity": [10.0, 20.0],
        "error": [1.0, 2.0],
        "elapsed_seconds": 1.5,
        "proton_charge_pc": 100.0,
    }
    values.update(overrides)
    return HistogramEventPayload(**values)


class RecordingPublisher:
    """Stands in for the INTERSECT EventPublisher, remembering what it was asked to publish."""

    def __init__(self) -> None:
        self.events: list[tuple[str, HistogramEventPayload]] = []
        self.closed = False

    def publish_event(self, event_name: str, payload) -> None:
        self.events.append((event_name, payload))

    def close(self) -> None:
        self.closed = True


class FakeSubscriber:
    """Returns queued results from receive(); raises KeyboardInterrupt once they run out."""

    def __init__(self, results: list[HistogramEventPayload | None]) -> None:
        self.results = list(results)
        self.closed = False

    def receive(self, timeout_ms: int = 1000) -> HistogramEventPayload | None:
        _ = timeout_ms
        if not self.results:
            raise KeyboardInterrupt
        return self.results.pop(0)

    def close(self) -> None:
        self.closed = True


# ---------------------------------------------------------------------------
# Message parsing
# ---------------------------------------------------------------------------


def test_parse_histogram_message_round_trips_the_pydantic_json():
    message = _payload().model_dump_json().encode("utf-8")

    assert parse_histogram_message(message) == _payload()


def test_parse_histogram_message_rejects_fields_the_model_does_not_define():
    # HistogramEventPayload forbids extra fields, so a producer whose copy of the model has
    # drifted fails loudly here instead of silently losing data.
    with pytest.raises(ValueError):
        parse_histogram_message(b'{"q": [], "intensity": [], "error": [], "unexpected": 1}')


# ---------------------------------------------------------------------------
# Relay loop
# ---------------------------------------------------------------------------


def test_relay_publishes_each_payload_as_the_configured_histogram_event():
    subscriber = FakeSubscriber([_payload(), None, _payload(elapsed_seconds=2.5)])
    publisher = RecordingPublisher()

    relayed = relay_zmq_histograms(subscriber, publisher, "histogram.updated", max_messages=2)

    assert relayed == 2
    assert publisher.events == [
        ("histogram.updated", _payload()),
        ("histogram.updated", _payload(elapsed_seconds=2.5)),
    ]


def test_relay_skips_receive_timeouts_without_publishing():
    subscriber = FakeSubscriber([None, None, _payload()])
    publisher = RecordingPublisher()

    relayed = relay_zmq_histograms(subscriber, publisher, "histogram.updated", max_messages=1)

    assert relayed == 1
    assert len(publisher.events) == 1


# ---------------------------------------------------------------------------
# Real ZeroMQ sockets
# ---------------------------------------------------------------------------


@pytest.fixture
def zmq_publisher():
    """A PUB socket bound to a free local port, as the FPGA host publishes histograms."""
    socket = zmq.Context.instance().socket(zmq.PUB)
    port = socket.bind_to_random_port("tcp://127.0.0.1")
    yield socket, f"tcp://127.0.0.1:{port}"
    socket.close(linger=0)


def _send_until_received(publisher_socket, subscriber: ZmqHistogramSubscriber, message: str):
    # PUB drops messages until the subscriber has finished connecting ("slow joiner"), so
    # keep sending until one arrives.
    for _ in range(50):
        publisher_socket.send_string(message)
        received = subscriber.receive(timeout_ms=100)
        if received is not None:
            return received
    raise AssertionError("subscriber never received a message")


def test_subscriber_receives_a_payload_from_a_zmq_publisher(zmq_publisher):
    publisher_socket, endpoint = zmq_publisher
    subscriber = ZmqHistogramSubscriber(endpoint)
    try:
        received = _send_until_received(publisher_socket, subscriber, _payload().model_dump_json())
    finally:
        subscriber.close()

    assert received == _payload()


def test_subscriber_returns_none_when_nothing_arrives_before_the_timeout(zmq_publisher):
    _, endpoint = zmq_publisher
    subscriber = ZmqHistogramSubscriber(endpoint)
    try:
        assert subscriber.receive(timeout_ms=10) is None
    finally:
        subscriber.close()


def test_subscriber_logs_and_skips_a_malformed_message(zmq_publisher, caplog):
    publisher_socket, endpoint = zmq_publisher
    subscriber = ZmqHistogramSubscriber(endpoint)
    try:
        _send_until_received(publisher_socket, subscriber, _payload().model_dump_json())
        publisher_socket.send_string("not json")
        publisher_socket.send_string(_payload(elapsed_seconds=9.0).model_dump_json())

        with caplog.at_level(logging.WARNING):
            skipped = subscriber.receive(timeout_ms=1000)
        received = subscriber.receive(timeout_ms=1000)
    finally:
        subscriber.close()

    assert skipped is None
    assert "Skipping malformed histogram message" in caplog.text
    assert received == _payload(elapsed_seconds=9.0)


# ---------------------------------------------------------------------------
# `analyze --zmq-histogram-stream`
# ---------------------------------------------------------------------------


def test_analyze_accepts_a_zmq_histogram_stream_as_its_source():
    args = build_parser().parse_args(["analyze", "--zmq-histogram-stream", "tcp://localhost:5556"])

    assert args.zmq_histogram_stream == "tcp://localhost:5556"


def test_zmq_histogram_stream_cannot_be_combined_with_another_source(tmp_path: Path):
    with pytest.raises(SystemExit):
        build_parser().parse_args(
            [
                "analyze",
                "--zmq-histogram-stream",
                "tcp://localhost:5556",
                "--adara-file",
                str(tmp_path / "sample.adara"),
            ]
        )


def test_analyze_with_zmq_histogram_stream_runs_the_relay(monkeypatch):
    received_args = []

    def fake_run(args):
        received_args.append(args)
        return 0

    monkeypatch.setattr(zmq_subscriber, "run_zmq_histogram_relay", fake_run)

    assert main(["analyze", "--zmq-histogram-stream", "tcp://localhost:5556"]) == 0
    assert received_args[0].zmq_histogram_stream == "tcp://localhost:5556"


def _write_intersect_config(tmp_path: Path) -> Path:
    config_path = tmp_path / "intersect.yaml"
    config_path.write_text(
        "events:\n"
        "  histogram: histogram.updated\n"
        "  run_complete: run.completed\n"
        "broker:\n"
        "  username: guest\n"
        "  password: guest\n",
        encoding="utf-8",
    )
    return config_path


def test_relay_publishes_to_intersect_until_interrupted(monkeypatch, tmp_path: Path):
    subscriber = FakeSubscriber([_payload(), _payload(elapsed_seconds=2.0)])
    publisher = RecordingPublisher()
    created_with = []

    def fake_create_event_publisher(config):
        created_with.append(config)
        return publisher

    monkeypatch.setattr(zmq_subscriber, "ZmqHistogramSubscriber", lambda _endpoint: subscriber)
    monkeypatch.setattr(zmq_subscriber, "create_event_publisher", fake_create_event_publisher)

    exit_code = main(
        [
            "analyze",
            "--zmq-histogram-stream",
            "tcp://localhost:5556",
            "--enable-intersect",
            "--intersect-config",
            str(_write_intersect_config(tmp_path)),
        ]
    )

    assert exit_code == 0
    assert created_with[0].histogram_event_name == "histogram.updated"
    assert publisher.events == [
        ("histogram.updated", _payload()),
        ("histogram.updated", _payload(elapsed_seconds=2.0)),
    ]
    assert publisher.closed
    assert subscriber.closed


def test_relay_without_intersect_still_receives_and_logs(monkeypatch, capsys):
    subscriber = FakeSubscriber([_payload()])
    monkeypatch.setattr(zmq_subscriber, "ZmqHistogramSubscriber", lambda _endpoint: subscriber)

    exit_code = main(["analyze", "--zmq-histogram-stream", "tcp://localhost:5556"])

    # The analyzer configures logging itself (replacing pytest's caplog handler), so read stderr.
    assert exit_code == 0
    assert "Relayed histogram" in capsys.readouterr().err
    assert subscriber.closed
