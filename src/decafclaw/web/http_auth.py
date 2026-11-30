"""Shared HTTP auth helpers for web route modules.

The ``_authenticated`` decorator and the username lookup are cross-cutting:
every per-resource route module (see ``workspace_routes.py``) applies them, and
so does the still-monolithic ``http_server``. They live in this leaf module —
which depends only on :mod:`decafclaw.web.auth` and Starlette/FastAPI — so both
``http_server`` and the resource modules can import them at module level without
a circular import.

Handlers read their dependencies off ``request.app.state`` (populated by
``create_app``); the decorator only resolves the authenticated username.
"""

import functools
import inspect

from fastapi import Request
from starlette.responses import JSONResponse


def _get_username(request: Request) -> str | None:
    """Resolve the authenticated username from session cookies, or ``None``.

    The single lookup primitive behind :func:`_authenticated`: it returns the
    username for a valid session, or ``None`` when there is no valid session.
    """
    from .auth import get_current_user

    return get_current_user(request, request.app.state.config)


def _authenticated(handler):
    """Decorator: extracts the authenticated username, 401 if missing.

    Forwards to ``handler(request, username, ...)``. Reads the active
    ``Config`` off ``request.app.state``, set up by ``create_app``.

    The wrapper is signature-transparent: FastAPI inspects the wrapped
    handler's parameters (minus ``username``) and return annotation, so a
    decorated route keeps the path/query params, operation ID, docstring, and
    response schema it would have without the decorator.
    """

    async def wrapper(**kwargs):
        username = _get_username(kwargs["request"])
        if not username:
            return JSONResponse({"error": "not authenticated"}, status_code=401)
        kwargs["username"] = username
        return await handler(**kwargs)

    # Set before wraps: functools.wraps copies the handler's (empty) __dict__
    # over this one, which would otherwise drop the attribute.
    signature = inspect.signature(handler)
    params = [p for name, p in signature.parameters.items() if name != "username"]
    wrapper.__signature__ = inspect.Signature(params, return_annotation=signature.return_annotation)
    return functools.wraps(handler)(wrapper)
