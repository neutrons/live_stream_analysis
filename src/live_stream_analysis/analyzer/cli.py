from __future__ import annotations

import argparse
import re

from .nexus import DEFAULT_NEXUS_PULSES_PER_CHUNK, NEXUS_REPLAY_ORDERS

_INSTRUMENT_NAME = re.compile(r"[A-Za-z0-9_-]{1,32}")


def _instrument_name(value: str) -> str:
    """An instrument name for events and the dashboard title, e.g. nomad or powgen."""
    if not _INSTRUMENT_NAME.fullmatch(value):
        raise argparse.ArgumentTypeError("must be 1-32 letters, digits, '-' or '_' (e.g. nomad, powgen)")
    return value


def _positive_int(text: str) -> int:
    value = int(text)
    if value <= 0:
        raise argparse.ArgumentTypeError(f"must be a positive integer, got {text}")
    return value


def add_intersect_listener_parser(subparsers: argparse._SubParsersAction) -> argparse.ArgumentParser:
    """Register the 'intersect-listen' subcommand and return its parser."""
    parser = subparsers.add_parser(
        "intersect-listen",
        help="Subscribe to INTERSECT events emitted by the analyzer service.",
        description="Listen for histogram and run-complete INTERSECT events using the configured broker.",
    )
    parser.set_defaults(_cmd="intersect-listen")
    parser.add_argument(
        "--intersect-config",
        metavar="FILE",
        required=True,
        help="YAML config file containing INTERSECT broker, data store, and hierarchy settings.",
    )
    return parser


