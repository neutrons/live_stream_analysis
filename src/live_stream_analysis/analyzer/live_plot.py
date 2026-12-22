from __future__ import annotations

import argparse
import html
import json
import logging
import math
import socketserver
import sys
import threading
import time
import webbrowser
from collections.abc import Callable
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Protocol
from urllib.parse import parse_qs, urlparse

import matplotlib
import matplotlib.pyplot as plt
import numpy as np
from matplotlib import colors
from matplotlib.collections import LineCollection
from matplotlib.widgets import Button

from ..statistics import StatisticsSnapshot
from .histogram import CORRECTION_KINDS, bin_centre_q_values, compute_relative_uncertainty, counting_variance

logger = logging.getLogger(__name__)


STATISTICS_X_AXIS_LABELS = {
    "time": "Elapsed time (s)",
    "proton-charge": "Proton charge (pC)",
}


class HistogramPlotter(Protocol):
    def update(
        self,
        intensity: list[float],
        error: list[float],
        relative_uncertainty: list[float],
        statistics: StatisticsSnapshot | None = None,
    ) -> None: ...

    def correction_replaced(self, kind: str, source: str, message: str) -> None: ...

    def wait_until_closed(self) -> None: ...

    def close(self) -> None: ...


# Takes the correction kind ("background" or "normalization"), the uploaded CSV text and its
# file name, applies it or raises ValueError, and returns a one-line summary for the page.
CorrectionHandler = Callable[[str, str, str], str]


class _BrowserPlotState:
    def __init__(
        self,
        q_values: list[float],
        correction_sources: dict[str, str | None] | None = None,
        uploads_enabled: bool = False,
    ):
        self._lock = threading.Lock()
        sources = correction_sources or {}
        self._corrections: dict[str, dict[str, object]] = {
            kind: {"source": sources.get(kind), "uploads_enabled": uploads_enabled, "message": None, "updated_at": None}
            for kind in CORRECTION_KINDS
        }
        self._statistics = StatisticsSnapshot([], [], [])
        self._map_version = 0
        self._map_cache: dict[str, tuple[int, dict[str, object]]] = {}
        self._payload = {
            "q_values": q_values,
            "intensity": [0.0] * len(q_values),
            "error": [0.0] * len(q_values),
            "relative_uncertainty": [None] * len(q_values),
            "statistics": StatisticsSnapshot([], [], []).as_payload(),
            "status": {
                "update_count": 0,
                "nonzero_bins": 0,
                "total_counts": 0.0,
                "max_intensity": 0.0,
                "mean_relative_uncertainty": 0.0,
                "elapsed_seconds": 0.0,
                "proton_charge_pc": 0.0,
            },
            "closed": False,
        }

    def snapshot(self) -> dict[str, object]:
        with self._lock:
            return {**self._payload, **{kind: dict(state) for kind, state in self._corrections.items()}}

    def correction_replaced(self, kind: str, source: str, message: str) -> None:
        with self._lock:
            self._corrections[kind] = {
                **self._corrections[kind],
                "source": source,
                "message": message,
                "updated_at": time.strftime("%Y-%m-%d %H:%M:%S"),
            }

    def statistics_map(self, axis: str) -> dict[str, object]:
        """Build the 2D map on demand, cached until the next update.

        The map is an order of magnitude larger than the rest of the state, and the page only
        needs it while the 2D view is selected, so it is served from its own endpoint instead
        of riding along on every poll.
        """
        with self._lock:
            snapshot = self._statistics
            cached = self._map_cache.get(axis)
            version = self._map_version
        if cached is not None and cached[0] == version:
            return cached[1]

        payload = snapshot.build_map(axis).as_payload()
        with self._lock:
            self._map_cache[axis] = (version, payload)
        return payload

    def update(
        self,
        intensity: list[float],
        error: list[float],
        relative_uncertainty: list[float],
        statistics: StatisticsSnapshot | None = None,
    ) -> None:
        nonzero_bins = sum(1 for value in intensity if value != 0.0)
        total_counts = float(sum(intensity))
        max_intensity = max(intensity, default=0.0)
        nonzero_relative_uncertainty = [value for value in relative_uncertainty if value != 0.0]
        mean_relative_uncertainty = (
            sum(nonzero_relative_uncertainty) / len(nonzero_relative_uncertainty)
            if nonzero_relative_uncertainty
            else 0.0
        )
        with self._lock:
            if statistics is not None:
                self._statistics = statistics
                self._map_version += 1
            statistics_payload = statistics.as_payload() if statistics is not None else self._payload["statistics"]
            self._payload = {
                "q_values": self._payload["q_values"],
                "intensity": intensity,
                "error": error,
                # None, not 0.0, where sigma/I is undefined, so the page leaves a gap there
                # instead of drawing an empty bin as a perfectly known one.
                "relative_uncertainty": [value if value != 0.0 else None for value in relative_uncertainty],
                "statistics": statistics_payload,
                "status": {
                    "update_count": int(self._payload["status"]["update_count"]) + 1,
                    "nonzero_bins": nonzero_bins,
                    "total_counts": total_counts,
                    "max_intensity": max_intensity,
                    "mean_relative_uncertainty": mean_relative_uncertainty,
                    "elapsed_seconds": statistics_payload["elapsed_seconds"][-1]
                    if statistics_payload["elapsed_seconds"]
                    else 0.0,
                    "proton_charge_pc": statistics_payload["proton_charge_pc"][-1]
                    if statistics_payload["proton_charge_pc"]
                    else 0.0,
                },
                "closed": False,
            }

    def close(self) -> None:
        with self._lock:
            self._payload["closed"] = True


class _BrowserPlotRequestHandler(BaseHTTPRequestHandler):
    server: "_BrowserPlotServer"

    def _write_response(self, body: bytes, content_type: str) -> None:
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        if content_type == "application/json":
            self.send_header("Cache-Control", "no-store")
        self.end_headers()
        try:
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError, socketserver.socket.error):
            logger.debug("Browser live plot client disconnected before response completed")

    def do_GET(self) -> None:  # noqa: N802
        parsed = urlparse(self.path)
        if parsed.path == "/":
            body = self.server.html.encode("utf-8")
            self._write_response(body, "text/html; charset=utf-8")
            return

        if parsed.path == "/state":
            body = json.dumps(self.server.state.snapshot()).encode("utf-8")
            self._write_response(body, "application/json")
            return

        if parsed.path == "/statistics-map":
            axis = parse_qs(parsed.query).get("axis", ["proton-charge"])[0]
            if axis not in STATISTICS_X_AXIS_LABELS:
                self.send_error(HTTPStatus.BAD_REQUEST, "axis must be time or proton-charge")
                return
            body = json.dumps(self.server.state.statistics_map(axis)).encode("utf-8")
            self._write_response(body, "application/json")
            return

        self.send_error(HTTPStatus.NOT_FOUND)

    def _write_json(self, status: HTTPStatus, payload: dict[str, object]) -> None:
        body = json.dumps(payload).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self) -> None:  # noqa: N802
        parsed = urlparse(self.path)
        kind = parsed.path.lstrip("/")
        handler = self.server.correction_handler
        if kind not in CORRECTION_KINDS or handler is None:
            self.send_error(HTTPStatus.NOT_FOUND)
            return

        length = int(self.headers.get("Content-Length") or 0)
        if length > BrowserHistogramPlotter.MAX_UPLOAD_BYTES:
            # Drained rather than left unread: closing on unread data resets the connection,
            # and the browser then reports a network error instead of this message.
            remaining = length
            while remaining > 0:
                chunk = self.rfile.read(min(remaining, 65536))
                if not chunk:
                    break
                remaining -= len(chunk)
            self._write_json(
                HTTPStatus.REQUEST_ENTITY_TOO_LARGE,
                {"error": f"{kind.capitalize()} CSV is larger than {BrowserHistogramPlotter.MAX_UPLOAD_BYTES} bytes"},
            )
            return

        source = parse_qs(parsed.query).get("name", [f"uploaded {kind}"])[0]
        try:
            csv_text = self.rfile.read(length).decode("utf-8-sig")
            message = handler(kind, csv_text, source)
        except (UnicodeDecodeError, ValueError) as exc:
            logger.warning("Rejected %s CSV %r uploaded to the live plot: %s", kind, source, exc)
            self._write_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
            return

        self._write_json(HTTPStatus.OK, {"status": "updated", "kind": kind, "source": source, "message": message})

    def log_message(self, _format: str, *_args) -> None:
        return


class _BrowserPlotServer(ThreadingHTTPServer):
    allow_reuse_address = True

    def __init__(
        self,
        server_address: tuple[str, int],
        state: _BrowserPlotState,
        html: str,
        correction_handler: CorrectionHandler | None = None,
    ):
        self.state = state
        self.html = html
        self.correction_handler = correction_handler
        super().__init__(server_address, _BrowserPlotRequestHandler)


