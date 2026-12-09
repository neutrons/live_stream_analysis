"""Relay histograms received over ZeroMQ to the INTERSECT ``histogram_updated`` event.

Used by ``analyze --zmq-histogram-stream ENDPOINT``. Instead of reading ADARA and
histogramming events on the CPU, a remote producer (for example the FPGA host in
host-to-fpga-to-host) has already computed the histogram. It publishes each one on a
ZeroMQ PUB socket as a single message: the JSON of a ``HistogramEventPayload``.

    producer (PUB, bind)  --JSON-->  ZmqHistogramSubscriber (SUB, connect)
                                      --> relay_zmq_histograms
                                      --> EventPublisher --> INTERSECT histogram_updated

Requires the optional ``zmq`` extra: ``pip install live_stream_analysis[zmq]``.
"""

from __future__ import annotations

import argparse
import logging

import zmq
from pydantic import ValidationError

from .config import load_intersect_config
from .data_models import HistogramEventPayload
from .service import EventPublisher, NullEventPublisher, create_event_publisher

LOGGER = logging.getLogger(__name__)

# Event name used when INTERSECT is disabled and there is no config to read it from.
DEFAULT_HISTOGRAM_EVENT_NAME = "histogram_updated"


def parse_histogram_message(message: bytes) -> HistogramEventPayload:
    """Validate one ZeroMQ message as a HistogramEventPayload; raises ValueError if it is not one."""
    return HistogramEventPayload.model_validate_json(message)


class ZmqHistogramSubscriber:
    """Subscribe to every message a ZeroMQ PUB socket at ``endpoint`` sends."""

    def __init__(self, endpoint: str) -> None:
        self.endpoint = endpoint
        self._context = zmq.Context()
        self._socket = self._context.socket(zmq.SUB)
        self._socket.setsockopt(zmq.LINGER, 0)
        self._socket.setsockopt_string(zmq.SUBSCRIBE, "")  # "" = all messages
        self._socket.connect(endpoint)

    def receive(self, timeout_ms: int = 1000) -> HistogramEventPayload | None:
        """Wait up to ``timeout_ms`` for the next histogram.

        Returns None if nothing arrived in time, or if what arrived was not a valid
        HistogramEventPayload (that message is logged and dropped, so one bad message
        does not stop the relay).
        """
        if not self._socket.poll(timeout_ms, zmq.POLLIN):
            return None
        message = self._socket.recv()
        try:
            return parse_histogram_message(message)
        except ValidationError as exc:
            LOGGER.warning("Skipping malformed histogram message from %s: %s", self.endpoint, exc)
            return None

    def close(self) -> None:
        self._socket.close(linger=0)
        self._context.term()


def relay_zmq_histograms(
    subscriber,
    publisher: EventPublisher,
    histogram_event_name: str,
    *,
    max_messages: int | None = None,
) -> int:
    """Publish every histogram the subscriber receives; return how many were relayed.

    Runs until ``max_messages`` have been relayed, or forever when it is None (stop it with
    Ctrl-C, i.e. KeyboardInterrupt).
    """
    relayed = 0
    while max_messages is None or relayed < max_messages:
        payload = subscriber.receive()
        if payload is None:
            continue
        publisher.publish_event(histogram_event_name, payload)
        relayed += 1
        LOGGER.info(
            "Relayed histogram #%d: bins=%d total_intensity=%.6g elapsed_seconds=%s proton_charge_pc=%s",
            relayed,
            len(payload.intensity),
            sum(payload.intensity),
            payload.elapsed_seconds,
            payload.proton_charge_pc,
        )
    return relayed


def run_zmq_histogram_relay(args: argparse.Namespace) -> int:
    """Entry point for ``analyze --zmq-histogram-stream``. Returns the process exit code."""
    if args.enable_intersect:
        config = load_intersect_config(args.intersect_config)
        publisher = create_event_publisher(config)
        event_name = config.histogram_event_name
    else:
        LOGGER.info("INTERSECT is disabled (no --enable-intersect): received histograms are only logged")
        publisher = NullEventPublisher()
        event_name = DEFAULT_HISTOGRAM_EVENT_NAME

    LOGGER.info("Subscribing to ZeroMQ histograms at %s", args.zmq_histogram_stream)
    subscriber = ZmqHistogramSubscriber(args.zmq_histogram_stream)
    try:
        relay_zmq_histograms(subscriber, publisher, event_name)
    except KeyboardInterrupt:
        LOGGER.info("Stopping ZeroMQ histogram relay")
    finally:
        subscriber.close()
        publisher.close()
    return 0
