"""One codebase, several instruments: nothing may assume NOMAD.

Each analyzer is told its instrument (``analyze --instrument``), and the dashboard must work
when served under a path prefix such as ``/nomad/`` or ``/powgen/`` behind a reverse proxy.
"""

from __future__ import annotations

import re
import urllib.request
from argparse import Namespace
from pathlib import Path

import pytest

from live_stream_analysis.analyzer.live_plot import (
    BrowserHistogramPlotter,
    _browser_plot_html,
    create_live_histogram_plotter,
)
from live_stream_analysis.intersect.config import build_client_config, build_service_config, load_intersect_config
from live_stream_analysis.intersect.data_models import IntersectConfig, RunMetadata
from live_stream_analysis.intersect.events import build_run_complete_payload, infer_run_metadata
from live_stream_analysis.intersect.service import LiveStreamAnalysisCapability
from live_stream_analysis.main import build_parser


def _intersect_config(hierarchy: dict[str, str]) -> IntersectConfig:
    return IntersectConfig(
        service_name="live-stream-analysis",
        publish_interval_seconds=5,
        histogram_event_name="histogram.updated",
        run_complete_event_name="run.completed",
        hierarchy=hierarchy,
        broker={"username": "guest", "password": "guest"},
        data_store={},
    )


# --- run metadata -----------------------------------------------------------------------------


def test_run_metadata_names_no_instrument_by_default():
    assert RunMetadata().instrument is None


def test_run_complete_payload_without_an_instrument_omits_it():
    payload = build_run_complete_payload(RunMetadata(run_number=51234))

    assert payload.model_dump(exclude_none=True) == {"run_number": 51234}


def test_infer_run_metadata_uses_the_configured_instrument():
    args = Namespace(
        adara_file=None,
        nexus_file=["/SNS/PG3/IPTS-33333/nexus/PG3_51234.nxs.h5"],
        instrument="powgen",
    )

    metadata = infer_run_metadata(args)

    assert metadata.instrument == "powgen"
    assert metadata.ipts == 33333
    assert metadata.run_number == 51234


def test_infer_run_metadata_without_an_instrument_names_none():
    args = Namespace(adara_file="/data/run-243451/sample.adara", nexus_file=None)

    assert infer_run_metadata(args).instrument is None


@pytest.mark.parametrize(
    ("path", "run_number"),
    [
        ("/tmp/NOM_243708.nxs.h5", 243708),
        ("/tmp/PG3_51234.nxs.h5", 51234),
        ("/tmp/PG3-51235_event.nxs", 51235),
    ],
)
def test_run_number_is_read_from_any_sns_file_prefix(path: str, run_number: int):
    assert infer_run_metadata(Namespace(adara_file=None, nexus_file=[path])).run_number == run_number


# --- INTERSECT identity -----------------------------------------------------------------------


def test_capability_name_is_instrument_neutral():
    # Instances are told apart by their hierarchy (…neutrons.nomad… vs …neutrons.powgen…).
    assert LiveStreamAnalysisCapability.intersect_sdk_capability_name == "livestreamanalysis"


def test_client_subscribes_to_the_capability_by_its_name(tmp_path: Path):
    config_path = tmp_path / "intersect.yaml"
    config_path.write_text(
        "events:\n  histogram: histogram.updated\n  run_complete: run.completed\n"
        "broker:\n  username: guest\n  password: guest\n",
        encoding="utf-8",
    )

    client_config = build_client_config(load_intersect_config(config_path))

    subscriptions = client_config.initial_message_event_config.services_to_start_listening_for_events
    assert {item.capability_name for item in subscriptions} == {"livestreamanalysis"}


def test_hierarchy_system_defaults_to_an_instrument_neutral_name():
    assert build_service_config(_intersect_config({})).hierarchy.system == "livestream"


def test_hierarchy_system_comes_from_the_config():
    assert build_service_config(_intersect_config({"system": "powgen"})).hierarchy.system == "powgen"


# --- analyze --instrument ---------------------------------------------------------------------


def _parse_analyze(*extra: str) -> Namespace:
    return build_parser().parse_args(["analyze", "--adara-stream", "bl11a-daq1.sns.gov", "31415", *extra])


def test_analyze_accepts_an_instrument():
    assert _parse_analyze("--instrument", "powgen").instrument == "powgen"


def test_analyze_instrument_is_optional():
    assert _parse_analyze().instrument is None


@pytest.mark.parametrize("bad", ["", "no spaces", "<script>", "x" * 33])
def test_analyze_rejects_instrument_names_that_are_not_simple_identifiers(bad: str):
    with pytest.raises(SystemExit):
        _parse_analyze("--instrument", bad)


# --- dashboard ---------------------------------------------------------------------------------


def test_dashboard_names_no_instrument_unless_told():
    html = _browser_plot_html()

    assert not re.search(r"\bNOM\b", html)
    assert ">nom<" not in html.lower()


def test_dashboard_title_shows_the_configured_instrument():
    html = _browser_plot_html(instrument="powgen")

    assert "<title>POWGEN Live Histogram</title>" in html
    assert ">POWGEN Live Histogram</h1>" in html


def test_dashboard_escapes_the_instrument_name():
    html = _browser_plot_html(instrument="a&b")

    assert "A&amp;B Live Histogram" in html
    assert "A&B" not in html


def test_dashboard_requests_use_relative_urls_so_it_works_under_a_path_prefix():
    # Served at /powgen/, fetch('/state') would leave the prefix; fetch('state') keeps it.
    html = _browser_plot_html()

    assert not re.search(r"fetch\(\s*[`'\"]/", html)
    assert re.search(r"fetch\(\s*'state'", html)
    assert re.search(r"fetch\(\s*`statistics-map\?", html)
    assert re.search(r"fetch\(\s*`\$\{kind\}\?", html)


def test_browser_plotter_serves_the_instrument_title():
    plotter = BrowserHistogramPlotter(0.0, 1.0, 2, "127.0.0.1", 0, open_browser=False, instrument="nomad")
    try:
        with urllib.request.urlopen(plotter.url, timeout=5) as response:
            html = response.read().decode("utf-8")
    finally:
        plotter.close()

    assert "<title>NOMAD Live Histogram</title>" in html


def test_create_live_histogram_plotter_passes_the_instrument_through(monkeypatch):
    captured: dict[str, object] = {}

    class _Recorder:
        def __init__(self, *_args, **kwargs):
            captured.update(kwargs)

    monkeypatch.setattr("live_stream_analysis.analyzer.live_plot.BrowserHistogramPlotter", _Recorder)
    args = Namespace(
        live_plot_mode="browser",
        histogram_q_min=0.0,
        histogram_q_bin_size=1.0,
        live_plot_host="127.0.0.1",
        live_plot_port=0,
        live_plot_no_open_browser=True,
        instrument="powgen",
    )

    create_live_histogram_plotter(args, 2)

    assert captured["instrument"] == "powgen"
