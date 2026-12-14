"""The strict base every dashboard wire model extends."""

from pydantic import BaseModel, ConfigDict


class Wire(BaseModel):
    """Base of every wire model: unknown keys are rejected and nothing is coerced."""

    model_config = ConfigDict(extra="forbid", strict=True)
