from typing import Any

from pydantic import BaseModel, ConfigDict

JsonObject = dict[str, Any]


class ApiModel(BaseModel):
    model_config = ConfigDict(from_attributes=True, extra="forbid")
