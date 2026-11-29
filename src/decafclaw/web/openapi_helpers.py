"""Shared OpenAPI schema helpers for web route modules.

Route registration happens at module import time, so a resource module cannot
import these from ``http_server`` (which imports the module's router first — a
circular import). They live in this leaf module, which depends only on
pydantic, so both ``http_server`` and the per-resource route modules can import
them at module level. See :mod:`decafclaw.web.http_auth` for the same pattern
applied to auth.
"""

from pydantic import BaseModel


def _request_schema(model: type[BaseModel]) -> dict:
    """Build schema-only request metadata with refs into OpenAPI components.

    ``model_json_schema`` collects nested definitions in a local ``$defs``
    block; the ref template points them at the global OpenAPI components
    instead, and the local ``$defs`` are dropped. The remaining refs (e.g.
    pydantic's special ``JsonValue`` type) resolve against components FastAPI
    registers for the response models that use them, so the generated spec
    stays self-contained.
    """
    schema = model.model_json_schema(ref_template="#/components/schemas/{model}")
    schema.pop("$defs", None)
    return schema