class BrowserHistogramPlotter:
    # A correction CSV is a few thousand rows; anything near this is the wrong file.
    MAX_UPLOAD_BYTES = 16 * 1024 * 1024
    # Updates only swap a payload under a lock, so a correction replaced from a request
    # thread can redraw at once.
    accepts_updates_from_any_thread = True

    def __init__(
        self,
        q_min: float,
        q_bin_size: float,
        histogram_bins: int,
        host: str,
        port: int,
        open_browser: bool,
        *,
        correction_handler: CorrectionHandler | None = None,
        correction_sources: dict[str, str | None] | None = None,
        instrument: str | None = None,
    ):
        """Serve the dashboard, accepting correction CSV uploads when ``correction_handler`` is given.

        The handler receives the kind, the uploaded CSV text and its file name, installs it or
        raises ValueError, and returns a one-line summary. ``correction_sources`` names the
        background and normalization the run started with. ``instrument`` titles the page.
        """
        q_values = bin_centre_q_values(q_min, q_bin_size, histogram_bins)
        self._state = _BrowserPlotState(q_values, correction_sources, uploads_enabled=correction_handler is not None)
        self._server = _BrowserPlotServer((host, port), self._state, _browser_plot_html(instrument), correction_handler)
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()
        self.url = f"http://{host}:{self._server.server_port}/"
        print(f"Browser live plot available at {self.url}", file=sys.stderr)
        if open_browser:
            webbrowser.open(self.url)

    def update(
        self,
        intensity: list[float],
        error: list[float],
        relative_uncertainty: list[float],
        statistics: StatisticsSnapshot | None = None,
    ) -> None:
        self._state.update(intensity, error, relative_uncertainty, statistics)

    def correction_replaced(self, kind: str, source: str, message: str) -> None:
        self._state.correction_replaced(kind, source, message)

    def wait_until_closed(self) -> None:
        # Processing is over by the time anything waits here, so mark it complete. Otherwise a
        # page kept open with --live-plot-keep-open reports "Streaming updates" indefinitely.
        self._state.close()
        self._thread.join()

    def close(self) -> None:
        self._state.close()
        self._server.shutdown()
        self._server.server_close()
        self._thread.join(timeout=1.0)


def _cell_edges(centres: list[float]) -> np.ndarray:
    """Cell boundaries for pcolormesh from bin centres.

    Samples land wherever the run happened to reach them rather than on a uniform grid, so
    edges are midpoints between neighbours instead of a fixed step.
    """
    if not centres:
        return np.array([0.0, 1.0])
    values = np.asarray(centres, dtype=float)
    if values.size == 1:
        return np.array([values[0] - 0.5, values[0] + 0.5])
    midpoints = (values[:-1] + values[1:]) / 2.0
    return np.concatenate(
        ([values[0] - (midpoints[0] - values[0])], midpoints, [values[-1] + (values[-1] - midpoints[-1])])
    )


class LiveHistogramPlotter:
    def __init__(
        self,
        q_min: float,
        q_bin_size: float,
        histogram_bins: int,
        statistics_x_axis: str = "proton-charge",
    ):
        plt.ion()
        # The statistics panel is plotted against time or charge, not Q, so it must not
        # share the x axis with the two Q panels. Only the first two are linked.
        self._figure, (self._axis, self._relative_axis, self._statistics_axis) = plt.subplots(3, 1, figsize=(12, 12))
        self._relative_axis.sharex(self._axis)
        self._statistics_x_axis = statistics_x_axis
        self._q_values = bin_centre_q_values(q_min, q_bin_size, histogram_bins)
        zeros = [0.0] * histogram_bins
        (self._line,) = self._axis.plot(self._q_values, zeros, color="tab:blue", linewidth=1.5, label="I(Q)")
        # Shaded envelope for the whole curve, plus per-bin bars that resolve when zoomed in.
        self._band = self._axis.fill_between(self._q_values, zeros, zeros, color="tab:blue", alpha=0.2)
        # A LineCollection of per-bin vertical segments. Rebuilding 2000 matplotlib errorbar
        # artists on every refresh is far too slow for a live plot; set_segments is not.
        self._error_bars = LineCollection(
            [], colors="tab:blue", linewidths=0.8, alpha=0.55, label="I(Q) $\\pm\\ \\sigma$"
        )
        self._axis.add_collection(self._error_bars)
        (self._relative_line,) = self._relative_axis.plot(
            self._q_values,
            zeros,
            color="tab:orange",
            linewidth=1.5,
            label="sigma / I(Q)",
        )
        self._axis.set_xlabel("Q")
        self._axis.set_ylabel("I(Q)")
        self._axis.set_title("Live Histogram")
        self._axis.grid(True, alpha=0.3)
        self._axis.legend(loc="best")
        self._relative_axis.set_xlabel("Q")
        self._relative_axis.set_ylabel("sigma / I(Q)")
        self._relative_axis.set_title("Live Relative Uncertainty")
        self._relative_axis.grid(True, alpha=0.3)
        self._relative_axis.legend(loc="best")
        (self._statistics_line,) = self._statistics_axis.plot(
            [],
            [],
            color="tab:green",
            linewidth=1.5,
            marker="o",
            markersize=3,
            label="mean sigma / I(Q)",
        )
        self._statistics_axis.set_xlabel(STATISTICS_X_AXIS_LABELS[statistics_x_axis])
        self._statistics_axis.set_ylabel("mean sigma / I(Q)")
        self._statistics_axis.set_title("Error Decay")
        self._statistics_axis.grid(True, alpha=0.3)
        self._statistics_axis.legend(loc="best")
        self._figure.tight_layout(rect=(0.0, 0.0, 1.0, 0.97))

        # 1D collapses the Q window to its mean; 2D keeps every Q column so you can see which
        # part of q-space is still noisy. Same series either way -- these only swap the view.
        self._statistics_view = "1d"
        self._statistics_log_colors = True
        self._statistics_mesh = None
        self._statistics_colorbar = None
        self._latest_statistics: StatisticsSnapshot | None = None
        self._view_button = Button(self._figure.add_axes((0.80, 0.975, 0.09, 0.02)), "2D map")
        self._view_button.on_clicked(self._toggle_statistics_view)
        self._scale_button = Button(self._figure.add_axes((0.90, 0.975, 0.09, 0.02)), "Linear")
        self._scale_button.on_clicked(self._toggle_statistics_colors)

        self._figure.canvas.draw_idle()
        self._figure.canvas.flush_events()
        plt.show(block=False)

    def _toggle_statistics_view(self, _event) -> None:
        self._statistics_view = "2d" if self._statistics_view == "1d" else "1d"
        self._view_button.label.set_text("1D trend" if self._statistics_view == "2d" else "2D map")
        self._render_statistics()
        self._figure.canvas.draw_idle()

    def _toggle_statistics_colors(self, _event) -> None:
        self._statistics_log_colors = not self._statistics_log_colors
        self._scale_button.label.set_text("Linear" if self._statistics_log_colors else "Log")
        if self._statistics_view == "2d":
            self._render_statistics()
            self._figure.canvas.draw_idle()

    def _clear_statistics_mesh(self) -> None:
        if self._statistics_colorbar is not None:
            self._statistics_colorbar.remove()
            self._statistics_colorbar = None
        if self._statistics_mesh is not None:
            self._statistics_mesh.remove()
            self._statistics_mesh = None

    def _render_statistics(self) -> None:
        statistics = self._latest_statistics
        if statistics is None:
            return

        if self._statistics_view == "1d":
            self._clear_statistics_mesh()
            self._statistics_line.set_visible(True)
            self._statistics_axis.grid(True, alpha=0.3)
            x_values = statistics.elapsed_seconds if self._statistics_x_axis == "time" else statistics.proton_charge_pc
            self._statistics_line.set_data(x_values, statistics.mean_relative_uncertainty)
            self._statistics_axis.set_xlabel(STATISTICS_X_AXIS_LABELS[self._statistics_x_axis])
            self._statistics_axis.set_ylabel("mean sigma / I(Q)")
            self._statistics_axis.set_title("Error Decay")
            self._statistics_axis.set_autoscale_on(True)
            self._statistics_axis.legend(loc="best")
            self._statistics_axis.relim()
            self._statistics_axis.autoscale_view()
            return

        self._statistics_line.set_visible(False)
        statistics_map = statistics.build_map(self._statistics_x_axis)
        self._clear_statistics_mesh()
        if not statistics_map.values or not statistics_map.q_values:
            return

        values = np.array(
            [[np.nan if value is None else value for value in row] for row in statistics_map.values],
            dtype=float,
        )
        masked = np.ma.masked_invalid(values)
        if masked.count() == 0:
            return
        norm = (
            colors.LogNorm(vmin=masked.min(), vmax=masked.max())
            if self._statistics_log_colors
            else colors.Normalize(vmin=masked.min(), vmax=masked.max())
        )
        q_edges = _cell_edges(statistics_map.q_values)
        axis_edges = _cell_edges(statistics_map.axis_values)
        self._statistics_mesh = self._statistics_axis.pcolormesh(
            q_edges,
            axis_edges,
            masked,
            cmap="viridis",
            norm=norm,
            shading="flat",
            rasterized=True,
        )
        self._statistics_colorbar = self._figure.colorbar(
            self._statistics_mesh, ax=self._statistics_axis, label="sigma / I(Q)"
        )
        self._statistics_axis.set_xlabel("Q")
        self._statistics_axis.set_ylabel(STATISTICS_X_AXIS_LABELS[self._statistics_x_axis])
        self._statistics_axis.set_title("Error Decay Map")
        self._statistics_axis.grid(False)
        if self._statistics_axis.legend_ is not None:
            self._statistics_axis.legend_.set_visible(False)
        # relim() walks lines and patches but not collections, so autoscaling here would keep
        # the 1D line's limits and leave the mesh off-screen entirely.
        self._statistics_axis.set_autoscale_on(False)
        self._statistics_axis.set_xlim(q_edges[0], q_edges[-1])
        self._statistics_axis.set_ylim(axis_edges[0], axis_edges[-1])

    def update(
        self,
        intensity: list[float],
        error: list[float],
        relative_uncertainty: list[float],
        statistics: StatisticsSnapshot | None = None,
    ) -> None:
        self._line.set_ydata(intensity)
        lower = [y_value - err_value for y_value, err_value in zip(intensity, error, strict=True)]
        upper = [y_value + err_value for y_value, err_value in zip(intensity, error, strict=True)]
        self._band.remove()
        self._band = self._axis.fill_between(self._q_values, lower, upper, color="tab:blue", alpha=0.2)
        segments = [
            [(q_value, y_value - err_value), (q_value, y_value + err_value)]
            for q_value, y_value, err_value in zip(self._q_values, intensity, error, strict=True)
            if err_value > 0.0
        ]
        self._error_bars.set_segments(segments)
        self._axis.relim()
        if segments:
            # relim() only walks lines and patches, so the collection's extent has to be
            # folded in explicitly or tall error bars get clipped by the autoscale.
            self._axis.update_datalim([point for segment in segments for point in segment])
        self._axis.autoscale_view()
        self._relative_line.set_ydata([value if value != 0.0 else math.nan for value in relative_uncertainty])
        self._relative_axis.relim()
        self._relative_axis.autoscale_view()
        if statistics is not None:
            self._latest_statistics = statistics
            self._render_statistics()
        self._figure.canvas.draw_idle()
        self._figure.canvas.flush_events()
        plt.pause(0.001)

    def correction_replaced(self, _kind: str, _source: str, _message: str) -> None:
        # The window has nowhere to show it; the analyzer log records the change.
        return

    def wait_until_closed(self) -> None:
        plt.show()

    def close(self) -> None:
        plt.ioff()


