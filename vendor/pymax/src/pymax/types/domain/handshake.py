from pydantic import Field

from .base import CamelModel


class HandshakeResponse(CamelModel):
    calls_seed: int | None = None
    app_update_type: int | None = Field(alias="app-update-type", default=None)
