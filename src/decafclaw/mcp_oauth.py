"""OAuth token storage for MCP HTTP servers (#36).

The MCP SDK's ``OAuthClientProvider`` (``mcp.client.auth``) handles discovery,
dynamic client registration, PKCE, and refresh — but it delegates persistence
to a ``TokenStorage``. This module supplies the file-based implementation:
one JSON file per server under ``data/{agent_id}/mcp_oauth/``.

The store lives in the admin data directory on purpose: the agent must not be
able to read or change its own credentials, so ``secret_policy`` refuses every
admin-tool operation on ``mcp_oauth/**`` (and the shell read-only tier treats
the directory as a credential store). To remove an authorization, an admin
deletes the file by hand.

SDK gap workaround (pinned by tests/test_mcp_oauth.py): ``OAuthClientProvider``
loads stored tokens without an expiry, so after a restart an expired access
token counts as valid and the SDK forces a full re-authorization instead of a
refresh. ``FileTokenStorage`` records ``token_expires_at`` beside the tokens;
the registry restores it onto ``provider.context.token_expiry_time`` before
first use so a restart refreshes without user action.
"""

import json
import logging
import os
import tempfile
import time
from pathlib import Path
from typing import Any

from mcp.shared.auth import OAuthClientInformationFull, OAuthToken

log = logging.getLogger(__name__)

# Directory under data/{agent_id}/ holding one token file per server.
OAUTH_DIR = "mcp_oauth"

# The redirect URI is not configurable: it is always
# {config.http_callback_base}{OAUTH_CALLBACK_PATH}.
OAUTH_CALLBACK_PATH = "/api/mcp/oauth/callback"


class FileTokenStorage:
    """SDK ``TokenStorage`` backed by one JSON file per server.

    File layout::

        {
          "tokens": {...OAuthToken JSON...},
          "token_expires_at": <unix time or null>,
          "client_info": {...OAuthClientInformationFull JSON...}
        }

    Writes go through a temp file plus ``os.replace`` so readers never see a
    torn file. The directory is created mode ``0700`` and the file mode
    ``0600``. A corrupt or unreadable file is treated as empty (debug log),
    never as a crash.
    """

    def __init__(self, agent_path: Path | str, server_name: str):
        self._path = Path(agent_path) / OAUTH_DIR / f"{server_name}.json"

    @property
    def path(self) -> Path:
        """The token file for this server."""
        return self._path

    # -- internals -----------------------------------------------------------

    def _read(self) -> dict:
        try:
            data = json.loads(self._path.read_text())
        except FileNotFoundError:
            return {}
        except (json.JSONDecodeError, OSError) as exc:
            log.debug("MCP OAuth token file %s unreadable (%s); treating as empty", self._path, exc)
            return {}
        if not isinstance(data, dict):
            log.debug("MCP OAuth token file %s is not an object; treating as empty", self._path)
            return {}
        return data

    def _write(self, data: dict) -> None:
        self._path.parent.mkdir(parents=True, exist_ok=True)
        # mkdir(mode) is subject to umask; enforce 0700 on the store directory.
        try:
            os.chmod(self._path.parent, 0o700)
        except OSError as exc:
            log.debug("MCP OAuth directory %s chmod failed: %s", self._path.parent, exc)
        # mkstemp creates the temp file 0600; os.replace preserves the mode.
        fd, tmp_name = tempfile.mkstemp(prefix=f".{self._path.name}.", dir=self._path.parent)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump(data, handle, indent=2)
                handle.write("\n")
            os.replace(tmp_name, self._path)
        except BaseException:
            try:
                os.unlink(tmp_name)
            except OSError:
                pass
            raise

    @staticmethod
    def _model_from(value: Any, model: type):
        """Validate a stored JSON object into an SDK model, or None when absent/invalid."""
        if not isinstance(value, dict):
            return None
        try:
            return model.model_validate(value)
        except Exception as exc:  # pydantic ValidationError and friends
            log.debug("MCP OAuth stored %s invalid (%s); treating as absent", model.__name__, exc)
            return None

    # -- TokenStorage protocol ----------------------------------------------

    async def get_tokens(self) -> OAuthToken | None:
        return self._model_from(self._read().get("tokens"), OAuthToken)

    async def set_tokens(self, tokens: OAuthToken) -> None:
        data = self._read()
        data["tokens"] = tokens.model_dump(mode="json")
        data["token_expires_at"] = time.time() + tokens.expires_in if tokens.expires_in is not None else None
        self._write(data)

    async def get_client_info(self) -> OAuthClientInformationFull | None:
        return self._model_from(self._read().get("client_info"), OAuthClientInformationFull)

    async def set_client_info(self, client_info: OAuthClientInformationFull) -> None:
        data = self._read()
        data["client_info"] = client_info.model_dump(mode="json")
        self._write(data)

    # -- restart-refresh workaround -----------------------------------------

    def token_expiry_time(self) -> float | None:
        """The stored expiry timestamp, for restoring onto the provider after a restart."""
        value = self._read().get("token_expires_at")
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            return float(value)
        return None
