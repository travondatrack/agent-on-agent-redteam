from app.schemas.common import ApiModel, JsonObject


class HealthResponse(ApiModel):
    status: str
    service: str
    version: str


class ReadinessResponse(ApiModel):
    status: str
    components: JsonObject
