import json
import re
import shutil
import subprocess
from pathlib import Path

import yaml

from decafclaw.config import Config
from decafclaw.http_server import create_app

_HTTP_METHODS = ("delete", "get", "head", "options", "patch", "post", "put")

# Prepended to the esbuild bundle so the generated-vs-authored boundary is
# visible in the committed file. check-js gates drift against it (Makefile).
# esbuild appends its own newline after the banner, so omit a trailing one.
GENERATED_BANNER = (
    "// DO NOT EDIT — regenerate via 'make gen-api-client'\n"
    "// Source: lib/api-client/index.ts (esbuild bundle of the generated client)"
)


def normalize_codegen_literals(value) -> None:
    """Expose OpenAPI 3.1 string constants to the TypeScript generator.

    Pydantic emits ``Literal["value"]`` as ``const``. The stock generator
    ignores that keyword but preserves a single-value ``enum``, so normalize
    the schema generically instead of copying literal values into a second
    client-side contract.
    """
    if isinstance(value, dict):
        constant = value.get("const")
        if isinstance(constant, str) and "enum" not in value:
            value["enum"] = [constant]
            del value["const"]
        for child in value.values():
            normalize_codegen_literals(child)
    elif isinstance(value, list):
        for child in value:
            normalize_codegen_literals(child)


def normalize_operation_ids(schema) -> None:
    """Make multi-method routes emit deterministic, unique operation IDs.

    FastAPI derives a route's unique ID from ``list(route.methods)[0]``, and
    ``route.methods`` is a set whose iteration order follows the per-process
    hash seed. A route registered for several methods therefore flips its ID
    suffix (``..._get`` vs ``..._post``) on every regeneration, and all of
    its operations share one ID. Rewrite each operation's ID from the method
    actually serving it so the generated client is stable and unambiguous.
    Path items without duplicate IDs are left untouched.
    """
    for item in schema.get("paths", {}).values():
        if not isinstance(item, dict):
            continue
        operations = {m: item[m] for m in _HTTP_METHODS if isinstance(item.get(m), dict)}
        ids = [op.get("operationId") for op in operations.values()]
        if len(ids) < 2 or len(set(ids)) == len(ids):
            continue
        for method, op in operations.items():
            operation_id = op.get("operationId") or ""
            base = re.sub(r"_(get|post|put|patch|delete|head|options)$", "", operation_id)
            op["operationId"] = f"{base}_{method}"


def add_discard_overload(service: Path, method_name: str, verb: str, url: str) -> None:
    """Derive both response call modes from the generated signature, never copy its types.

    Some callers read JSON; others only wait for HTTP success. The stock generator
    has no per-call option to skip decoding an unused response body.
    """
    source = service.read_text()
    # The generator puts zero-argument signatures on one line.
    source = source.replace(f"public static {method_name}():", f"public static {method_name}(\n    ):")
    pattern = (
        rf"    public static {re.escape(method_name)}\(\n"
        r"(?P<parameters>.*?)    \): CancelablePromise<(?P<response>[^>]+)> \{"
    )

    def overload(match: re.Match) -> str:
        method = f"    public static {method_name}(\n"
        parameters = match["parameters"]
        response = match["response"]
        return (
            method
            + parameters
            + f"    ): CancelablePromise<{response}>;\n"
            + method
            + parameters
            + "        discardResponse: true,\n    ): CancelablePromise<void>;\n"
            + method
            + parameters
            + "        discardResponse = false,\n"
            + f"    ): CancelablePromise<{response} | void> {{"
        )

    source, count = re.subn(pattern, overload, source, flags=re.DOTALL)
    if count != 1:
        raise ValueError(f"Expected exactly one generated {method_name} method")
    marker = f"            method: '{verb}',\n            url: '{url}',"
    if source.count(marker) != 1:
        raise ValueError(f"Expected exactly one generated {verb} {url} request")
    service.write_text(source.replace(marker, "            discardResponse,\n" + marker))


