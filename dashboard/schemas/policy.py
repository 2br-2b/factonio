"""Wire models of `GET /v2/policy` and the repository settings it shares with `GET /v2/repos` (exported through
`dashboard/schemas/__init__.py`)."""

from typing import Literal, Optional

from pydantic import Field, model_validator

from .wire import Wire

PolicySource = Literal["repo", "global", "default", "invalid"]


class PolicyFieldV2(Wire):
    """One inheritable setting: the stored ``value`` at this level, the ``inherited`` one, the ``effective`` one and
    where it comes from (precedence repo > global > default; ``invalid`` fails closed, ``ask`` for approval policies)."""

    value: str | int | None
    inherited: str | int | None
    effective: str | int | None
    source: PolicySource


class ModelFieldV2(Wire):
    """One phase model: ``{value, inherited, effective, source}`` plus its vendor family, short model id and read-only
    reasoning effort (a level or ``None``; ``reasoning_effort_source`` ``invalid`` when the stored value is rejected)."""

    value: Optional[str]
    inherited: Optional[str]
    effective: Optional[str]
    source: PolicySource
    vendor: Optional[str]
    model_short: Optional[str]
    reasoning_effort: Optional[str]
    reasoning_effort_source: PolicySource


class PolicyFieldsV2(Wire):
    """Every inheritable repository setting; the approval policies never resolve to ``auto`` by a fallback."""

    merge_policy: PolicyFieldV2
    merge_method: PolicyFieldV2
    publish_policy: PolicyFieldV2
    max_retries: PolicyFieldV2
    gate_verify_on_ci: PolicyFieldV2
    overlap_rebase_policy: PolicyFieldV2
    default_rigor: PolicyFieldV2
    design_provider: PolicyFieldV2
    design_approval: PolicyFieldV2
    o11y_check: PolicyFieldV2
    flag_audit: PolicyFieldV2

    @model_validator(mode="after")
    def _never_auto_by_fallback(self) -> "PolicyFieldsV2":
        for name in ("merge_policy", "publish_policy", "design_approval"):
            field = getattr(self, name)
            if field.effective not in ("ask", "auto") or (field.source == "invalid" and field.effective != "ask"):
                raise ValueError(f"{name} must resolve to ask or auto, and to ask when invalid")
        return self


class PolicyDefaultsV2(PolicyFieldsV2):
    """Every inheritable repository setting at the global level."""


class VerifyPanelMemberV2(Wire):
    label: str; vendor: Optional[str]; model_short: Optional[str]; reasoning_effort: Optional[str]


class VerifyPanelV2(Wire):
    source: PolicySource; valid: bool; warning: Optional[str]; advisories: list[str]; members: list[VerifyPanelMemberV2]


class WatchdogPolicyV2(Wire):
    interval_minutes: int; stale_heartbeat_minutes: int; initial_progress_minutes: int


class DoctorCheckV2(Wire):
    name: str; ok: bool


class DoctorSummaryV2(Wire):
    """Path-free Doctor summary: no ``detail`` text."""

    ok: bool; failing: list[str]; warnings_count: int; checks: list[DoctorCheckV2]


class OtlpEndpointV2(Wire):
    """Global OTLP collector: ``value`` only when valid (an invalid one is never echoed), ``effective`` its traces URL."""

    value: Optional[str]
    effective: Optional[str]
    source: Literal["global", "default", "invalid"]


class TelemetryPolicyV2(Wire):
    """Trace export (OTLP), server-resolved and fail-closed: never a file path, an invalid endpoint or a header; only
    the number of auth headers the env configures."""

    otlp_export: PolicyFieldV2
    otlp_endpoint: OtlpEndpointV2
    file_sink: Literal["default", "custom", "invalid"]
    sinks: list[Literal["file", "http"]]
    auth_header_env: list[str]
    auth_headers_configured: int
    warnings: list[str]


class SharedResourceV2(Wire):
    """One owner-configured shared resource: its slot names and live use from `resources.db`."""

    name: str
    slots: list[str]
    in_use: int = Field(ge=0)
    queued: int = Field(ge=0)
    busy: list[str] = Field(description="Labels held right now, including removed slots still finishing.")


class ResourcesPolicyV2(Wire):
    """`settings.resources` (no items and the validation ``error`` when it is invalid), ``settings.resources_tab``, and
    the name and slot rules in words for the editor."""

    tab: bool
    name_hint: str
    slot_hint: str
    items: list[SharedResourceV2]
    error: Optional[str]


class ResourceUserV2(Wire):
    """A Card holding or waiting for a slot; ``title`` and ``workstream`` are empty once the board drops the Card."""

    card_id: Optional[str]; title: str; workstream: str; hook: str; repo: str
    since: float = Field(description="Epoch seconds: when the slot was taken, or when the Card joined the queue.")


class ResourceQueueEntryV2(ResourceUserV2):
    needed: int = Field(ge=1)


class ResourceSlotV2(Wire):
    label: str
    holder: Optional[ResourceUserV2]


class ResourceBoardItemV2(Wire):
    name: str
    slots: list[ResourceSlotV2]
    retiring: list[ResourceSlotV2] = Field(description="Removed slots still held until their hooks end.")
    queue: list[ResourceQueueEntryV2]


class ResourcesBoardV2(Wire):
    """`GET /v2/resources`: each slot's holder and each resource's FIFO queue (oldest first)."""

    tab: bool
    items: list[ResourceBoardItemV2]
    error: Optional[str]


class ResourcesWriteResponseV2(Wire):
    """`PUT /v2/resources`: the saved shared resources."""

    ok: Literal[True]
    resources: ResourcesPolicyV2
    stopping: int = Field(ge=0, description="Hooks asked to stop because they held a slot the write removed.")


class PolicyResponse(Wire):
    """`GET /v2/policy`: global defaults, phase models, Verification Panel, precedence, watchdog, trace export, shared
    resources, Doctor."""

    defaults: PolicyDefaultsV2; phase_models: dict[str, ModelFieldV2]; verify_panel: VerifyPanelV2
    precedence: list[str]; watchdog: WatchdogPolicyV2; telemetry: TelemetryPolicyV2; doctor: DoctorSummaryV2
    resources: ResourcesPolicyV2