def add_parser(subparsers: argparse._SubParsersAction) -> argparse.ArgumentParser:
    """Register the 'analyze' subcommand and return its parser."""
    parser = subparsers.add_parser(
        "analyze",
        help="Read and analyze ADARA packet streams.",
        description=(
            "Analyze an ADARA or NeXus data source.  "
            "Exactly one of --adara-file, --nexus-file, --adara-stream, or --zmq-histogram-stream must be provided."
        ),
    )
    parser.set_defaults(_cmd="analyze")

    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument(
        "--adara-file",
        metavar="FILE",
        help="Path to an ADARA binary file to analyze.",
    )
    source.add_argument(
        "--nexus-file",
        metavar="FILE",
        action="append",
        default=None,
        help="Path to an event NeXus HDF5 file to analyze. Repeat to combine multiple files.",
    )
    source.add_argument(
        "--adara-stream",
        nargs=2,
        metavar=("HOSTNAME", "PORT"),
        help="Hostname and port of a live ADARA stream (e.g. bl10-daq1 31415).",
    )
    source.add_argument(
        "--zmq-histogram-stream",
        metavar="ENDPOINT",
        help=(
            "ZeroMQ PUB endpoint publishing already-computed histograms as HistogramEventPayload JSON "
            "(e.g. tcp://localhost:5556), such as the FPGA host. Each one is relayed as the INTERSECT "
            "histogram_updated event; no ADARA events are read. Requires the 'zmq' extra."
        ),
    )
    parser.add_argument(
        "--nexus-replay-order",
        choices=NEXUS_REPLAY_ORDERS,
        default="time",
        help=(
            "Order to replay NeXus events in: 'time' follows the run pulse by pulse across every detector bank, "
            "as ADARA streams it; 'bank' reads one bank (one Q range) at a time (default: time)."
        ),
    )
    parser.add_argument(
        "--nexus-pulses-per-chunk",
        type=_positive_int,
        default=DEFAULT_NEXUS_PULSES_PER_CHUNK,
        help=(
            "Pulses read per NeXus chunk in time order; 60 is one second of beam, 1 matches ADARA pulse for pulse "
            f"(default: {DEFAULT_NEXUS_PULSES_PER_CHUNK})."
        ),
    )
    parser.add_argument(
        "--adara-stream-reconnect-delay",
        type=float,
        default=5.0,
        help="Seconds to wait before reconnecting after an ADARA live stream disconnect (default: 5.0).",
    )
    parser.add_argument(
        "--adara-stream-max-reconnects",
        type=int,
        default=-1,
        help="Maximum ADARA live stream reconnect attempts after disconnect; use -1 for unlimited (default: -1).",
    )

    parser.add_argument(
        "--instrument",
        type=_instrument_name,
        default=None,
        metavar="NAME",
        help=(
            "Instrument this analyzer watches (e.g. nomad, powgen). Named in run_completed events "
            "and the dashboard title; nothing assumes a particular instrument when unset."
        ),
    )
    parser.add_argument(
        "--enable-intersect",
        action="store_true",
        help="Enable INTERSECT event publishing for histogram updates and run completion.",
    )
    parser.add_argument(
        "--intersect-config",
        metavar="FILE",
        help="YAML config file containing INTERSECT broker, data store, and event settings.",
    )
    parser.add_argument(
        "--adara-file-delay-read",
        type=float,
        default=0.0,
        help="Delay reading an ADARA file source by N seconds after startup (default: 0).",
    )
    parser.add_argument(
        "--adara-file-delay-intersect",
        action="store_true",
        help="Wait for the INTERSECT start_adara_file_read operation before reading an ADARA file source.",
    )
    parser.add_argument(
        "--histogram-pixel-geometry-csv",
        metavar="FILE",
        help=(
            "Pixel geometry CSV from the preparer command. "
            "When provided, compute FPGA-style Q-bin histogram while reading ADARA events."
        ),
    )
    parser.add_argument(
        "--histogram-q-bin-size",
        type=float,
        default=0.02,
        help="Histogram bin width in Q units (default: 0.02).",
    )
    parser.add_argument(
        "--histogram-q-min",
        type=float,
        default=0.0,
        help="Expected Q lower bound used for bin scaling (default: 0.0).",
    )
    parser.add_argument(
        "--histogram-q-max",
        type=float,
        default=30.0,
        help="Expected Q upper bound used for bin scaling (default: 30.0).",
    )
    parser.add_argument(
        "--tof-tick-us",
        type=float,
        default=1.0,
        help=(
            "TOF tick size in microseconds used by ADARA events. "
            "Use 0.1 if CSV constants are unscaled; use 1.0 if CSV constants were pre-scaled by 10."
        ),
    )
    parser.add_argument(
        "--histogram-output-csv",
        metavar="FILE",
        help="Optional output CSV file with columns: Q value, I(Q), Error I(Q).",
    )
    parser.add_argument(
        "--histogram-snapshot-every",
        type=int,
        default=0,
        help=(
            "Optionally write the current corrected histogram CSV every N accepted events while processing. "
            "Useful for long-running live streams; disabled by default."
        ),
    )
    parser.add_argument(
        "--background-subtraction",
        metavar="FILE",
        help=(
            "Optional CSV with Q value, I(Q), Error I(Q) to subtract from the histogrammed signal. "
            "Proton charge (pC) and Duration (s) columns, as written by the preparer, scale it by its own exposure."
        ),
    )
    parser.add_argument(
        "--normalization",
        metavar="FILE",
        help=(
            "Optional CSV with Q value, I(Q), Error I(Q) used to normalize the histogrammed signal. "
            "Proton charge (pC) and Duration (s) columns, as written by the preparer, scale it by its own exposure."
        ),
    )
    parser.add_argument(
        "--normalize-by",
        choices=("proton-charge", "time", "none"),
        default="proton-charge",
        help=(
            "Normalize the histogrammed signal by integrated proton charge or accumulated run time, "
            "and background/normalization CSVs by their recorded totals (default: proton-charge). "
            "Counts are reported unscaled until the chosen quantity starts accumulating, and when "
            "the source reports neither. Use 'none' for raw counts."
        ),
    )
    parser.add_argument(
        "--statistics-output-csv",
        metavar="FILE",
        help=(
            "Optional output CSV recording the decay of mean sigma/I(Q) against elapsed time and "
            "proton charge, for downstream forecasting of time-to-target-error."
        ),
    )
    parser.add_argument(
        "--statistics-map-output-csv",
        metavar="FILE",
        help=(
            "Optional output CSV with the 2D sigma/I(Q) map: one row per sample, one column per Q "
            "in the statistics window, prefixed by elapsed time and proton charge."
        ),
    )
    parser.add_argument(
        "--statistics-q-min",
        type=float,
        help="Lower Q bound for the mean sigma/I(Q) statistic (default: all populated bins).",
    )
    parser.add_argument(
        "--statistics-q-max",
        type=float,
        help="Upper Q bound for the mean sigma/I(Q) statistic (default: all populated bins).",
    )
    parser.add_argument(
        "--statistics-sample-interval-seconds",
        type=float,
        default=1.0,
        help="Minimum accumulated run time between error-decay samples (default: 1.0).",
    )
    parser.add_argument(
        "--statistics-x-axis",
        choices=("time", "proton-charge"),
        default="proton-charge",
        help=(
            "Independent variable for the desktop error-decay panel (default: proton-charge). "
            "The browser live plot can toggle between both without restarting."
        ),
    )
    parser.add_argument(
        "--sample-coherent-scatter-length",
        type=float,
        help=(
            "Optional average coherent scattering length for the sample in fm. "
            "When provided with --sample-total-scatter-length-squared, "
            "convert corrected intensity to Mantid-style S(Q)."
        ),
    )
    parser.add_argument(
        "--sample-total-scatter-length-squared",
        type=float,
        help=(
            "Optional average total scattering length squared for the sample in fm^2. "
            "Used with --sample-coherent-scatter-length to convert corrected intensity to Mantid-style S(Q)."
        ),
    )
    parser.add_argument(
        "--live-plot-mode",
        choices=("desktop", "browser"),
        help=(
            "Show a live-updating histogram while processing. "
            "Use 'desktop' for an interactive matplotlib window or 'browser' for a local web UI."
        ),
    )
    parser.add_argument(
        "--live-plot-refresh-every",
        type=int,
        default=1,
        help="Refresh the live plot every N ADARA packets or NeXus chunks (default: 1).",
    )
    parser.add_argument(
        "--live-plot-host",
        default="127.0.0.1",
        help="Host interface for browser live plot mode (default: 127.0.0.1).",
    )
    parser.add_argument(
        "--live-plot-port",
        type=int,
        default=8000,
        help="Port for browser live plot mode (default: 8000).",
    )
    parser.add_argument(
        "--live-plot-no-open-browser",
        action="store_true",
        help="Do not automatically open the browser when using browser live plot mode.",
    )
    parser.add_argument(
        "--live-plot-keep-open",
        action="store_true",
        help="Keep the browser live plot server running after processing completes until interrupted.",
    )
    parser.add_argument(
        "--log-level",
        default="INFO",
        help="Logging level for analyzer setup and progress messages (default: INFO).",
    )
    parser.add_argument(
        "--event-log-interval",
        type=int,
        default=100_000,
        help="Log histogramming progress every N accepted events (default: 100000).",
    )

    return parser