def repair_arbitrary_json_types(static: Path) -> None:
    """Keep arbitrary JSON explicit when the stock generator emits ``any``.

    Pydantic's ``JsonValue`` schema is intentionally unconstrained. The client
    generator turns that component into an empty object and turns an embedded
    JSON object in a request into ``Record<string, any>``. Both erase checking
    beyond the intended arbitrary-data boundary. Repair those generated forms
    to ``unknown`` / ``JsonValue`` while leaving the generated operation and
    all structural canvas fields intact.
    """
    json_value = static / "lib/api-client/models/JsonValue.ts"
    source = json_value.read_text()
    old = "export type JsonValue = {\n};"
    if source.count(old) != 1:
        raise ValueError("Expected exactly one generated empty JsonValue type")
    json_value.write_text(source.replace(old, "export type JsonValue = unknown;"))

    service = static / "lib/api-client/services/DefaultService.ts"
    source = service.read_text()
    import_marker = "import type { ContextDiagnosticsResponse }"
    if source.count(import_marker) != 1:
        raise ValueError("Expected generated service import marker")
    json_import = "import type { JsonValue } from '../models/JsonValue';"
    if json_import not in source:
        source = source.replace(import_marker, json_import + "\n" + import_marker)
    # Arbitrary-JSON request bodies: repair each method whose Pydantic
    # ``dict[str, object]`` field the stock generator emits as
    # ``Record<string, any>``.
    old_data = "            data: Record<string, any>;"
    for method_name in (
        "postCanvasNewTabApiCanvasConvIdNewTabPost",
        "postStickyStateApiStickyConvIdPost",
    ):
        method_start = source.index(f"    public static {method_name}(")
        method_end = source.index("    /**", method_start)
        method = source[method_start:method_end]
        if method.count(old_data) == 1:
            method = method.replace(old_data, "            data: Record<string, JsonValue>;")
        elif "            data:" in method:
            raise ValueError(f"Unexpected generated {method_name} arbitrary data field")
        # A contract-change test can deliberately rename ``data``. Leave that
        # incompatible generated signature alone so tsc reports the unchanged
        # caller rather than the generator masking it with its own failure.
        source = source[:method_start] + method + source[method_end:]
    service.write_text(source)


def add_native_workspace_url_builder(static: Path) -> None:
    """Emit a URL builder whose path type comes from the generated operation."""
    index = static / "lib/api-client/index.ts"
    source = index.read_text()
    service_export = "export { DefaultService } from './services/DefaultService';"
    if source.count(service_export) != 1:
        raise ValueError("Expected generated DefaultService export")
    addition = """
import { DefaultService as __DefaultService } from './services/DefaultService';

type NativeWorkspacePath = Parameters<
    typeof __DefaultService.serveWorkspaceFileApiWorkspacePathGet
>[0];

/** Build the native workspace URL while retaining each caller's URL semantics. */
export const buildNativeWorkspaceUrl = (
    path: NativeWorkspacePath,
    mode: 'segments' | 'raw' = 'segments',
): string => {
    const pathText = String(path);
    const suffix = mode === 'raw'
        ? pathText
        : pathText.split('/').map(encodeURIComponent).join('/');
    return `/api/workspace/${suffix}`;
};
"""
    index.write_text(source.replace(service_export, service_export + addition))