class NullHistogramPlotter:
    def update(
        self,
        _intensity: list[float],
        _error: list[float],
        _relative_uncertainty: list[float],
        _statistics: StatisticsSnapshot | None = None,
    ) -> None:
        return

    def correction_replaced(self, _kind: str, _source: str, _message: str) -> None:
        return

    def wait_until_closed(self) -> None:
        return

    def close(self) -> None:
        return


def create_live_histogram_plotter(
    args: argparse.Namespace,
    histogram_bins: int,
    *,
    correction_handler: CorrectionHandler | None = None,
    correction_sources: dict[str, str | None] | None = None,
) -> HistogramPlotter:
    """Build the plotter ``--live-plot-mode`` asks for; only the browser one takes uploads."""
    mode = getattr(args, "live_plot_mode", None)
    if mode is None:
        return NullHistogramPlotter()

    if mode == "browser":
        return BrowserHistogramPlotter(
            args.histogram_q_min,
            args.histogram_q_bin_size,
            histogram_bins,
            args.live_plot_host,
            args.live_plot_port,
            not args.live_plot_no_open_browser,
            correction_handler=correction_handler,
            correction_sources=correction_sources,
            instrument=getattr(args, "instrument", None),
        )

    backend = matplotlib.get_backend().lower()
    if backend == "agg" or backend.endswith(":agg"):
        print("Matplotlib is using a non-interactive backend; disabling live plot.", file=sys.stderr)
        return NullHistogramPlotter()

    return LiveHistogramPlotter(
        args.histogram_q_min,
        args.histogram_q_bin_size,
        histogram_bins,
        getattr(args, "statistics_x_axis", "proton-charge"),
    )


DisplayTransform = Callable[[list[int]], tuple[list[float], list[float]]]


def raw_counts_display(hist: list[int] | list[float]) -> tuple[list[float], list[float]]:
    """Show the histogram as raw counts with Poisson errors, one count for an empty bin."""
    return [float(value) for value in hist], [math.sqrt(counting_variance(float(value))) for value in hist]


def maybe_update_live_plot(
    plotter: HistogramPlotter,
    hist: list[int] | list[float],
    error: list[float] | None,
    refresh_every: int,
    update_index: int,
    *,
    force: bool = False,
    statistics_series=None,
    display_transform: DisplayTransform | None = None,
) -> None:
    """Refresh the plot if due, showing ``hist`` through ``display_transform`` when given.

    The accumulation loops pass the raw histogram plus a transform that applies the run's
    corrections and exposure normalization, so the plot shows the same I(Q) the run will
    report. Without ``error`` or a transform, the histogram is shown as raw counts.
    """
    if not force and update_index % refresh_every != 0:
        return

    # Snapshotting copies the whole series, and the transform makes a pass over every bin, so
    # both happen after the throttle check rather than on every packet.
    statistics = statistics_series.snapshot() if statistics_series is not None else None
    if display_transform is not None:
        intensity, error = display_transform(hist)
    elif error is None:
        intensity, error = raw_counts_display(hist)
    else:
        intensity = [float(value) for value in hist]
    plotter.update(intensity, error, compute_relative_uncertainty(intensity, error), statistics)


def _browser_plot_html(instrument: str | None = None) -> str:
    """The dashboard page, titled for ``instrument`` (e.g. "powgen") when given.

    Every request the page makes uses a relative URL, so it also works when a reverse proxy
    serves it under a path prefix such as /powgen/ (with the prefix stripped upstream).
    """
    title = f"{instrument.upper()} Live Histogram" if instrument else "Live Histogram"
    crumb = f'<a href="#">{html.escape(instrument.lower())}</a> &#8250; ' if instrument else ""
    return _BROWSER_PLOT_HTML.replace("__PAGE_TITLE__", html.escape(title)).replace("__INSTRUMENT_CRUMB__", crumb)


