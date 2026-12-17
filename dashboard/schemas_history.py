# The additive /v2 retry-history wire models of `dashboard/schemas.py` (stdlib + Pydantic only, like it).
#
# Never imported: `dashboard/schemas.py` is loaded by file path, so it runs this file in its own namespace after its
# shared bases (``_Wire``, ``_FINITE_WIRE``, ``StageStatusV2``, ``ToneV2``, ``_non_blank_text``) and before the models
# that use these. The models below are therefore that module's own (its ``__module__``, ``__all__`` and OpenAPI).
# No module docstring: it would replace that module's ``__doc__``. The TYPE_CHECKING import is for mypy only.

from typing import TYPE_CHECKING, Any, Literal, Optional

from pydantic import Field, field_validator, model_validator

if TYPE_CHECKING:
    from dashboard.schemas import _FINITE_WIRE, StageStatusV2, ToneV2, _non_blank_text, _Wire


def _ensure(model: Any, ok: bool, message: str) -> Any:  # `model_validator` tail: ``model``, else ValueError
    if not ok:
        raise ValueError(message)
    return model


class RetrySummaryV2(_Wire):  # Build retries ``used`` of the effective ``limit`` (null: unknown, never max rounds), one mark per round, same-round ``reruns``
    used: int = Field(ge=0); limit: Optional[int] = Field(ge=0); rounds: list[StageStatusV2] = Field(min_length=1); reruns: int = Field(ge=0)

    @model_validator(mode="after")
    def _counted(self) -> "RetrySummaryV2":
        return _ensure(self, self.used + self.reruns > 0, "retry_summary is null when used and reruns are both zero")


class EarlierRunV2(_Wire):  # one earlier execution of a Card, oldest first: a short outcome word (never an error), its span
    label: str = Field(max_length=40); tone: ToneV2; active_seconds: Optional[int] = Field(ge=0)
    _text = field_validator("label")(staticmethod(_non_blank_text))


class MechanicalRunV2(_Wire):  # one receipt: Harness hooks (never Formal or CI), Formal (null: not run), wall time (null: unknown)
    model_config = _FINITE_WIRE
    state: StageStatusV2; harness_passed: int = Field(ge=0); harness_total: int = Field(ge=0)
    formal: Optional[Literal["pass", "fail", "skipped"]]; duration_seconds: Optional[float] = Field(ge=0)

    @model_validator(mode="after")
    def _counts(self) -> "MechanicalRunV2":
        return _ensure(self, self.harness_passed <= self.harness_total, "harness_passed must not exceed harness_total")


class MechanicalRoundV2(MechanicalRunV2): earlier_runs: list[MechanicalRunV2]  # replaced same-round receipts, oldest first


class CardV2(_Wire):
    """One card of a round: server-inferred ``vendor`` / ``model_short`` and integer timers (``anchor_epoch_ms``:
    start of the open run of a running card; live seconds = ``active_seconds + (now - anchor) / 1000``)."""

    id: str; phase: Optional[str]; title: str; status: str; verdict: Optional[str]; vendor: Optional[str]
    model_short: Optional[str]; active_seconds: Optional[int]; anchor_epoch_ms: Optional[int]; panel_id: Optional[str]
    superseded: bool = False; earlier_runs: list[EarlierRunV2] = Field(default_factory=list)  # replaced by a later non-Panel Card of the same built-in check in its round; oldest first, absent from an older backend


class RoundV2(_Wire):
    index: int; started_ms: Optional[int]; ended_ms: Optional[int]; duration_seconds: Optional[int]
    verdicts: dict[str, str]; cards: list[CardV2]; mechanical: Optional[MechanicalRoundV2] = None  # the round's governing receipt; absent from an older backend
