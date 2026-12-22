"""Additions to the generated OpenAPI document."""

from typing import Any

from fastapi import FastAPI
from fastapi.openapi.utils import get_openapi
from pydantic.json_schema import models_json_schema

from callbacks.api.problems import Problem
from callbacks.api.schemas import AsyncRequest, RotateRequest, SignupRequest, SyncRequest

_REF_TEMPLATE = "#/components/schemas/{model}"
# FastAPI collects schemas only from declared parameters and response models.
# Request bodies are read in a dependency, and errors use their own media
# type, so these models are added by hand.
_EXTRA_MODELS = (SyncRequest, AsyncRequest, SignupRequest, RotateRequest, Problem)


def json_request_body(schema_name: str, *, required: bool = True) -> dict[str, Any]:
    """Returns the ``openapi_extra`` value that documents a JSON request body."""
    schema = {"$ref": _REF_TEMPLATE.format(model=schema_name)}
    content = {"application/json": {"schema": schema}}
    return {"requestBody": {"required": required, "content": content}}


def build_openapi(app: FastAPI) -> dict[str, Any]:
    document = get_openapi(
        title=app.title,
        version=app.version,
        summary=app.summary,
        description=app.description,
        routes=app.routes,
        tags=app.openapi_tags,
    )
    _, extra = models_json_schema(
        [(model, "validation") for model in _EXTRA_MODELS], ref_template=_REF_TEMPLATE
    )
    document["components"]["schemas"].update(extra["$defs"])
    return document