def dump_openapi():
    app = create_app(Config(), None, None, None)
    openapi_schema = app.openapi()
    normalize_codegen_literals(openapi_schema)
    normalize_operation_ids(openapi_schema)

    with open("openapi.json", "w") as f:
        json.dump(openapi_schema, f, indent=2)

    with open("openapi.yaml", "w") as f:
        yaml.dump(openapi_schema, f, sort_keys=False)

    static = Path("src/decafclaw/web/static")
    cmd = [
        str(static / "node_modules/.bin/openapi"),
        "--input",
        "openapi.json",
        "--output",
        "src/decafclaw/web/static/lib/api-client",
        "--client",
        "fetch",
    ]
    subprocess.run(cmd, check=True)
    repair_arbitrary_json_types(static)
    add_native_workspace_url_builder(static)
    for method, verb, url in (
        ("postCanvasNewTabApiCanvasConvIdNewTabPost", "POST", "/api/canvas/{conv_id}/new_tab"),
        ("postCanvasActiveTabApiCanvasConvIdActiveTabPost", "POST", "/api/canvas/{conv_id}/active_tab"),
        ("postCanvasCloseTabApiCanvasConvIdCloseTabPost", "POST", "/api/canvas/{conv_id}/close_tab"),
        ("notificationsMarkReadApiNotificationsIdReadPost", "POST", "/api/notifications/{id}/read"),
        ("notificationsMarkAllReadApiNotificationsReadAllPost", "POST", "/api/notifications/read-all"),
        ("authLogoutApiAuthLogoutPost", "POST", "/api/auth/logout"),
        ("authMeApiAuthMeGet", "GET", "/api/auth/me"),
        ("archiveConversationApiConversationsIdArchivePost", "POST", "/api/conversations/{id}/archive"),
        ("unarchiveConversationApiConversationsIdUnarchivePost", "POST", "/api/conversations/{id}/unarchive"),
        ("deleteConversationApiConversationsIdDelete", "DELETE", "/api/conversations/{id}"),
        ("renameConversationApiConversationsIdPatch", "PATCH", "/api/conversations/{id}"),
        ("createConvFolderApiConversationsFoldersPost", "POST", "/api/conversations/folders"),
        ("deleteConvFolderApiConversationsFoldersPathDelete", "DELETE", "/api/conversations/folders/{path}"),
        ("renameConvFolderApiConversationsFoldersPathPut", "PUT", "/api/conversations/folders/{path}"),
        ("workspaceDeleteApiWorkspacePathDelete", "DELETE", "/api/workspace/{path}"),
        ("vaultCreateApiVaultPost", "POST", "/api/vault"),
        ("vaultCreateFolderApiVaultFoldersPost", "POST", "/api/vault/folders"),
        ("vaultWriteApiVaultPagePut", "PUT", "/api/vault/{page}"),
        ("vaultDeleteApiVaultPageDelete", "DELETE", "/api/vault/{page}"),
        ("schedulesUpdateApiSchedulesNamePut", "PUT", "/api/schedules/{name}"),
        ("schedulesRunApiSchedulesNameRunPost", "POST", "/api/schedules/{name}/run"),
        ("schedulesResetApiSchedulesNameOverlayDelete", "DELETE", "/api/schedules/{name}/overlay"),
    ):
        add_discard_overload(static / "lib/api-client/services/DefaultService.ts", method, verb, url)
    service = static / "lib/api-client/services/DefaultService.ts"
    source = service.read_text()
    source = "import { textRequest as __textRequest } from '../core/request';\n" + source
    # Only the documented text operation uses this strictly string transport.
    pattern = r"(public static exportConversationApiConversationsIdExportGet\([\s\S]*?return )__request"
    source, count = re.subn(pattern, r"\1__textRequest", source)
    if count != 1:
        raise ValueError("Expected exactly one generated text export method")
    service.write_text(source)
    # Preserve the stock transport outside migrated conversation operations.
    # The adapter uses generated helpers but retains those callers' encoding and
    # error behavior without mutating the shared OpenAPI configuration.
    core = static / "lib/api-client/core"
    (core / "request.ts").replace(core / "generated-request.ts")
    shutil.copyfile("scripts/sticky_api_request.ts", core / "request.ts")
    # Bundle only the generated runtime. The adjacent index.ts preserves
    # response types for checkJs callers importing index.js.
    subprocess.run(
        [
            str(static / "node_modules/.bin/esbuild"),
            str(static / "lib/api-client/index.ts"),
            "--bundle",
            "--format=esm",
            "--platform=browser",
            "--target=es2022",
            "--banner:js=" + GENERATED_BANNER,
            "--outfile=" + str(static / "lib/api-client/index.js"),
        ],
        check=True,
    )


if __name__ == "__main__":
    dump_openapi()
