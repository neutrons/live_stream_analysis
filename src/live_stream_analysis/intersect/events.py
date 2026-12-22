import re

from ..statistics import StatisticsSample
from .data_models import HistogramEventPayload, RunCompleteEventPayload, RunMetadata


def build_histogram_payload(
    q_values: list[float],
    intensities: list[float],
    errors: list[float],
    sample: StatisticsSample | None = None,
) -> HistogramEventPayload:
    return HistogramEventPayload(
        q=q_values,
        intensity=intensities,
        error=errors,
        elapsed_seconds=sample.elapsed_seconds if sample is not None else None,
        proton_charge_pc=sample.proton_charge_pc if sample is not None else None,
        mean_relative_uncertainty=sample.mean_relative_uncertainty if sample is not None else None,
    )


def build_run_complete_payload(metadata: RunMetadata) -> RunCompleteEventPayload:
    return RunCompleteEventPayload(**metadata.model_dump())


def infer_run_metadata(args) -> RunMetadata:
    source = args.adara_file
    if source is None and args.nexus_file:
        source = args.nexus_file[0]
    run_number = _extract_run_number(source) if source is not None else None
    ipts = _extract_ipts(source) if source is not None else None
    return RunMetadata(instrument=getattr(args, "instrument", None), ipts=ipts, run_number=run_number)


def _extract_run_number(source: str | None) -> int | None:
    if not source:
        return None
    # "run-243451" in a path, or an SNS file prefix such as NOM_243708 or PG3_51234 (but not
    # the IPTS-12345 proposal directory, which _extract_ipts reads).
    match = re.search(r"run[-_](\d+)|(?<![A-Za-z0-9])(?!IPTS[-_])[A-Z][A-Z0-9]*[_-](\d+)", source)
    if match is None:
        return None
    for group in match.groups():
        if group is not None:
            return int(group)
    return None


def _extract_ipts(source: str | None) -> int | None:
    if not source:
        return None
    match = re.search(r"IPTS[-_](\d+)", source, re.IGNORECASE)
    if match is None:
        return None
    return int(match.group(1))