_BROWSER_PLOT_HTML = """<!doctype html>
<html lang=\"en\">
<head>
    <meta charset=\"utf-8\">
    <meta name=\"viewport\" content=\"width=device-width, initial-scale=1\">
    <title>__PAGE_TITLE__</title>
    <script src=\"https://cdn.jsdelivr.net/npm/chart.js@4.4.3/dist/chart.umd.min.js\"></script>
    <script src=\"https://cdn.jsdelivr.net/npm/chartjs-plugin-zoom@2.0.1/dist/chartjs-plugin-zoom.min.js\"></script>
    <style>
        :root {
            --page-bg: #eef2f5;
            --panel-bg: #ffffff;
            --panel-border: #cfd8e3;
            --banner-bg: linear-gradient(90deg, #1f5f3b 0%, #2f7a4a 52%, #5a9a67 100%);
            --banner-accent: #d7e8b6;
            --text-main: #1f2d3d;
            --text-muted: #5f6f82;
            --crumb-bg: #dfe7ef;
            --metric-bg: #f7fafc;
            --metric-border: #d8e2ec;
            --plot-bg: #e5ecf6;
            --line-primary: #1f77b4;
            --line-secondary: #d95f02;
            --shadow: 0 12px 28px rgba(16, 42, 67, 0.08);
        }

        * { box-sizing: border-box; }
        body {
            margin: 0;
            background: radial-gradient(circle at top, #f8fbfd 0%, var(--page-bg) 42%, #e7edf3 100%);
            color: var(--text-main);
            font-family: Arial, Helvetica, sans-serif;
        }

        a { color: #0f5f9a; text-decoration: none; }
        a:hover { text-decoration: underline; }

        .banner {
            position: relative;
            padding: 18px 28px 22px;
            background: var(--banner-bg);
            color: #fff;
            border-bottom: 4px solid var(--banner-accent);
            box-shadow: 0 8px 24px rgba(13, 42, 69, 0.22);
        }

        .banner::after {
            content: '';
            position: absolute;
            inset: 0;
            background: linear-gradient(120deg, rgba(255,255,255,0.08), transparent 35%, transparent 65%, rgba(255,255,255,0.06));
            pointer-events: none;
        }

        .banner-top {
            display: flex;
            justify-content: space-between;
            align-items: center;
            gap: 16px;
            position: relative;
            z-index: 1;
        }

        .banner-mark {
            display: inline-flex;
            align-items: center;
            gap: 12px;
            font-size: 0.9rem;
            letter-spacing: 0.08em;
            text-transform: uppercase;
            color: rgba(244, 250, 240, 0.9);
        }

        .mark-badge {
            width: 42px;
            height: 42px;
            border-radius: 50%;
            display: grid;
            place-items: center;
            background: rgba(235, 245, 228, 0.18);
            border: 1px solid rgba(235, 245, 228, 0.34);
            font-weight: 700;
            color: #f3f8ee;
        }

        .banner-title {
            margin: 18px 0 4px;
            position: relative;
            z-index: 1;
            font-size: clamp(2rem, 4vw, 2.8rem);
            font-weight: 700;
            letter-spacing: 0.01em;
        }

        .banner-subtitle {
            position: relative;
            z-index: 1;
            margin: 0;
            max-width: 900px;
            color: rgba(243, 248, 238, 0.9);
            font-size: 1rem;
        }

        .breadcrumbs {
            display: flex;
            justify-content: space-between;
            gap: 16px;
            flex-wrap: wrap;
            padding: 12px 28px;
            background: var(--crumb-bg);
            border-bottom: 1px solid #c8d4df;
            color: #31465a;
            font-size: 0.95rem;
        }

        .page {
            max-width: 1760px;
            margin: 0 auto;
            padding: 24px 24px 40px;
        }

        .summary {
            background: var(--panel-bg);
            border: 1px solid var(--panel-border);
            border-radius: 10px;
            box-shadow: var(--shadow);
            padding: 22px;
            margin-bottom: 18px;
        }

        .summary-header {
            display: flex;
            justify-content: space-between;
            gap: 16px;
            align-items: start;
            flex-wrap: wrap;
            margin-bottom: 18px;
        }

        .summary-title {
            margin: 0;
            font-size: 1.45rem;
            font-weight: 700;
        }

        .summary-note {
            margin: 6px 0 0;
            color: var(--text-muted);
        }

        .run-state {
            padding: 10px 14px;
            border-radius: 999px;
            background: #edf6ee;
            color: #2f6b3b;
            border: 1px solid #cfe4d2;
            font-weight: 700;
            white-space: nowrap;
        }

        .metrics {
            display: grid;
            grid-template-columns: repeat(auto-fit, minmax(180px, 1fr));
            gap: 12px;
        }

        .metric {
            background: var(--metric-bg);
            border: 1px solid var(--metric-border);
            border-radius: 8px;
            padding: 14px 16px;
        }

        .metric-label {
            display: block;
            margin-bottom: 8px;
            color: var(--text-muted);
            font-size: 0.78rem;
            text-transform: uppercase;
            letter-spacing: 0.08em;
            font-weight: 700;
        }

        .metric-value {
            display: block;
            font-size: 1.5rem;
            font-weight: 700;
            color: #17324d;
        }

        .layout {
            display: grid;
            grid-template-columns: minmax(0, 3.4fr) minmax(260px, 0.8fr);
            gap: 18px;
            align-items: start;
        }

        .panel {
            background: var(--panel-bg);
            border: 1px solid var(--panel-border);
            border-radius: 10px;
            box-shadow: var(--shadow);
            overflow: hidden;
        }

        .panel-header {
            padding: 14px 18px;
            border-bottom: 1px solid #d9e2eb;
            background: linear-gradient(180deg, #fbfdff 0%, #f1f6fb 100%);
        }

        .panel-kicker {
            display: block;
            color: #6b7f92;
            font-size: 0.76rem;
            text-transform: uppercase;
            letter-spacing: 0.08em;
            font-weight: 700;
            margin-bottom: 4px;
        }

        .panel-title {
            margin: 0;
            font-size: 1.15rem;
        }

        .panel-copy {
            margin: 4px 0 0;
            color: var(--text-muted);
            font-size: 0.95rem;
        }

        .panel-body {
            padding: 16px 18px 18px;
        }

        .chart-shell {
            background: linear-gradient(180deg, #f9fbfd 0%, #f2f6fb 100%);
            border: 1px solid #dce5ef;
            border-radius: 8px;
            padding: 12px;
            height: 420px;
            display: flex;
            flex-direction: column;
            overflow: hidden;
        }

        .chart-toolbar {
            display: flex;
            justify-content: space-between;
            align-items: center;
            gap: 12px;
            flex-wrap: wrap;
            margin-bottom: 10px;
        }

        .chart-hint {
            color: var(--text-muted);
            font-size: 0.82rem;
        }

        .chart-actions {
            display: flex;
            gap: 8px;
            flex-wrap: wrap;
        }

        .chart-reset {
            border: 1px solid #b8c7d8;
            background: #f7fafc;
            color: #24415c;
            border-radius: 999px;
            padding: 7px 12px;
            font-size: 0.82rem;
            font-weight: 700;
            cursor: pointer;
        }

        .chart-reset:hover {
            background: #edf3f8;
        }

        .upload-zone {
            display: block;
            border: 1px dashed #b8c7d8;
            border-radius: 8px;
            background: #f7fafc;
            padding: 14px;
            text-align: center;
            color: #24415c;
            font-size: 0.86rem;
            cursor: pointer;
        }

        .upload-zone.dragging { background: #edf6ee; border-color: #2f7a4a; }
        .upload-zone.disabled { cursor: not-allowed; color: var(--text-muted); }
        .upload-feedback { margin: 8px 0 0 0; font-size: 0.82rem; }
        .upload-feedback.ok { color: #2f6b3b; }
        .upload-feedback.error { color: #a12b2b; }

        canvas {
            width: 100% !important;
            height: 100% !important;
            display: block;
            flex: 1 1 auto;
            min-height: 0;
        }

        /* The 1D and 2D views swap inside the fixed-height chart shell, so each wrapper has to
           carry the flex sizing itself or the canvas inside it collapses. */
        #statistics-1d,
        #statistics-2d {
            flex: 1 1 auto;
            min-height: 0;
            display: flex;
            flex-direction: column;
        }

        #statistics-map-hint {
            margin: 6px 0 0 0;
            flex: 0 0 auto;
        }

        .stack {
            display: grid;
            gap: 18px;
        }

        .detail-list {
            display: grid;
            gap: 12px;
        }

        .detail-row {
            padding-bottom: 12px;
            border-bottom: 1px solid #e3eaf1;
        }

        .detail-row:last-child {
            padding-bottom: 0;
            border-bottom: 0;
        }

        .detail-label {
            display: block;
            color: var(--text-muted);
            font-size: 0.78rem;
            text-transform: uppercase;
            letter-spacing: 0.08em;
            font-weight: 700;
            margin-bottom: 4px;
        }

        .detail-value {
            font-size: 1rem;
            line-height: 1.45;
        }

        .status-live { color: #2f6b3b; }
        .status-complete { color: #7a4b00; }

        @media (max-width: 980px) {
            .layout { grid-template-columns: 1fr; }
            .page { padding: 18px 14px 28px; }
            .banner, .breadcrumbs { padding-left: 16px; padding-right: 16px; }
        }
    </style>
</head>
<body>
    <header class=\"banner\">
        <div class=\"banner-top\">
            <div class=\"banner-mark\">
                <span class=\"mark-badge\">N</span>
                <span>Spallation Neutron Source</span>
            </div>
            <div>Live reduction monitor</div>
        </div>
        <h1 class=\"banner-title\">__PAGE_TITLE__</h1>
        <p class=\"banner-subtitle\">A browser-based monitoring view styled after the SNS run reports, with live I(Q) and relative uncertainty updates from the analyzer.</p>
    </header>

    <div class=\"breadcrumbs\">
        <div>
            <a href=\"#\">home</a> &#8250; __INSTRUMENT_CRUMB__<a href=\"#\">live monitor</a> &#8250; histogram
        </div>
        <div>status: <strong id=\"status\" class=\"status-live\">Waiting for data...</strong></div>
    </div>

    <main class=\"page\">
        <section class=\"summary\">
            <div class=\"summary-header\">
                <div>
                    <h2 class=\"summary-title\">Run Summary</h2>
                    <p class=\"summary-note\">Live histogram telemetry for the current analyzer session.</p>
                </div>
                <div class=\"run-state\" id=\"run-state\">Streaming</div>
            </div>
            <div class=\"metrics\">
                <div class=\"metric\"><span class=\"metric-label\">Plot updates</span><span class=\"metric-value\" id=\"update-count\">0</span></div>
                <div class=\"metric\"><span class=\"metric-label\">Total I(Q)</span><span class=\"metric-value\" id=\"total-counts\">0</span></div>
                <div class=\"metric\"><span class=\"metric-label\">Nonzero bins</span><span class=\"metric-value\" id=\"nonzero-bins\">0</span></div>
                <div class=\"metric\"><span class=\"metric-label\">Peak I(Q)</span><span class=\"metric-value\" id=\"max-intensity\">0</span></div>
                <div class=\"metric\"><span class=\"metric-label\">Mean sigma / I(Q)</span><span class=\"metric-value\" id=\"mean-relative-uncertainty\">0</span></div>
                <div class=\"metric\"><span class=\"metric-label\">Elapsed time (s)</span><span class=\"metric-value\" id=\"elapsed-seconds\">0</span></div>
                <div class=\"metric\"><span class=\"metric-label\">Proton charge (pC)</span><span class=\"metric-value\" id=\"proton-charge\">0</span></div>
            </div>
        </section>

        <section class=\"layout\">
            <div class=\"stack\">
                <section class=\"panel\">
                    <div class=\"panel-header\">
                        <span class=\"panel-kicker\">MTS Reduction</span>
                        <h3 class=\"panel-title\">Live I(Q)</h3>
                        <p class=\"panel-copy\">Intensity per Q bin, with I(Q) &plusmn; &sigma; error bars.</p>
                    </div>
                    <div class=\"panel-body\">
                        <div class=\"chart-shell\">
                            <div class=\"chart-toolbar\">
                                <span class=\"chart-hint\">Use the controls to zoom and pan along Q.</span>
                                <div class=\"chart-actions\">
                                    <button class=\"chart-reset\" type=\"button\" id=\"zoom-in-intensity\">Zoom in</button>
                                    <button class=\"chart-reset\" type=\"button\" id=\"zoom-out-intensity\">Zoom out</button>
                                    <button class=\"chart-reset\" type=\"button\" id=\"pan-left-intensity\">Pan left</button>
                                    <button class=\"chart-reset\" type=\"button\" id=\"pan-right-intensity\">Pan right</button>
                                    <button class=\"chart-reset\" type=\"button\" id=\"scale-toggle\">Log</button>
                                    <button class=\"chart-reset\" type=\"button\" id=\"reset-intensity\">Reset view</button>
                                </div>
                            </div>
                            <canvas id=\"intensity\"></canvas>
                        </div>
                    </div>
                </section>

                <section class=\"panel\">
                    <div class=\"panel-header\">
                        <span class=\"panel-kicker\">Quality Monitor</span>
                        <h3 class=\"panel-title\">Relative Uncertainty</h3>
                        <p class=\"panel-copy\">Per-bin σ / I(Q) trend for the current live histogram.</p>
                    </div>
                    <div class=\"panel-body\">
                        <div class=\"chart-shell\">
                            <div class=\"chart-toolbar\">
                                <span class=\"chart-hint\">Use the controls to zoom and pan along Q.</span>
                                <div class=\"chart-actions\">
                                    <button class=\"chart-reset\" type=\"button\" id=\"zoom-in-relative\">Zoom in</button>
                                    <button class=\"chart-reset\" type=\"button\" id=\"zoom-out-relative\">Zoom out</button>
                                    <button class=\"chart-reset\" type=\"button\" id=\"pan-left-relative\">Pan left</button>
                                    <button class=\"chart-reset\" type=\"button\" id=\"pan-right-relative\">Pan right</button>
                                    <button class=\"chart-reset\" type=\"button\" id=\"reset-relative\">Reset view</button>
                                </div>
                            </div>
                            <canvas id=\"relative\"></canvas>
                        </div>
                    </div>
                </section>

                <section class=\"panel\">
                    <div class=\"panel-header\">
                        <span class=\"panel-kicker\">Forecasting</span>
                        <h3 class=\"panel-title\">Error Decay</h3>
                        <p class=\"panel-copy\">Mean &sigma; / I(Q) over populated bins as time and proton charge accumulate.</p>
                    </div>
                    <div class=\"panel-body\">
                        <div class=\"chart-shell\">
                            <div class=\"chart-toolbar\">
                                <span class=\"chart-hint\">Switch the x axis between elapsed time and integrated proton charge.</span>
                                <div class=\"chart-actions\">
                                    <button class=\"chart-reset\" type=\"button\" id=\"statistics-view-toggle\">2D map</button>
                                    <button class=\"chart-reset\" type=\"button\" id=\"statistics-x-toggle\">Proton charge</button>
                                    <button class=\"chart-reset\" type=\"button\" id=\"statistics-scale-toggle\">Linear</button>
                                    <button class=\"chart-reset\" type=\"button\" id=\"zoom-in-statistics\">Zoom in</button>
                                    <button class=\"chart-reset\" type=\"button\" id=\"zoom-out-statistics\">Zoom out</button>
                                    <button class=\"chart-reset\" type=\"button\" id=\"pan-left-statistics\">Pan left</button>
                                    <button class=\"chart-reset\" type=\"button\" id=\"pan-right-statistics\">Pan right</button>
                                    <button class=\"chart-reset\" type=\"button\" id=\"reset-statistics\">Reset view</button>
                                </div>
                            </div>
                            <div id=\"statistics-1d\">
                                <canvas id=\"statistics\"></canvas>
                            </div>
                            <div id=\"statistics-2d\" style=\"display: none;\">
                                <canvas id=\"statistics-map\"></canvas>
                                <p class=\"chart-hint\" id=\"statistics-map-hint\">Waiting for data...</p>
                            </div>
                        </div>
                    </div>
                </section>
            </div>

            <aside class=\"stack\">
                <section class=\"panel\">
                    <div class=\"panel-header\">
                        <span class=\"panel-kicker\">Session Details</span>
                        <h3 class=\"panel-title\">Monitor State</h3>
                    </div>
                    <div class=\"panel-body detail-list\">
                        <div class=\"detail-row\">
                            <span class=\"detail-label\">Current mode</span>
                            <div class=\"detail-value\">Browser live plot</div>
                        </div>
                        <div class=\"detail-row\">
                            <span class=\"detail-label\">Update cadence</span>
                            <div class=\"detail-value\">500 ms polling from local analyzer state</div>
                        </div>
                        <div class=\"detail-row\">
                            <span class=\"detail-label\">Q coverage</span>
                            <div class=\"detail-value\" id=\"q-range\">Waiting for data...</div>
                        </div>
                        <div class=\"detail-row\">
                            <span class=\"detail-label\">Histogram bins</span>
                            <div class=\"detail-value\" id=\"bin-count\">0</div>
                        </div>
                    </div>
                </section>

                <section class=\"panel\">
                    <div class=\"panel-header\">
                        <span class=\"panel-kicker\">Corrections</span>
                        <h3 class=\"panel-title\">Background &amp; Normalization</h3>
                        <p class=\"panel-copy\">Replace either correction mid-run. It applies at once; the counts collected so far are kept and re-corrected.</p>
                    </div>
                    <div class=\"panel-body detail-list\">
                        <div class=\"detail-row\">
                            <span class=\"detail-label\">Active background</span>
                            <div class=\"detail-value\" id=\"background-source\">None</div>
                            <div class=\"chart-hint\" id=\"background-detail\"></div>
                        </div>
                        <div class=\"detail-row\">
                            <label class=\"upload-zone\" id=\"background-upload\" for=\"background-file\">
                                Drop a background CSV here, or click to choose one.
                                <input type=\"file\" id=\"background-file\" accept=\".csv,text/csv\" hidden>
                            </label>
                            <p class=\"upload-feedback\" id=\"background-feedback\"></p>
                            <p class=\"chart-hint\">Same format as --background-subtraction.</p>
                        </div>
                        <div class=\"detail-row\">
                            <span class=\"detail-label\">Active normalization</span>
                            <div class=\"detail-value\" id=\"normalization-source\">None</div>
                            <div class=\"chart-hint\" id=\"normalization-detail\"></div>
                        </div>
                        <div class=\"detail-row\">
                            <label class=\"upload-zone\" id=\"normalization-upload\" for=\"normalization-file\">
                                Drop a normalization (vanadium) CSV here, or click to choose one.
                                <input type=\"file\" id=\"normalization-file\" accept=\".csv,text/csv\" hidden>
                            </label>
                            <p class=\"upload-feedback\" id=\"normalization-feedback\"></p>
                            <p class=\"chart-hint\">Same format as --normalization.</p>
                        </div>
                    </div>
                </section>

                <section class=\"panel\">
                    <div class=\"panel-header\">
                        <span class=\"panel-kicker\">Interpretation</span>
                        <h3 class=\"panel-title\">What To Watch</h3>
                    </div>
                    <div class=\"panel-body detail-list\">
                        <div class=\"detail-row\">
                            <span class=\"detail-label\">Intensity panel</span>
                            <div class=\"detail-value\">Tracks the live corrected histogram shape as events accumulate.</div>
                        </div>
                        <div class=\"detail-row\">
                            <span class=\"detail-label\">Uncertainty panel</span>
                            <div class=\"detail-value\">Highlights sparse or unstable regions where relative error remains elevated.</div>
                        </div>
                        <div class=\"detail-row\">
                            <span class=\"detail-label\">Completion state</span>
                            <div class=\"detail-value\">The banner switches from streaming to complete when the analyzer closes the session.</div>
                        </div>
                    </div>
                </section>
            </aside>
        </section>
    </main>
    <script>
        const plotBackground = getComputedStyle(document.documentElement).getPropertyValue('--plot-bg').trim();
        const primaryLine = getComputedStyle(document.documentElement).getPropertyValue('--line-primary').trim();
        const secondaryLine = getComputedStyle(document.documentElement).getPropertyValue('--line-secondary').trim();

        Chart.register(ChartZoom);

        function integerTickFormatter(value) {
            return Math.trunc(Number(value));
        }

        // Linear by default so the browser and desktop views agree out of the box.
        let intensityScaleType = 'linear';
        let latestPayload = null;

        function toSeries(xValues, yValues) {
            return xValues.map((xValue, index) => ({ x: xValue, y: yValues[index] ?? 0 }));
        }

        // sigma/I(Q) arrives as null where it is undefined (I(Q) = 0). Keep the null so Chart.js
        // leaves a gap; toSeries would draw it as 0, which reads as a perfectly known bin.
        function toGapSeries(xValues, yValues) {
            return xValues.map((xValue, index) => ({ x: xValue, y: yValues[index] ?? null }));
        }

        // A log axis cannot render zero or negative bins. Emit null so Chart.js leaves a gap
        // rather than drawing them along an artificial floor, which reads as real signal.
        function toScaleSafeSeries(xValues, yValues) {
            if (intensityScaleType !== 'logarithmic') {
                return toSeries(xValues, yValues);
            }
            return xValues.map((xValue, index) => {
                const value = yValues[index] ?? 0;
                return { x: xValue, y: value > 0 ? value : null };
            });
        }

        // The band's lower edge is a drawing artefact, not a series worth naming in the legend.
        function hideBandEdge(item) {
            return item.text !== 'sigma-lower';
        }

        // One edge of the shaded I(Q) +/- sigma envelope; sign is +1 for upper, -1 for lower.
        function toBandSeries(xValues, intensity, error, sign) {
            return xValues.map((xValue, index) => {
                const value = (intensity[index] ?? 0) + sign * (error[index] ?? 0);
                if (intensityScaleType === 'logarithmic') {
                    return { x: xValue, y: value > 0 ? value : null };
                }
                return { x: xValue, y: value };
            });
        }

        // Per-bin [low, high] extents for the error bars. A log axis cannot draw a bar whose
        // top is non-positive, so those are dropped; a bar straddling zero is clipped to its
        // positive part rather than discarded.
        let errorBarSeries = [];

        function buildErrorBars(xValues, intensity, error) {
            const bars = [];
            for (let index = 0; index < xValues.length; index += 1) {
                const centre = intensity[index] ?? 0;
                const sigma = error[index] ?? 0;
                if (!(sigma > 0)) {
                    continue;
                }
                let low = centre - sigma;
                const high = centre + sigma;
                if (intensityScaleType === 'logarithmic') {
                    if (!(high > 0)) {
                        continue;
                    }
                    if (!(low > 0)) {
                        low = high / 1000;
                    }
                }
                bars.push({ x: xValues[index], low, high });
            }
            return bars;
        }

        // Chart.js has no native error bars, so draw them onto the canvas after the line.
        const errorBarPlugin = {
            id: 'errorBars',
            afterDatasetsDraw(chart) {
                if (!errorBarSeries.length) {
                    return;
                }
                const xScale = chart.scales.x;
                const yScale = chart.scales.y;
                const ctx = chart.ctx;
                // Only cap the bars once they are far enough apart to be distinguishable.
                const visible = errorBarSeries.filter((bar) => bar.x >= xScale.min && bar.x <= xScale.max);
                if (!visible.length) {
                    return;
                }
                const spacing = (xScale.right - xScale.left) / visible.length;
                const capHalfWidth = spacing >= 6 ? 2.5 : 0;
                ctx.save();
                ctx.strokeStyle = 'rgba(31, 119, 180, 0.55)';
                ctx.lineWidth = 1;
                ctx.beginPath();
                for (const bar of visible) {
                    const px = xScale.getPixelForValue(bar.x);
                    const pLow = yScale.getPixelForValue(bar.low);
                    const pHigh = yScale.getPixelForValue(bar.high);
                    if (!Number.isFinite(px) || !Number.isFinite(pLow) || !Number.isFinite(pHigh)) {
                        continue;
                    }
                    ctx.moveTo(px, pLow);
                    ctx.lineTo(px, pHigh);
                    if (capHalfWidth > 0) {
                        ctx.moveTo(px - capHalfWidth, pLow);
                        ctx.lineTo(px + capHalfWidth, pLow);
                        ctx.moveTo(px - capHalfWidth, pHigh);
                        ctx.lineTo(px + capHalfWidth, pHigh);
                    }
                }
                ctx.stroke();
                ctx.restore();
            },
        };

        function computeLogYAxisBounds(series) {
            const yValues = series.map((point) => point.y).filter((value) => Number.isFinite(value) && value > 0);
            if (!yValues.length) {
                return { min: 1e-6, max: 1 };
            }
            const dataMin = Math.min(...yValues);
            const dataMax = Math.max(...yValues);
            const min = Math.max(1e-6, dataMin / 1.35);
            const max = Math.max(min * 1.5, dataMax * 1.08);
            return { min, max };
        }

        function initializeXAxisBounds(chart, qValues) {
            if (!qValues.length || chart.$liveBoundsInitialized) {
                return;
            }
            chart.$liveOriginalXBounds = {
                min: qValues[0],
                max: qValues[qValues.length - 1],
            };
            chart.$liveBoundsInitialized = true;
        }

        // The statistics x domain grows as the run accumulates, so unlike the fixed Q axis
        // its bounds must be refreshed on every update rather than latched on first data.
        function refreshXAxisBounds(chart, xValues) {
            if (!xValues.length) {
                return;
            }
            chart.$liveOriginalXBounds = {
                min: xValues[0],
                max: Math.max(xValues[xValues.length - 1], xValues[0] + 1e-9),
            };
            chart.$liveBoundsInitialized = true;
        }

        function resetXAxisBounds(chart) {
            const bounds = chart.$liveOriginalXBounds;
            if (!bounds) {
                chart.resetZoom();
                return;
            }
            chart.zoomScale('x', bounds, 'default');
        }

        function zoomXAxis(chart, factor) {
            const scale = chart.scales.x;
            const bounds = chart.$liveOriginalXBounds;
            if (!scale || !bounds) {
                return;
            }
            const currentMin = scale.min;
            const currentMax = scale.max;
            const center = (currentMin + currentMax) / 2;
            const halfRange = ((currentMax - currentMin) * factor) / 2;
            const nextMin = Math.max(bounds.min, center - halfRange);
            const nextMax = Math.min(bounds.max, center + halfRange);
            chart.zoomScale('x', { min: nextMin, max: nextMax }, 'default');
        }

        function panXAxis(chart, fraction) {
            const scale = chart.scales.x;
            const bounds = chart.$liveOriginalXBounds;
            if (!scale || !bounds) {
                return;
            }
            const currentMin = scale.min;
            const currentMax = scale.max;
            const range = currentMax - currentMin;
            const delta = range * fraction;
            let nextMin = currentMin + delta;
            let nextMax = currentMax + delta;
            if (nextMin < bounds.min) {
                nextMax += bounds.min - nextMin;
                nextMin = bounds.min;
            }
            if (nextMax > bounds.max) {
                nextMin -= nextMax - bounds.max;
                nextMax = bounds.max;
            }
            chart.zoomScale('x', { min: nextMin, max: nextMax }, 'default');
        }

        function zoomPluginOptions() {
            return {
                limits: {
                    x: { min: 'original', max: 'original' },
                },
                pan: {
                    enabled: true,
                    mode: 'x',
                    modifierKey: 'shift',
                },
                zoom: {
                    wheel: { enabled: false },
                    pinch: { enabled: false },
                    drag: {
                        enabled: true,
                        backgroundColor: 'rgba(31, 95, 59, 0.12)',
                        borderColor: 'rgba(31, 95, 59, 0.35)',
                        borderWidth: 1,
                    },
                    mode: 'x',
                },
            };
        }

        const intensityChart = new Chart(document.getElementById('intensity'), {
            type: 'line',
            data: {
                // Order matters: the band edges are declared first so the I(Q) line draws on top.
                datasets: [
                    {
                        label: 'sigma-lower',
                        data: [],
                        borderColor: 'rgba(31, 119, 180, 0)',
                        backgroundColor: 'rgba(31, 119, 180, 0.18)',
                        pointRadius: 0,
                        borderWidth: 0,
                        tension: 0.08,
                        fill: false,
                    },
                    {
                        label: 'I(Q) +/- sigma',
                        data: [],
                        borderColor: 'rgba(31, 119, 180, 0)',
                        backgroundColor: 'rgba(31, 119, 180, 0.18)',
                        pointRadius: 0,
                        borderWidth: 0,
                        tension: 0.08,
                        fill: '-1',
                    },
                    {
                        label: 'I(Q)',
                        data: [],
                        borderColor: primaryLine,
                        backgroundColor: 'rgba(31, 119, 180, 0.12)',
                        pointRadius: 0,
                        borderWidth: 1.8,
                        tension: 0.08,
                        fill: false,
                    },
                ],
            },
            plugins: [errorBarPlugin],
            options: {
                animation: false,
                responsive: true,
                maintainAspectRatio: false,
                plugins: {
                    legend: { labels: { color: '#29435c', boxWidth: 14, filter: hideBandEdge } },
                    zoom: zoomPluginOptions(),
                },
                scales: {
                    x: {
                        type: 'linear',
                        title: { display: true, text: 'Q', color: '#29435c', font: { weight: '700' } },
                        ticks: { color: '#4f6478', maxTicksLimit: 10, callback: integerTickFormatter },
                        grid: { color: 'rgba(120, 144, 168, 0.18)' },
                    },
                    y: {
                        type: intensityScaleType,
                        title: { display: true, text: 'I(Q)', color: '#29435c', font: { weight: '700' } },
                        ticks: { color: '#4f6478' },
                        grid: { color: 'rgba(120, 144, 168, 0.18)' },
                    },
                },
                layout: { padding: { left: 6, right: 10, top: 8, bottom: 4 } },
            }
        });
        const relativeChart = new Chart(document.getElementById('relative'), {
            type: 'line',
            data: {
                datasets: [{
                    label: 'sigma / I(Q)',
                    data: [],
                    borderColor: secondaryLine,
                    backgroundColor: 'rgba(217, 95, 2, 0.12)',
                    pointRadius: 0,
                    borderWidth: 1.8,
                    tension: 0.08,
                    fill: false,
                }],
            },
            options: {
                animation: false,
                responsive: true,
                maintainAspectRatio: false,
                plugins: {
                    legend: { labels: { color: '#29435c', boxWidth: 14 } },
                    zoom: zoomPluginOptions(),
                },
                scales: {
                    x: {
                        type: 'linear',
                        title: { display: true, text: 'Q', color: '#29435c', font: { weight: '700' } },
                        ticks: { color: '#4f6478', maxTicksLimit: 10, callback: integerTickFormatter },
                        grid: { color: 'rgba(120, 144, 168, 0.18)' },
                    },
                    y: {
                        title: { display: true, text: 'sigma / I(Q)', color: '#29435c', font: { weight: '700' } },
                        ticks: { color: '#4f6478' },
                        grid: { color: 'rgba(120, 144, 168, 0.18)' },
                    },
                },
                layout: { padding: { left: 6, right: 10, top: 8, bottom: 4 } },
            }
        });

        const statisticsChart = new Chart(document.getElementById('statistics'), {
            type: 'line',
            data: {
                datasets: [{
                    label: 'mean sigma / I(Q)',
                    data: [],
                    borderColor: '#1b7837',
                    backgroundColor: 'rgba(27, 120, 55, 0.12)',
                    pointRadius: 2,
                    borderWidth: 1.8,
                    tension: 0.08,
                    fill: false,
                }],
            },
            options: {
                animation: false,
                responsive: true,
                maintainAspectRatio: false,
                plugins: {
                    legend: { labels: { color: '#29435c', boxWidth: 14 } },
                    zoom: zoomPluginOptions(),
                },
                scales: {
                    x: {
                        type: 'linear',
                        title: { display: true, text: 'Proton charge (pC)', color: '#29435c', font: { weight: '700' } },
                        ticks: { color: '#4f6478', maxTicksLimit: 10 },
                        grid: { color: 'rgba(120, 144, 168, 0.18)' },
                    },
                    y: {
                        title: { display: true, text: 'mean sigma / I(Q)', color: '#29435c', font: { weight: '700' } },
                        ticks: { color: '#4f6478' },
                        grid: { color: 'rgba(120, 144, 168, 0.18)' },
                    },
                },
                layout: { padding: { left: 6, right: 10, top: 8, bottom: 4 } },
            }
        });

        intensityChart.canvas.parentNode.style.background = plotBackground;
        relativeChart.canvas.parentNode.style.background = plotBackground;
        statisticsChart.canvas.parentNode.style.background = plotBackground;

        let interactionDepth = 0;

        function beginChartInteraction() {
            interactionDepth += 1;
        }

        function endChartInteraction() {
            interactionDepth = Math.max(0, interactionDepth - 1);
        }

        function registerInteractionGuards(chart) {
            const canvas = chart.canvas;
            canvas.addEventListener('pointerdown', beginChartInteraction);
            canvas.addEventListener('pointerup', endChartInteraction);
            canvas.addEventListener('pointercancel', endChartInteraction);
            canvas.addEventListener('pointerleave', endChartInteraction);
            canvas.addEventListener('wheel', beginChartInteraction, { passive: true });
            canvas.addEventListener('wheel', () => {
                window.setTimeout(endChartInteraction, 250);
            }, { passive: true });
        }

        registerInteractionGuards(intensityChart);
        registerInteractionGuards(relativeChart);
        registerInteractionGuards(statisticsChart);

        document.getElementById('zoom-in-intensity').addEventListener('click', () => zoomXAxis(intensityChart, 0.5));
        document.getElementById('zoom-out-intensity').addEventListener('click', () => zoomXAxis(intensityChart, 2));
        document.getElementById('pan-left-intensity').addEventListener('click', () => panXAxis(intensityChart, -0.2));
        document.getElementById('pan-right-intensity').addEventListener('click', () => panXAxis(intensityChart, 0.2));
        document.getElementById('reset-intensity').addEventListener('click', () => resetXAxisBounds(intensityChart));
        document.getElementById('zoom-in-relative').addEventListener('click', () => zoomXAxis(relativeChart, 0.5));
        document.getElementById('zoom-out-relative').addEventListener('click', () => zoomXAxis(relativeChart, 2));
        document.getElementById('pan-left-relative').addEventListener('click', () => panXAxis(relativeChart, -0.2));
        document.getElementById('pan-right-relative').addEventListener('click', () => panXAxis(relativeChart, 0.2));
        document.getElementById('reset-relative').addEventListener('click', () => resetXAxisBounds(relativeChart));
        document.getElementById('zoom-in-statistics').addEventListener('click', () => zoomXAxis(statisticsChart, 0.5));
        document.getElementById('zoom-out-statistics').addEventListener('click', () => zoomXAxis(statisticsChart, 2));
        document.getElementById('pan-left-statistics').addEventListener('click', () => panXAxis(statisticsChart, -0.2));
        document.getElementById('pan-right-statistics').addEventListener('click', () => panXAxis(statisticsChart, 0.2));
        document.getElementById('reset-statistics').addEventListener('click', () => resetXAxisBounds(statisticsChart));

        let statisticsXAxis = 'proton-charge';

        function renderStatistics(payload) {
            const statistics = payload.statistics;
            const xValues = statisticsXAxis === 'time' ? statistics.elapsed_seconds : statistics.proton_charge_pc;
            const series = toSeries(xValues, statistics.mean_relative_uncertainty);
            refreshXAxisBounds(statisticsChart, xValues);
            statisticsChart.data.datasets[0].data = series;
            statisticsChart.options.scales.x.title.text =
                statisticsXAxis === 'time' ? 'Elapsed time (s)' : 'Proton charge (pC)';
            statisticsChart.update('none');
        }

        // --- 2D sigma/I(Q) map -------------------------------------------------------------
        // Chart.js has no heatmap and the page loads no other chart library, so the map is
        // drawn straight onto a canvas: axes, cells and colour bar.

        let statisticsView = '1d';
        let statisticsMapScale = 'logarithmic';
        let latestMap = null;

        // Viridis anchors. Perceptually uniform, and readable for the colour-vision deficient,
        // which a red-green ramp would not be.
        const VIRIDIS = [
            [68, 1, 84], [72, 40, 120], [62, 74, 137], [49, 104, 142],
            [38, 130, 142], [31, 158, 137], [53, 183, 121], [110, 206, 88],
            [181, 222, 43], [253, 231, 37],
        ];

        function viridis(t) {
            const clamped = Math.min(1, Math.max(0, t));
            const scaled = clamped * (VIRIDIS.length - 1);
            const index = Math.min(VIRIDIS.length - 2, Math.floor(scaled));
            const frac = scaled - index;
            const [r1, g1, b1] = VIRIDIS[index];
            const [r2, g2, b2] = VIRIDIS[index + 1];
            return `rgb(${Math.round(r1 + (r2 - r1) * frac)}, ${Math.round(g1 + (g2 - g1) * frac)}, ${Math.round(b1 + (b2 - b1) * frac)})`;
        }

        function mapExtent(values) {
            let min = Infinity;
            let max = -Infinity;
            for (const row of values) {
                for (const value of row) {
                    if (value === null || !Number.isFinite(value) || value <= 0) {
                        continue;
                    }
                    if (value < min) min = value;
                    if (value > max) max = value;
                }
            }
            return Number.isFinite(min) ? { min, max: Math.max(max, min * 1.000001) } : null;
        }

        function normalize(value, extent) {
            if (statisticsMapScale === 'logarithmic') {
                return (Math.log(value) - Math.log(extent.min)) / (Math.log(extent.max) - Math.log(extent.min));
            }
            return (value - extent.min) / (extent.max - extent.min);
        }

        // Rows land wherever their sample landed, so each one spans to the midpoint of its
        // neighbours rather than assuming a uniform grid.
        function rowEdges(axisValues) {
            const n = axisValues.length;
            if (n === 1) {
                return [[axisValues[0] - 0.5, axisValues[0] + 0.5]];
            }
            return axisValues.map((value, index) => {
                const previous = index === 0 ? value - (axisValues[1] - value) : axisValues[index - 1];
                const next = index === n - 1 ? value + (value - axisValues[n - 2]) : axisValues[index + 1];
                return [(previous + value) / 2, (value + next) / 2];
            });
        }

        function formatAxisNumber(value, span) {
            if (span !== 0 && (Math.abs(value) >= 1e5 || (Math.abs(value) > 0 && Math.abs(span) < 1e-2))) {
                return value.toExponential(1);
            }
            return value.toFixed(Math.abs(span) < 10 ? 2 : 0);
        }

        function drawStatisticsMap() {
            const canvas = document.getElementById('statistics-map');
            const hint = document.getElementById('statistics-map-hint');
            // The stylesheet sizes canvases with `!important`, which beats an inline style, so
            // the layout size is read back rather than assigned: the backing store is matched
            // to whatever CSS actually gave us, and everything below is drawn in CSS pixels.
            const cssWidth = Math.max(320, canvas.clientWidth || 640);
            const cssHeight = Math.max(240, canvas.clientHeight || 340);
            const ratio = window.devicePixelRatio || 1;
            canvas.width = Math.round(cssWidth * ratio);
            canvas.height = Math.round(cssHeight * ratio);
            const ctx = canvas.getContext('2d');
            ctx.setTransform(ratio, 0, 0, ratio, 0, 0);
            ctx.clearRect(0, 0, cssWidth, cssHeight);

            if (!latestMap || !latestMap.values.length || !latestMap.q_values.length) {
                hint.textContent = 'Waiting for data...';
                return;
            }
            const extent = mapExtent(latestMap.values);
            if (!extent) {
                hint.textContent = 'No populated bins in the statistics Q window yet.';
                return;
            }

            const left = 72;
            const right = cssWidth - 96;
            const top = 14;
            const bottom = cssHeight - 46;
            const plotWidth = right - left;
            const plotHeight = bottom - top;

            const qValues = latestMap.q_values;
            const qStep = qValues.length > 1 ? qValues[1] - qValues[0] : 1;
            const qMin = qValues[0] - qStep / 2;
            const qMax = qValues[qValues.length - 1] + qStep / 2;
            const edges = rowEdges(latestMap.axis_values);
            const yMin = edges[0][0];
            const yMax = edges[edges.length - 1][1];

            const xOf = (q) => left + ((q - qMin) / (qMax - qMin)) * plotWidth;
            // Charge grows downward in the source data but reads better growing upward.
            const yOf = (value) => bottom - ((value - yMin) / (yMax - yMin || 1)) * plotHeight;

            ctx.fillStyle = '#f4f6f8';
            ctx.fillRect(left, top, plotWidth, plotHeight);

            for (let row = 0; row < latestMap.values.length; row += 1) {
                const [lowEdge, highEdge] = edges[row];
                const yHigh = yOf(highEdge);
                const cellHeight = Math.max(1, yOf(lowEdge) - yHigh);
                const profile = latestMap.values[row];
                for (let col = 0; col < profile.length; col += 1) {
                    const value = profile[col];
                    if (value === null || !Number.isFinite(value) || value <= 0) {
                        continue;
                    }
                    const xStart = xOf(qValues[col] - qStep / 2);
                    const cellWidth = Math.max(1, xOf(qValues[col] + qStep / 2) - xStart);
                    ctx.fillStyle = viridis(normalize(value, extent));
                    ctx.fillRect(xStart, yHigh, cellWidth, cellHeight);
                }
            }

            ctx.strokeStyle = 'rgba(120, 144, 168, 0.55)';
            ctx.lineWidth = 1;
            ctx.strokeRect(left, top, plotWidth, plotHeight);

            ctx.fillStyle = '#4f6478';
            ctx.font = '11px system-ui, sans-serif';
            ctx.textAlign = 'center';
            ctx.textBaseline = 'top';
            for (let tick = 0; tick <= 5; tick += 1) {
                const q = qMin + ((qMax - qMin) * tick) / 5;
                ctx.fillText(formatAxisNumber(q, qMax - qMin), xOf(q), bottom + 6);
            }
            ctx.textAlign = 'right';
            ctx.textBaseline = 'middle';
            for (let tick = 0; tick <= 5; tick += 1) {
                const value = yMin + ((yMax - yMin) * tick) / 5;
                ctx.fillText(formatAxisNumber(value, yMax - yMin), left - 8, yOf(value));
            }

            ctx.fillStyle = '#29435c';
            ctx.font = '700 12px system-ui, sans-serif';
            ctx.textAlign = 'center';
            ctx.textBaseline = 'top';
            ctx.fillText('Q', (left + right) / 2, bottom + 24);
            ctx.save();
            ctx.translate(14, (top + bottom) / 2);
            ctx.rotate(-Math.PI / 2);
            ctx.fillText(statisticsXAxis === 'time' ? 'Elapsed time (s)' : 'Proton charge (pC)', 0, 0);
            ctx.restore();

            const barLeft = right + 18;
            const barWidth = 14;
            for (let y = 0; y < plotHeight; y += 1) {
                ctx.fillStyle = viridis(1 - y / plotHeight);
                ctx.fillRect(barLeft, top + y, barWidth, 1);
            }
            ctx.strokeRect(barLeft, top, barWidth, plotHeight);
            ctx.fillStyle = '#4f6478';
            ctx.font = '11px system-ui, sans-serif';
            ctx.textAlign = 'left';
            ctx.textBaseline = 'middle';
            ctx.fillText(extent.max.toExponential(1), barLeft + barWidth + 5, top + 6);
            ctx.fillText(extent.min.toExponential(1), barLeft + barWidth + 5, bottom - 6);

            hint.textContent =
                `sigma / I(Q) over ${latestMap.values.length} samples x ${qValues.length} Q columns `
                + `(${statisticsMapScale === 'logarithmic' ? 'log' : 'linear'} colour scale).`;
        }

        async function refreshStatisticsMap() {
            if (statisticsView !== '2d') {
                return;
            }
            try {
                const response = await fetch(`statistics-map?axis=${statisticsXAxis}`, { cache: 'no-store' });
                latestMap = await response.json();
            } catch (error) {
                return;
            }
            drawStatisticsMap();
        }

        function applyStatisticsView() {
            const is2d = statisticsView === '2d';
            document.getElementById('statistics-1d').style.display = is2d ? 'none' : '';
            document.getElementById('statistics-2d').style.display = is2d ? '' : 'none';
            document.getElementById('statistics-view-toggle').textContent = is2d ? '1D trend' : '2D map';
            document.getElementById('statistics-scale-toggle').style.display = is2d ? '' : 'none';
            for (const id of ['zoom-in', 'zoom-out', 'pan-left', 'pan-right', 'reset']) {
                document.getElementById(`${id}-statistics`).style.display = is2d ? 'none' : '';
            }
            if (is2d) {
                refreshStatisticsMap();
            }
        }

        document.getElementById('statistics-view-toggle').addEventListener('click', () => {
            statisticsView = statisticsView === '2d' ? '1d' : '2d';
            applyStatisticsView();
        });

        document.getElementById('statistics-scale-toggle').addEventListener('click', () => {
            statisticsMapScale = statisticsMapScale === 'logarithmic' ? 'linear' : 'logarithmic';
            document.getElementById('statistics-scale-toggle').textContent =
                statisticsMapScale === 'logarithmic' ? 'Linear' : 'Log';
            drawStatisticsMap();
        });

        window.addEventListener('resize', () => {
            if (statisticsView === '2d') {
                drawStatisticsMap();
            }
        });

        document.getElementById('statistics-x-toggle').addEventListener('click', () => {
            statisticsXAxis = statisticsXAxis === 'time' ? 'proton-charge' : 'time';
            document.getElementById('statistics-x-toggle').textContent =
                statisticsXAxis === 'time' ? 'Elapsed time' : 'Proton charge';
            if (statisticsView === '2d') {
                refreshStatisticsMap();
            } else if (latestPayload) {
                renderStatistics(latestPayload);
            }
        });

        applyStatisticsView();

        // Normalized by proton charge, I(Q) is counts per pC -- around 1e-7 -- so a fixed number
        // of decimal places would round every readout to zero.
        function formatMagnitude(value) {
            const magnitude = Math.abs(value);
            if (magnitude === 0) {
                return '0';
            }
            if (magnitude >= 1000) {
                return value.toLocaleString(undefined, { maximumFractionDigits: 0 });
            }
            if (magnitude < 0.01) {
                return value.toExponential(3);
            }
            return value.toLocaleString(undefined, { maximumSignificantDigits: 4 });
        }

        function formatRange(values) {
            if (!values.length) {
                return 'Waiting for data...';
            }
            const first = values[0];
            const last = values[values.length - 1];
            return `${first.toFixed(2)} to ${last.toFixed(2)}`;
        }

        function renderIntensity(payload) {
            const lineSeries = toScaleSafeSeries(payload.q_values, payload.intensity);
            const lowerSeries = toBandSeries(payload.q_values, payload.intensity, payload.error, -1);
            const upperSeries = toBandSeries(payload.q_values, payload.intensity, payload.error, 1);
            errorBarSeries = buildErrorBars(payload.q_values, payload.intensity, payload.error);
            initializeXAxisBounds(intensityChart, payload.q_values);
            intensityChart.data.datasets[0].data = lowerSeries;
            intensityChart.data.datasets[1].data = upperSeries;
            intensityChart.data.datasets[2].data = lineSeries;
            intensityChart.options.scales.y.type = intensityScaleType;
            if (intensityScaleType === 'logarithmic') {
                // Include the band top so the tallest error bar is not clipped by the axis.
                const bounds = computeLogYAxisBounds(lineSeries.concat(upperSeries));
                intensityChart.options.scales.y.min = bounds.min;
                intensityChart.options.scales.y.max = bounds.max;
            } else {
                intensityChart.options.scales.y.min = undefined;
                intensityChart.options.scales.y.max = undefined;
            }
            intensityChart.update('none');
        }

        document.getElementById('scale-toggle').addEventListener('click', () => {
            intensityScaleType = intensityScaleType === 'logarithmic' ? 'linear' : 'logarithmic';
            document.getElementById('scale-toggle').textContent =
                intensityScaleType === 'logarithmic' ? 'Linear' : 'Log';
            if (latestPayload) {
                renderIntensity(latestPayload);
            }
        });

        // One upload control per correction; both post to /<kind> and share this code.
        const correctionVerbs = { background: 'subtracting', normalization: 'normalizing by' };
        const correctionUploads = {};

        function showCorrectionFeedback(kind, text, ok) {
            const feedback = document.getElementById(`${kind}-feedback`);
            feedback.textContent = text;
            feedback.className = `upload-feedback ${ok ? 'ok' : 'error'}`;
        }

        function renderCorrection(kind, correction) {
            if (!correction) {
                return;
            }
            const upload = correctionUploads[kind];
            upload.enabled = correction.uploads_enabled;
            document.getElementById(`${kind}-source`).textContent = correction.source || 'None';
            const detail = [correction.message, correction.updated_at ? `replaced ${correction.updated_at}` : null];
            document.getElementById(`${kind}-detail`).textContent = detail.filter(Boolean).join(' \u00b7 ');
            upload.zone.classList.toggle('disabled', !upload.enabled);
            upload.input.disabled = !upload.enabled;
        }

        async function uploadCorrection(kind, file) {
            if (!correctionUploads[kind].enabled) {
                showCorrectionFeedback(kind, `This analyzer session does not accept ${kind} uploads.`, false);
                return;
            }
            showCorrectionFeedback(kind, `Uploading ${file.name}...`, true);
            try {
                const response = await fetch(`${kind}?name=${encodeURIComponent(file.name)}`, {
                    method: 'POST',
                    headers: { 'Content-Type': 'text/csv' },
                    body: await file.text(),
                });
                const reply = await response.json().catch(() => ({ error: response.statusText }));
                if (response.ok) {
                    showCorrectionFeedback(kind, `Now ${correctionVerbs[kind]} ${reply.source}: ${reply.message}.`, true);
                } else {
                    showCorrectionFeedback(kind, `Rejected ${file.name}: ${reply.error}`, false);
                }
            } catch (error) {
                showCorrectionFeedback(kind, `Upload failed: ${error}`, false);
            }
        }

        for (const kind of Object.keys(correctionVerbs)) {
            const zone = document.getElementById(`${kind}-upload`);
            const input = document.getElementById(`${kind}-file`);
            correctionUploads[kind] = { zone, input, enabled: false };
            input.addEventListener('change', () => {
                if (input.files.length > 0) {
                    uploadCorrection(kind, input.files[0]);
                }
                // Cleared so choosing the same file again, e.g. after editing it, still uploads.
                input.value = '';
            });
            zone.addEventListener('dragover', (event) => {
                event.preventDefault();
                zone.classList.add('dragging');
            });
            zone.addEventListener('dragleave', () => zone.classList.remove('dragging'));
            zone.addEventListener('drop', (event) => {
                event.preventDefault();
                zone.classList.remove('dragging');
                if (event.dataTransfer.files.length > 0) {
                    uploadCorrection(kind, event.dataTransfer.files[0]);
                }
            });
        }

        async function refresh() {
            if (interactionDepth > 0) {
                return;
            }
            const response = await fetch('state', { cache: 'no-store' });
            const payload = await response.json();
            const status = payload.status;
            latestPayload = payload;
            const relativeSeries = toGapSeries(payload.q_values, payload.relative_uncertainty);
            renderIntensity(payload);
            initializeXAxisBounds(relativeChart, payload.q_values);
            relativeChart.data.datasets[0].data = relativeSeries;
            relativeChart.update('none');
            renderStatistics(payload);
            refreshStatisticsMap();
            renderCorrection('background', payload.background);
            renderCorrection('normalization', payload.normalization);
            const statusElement = document.getElementById('status');
            const runStateElement = document.getElementById('run-state');
            const isClosed = payload.closed;
            statusElement.textContent = isClosed ? 'Analysis complete' : 'Streaming updates';
            statusElement.className = isClosed ? 'status-complete' : 'status-live';
            runStateElement.textContent = isClosed ? 'Complete' : 'Streaming';
            runStateElement.style.background = isClosed ? '#fff4e5' : '#edf6ee';
            runStateElement.style.borderColor = isClosed ? '#f0d3a6' : '#cfe4d2';
            runStateElement.style.color = isClosed ? '#8a5a00' : '#2f6b3b';
            document.getElementById('update-count').textContent = status.update_count.toLocaleString();
            document.getElementById('total-counts').textContent = formatMagnitude(status.total_counts);
            document.getElementById('nonzero-bins').textContent = status.nonzero_bins.toLocaleString();
            document.getElementById('max-intensity').textContent = formatMagnitude(status.max_intensity);
            document.getElementById('mean-relative-uncertainty').textContent = status.mean_relative_uncertainty.toLocaleString(undefined, { maximumFractionDigits: 4 });
            document.getElementById('elapsed-seconds').textContent = status.elapsed_seconds.toLocaleString(undefined, { maximumFractionDigits: 1 });
            document.getElementById('proton-charge').textContent = status.proton_charge_pc.toLocaleString(undefined, { maximumFractionDigits: 0 });
            document.getElementById('q-range').textContent = formatRange(payload.q_values);
            document.getElementById('bin-count').textContent = payload.q_values.length.toLocaleString();
        }

        refresh();
        setInterval(refresh, 500);
    </script>
</body>
</html>
"""
