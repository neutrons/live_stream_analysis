from pydantic import BaseModel, ConfigDict, Field


class HistogramEventPayload(BaseModel):
    model_config = ConfigDict(extra="forbid")

    q: list[float]
    intensity: list[float]
    error: list[float]
    # Each event is also a point on the error-decay curve, so a subscriber can accumulate
    # them and forecast how long the run needs to reach a target error in q-space.
    elapsed_seconds: float | None = None
    proton_charge_pc: float | None = None
    mean_relative_uncertainty: float | None = None


class RunCompleteEventPayload(BaseModel):
    model_config = ConfigDict(extra="forbid")

    instrument: str | None = None
    ipts: int | None = None
    run_number: int | None = None


# INTERSECT capability name shared by every instrument's analyzer; instances are told apart by
# their hierarchy system (e.g. ornl.neutrons.nomad.… vs ornl.neutrons.powgen.…).
CAPABILITY_NAME = "livestreamanalysis"


class RunMetadata(BaseModel):
    model_config = ConfigDict(extra="forbid")

    instrument: str | None = None
    ipts: int | None = None
    run_number: int | None = None


class ServiceStatusPayload(BaseModel):
    model_config = ConfigDict(extra="forbid")

    status: str


class IntersectConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    service_name: str = Field(default="live-stream-analysis")
    publish_interval_seconds: int = Field(default=5, ge=1)
    histogram_event_name: str
    run_complete_event_name: str
    hierarchy: dict[str, str] = Field(default_factory=dict)
    broker: dict[str, str | int | bool] = Field(default_factory=dict)
    data_store: dict[str, str | int | bool] = Field(default_factory=dict)


class CsvTextRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    csv_text: str = Field(min_length=1)


class StartAdaraFileReadRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    release: bool = True


class UpdateResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    status: str
    kind: str
    # A one-line summary of what was applied, e.g. how many bins a background covers.
    message: str | None = None


class StartAdaraFileReadResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    status: str
    kind: str
    released: bool


CsvTextRequest.model_rebuild()
StartAdaraFileReadRequest.model_rebuild()
StartAdaraFileReadResponse.model_rebuild()
UpdateResponse.model_rebuild()
ServiceStatusPayload.model_rebuild()
