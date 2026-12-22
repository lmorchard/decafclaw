// DO NOT EDIT — regenerate via 'make gen-api-client'
// Source: lib/api-client/index.ts (esbuild bundle of the generated client)

// src/decafclaw/web/static/lib/api-client/core/ApiError.ts
var ApiError = class extends Error {
  url;
  status;
  statusText;
  body;
  request;
  constructor(request3, response, message) {
    super(message);
    this.name = "ApiError";
    this.url = response.url;
    this.status = response.status;
    this.statusText = response.statusText;
    this.body = response.body;
    this.request = request3;
  }
};

// src/decafclaw/web/static/lib/api-client/core/CancelablePromise.ts
var CancelError = class extends Error {
  constructor(message) {
    super(message);
    this.name = "CancelError";
  }
  get isCancelled() {
    return true;
  }
};
var CancelablePromise = class {
  #isResolved;
  #isRejected;
  #isCancelled;
  #cancelHandlers;
  #promise;
  #resolve;
  #reject;
  constructor(executor) {
    this.#isResolved = false;
    this.#isRejected = false;
    this.#isCancelled = false;
    this.#cancelHandlers = [];
    this.#promise = new Promise((resolve2, reject) => {
      this.#resolve = resolve2;
      this.#reject = reject;
      const onResolve = (value) => {
        if (this.#isResolved || this.#isRejected || this.#isCancelled) {
          return;
        }
        this.#isResolved = true;
        if (this.#resolve) this.#resolve(value);
      };
      const onReject = (reason) => {
        if (this.#isResolved || this.#isRejected || this.#isCancelled) {
          return;
        }
        this.#isRejected = true;
        if (this.#reject) this.#reject(reason);
      };
      const onCancel = (cancelHandler) => {
        if (this.#isResolved || this.#isRejected || this.#isCancelled) {
          return;
        }
        this.#cancelHandlers.push(cancelHandler);
      };
      Object.defineProperty(onCancel, "isResolved", {
        get: () => this.#isResolved
      });
      Object.defineProperty(onCancel, "isRejected", {
        get: () => this.#isRejected
      });
      Object.defineProperty(onCancel, "isCancelled", {
        get: () => this.#isCancelled
      });
      return executor(onResolve, onReject, onCancel);
    });
  }
  get [Symbol.toStringTag]() {
    return "Cancellable Promise";
  }
  then(onFulfilled, onRejected) {
    return this.#promise.then(onFulfilled, onRejected);
  }
  catch(onRejected) {
    return this.#promise.catch(onRejected);
  }
  finally(onFinally) {
    return this.#promise.finally(onFinally);
  }
  cancel() {
    if (this.#isResolved || this.#isRejected || this.#isCancelled) {
      return;
    }
    this.#isCancelled = true;
    if (this.#cancelHandlers.length) {
      try {
        for (const cancelHandler of this.#cancelHandlers) {
          cancelHandler();
        }
      } catch (error) {
        console.warn("Cancellation threw an error", error);
        return;
      }
    }
    this.#cancelHandlers.length = 0;
    if (this.#reject) this.#reject(new CancelError("Request aborted"));
  }
  get isCancelled() {
    return this.#isCancelled;
  }
};

// src/decafclaw/web/static/lib/api-client/core/OpenAPI.ts
var OpenAPI = {
  BASE: "",
  VERSION: "0.1.0",
  WITH_CREDENTIALS: false,
  CREDENTIALS: "include",
  TOKEN: void 0,
  USERNAME: void 0,
  PASSWORD: void 0,
  HEADERS: void 0,
  ENCODE_PATH: void 0
};

// src/decafclaw/web/static/lib/api-client/models/BookmarkEntry.ts
var BookmarkEntry;
((BookmarkEntry2) => {
  let kind;
  ((kind2) => {
    kind2["FILE"] = "file";
    kind2["DIR"] = "dir";
    kind2["PAGE"] = "page";
    kind2["FOLDER"] = "folder";
  })(kind = BookmarkEntry2.kind || (BookmarkEntry2.kind = {}));
})(BookmarkEntry || (BookmarkEntry = {}));

// src/decafclaw/web/static/lib/api-client/models/ConfigFileEntry.ts
var ConfigFileEntry;
((ConfigFileEntry2) => {
  let scope;
  ((scope2) => {
    scope2["ADMIN"] = "admin";
    scope2["WORKSPACE"] = "workspace";
  })(scope = ConfigFileEntry2.scope || (ConfigFileEntry2.scope = {}));
})(ConfigFileEntry || (ConfigFileEntry = {}));

// src/decafclaw/web/static/lib/api-client/models/FileCompletion.ts
var FileCompletion;
((FileCompletion2) => {
  let type;
  ((type2) => {
    type2["FILE"] = "file";
  })(type = FileCompletion2.type || (FileCompletion2.type = {}));
})(FileCompletion || (FileCompletion = {}));

// src/decafclaw/web/static/lib/api-client/models/McpCompletion.ts
var McpCompletion;
((McpCompletion2) => {
  let type;
  ((type2) => {
    type2["MCP"] = "mcp";
  })(type = McpCompletion2.type || (McpCompletion2.type = {}));
})(McpCompletion || (McpCompletion = {}));

// src/decafclaw/web/static/lib/api-client/models/ScheduleResponse.ts
var ScheduleResponse;
((ScheduleResponse2) => {
  let source_tier;
  ((source_tier2) => {
    source_tier2["ADMIN"] = "admin";
    source_tier2["WORKSPACE"] = "workspace";
    source_tier2["BUNDLED"] = "bundled";
    source_tier2["EXTRA"] = "extra";
  })(source_tier = ScheduleResponse2.source_tier || (ScheduleResponse2.source_tier = {}));
})(ScheduleResponse || (ScheduleResponse = {}));

// src/decafclaw/web/static/lib/api-client/models/VaultCompletion.ts
var VaultCompletion;
((VaultCompletion2) => {
  let type;
  ((type2) => {
    type2["VAULT"] = "vault";
  })(type = VaultCompletion2.type || (VaultCompletion2.type = {}));
})(VaultCompletion || (VaultCompletion = {}));

// src/decafclaw/web/static/lib/api-client/models/WorkspaceFileEntry.ts
var WorkspaceFileEntry;
((WorkspaceFileEntry2) => {
  let kind;
  ((kind2) => {
    kind2["TEXT"] = "text";
    kind2["IMAGE"] = "image";
    kind2["BINARY"] = "binary";
  })(kind = WorkspaceFileEntry2.kind || (WorkspaceFileEntry2.kind = {}));
})(WorkspaceFileEntry || (WorkspaceFileEntry = {}));

// src/decafclaw/web/static/lib/api-client/core/generated-request.ts
var isDefined = (value) => {
  return value !== void 0 && value !== null;
};
var isString = (value) => {
  return typeof value === "string";
};
var isStringWithValue = (value) => {
  return isString(value) && value !== "";
};
var isBlob = (value) => {
  return typeof value === "object" && typeof value.type === "string" && typeof value.stream === "function" && typeof value.arrayBuffer === "function" && typeof value.constructor === "function" && typeof value.constructor.name === "string" && /^(Blob|File)$/.test(value.constructor.name) && /^(Blob|File)$/.test(value[Symbol.toStringTag]);
};
var isFormData = (value) => {
  return value instanceof FormData;
};
var base64 = (str) => {
  try {
    return btoa(str);
  } catch (err) {
    return Buffer.from(str).toString("base64");
  }
};
var getQueryString = (params) => {
  const qs = [];
  const append = (key, value) => {
    qs.push(`${encodeURIComponent(key)}=${encodeURIComponent(String(value))}`);
  };
  const process = (key, value) => {
    if (isDefined(value)) {
      if (Array.isArray(value)) {
        value.forEach((v) => {
          process(key, v);
        });
      } else if (typeof value === "object") {
        Object.entries(value).forEach(([k, v]) => {
          process(`${key}[${k}]`, v);
        });
      } else {
        append(key, value);
      }
    }
  };
  Object.entries(params).forEach(([key, value]) => {
    process(key, value);
  });
  if (qs.length > 0) {
    return `?${qs.join("&")}`;
  }
  return "";
};
var getUrl = (config, options) => {
  const encoder = config.ENCODE_PATH || encodeURI;
  const path = options.url.replace("{api-version}", config.VERSION).replace(/{(.*?)}/g, (substring, group) => {
    if (options.path?.hasOwnProperty(group)) {
      return encoder(String(options.path[group]));
    }
    return substring;
  });
  const url = `${config.BASE}${path}`;
  if (options.query) {
    return `${url}${getQueryString(options.query)}`;
  }
  return url;
};
var getFormData = (options) => {
  if (options.formData) {
    const formData = new FormData();
    const process = (key, value) => {
      if (isString(value) || isBlob(value)) {
        formData.append(key, value);
      } else {
        formData.append(key, JSON.stringify(value));
      }
    };
    Object.entries(options.formData).filter(([_, value]) => isDefined(value)).forEach(([key, value]) => {
      if (Array.isArray(value)) {
        value.forEach((v) => process(key, v));
      } else {
        process(key, value);
      }
    });
    return formData;
  }
  return void 0;
};
var resolve = async (options, resolver) => {
  if (typeof resolver === "function") {
    return resolver(options);
  }
  return resolver;
};
var getHeaders = async (config, options) => {
  const [token, username, password, additionalHeaders] = await Promise.all([
    resolve(options, config.TOKEN),
    resolve(options, config.USERNAME),
    resolve(options, config.PASSWORD),
    resolve(options, config.HEADERS)
  ]);
  const headers = Object.entries({
    Accept: "application/json",
    ...additionalHeaders,
    ...options.headers
  }).filter(([_, value]) => isDefined(value)).reduce((headers2, [key, value]) => ({
    ...headers2,
    [key]: String(value)
  }), {});
  if (isStringWithValue(token)) {
    headers["Authorization"] = `Bearer ${token}`;
  }
  if (isStringWithValue(username) && isStringWithValue(password)) {
    const credentials = base64(`${username}:${password}`);
    headers["Authorization"] = `Basic ${credentials}`;
  }
  if (options.body !== void 0) {
    if (options.mediaType) {
      headers["Content-Type"] = options.mediaType;
    } else if (isBlob(options.body)) {
      headers["Content-Type"] = options.body.type || "application/octet-stream";
    } else if (isString(options.body)) {
      headers["Content-Type"] = "text/plain";
    } else if (!isFormData(options.body)) {
      headers["Content-Type"] = "application/json";
    }
  }
  return new Headers(headers);
};
var getRequestBody = (options) => {
  if (options.body !== void 0) {
    if (options.mediaType?.includes("/json")) {
      return JSON.stringify(options.body);
    } else if (isString(options.body) || isBlob(options.body) || isFormData(options.body)) {
      return options.body;
    } else {
      return JSON.stringify(options.body);
    }
  }
  return void 0;
};
var sendRequest = async (config, options, url, body, formData, headers, onCancel) => {
  const controller = new AbortController();
  const request3 = {
    headers,
    body: body ?? formData,
    method: options.method,
    signal: controller.signal
  };
  if (config.WITH_CREDENTIALS) {
    request3.credentials = config.CREDENTIALS;
  }
  onCancel(() => controller.abort());
  return await fetch(url, request3);
};
var getResponseHeader = (response, responseHeader) => {
  if (responseHeader) {
    const content = response.headers.get(responseHeader);
    if (isString(content)) {
      return content;
    }
  }
  return void 0;
};
var getResponseBody = async (response) => {
  if (response.status !== 204) {
    try {
      const contentType = response.headers.get("Content-Type");
      if (contentType) {
        const jsonTypes = ["application/json", "application/problem+json"];
        const isJSON = jsonTypes.some((type) => contentType.toLowerCase().startsWith(type));
        if (isJSON) {
          return await response.json();
        } else {
          return await response.text();
        }
      }
    } catch (error) {
      console.error(error);
    }
  }
  return void 0;
};
var catchErrorCodes = (options, result) => {
  const errors = {
    400: "Bad Request",
    401: "Unauthorized",
    403: "Forbidden",
    404: "Not Found",
    500: "Internal Server Error",
    502: "Bad Gateway",
    503: "Service Unavailable",
    ...options.errors
  };
  const error = errors[result.status];
  if (error) {
    throw new ApiError(options, result, error);
  }
  if (!result.ok) {
    const errorStatus = result.status ?? "unknown";
    const errorStatusText = result.statusText ?? "unknown";
    const errorBody = (() => {
      try {
        return JSON.stringify(result.body, null, 2);
      } catch (e) {
        return void 0;
      }
    })();
    throw new ApiError(
      options,
      result,
      `Generic Error: status: ${errorStatus}; status text: ${errorStatusText}; body: ${errorBody}`
    );
  }
};
var request = (config, options) => {
  return new CancelablePromise(async (resolve2, reject, onCancel) => {
    try {
      const url = getUrl(config, options);
      const formData = getFormData(options);
      const body = getRequestBody(options);
      const headers = await getHeaders(config, options);
      if (!onCancel.isCancelled) {
        const response = await sendRequest(config, options, url, body, formData, headers, onCancel);
        const responseBody = await getResponseBody(response);
        const responseHeader = getResponseHeader(response, options.responseHeader);
        const result = {
          url,
          ok: response.ok,
          status: response.status,
          statusText: response.statusText,
          body: responseHeader ?? responseBody
        };
        catchErrorCodes(options, result);
        resolve2(result.body);
      }
    } catch (error) {
      reject(error);
    }
  });
};

// src/decafclaw/web/static/lib/api-client/core/request.ts
var request2 = (config, options) => {
  const notificationRead = options.method === "POST" && ["/api/notifications/{id}/read", "/api/notifications/read-all"].includes(options.url);
  const notification = notificationRead || options.method === "GET" && ["/api/notifications", "/api/notifications/unread-count"].includes(options.url);
  const login = options.method === "POST" && options.url === "/api/auth/login";
  const logout = options.method === "POST" && options.url === "/api/auth/logout";
  const vaultGuard = options.method === "GET" && options.url === "/api/auth/me" && options.discardResponse;
  const diagnostics = options.method === "GET" && ["/api/conversations/{id}/context", "/api/conversations/{id}/context/raw"].includes(options.url);
  const sticky = options.url === "/api/sticky/{conv_id}";
  const widgetCatalog = options.method === "GET" && options.url === "/api/widgets";
  const canvasState = options.method === "GET" && options.url === "/api/canvas/{conv_id}";
  const canvasNewTab = options.method === "POST" && options.url === "/api/canvas/{conv_id}/new_tab";
  const canvasIgnoredMutation = options.method === "POST" && ["/api/canvas/{conv_id}/active_tab", "/api/canvas/{conv_id}/close_tab"].includes(options.url);
  const canvas = canvasState || canvasNewTab || canvasIgnoredMutation;
  const workspaceRead = options.method === "GET" && ["/api/workspace", "/api/workspace/recent", "/api/workspace-file/{path}", "/api/autocomplete"].includes(options.url);
  const vaultRead = options.method === "GET" && ["/api/vault", "/api/vault/recent", "/api/vault/tags", "/api/vault/{page}"].includes(options.url);
  const vaultMutation = ["POST", "PUT", "DELETE"].includes(options.method) && ["/api/vault", "/api/vault/folders", "/api/vault/{page}"].includes(options.url);
  const configFile = options.url === "/api/config/files" || options.url === "/api/config/files/{path}";
  const schedule = options.url === "/api/models" || options.url === "/api/schedules" || [
    "/api/schedules/{name}",
    "/api/schedules/{name}/run",
    "/api/schedules/{name}/overlay"
  ].includes(options.url);
  const scheduleMutation = options.method === "PUT" && options.url === "/api/schedules/{name}";
  const workspaceMutation = options.url === "/api/workspace/{path}" && ["PUT", "DELETE"].includes(options.method);
  const upload = options.method === "POST" && options.url === "/api/upload/{conv_id}";
  const listing = ["/api/conversations", "/api/conversations/archived", "/api/conversations/system"].includes(options.url);
  const patch = options.method === "PATCH" && options.url === "/api/conversations/{id}";
  const create = options.method === "POST" && options.url === "/api/conversations";
  const lifecycle = options.method === "DELETE" && options.url === "/api/conversations/{id}" || options.method === "POST" && ["/api/conversations/{id}/archive", "/api/conversations/{id}/unarchive"].includes(options.url);
  const folder = options.method === "POST" && options.url === "/api/conversations/folders" || ["PUT", "DELETE"].includes(options.method) && options.url === "/api/conversations/folders/{path}";
  const bookmarks = options.url === "/api/bookmarks";
  if (!notification && !diagnostics && !login && !logout && !vaultGuard && !create && !lifecycle && !folder && !patch && !widgetCatalog && !canvas && !workspaceRead && !vaultRead && !vaultMutation && !configFile && !schedule && !workspaceMutation && !upload && !bookmarks && (options.method !== "GET" || !sticky && !listing)) {
    return request(config, options);
  }
  return new CancelablePromise(async (resolve2, reject, onCancel) => {
    try {
      const query = listing && options.query?.folder === "" ? void 0 : options.query;
      const url = upload ? `${config.BASE}/api/upload/${encodeURIComponent(options.path.conv_id)}` : workspaceMutation ? `${config.BASE}/api/workspace/${String(options.path.path).split("/").map(encodeURIComponent).join("/")}${options.query ? getQueryString(options.query) : ""}` : schedule && options.path ? `${config.BASE}${options.url.replace("{name}", encodeURIComponent(options.path.name))}` : schedule ? `${config.BASE}${options.url}` : configFile && options.path ? `${config.BASE}/api/config/files/${String(options.path.path).split("/").map(encodeURIComponent).join("/")}` : configFile ? `${config.BASE}/api/config/files` : vaultMutation && options.url === "/api/vault/{page}" ? `${config.BASE}/api/vault/${String(options.path.page).split("/").map(encodeURIComponent).join("/")}` : vaultRead && options.url === "/api/vault/{page}" ? `${config.BASE}/api/vault/${String(options.path.page).split("/").map(encodeURIComponent).join("/")}` : vaultRead ? `${config.BASE}${options.url}${options.query ? getQueryString(options.query) : ""}` : workspaceRead && options.url === "/api/workspace-file/{path}" ? `${config.BASE}/api/workspace-file/${String(options.path.path).split("/").map(encodeURIComponent).join("/")}` : workspaceRead ? `${config.BASE}${options.url}${options.query ? getQueryString(options.query) : ""}` : folder ? `${config.BASE}/api/conversations/folders${options.path ? "/" + String(options.path.path).split("/").map(encodeURIComponent).join("/") : ""}` : canvas ? `${config.BASE}${options.url.replace("{conv_id}", encodeURIComponent(options.path.conv_id))}` : patch || lifecycle || diagnostics || notificationRead && options.path ? `${config.BASE}${options.url.replace("{id}", encodeURIComponent(options.path.id))}${query ? getQueryString(query) : ""}` : sticky ? `${config.BASE}/api/sticky/${encodeURIComponent(options.path.conv_id)}` : `${config.BASE}${options.url}${query ? getQueryString(query) : ""}`;
      const headers = await getHeaders(config, options);
      if (onCancel.isCancelled) return;
      let formData = getFormData(options);
      if (upload) {
        formData = new FormData();
        const file = options.formData?.file;
        if (file !== void 0) formData.append("file", file);
      }
      const response = await sendRequest(
        {
          ...config,
          WITH_CREDENTIALS: true,
          CREDENTIALS: widgetCatalog ? "include" : "same-origin"
        },
        options,
        url,
        getRequestBody(options),
        formData,
        headers,
        onCancel
      );
      const workspaceSave = workspaceMutation && options.method === "PUT" && options.query?.rename_to === void 0;
      const workspaceRename = workspaceMutation && options.method === "PUT" && options.query?.rename_to !== void 0;
      if (upload && !response.ok) {
        const errorBody = await response.json().catch(() => void 0);
        const serverError = typeof errorBody === "object" && errorBody !== null && "error" in errorBody ? errorBody.error : void 0;
        throw new Error(serverError ? String(serverError) : `Upload failed: ${response.status}`);
      }
      if (!upload && !((logout || notificationRead || canvasIgnoredMutation) && options.discardResponse)) catchErrorCodes(options, {
        url,
        ok: response.ok,
        status: response.status,
        statusText: response.statusText,
        body: folder && !response.ok ? await response.json() : vaultMutation && !response.ok ? await response.json().catch(() => void 0) : scheduleMutation && !response.ok ? await response.json().catch(() => void 0) : workspaceMutation && !response.ok ? workspaceSave ? await response.text() : await response.json().catch(() => void 0) : canvasNewTab && !response.ok ? await response.text() : void 0
      });
      if (options.discardResponse || workspaceRename) {
        resolve2(void 0);
      } else {
        resolve2(workspaceSave ? await response.json().catch(() => ({})) : await response.json());
      }
    } catch (error) {
      reject(error);
    }
  });
};
var textRequest = (config, options) => {
  return new CancelablePromise(async (resolve2, reject, onCancel) => {
    try {
      const url = `${config.BASE}${options.url.replace("{id}", encodeURIComponent(options.path.id))}${options.query ? getQueryString(options.query) : ""}`;
      const headers = await getHeaders(config, options);
      if (onCancel.isCancelled) return;
      const response = await sendRequest(
        { ...config, WITH_CREDENTIALS: true, CREDENTIALS: "same-origin" },
        options,
        url,
        void 0,
        void 0,
        headers,
        onCancel
      );
      catchErrorCodes(options, {
        url,
        ok: response.ok,
        status: response.status,
        statusText: response.statusText,
        body: void 0
      });
      resolve2(await response.text());
    } catch (error) {
      reject(error);
    }
  });
};

// src/decafclaw/web/static/lib/api-client/services/DefaultService.ts
var DefaultService = class {
  /**
   * Health
   * Health/readiness probe for monitoring and deploy gates.
   *
   * Returns 503 when any section failed to gather. The payload carries the
   * commit the process started from and the busy-conversation state, so an
   * external runner can tell a fresh process from a stale one.
   * @returns any Healthy
   * @throws ApiError
   */
  static healthHealthGet() {
    return request2(OpenAPI, {
      method: "GET",
      url: "/health",
      errors: {
        503: `Degraded: one or more health sections failed`
      }
    });
  }
  /**
   * Metrics Endpoint
   * Prometheus text format metrics endpoint.
   * @returns any Successful Response
   * @throws ApiError
   */
  static metricsEndpointMetricsGet() {
    return request2(OpenAPI, {
      method: "GET",
      url: "/metrics"
    });
  }
  /**
   * Handle Confirm
   * Handle interactive button/link callbacks for tool confirmation.
   * @returns any Successful Response
   * @throws ApiError
   */
  static confirmActionGet() {
    return request2(OpenAPI, {
      method: "GET",
      url: "/actions/confirm"
    });
  }
  /**
   * Handle Confirm
   * Handle interactive button/link callbacks for tool confirmation.
   * @returns any Successful Response
   * @throws ApiError
   */
  static confirmActionPost() {
    return request2(OpenAPI, {
      method: "POST",
      url: "/actions/confirm"
    });
  }
  /**
   * Handle Cancel
   * Handle interactive button/link callback for stop/cancel.
   * @returns any Successful Response
   * @throws ApiError
   */
  static cancelActionGet() {
    return request2(OpenAPI, {
      method: "GET",
      url: "/actions/cancel"
    });
  }
  /**
   * Handle Cancel
   * Handle interactive button/link callback for stop/cancel.
   * @returns any Successful Response
   * @throws ApiError
   */
  static cancelActionPost() {
    return request2(OpenAPI, {
      method: "POST",
      url: "/actions/cancel"
    });
  }
  /**
   * Handle Answer
   * Resolve a generic ask, or render the page that would resolve it.
   *
   * **POST resolves. GET only reports.** This asymmetry is the security
   * property, not a style choice: link-preview crawlers and chat unfurlers
   * issue GETs, so a generic ask -- which can carry "delete the branch" as an
   * option -- must not be answerable by a bot that merely previews a URL.
   *
   * The two response shapes serve different clients from the same route:
   *
   * * A browser on a phone POSTs a form and wants an HTML result page.
   * * An ntfy ``action=http`` button wants the JSON ``update`` shape used by
   * the confirm route.
   *
   * They are told apart by the ``Accept`` header rather than a query
   * parameter, so the URL a notification carries has exactly one form and
   * nothing about the caller has to be encoded in it.
   * @returns any Successful Response
   * @throws ApiError
   */
  static answerActionGet() {
    return request2(OpenAPI, {
      method: "GET",
      url: "/actions/answer"
    });
  }
  /**
   * Handle Answer
   * Resolve a generic ask, or render the page that would resolve it.
   *
   * **POST resolves. GET only reports.** This asymmetry is the security
   * property, not a style choice: link-preview crawlers and chat unfurlers
   * issue GETs, so a generic ask -- which can carry "delete the branch" as an
   * option -- must not be answerable by a bot that merely previews a URL.
   *
   * The two response shapes serve different clients from the same route:
   *
   * * A browser on a phone POSTs a form and wants an HTML result page.
   * * An ntfy ``action=http`` button wants the JSON ``update`` shape used by
   * the confirm route.
   *
   * They are told apart by the ``Accept`` header rather than a query
   * parameter, so the URL a notification carries has exactly one form and
   * nothing about the caller has to be encoded in it.
   * @returns any Successful Response
   * @throws ApiError
   */
  static answerActionPost() {
    return request2(OpenAPI, {
      method: "POST",
      url: "/actions/answer"
    });
  }
  /**
   * Asks List
   * GET /api/asks?status=pending — the digest list of asks.
   *
   * ``status=pending`` (the default) lists asks a human can still answer;
   * ``status=all`` includes answered and timed-out asks. ``conv_id`` narrows
   * to one conversation.
   * @returns any Successful Response
   * @throws ApiError
   */
  static asksList() {
    return request2(OpenAPI, {
      method: "GET",
      url: "/api/asks"
    });
  }
  /**
   * Asks Get
   * GET /api/asks/{ask_id} — one ask's state.
   * @param askId
   * @returns any Successful Response
   * @throws ApiError
   */
  static asksGet(askId) {
    return request2(OpenAPI, {
      method: "GET",
      url: "/api/asks/{ask_id}",
      path: {
        "ask_id": askId
      },
      errors: {
        422: `Validation Error`
      }
    });
  }
  /**
   * Auth Login
   * Validate a one-time login token, then set the session cookie.
   * @param requestBody
   * @returns LoginResponse Successful Response
   * @throws ApiError
   */
  static authLoginApiAuthLoginPost(requestBody) {
    return request2(OpenAPI, {
      method: "POST",
      url: "/api/auth/login",
      body: requestBody,
      mediaType: "application/json"
    });
  }
  static authLogoutApiAuthLogoutPost(discardResponse = false) {
    return request2(OpenAPI, {
      discardResponse,
      method: "POST",
      url: "/api/auth/logout"
    });
  }
  static authMeApiAuthMeGet(discardResponse = false) {
    return request2(OpenAPI, {
      discardResponse,
      method: "GET",
      url: "/api/auth/me"
    });
  }
  /**
   * List Conversations
   * List conversations and subfolders for a specific folder.
   *
   * Query params:
   * folder — folder path (default: top-level)
   *
   * Returns ``{folder, folders, conversations}`` mirroring vault_list pattern.
   * @param folder
   * @returns ConversationListingResponse Successful Response
   * @throws ApiError
   */
  static listConversationsApiConversationsGet(folder = "") {
    return request2(OpenAPI, {
      method: "GET",
      url: "/api/conversations",
      query: {
        "folder": folder
      },
      errors: {
        422: `Validation Error`
      }
    });
  }
  /**
   * Create Conversation
   * Create a new conversation, optionally in a folder with a model.
   *
   * ``agent`` names a discovered specialist profile (``agents/<name>.md``
   * with ``mode: session`` or ``all``): the session boots pinned to that
   * profile through the same sidecar/skill-pinning helper
   * ``session_create(agent=...)`` uses (#2301, #2339). Unknown profiles are
   * 404; ``subagent``-only profiles are 400 — those belong to
   * ``delegate_task(agent=...)``.
   * @param requestBody
   * @returns ConversationCreateResponse Successful Response
   * @throws ApiError
   */
  static createConversationApiConversationsPost(requestBody) {
    return request2(OpenAPI, {
      method: "POST",
      url: "/api/conversations",
      body: requestBody,
      mediaType: "application/json"
    });
  }
  /**
   * Get Home Conversation
   * GET /api/conversations/home — get or lazily create the user's Home/Lobby conversation.
   * @returns any Successful Response
   * @throws ApiError
   */
  static getHomeConversationApiConversationsHomeGet() {
    return request2(OpenAPI, {
      method: "GET",
      url: "/api/conversations/home"
    });
  }
  /**
   * Search Conversations
   * Search the user's sessions by title and message content (#1451).
   *
   * Query params:
   * q — search phrase; empty returns no matches
   * limit — maximum results (clamped by the search helper)
   * include_archived — include archived sessions (default true, so old
   * threads remain findable from the UI)
   * @param q
   * @param limit
   * @param includeArchived
   * @returns ConversationSearchResponse Successful Response
   * @throws ApiError
   */
  static searchConversationsApiConversationsSearchGet(q = "", limit = 20, includeArchived = true) {
    return request2(OpenAPI, {
      method: "GET",
      url: "/api/conversations/search",
      query: {
        "q": q,
        "limit": limit,
        "include_archived": includeArchived
      },
      errors: {
        422: `Validation Error`
      }
    });
  }
  /**
   * List Archived Conversations
   * List archived conversations, optionally filtered by folder.
   * @param folder
   * @returns ConversationListingResponse Successful Response
   * @throws ApiError
   */
  static listArchivedConversationsApiConversationsArchivedGet(folder = "") {
    return request2(OpenAPI, {
      method: "GET",
      url: "/api/conversations/archived",
      query: {
        "folder": folder
      },
      errors: {
        422: `Validation Error`
      }
    });
  }
  /**
   * List System Conversations
   * List system conversations, grouped by type sub-folders.
   * @param folder
   * @returns SystemConversationListingResponse Successful Response
   * @throws ApiError
   */
  static listSystemConversationsApiConversationsSystemGet(folder = "") {
    return request2(OpenAPI, {
      method: "GET",
      url: "/api/conversations/system",
      query: {
        "folder": folder
      },
      errors: {
        422: `Validation Error`
      }
    });
  }
  /**
   * List Sessions
   * List sessions (root conversation + delegated subagents) for the sidebar hierarchy.
   *
   * Query params:
   * folder — optional folder path (default: top-level). Sessions whose
   * root conversation is assigned to the folder are returned.
   *
   * Returns ``{folder, sessions}`` where each session carries its root
   * conversation metadata plus the nested subagent conversations.
   *
   * Subagent children are discovered from the archive layer — they have no
   * ConversationIndex entries (see ``discover_child_convs``). A session's
   * ``status`` reflects its root conversation only; children carry per-item
   * status.
   * @param folder
   * @returns SessionListingResponse Successful Response
   * @throws ApiError
   */
  static listSessionsApiSessionsGet(folder = "") {
    return request2(OpenAPI, {
      method: "GET",
      url: "/api/sessions",
      query: {
        "folder": folder
      },
      errors: {
        422: `Validation Error`
      }
    });
  }
  /**
   * List Session Conversations
   * List the conversations within one session.
   *
   * ``session_id`` may name a root conversation (optionally with delegated
   * subagents) or one of its subagent conversation ids; both resolve to the
   * same session list — the root plus its subagent children. Children are
   * discovered from the archive layer; they have no ConversationIndex
   * entries (see ``discover_child_convs``).
   * @param sessionId
   * @returns SessionConversationsResponse Successful Response
   * @throws ApiError
   */
  static listSessionConversationsApiSessionsSessionIdConversationsGet(sessionId) {
    return request2(OpenAPI, {
      method: "GET",
      url: "/api/sessions/{session_id}/conversations",
      path: {
        "session_id": sessionId
      },
      errors: {
        422: `Validation Error`
      }
    });
  }
  /**
   * Pin Session
   * Pin a session to the top of the sidebar. ``session_id`` may name a
   * subagent conversation; it resolves to its root session.
   * @param sessionId
   * @returns SessionPinResponse Successful Response
   * @throws ApiError
   */
  static pinSessionApiSessionsSessionIdPinPost(sessionId) {
    return request2(OpenAPI, {
      method: "POST",
      url: "/api/sessions/{session_id}/pin",
      path: {
        "session_id": sessionId
      },
      errors: {
        422: `Validation Error`
      }
    });
  }
  /**
   * Unpin Session
   * Remove a session from the pinned section. Idempotent when not pinned.
   * @param sessionId
   * @returns SessionPinResponse Successful Response
   * @throws ApiError
   */
  static unpinSessionApiSessionsSessionIdPinDelete(sessionId) {
    return request2(OpenAPI, {
      method: "DELETE",
      url: "/api/sessions/{session_id}/pin",
      path: {
        "session_id": sessionId
      },
      errors: {
        422: `Validation Error`
      }
    });
  }
  /**
   * Fork Conversation
   * Fork a conversation up to one message (#1581).
   *
   * Body: ``{"message_index": N}`` (raw archive index, inclusive) or
   * ``{"message_timestamp": "..."}``. The slice ends at the nearest complete
   * turn boundary at or before the anchor. The new conversation inherits the
   * source's folder and current model, and the source is left untouched.
   * @param id
   * @param requestBody
   * @returns ConversationForkResponse Successful Response
   * @throws ApiError
   */
  static forkConversationApiConversationsIdForkPost(id, requestBody) {
    return request2(OpenAPI, {
      method: "POST",
      url: "/api/conversations/{id}/fork",
      path: {
        "id": id
      },
      body: requestBody,
      mediaType: "application/json",
      errors: {
        422: `Validation Error`
      }
    });
  }
  /**
   * Get Conversation
   * Get conversation metadata.
   * @returns any Successful Response
   * @throws ApiError
   */
  static getConversationApiConversationsIdGet() {
    return request2(OpenAPI, {
      method: "GET",
      url: "/api/conversations/{id}"
    });
  }
  static renameConversationApiConversationsIdPatch(id, requestBody, discardResponse = false) {
    return request2(OpenAPI, {
      discardResponse,
      method: "PATCH",
      url: "/api/conversations/{id}",
      path: {
        "id": id
      },
      body: requestBody,
      mediaType: "application/json",
      errors: {
        422: `Validation Error`
      }
    });
  }
  static deleteConversationApiConversationsIdDelete(id, discardResponse = false) {
    return request2(OpenAPI, {
      discardResponse,
      method: "DELETE",
      url: "/api/conversations/{id}",
      path: {
        "id": id
      },
      errors: {
        422: `Validation Error`
      }
    });
  }
  /**
   * Get Conversation History
   * Load paginated conversation history.
   * @returns any Successful Response
   * @throws ApiError
   */
  static getConversationHistoryApiConversationsIdHistoryGet() {
    return request2(OpenAPI, {
      method: "GET",
      url: "/api/conversations/{id}/history"
    });
  }
  /**
   * Handle Side Question
   * Stream an ephemeral explanation-only side question via SSE.
   * @param id
   * @param requestBody
   * @returns any SSE stream of response tokens and completion events
   * @throws ApiError
   */
  static handleSideQuestionApiConversationsIdSideQuestionPost(id, requestBody) {
    return request2(OpenAPI, {
      method: "POST",
      url: "/api/conversations/{id}/side-question",
      path: {
        "id": id
      },
      body: requestBody,
      mediaType: "application/json",
      errors: {
        422: `Validation Error`
      }
    });
  }
  /**
   * Handle Cancel Side Question
   * Cancel in-flight side questions for a conversation.
   * @param id
   * @returns SideQuestionCancelResponse Successful Response
   * @throws ApiError
   */
  static handleCancelSideQuestionApiConversationsIdSideQuestionCancelPost(id) {
    return request2(OpenAPI, {
      method: "POST",
      url: "/api/conversations/{id}/side-question/cancel",
      path: {
        "id": id
      },
      errors: {
        422: `Validation Error`
      }
    });
  }
  /**
   * Handle Spawn Side Question
   * Spawn a new top-level conversation seeded with a side-question thread (#2196, #2318).
   *
   * Body: ``{"side_history": [{"role": "user"|"assistant", "content": "..."}]}``
   * seeds every exchange up to the clicked answer; the legacy
   * ``{"question": "...", "answer": "..."}`` shape still works for direct API
   * callers. The new conversation's archive receives a provenance system note
   * citing the parent (``conv://<id>``, plus ``parent_conv_id`` metadata for
   * the visible return link) and the seeded exchanges. Parent history is not
   * copied; cross-conversation read tools cover any further context needs.
   * The spawn inherits the parent's folder, like a fork.
   * @param id
   * @param requestBody
   * @returns ConversationSpawnResponse Successful Response
   * @throws ApiError
   */
  static handleSpawnSideQuestionApiConversationsIdSideQuestionSpawnPost(id, requestBody) {
    return request2(OpenAPI, {
      method: "POST",
      url: "/api/conversations/{id}/side-question/spawn",
      path: {
        "id": id
      },
      body: requestBody,
      mediaType: "application/json",
      errors: {
        422: `Validation Error`
      }
    });
  }
  /**
   * Get Context Diagnostics
   * Return context composer diagnostics for a conversation.
   * @param id
   * @returns ContextDiagnosticsResponse Successful Response
   * @throws ApiError
   */
  static getContextDiagnosticsApiConversationsIdContextGet(id) {
    return request2(OpenAPI, {
      method: "GET",
      url: "/api/conversations/{id}/context",
      path: {
        "id": id
      },
      errors: {
        422: `Validation Error`
      }
    });
  }
  /**
   * Get Context Raw
   * Return raw last request payload for a conversation.
   * @param id
   * @returns ContextRawResponse Successful Response
   * @throws ApiError
   */
  static getContextRawApiConversationsIdContextRawGet(id) {
    return request2(OpenAPI, {
      method: "GET",
      url: "/api/conversations/{id}/context/raw",
      path: {
        "id": id
      },
      errors: {
        422: `Validation Error`
      }
    });
  }
  /**
   * Export Conversation
   * Export a conversation as raw JSONL or rendered markdown.
   *
   * Query param ``format`` must be ``jsonl`` or ``markdown``. 400 on missing
   * or unknown format, 404 if the conversation isn't owned by the user or
   * no archive exists.
   * @param id
   * @param format
   * @returns string Successful Response
   * @throws ApiError
   */
  static exportConversationApiConversationsIdExportGet(id, format) {
    return textRequest(OpenAPI, {
      method: "GET",
      url: "/api/conversations/{id}/export",
      path: {
        "id": id
      },
      query: {
        "format": format
      },
      errors: {
        422: `Validation Error`
      }
    });
  }
  static createConvFolderApiConversationsFoldersPost(requestBody, discardResponse = false) {
    return request2(OpenAPI, {
      discardResponse,
      method: "POST",
      url: "/api/conversations/folders",
      body: requestBody,
      mediaType: "application/json"
    });
  }
  static deleteConvFolderApiConversationsFoldersPathDelete(path, discardResponse = false) {
    return request2(OpenAPI, {
      discardResponse,
      method: "DELETE",
      url: "/api/conversations/folders/{path}",
      path: {
        "path": path
      },
      errors: {
        422: `Validation Error`
      }
    });
  }
  static renameConvFolderApiConversationsFoldersPathPut(path, requestBody, discardResponse = false) {
    return request2(OpenAPI, {
      discardResponse,
      method: "PUT",
      url: "/api/conversations/folders/{path}",
      path: {
        "path": path
      },
      body: requestBody,
      mediaType: "application/json",
      errors: {
        422: `Validation Error`
      }
    });
  }
  static archiveConversationApiConversationsIdArchivePost(id, discardResponse = false) {
    return request2(OpenAPI, {
      discardResponse,
      method: "POST",
      url: "/api/conversations/{id}/archive",
      path: {
        "id": id
      },
      errors: {
        422: `Validation Error`
      }
    });
  }
  static unarchiveConversationApiConversationsIdUnarchivePost(id, discardResponse = false) {
    return request2(OpenAPI, {
      discardResponse,
      method: "POST",
      url: "/api/conversations/{id}/unarchive",
      path: {
        "id": id
      },
      errors: {
        422: `Validation Error`
      }
    });
  }
  /**
   * List Agents
   * GET /api/agents — specialist profiles that can back standalone
   * sessions (#2339).
   *
   * Profiles whose ``mode`` is ``session`` or ``all``; ``subagent``-only
   * profiles are omitted (they are reachable through ``delegate_task``
   * instead). Sorted by name for a stable sidebar launcher.
   * @returns AgentsResponse Successful Response
   * @throws ApiError
   */
  static listAgentsApiAgentsGet() {
    return request2(OpenAPI, {
      method: "GET",
      url: "/api/agents"
    });
  }
  /**
   * List Notifications
   * Return inbox records newest first, with a joined ``read`` bool.
   * @param limit
   * @param before
   * @returns NotificationListResponse Successful Response
   * @throws ApiError
   */
  static listNotificationsApiNotificationsGet(limit = 20, before) {
    return request2(OpenAPI, {
      method: "GET",
      url: "/api/notifications",
      query: {
        "limit": limit,
        "before": before
      }
    });
  }
  /**
   * Notifications Unread Count
   * Return ``{"count": N}`` — called frequently, stays cheap.
   * @returns NotificationCountResponse Successful Response
   * @throws ApiError
   */
  static notificationsUnreadCountApiNotificationsUnreadCountGet() {
    return request2(OpenAPI, {
      method: "GET",
      url: "/api/notifications/unread-count"
    });
  }
  static notificationsMarkAllReadApiNotificationsReadAllPost(discardResponse = false) {
    return request2(OpenAPI, {
      discardResponse,
      method: "POST",
      url: "/api/notifications/read-all"
    });
  }
  static notificationsMarkReadApiNotificationsIdReadPost(id, discardResponse = false) {
    return request2(OpenAPI, {
      discardResponse,
      method: "POST",
      url: "/api/notifications/{id}/read",
      path: {
        "id": id
      },
      errors: {
        422: `Validation Error`
      }
    });
  }
  /**
   * Handle Upload
   * Handle file upload for a conversation.
   * @param convId
   * @param formData
   * @returns AttachmentResponse Successful Response
   * @throws ApiError
   */
  static handleUploadApiUploadConvIdPost(convId, formData) {
    return request2(OpenAPI, {
      method: "POST",
      url: "/api/upload/{conv_id}",
      path: {
        "conv_id": convId
      },
      formData,
      mediaType: "multipart/form-data"
    });
  }
  /**
   * Workspace List
   * List workspace files and subfolders for a given folder.
   *
   * Returns ``{folder, folders, files}``. Folders alphabetical first, then
   * files alphabetical. Dotfiles included; the frontend hides what it wants.
   * @param folder
   * @returns WorkspaceListingResponse Successful Response
   * @throws ApiError
   */
  static workspaceListApiWorkspaceGet(folder) {
    return request2(OpenAPI, {
      method: "GET",
      url: "/api/workspace",
      query: {
        "folder": folder
      }
    });
  }
  /**
   * Workspace Create
   * Create a new workspace file or folder.
   *
   * Body: ``{"type": "file"|"folder", "path": str, "content"?: str}``.
   * Secret / readonly paths → 403. Path-escape → 404. Already-exists → 409.
   * @returns any Successful Response
   * @throws ApiError
   */
  static workspaceCreateApiWorkspacePost() {
    return request2(OpenAPI, {
      method: "POST",
      url: "/api/workspace"
    });
  }
  /**
   * Workspace Recent
   * Return up to ``_WORKSPACE_RECENT_MAX_FILES`` workspace files sorted by mtime descending.
   * @returns WorkspaceRecentResponse Successful Response
   * @throws ApiError
   */
  static workspaceRecentApiWorkspaceRecentGet() {
    return request2(OpenAPI, {
      method: "GET",
      url: "/api/workspace/recent"
    });
  }
  /**
   * Workspace Search
   * Search workspace file *paths* by case-insensitive substring.
   *
   * Query params:
   * q — filename/path phrase; blank returns no results
   * limit — maximum results, clamped to ``_WORKSPACE_SEARCH_MAX_RESULTS``
   *
   * This intentionally does not search file contents: the workspace index
   * stores filenames only (#2021). ``complete`` is false when more paths
   * matched than ``limit``.
   * @param q
   * @param limit
   * @returns WorkspaceSearchResponse Successful Response
   * @throws ApiError
   */
  static workspaceSearchApiWorkspaceSearchGet(q, limit) {
    return request2(OpenAPI, {
      method: "GET",
      url: "/api/workspace/search",
      query: {
        "q": q,
        "limit": limit
      }
    });
  }
  /**
   * Autocomplete
   * Return autocomplete suggestions for files, MCP resources, and vault pages.
   * @param q
   * @returns AutocompleteResponse Successful Response
   * @throws ApiError
   */
  static autocompleteApiAutocompleteGet(q) {
    return request2(OpenAPI, {
      method: "GET",
      url: "/api/autocomplete",
      query: {
        "q": q
      }
    });
  }
  /**
   * Workspace Read Json
   * Return text file content as JSON for the Files-tab editor.
   * @param path
   * @returns WorkspaceTextResponse Successful Response
   * @throws ApiError
   */
  static workspaceReadJsonApiWorkspaceFilePathGet(path) {
    return request2(OpenAPI, {
      method: "GET",
      url: "/api/workspace-file/{path}",
      path: {
        "path": path
      }
    });
  }
  /**
   * Serve Workspace File
   * Serve a file from the agent workspace (authenticated, read-only).
   * @param path
   * @returns binary Workspace file bytes
   * @throws ApiError
   */
  static serveWorkspaceFileApiWorkspacePathGet(path) {
    return request2(OpenAPI, {
      method: "GET",
      url: "/api/workspace/{path}",
      path: {
        "path": path
      }
    });
  }
  /**
   * Workspace Write
   * Create or update a workspace text file, or rename if ``rename_to`` set.
   * @param path
   * @param renameTo
   * @param requestBody
   * @returns WorkspaceWriteResponse Successful Response
   * @throws ApiError
   */
  static workspaceWriteApiWorkspacePathPut(path, renameTo, requestBody) {
    return request2(OpenAPI, {
      method: "PUT",
      url: "/api/workspace/{path}",
      path: {
        "path": path
      },
      query: {
        "rename_to": renameTo
      },
      body: requestBody,
      mediaType: "application/json"
    });
  }
  static workspaceDeleteApiWorkspacePathDelete(path, discardResponse = false) {
    return request2(OpenAPI, {
      discardResponse,
      method: "DELETE",
      url: "/api/workspace/{path}",
      path: {
        "path": path
      }
    });
  }
  /**
   * Config List Files
   * List editable config files (admin + workspace scopes + schedules).
   * @returns ConfigFileEntry Successful Response
   * @throws ApiError
   */
  static configListFilesApiConfigFilesGet() {
    return request2(OpenAPI, {
      method: "GET",
      url: "/api/config/files"
    });
  }
  /**
   * Config Read File
   * Read a config file (falls through to bundled default if missing).
   * @param path
   * @returns ConfigFileResponse Successful Response
   * @throws ApiError
   */
  static configReadFileApiConfigFilesPathGet(path) {
    return request2(OpenAPI, {
      method: "GET",
      url: "/api/config/files/{path}",
      path: {
        "path": path
      }
    });
  }
  /**
   * Config Write File
   * Write a config file with optimistic-concurrency mtime check.
   * @param path
   * @param requestBody
   * @returns ConfigWriteResponse Successful Response
   * @throws ApiError
   */
  static configWriteFileApiConfigFilesPathPut(path, requestBody) {
    return request2(OpenAPI, {
      method: "PUT",
      url: "/api/config/files/{path}",
      path: {
        "path": path
      },
      body: requestBody,
      mediaType: "application/json"
    });
  }
  /**
   * Models List
   * GET /api/models — named model configs for UI pickers.
   *
   * A standalone route rather than a field on the schedules payload: the
   * schedules page is reachable with no conversation open, and the WS
   * `available_models` push is only populated once one loads.
   *
   * Returns the picker's model list: hand-authored configs plus enabled
   * models discovered from providers (#1211), and the effective global
   * default (catalog pointer → config.json default_model).
   * @returns ModelListResponse Successful Response
   * @throws ApiError
   */
  static modelsListApiModelsGet() {
    return request2(OpenAPI, {
      method: "GET",
      url: "/api/models"
    });
  }
  /**
   * Host Metrics
   * Live capacity and load for the host VM (VM 302).
   *
   * Both processes and disk contents are visible here, so this is
   * authenticated like the rest of ``/api`` — ``/health`` and ``/metrics`` are
   * deliberately probe-only and carry no host inventory.
   * @returns HostMetricsResponse Successful Response
   * @throws ApiError
   */
  static hostMetricsApiHostGet() {
    return request2(OpenAPI, {
      method: "GET",
      url: "/api/host"
    });
  }
  /**
   * Models Catalog Get
   * GET /api/models/catalog — full catalog for the management UI.
   * @returns ModelCatalogResponse Successful Response
   * @throws ApiError
   */
  static modelsCatalogGetApiModelsCatalogGet() {
    return request2(OpenAPI, {
      method: "GET",
      url: "/api/models/catalog"
    });
  }
  /**
   * Models Catalog Discover
   * POST /api/models/catalog/discover — run discovery on demand.
   *
   * Explicit refresh only, user-triggered; never polled. A failing
   * gateway records its error and keeps cached entries.
   * @returns ModelCatalogResponse Successful Response
   * @throws ApiError
   */
  static modelsCatalogDiscoverApiModelsCatalogDiscoverPost() {
    return request2(OpenAPI, {
      method: "POST",
      url: "/api/models/catalog/discover"
    });
  }
  /**
   * Models Catalog Set Enabled
   * POST /api/models/catalog/model — enable/disable a discovered model.
   * @param requestBody
   * @returns ModelCatalogResponse Successful Response
   * @throws ApiError
   */
  static modelsCatalogSetEnabledApiModelsCatalogModelPost(requestBody) {
    return request2(OpenAPI, {
      method: "POST",
      url: "/api/models/catalog/model",
      body: requestBody,
      mediaType: "application/json"
    });
  }
  /**
   * Models Catalog Set Default
   * @param requestBody
   * @returns ModelCatalogResponse Successful Response
   * @throws ApiError
   */
  static modelsCatalogSetDefaultApiModelsCatalogDefaultPost(requestBody) {
    return request2(OpenAPI, {
      method: "POST",
      url: "/api/models/catalog/default",
      body: requestBody,
      mediaType: "application/json"
    });
  }
  /**
   * Models Catalog Set Aux Approval
   * @param requestBody
   * @returns ModelCatalogResponse Successful Response
   * @throws ApiError
   */
  static modelsCatalogSetAuxApprovalApiModelsCatalogAuxApprovalPost(requestBody) {
    return request2(OpenAPI, {
      method: "POST",
      url: "/api/models/catalog/aux_approval",
      body: requestBody,
      mediaType: "application/json"
    });
  }
  /**
   * Models Catalog Set Reflection
   * @param requestBody
   * @returns ModelCatalogResponse Successful Response
   * @throws ApiError
   */
  static modelsCatalogSetReflectionApiModelsCatalogReflectionPost(requestBody) {
    return request2(OpenAPI, {
      method: "POST",
      url: "/api/models/catalog/reflection",
      body: requestBody,
      mediaType: "application/json"
    });
  }
  /**
   * Models Catalog Set Verifier
   * @param requestBody
   * @returns ModelCatalogResponse Successful Response
   * @throws ApiError
   */
  static modelsCatalogSetVerifierApiModelsCatalogVerifierPost(requestBody) {
    return request2(OpenAPI, {
      method: "POST",
      url: "/api/models/catalog/verifier",
      body: requestBody,
      mediaType: "application/json"
    });
  }
  /**
   * Models Catalog Set Provider Enabled
   * POST /api/models/catalog/provider — bulk enable/disable a provider's discovered models.
   *
   * Applies to that provider's catalog entries only; hand-authored
   * `model_configs` entries are never touched and `config.json` is never
   * written.
   * @param requestBody
   * @returns ModelCatalogResponse Successful Response
   * @throws ApiError
   */
  static modelsCatalogSetProviderEnabledApiModelsCatalogProviderPost(requestBody) {
    return request2(OpenAPI, {
      method: "POST",
      url: "/api/models/catalog/provider",
      body: requestBody,
      mediaType: "application/json"
    });
  }
  /**
   * Calendar Events List
   * GET /api/calendar/events — list the user's events.
   * @param from
   * @param to
   * @param status
   * @param convId
   * @returns CalendarEventListResponse Successful Response
   * @throws ApiError
   */
  static calendarEventsListApiCalendarEventsGet(from, to, status, convId) {
    return request2(OpenAPI, {
      method: "GET",
      url: "/api/calendar/events",
      query: {
        "from": from,
        "to": to,
        "status": status,
        "conv_id": convId
      }
    });
  }
  /**
   * Calendar Events Create
   * POST /api/calendar/events — create a one-shot or recurring event.
   * @param requestBody
   * @returns CalendarEventResponse Successful Response
   * @throws ApiError
   */
  static calendarEventsCreateApiCalendarEventsPost(requestBody) {
    return request2(OpenAPI, {
      method: "POST",
      url: "/api/calendar/events",
      body: requestBody,
      mediaType: "application/json"
    });
  }
  /**
   * Calendar Occurrences List
   * GET /api/calendar/occurrences — expand events in a range.
   * @param from
   * @param to
   * @param convId
   * @param includeFired
   * @returns CalendarOccurrenceListResponse Successful Response
   * @throws ApiError
   */
  static calendarOccurrencesListApiCalendarOccurrencesGet(from, to, convId, includeFired) {
    return request2(OpenAPI, {
      method: "GET",
      url: "/api/calendar/occurrences",
      query: {
        "from": from,
        "to": to,
        "conv_id": convId,
        "include_fired": includeFired
      }
    });
  }
  /**
   * Calendar Events Update
   * PUT /api/calendar/events/{event_id} — update a pending event.
   * @param eventId
   * @param requestBody
   * @returns CalendarEventResponse Successful Response
   * @throws ApiError
   */
  static calendarEventsUpdateApiCalendarEventsEventIdPut(eventId, requestBody) {
    return request2(OpenAPI, {
      method: "PUT",
      url: "/api/calendar/events/{event_id}",
      path: {
        "event_id": eventId
      },
      body: requestBody,
      mediaType: "application/json"
    });
  }
  /**
   * Calendar Events Cancel
   * DELETE /api/calendar/events/{event_id} — cancel the event or series.
   * @param eventId
   * @returns any Successful Response
   * @throws ApiError
   */
  static calendarEventsCancelApiCalendarEventsEventIdDelete(eventId) {
    return request2(OpenAPI, {
      method: "DELETE",
      url: "/api/calendar/events/{event_id}",
      path: {
        "event_id": eventId
      }
    });
  }
  /**
   * Calendar Events Snooze
   * POST /api/calendar/events/{event_id}/snooze — move the next occurrence.
   * @param eventId
   * @param requestBody
   * @returns CalendarEventResponse Successful Response
   * @throws ApiError
   */
  static calendarEventsSnoozeApiCalendarEventsEventIdSnoozePost(eventId, requestBody) {
    return request2(OpenAPI, {
      method: "POST",
      url: "/api/calendar/events/{event_id}/snooze",
      path: {
        "event_id": eventId
      },
      body: requestBody,
      mediaType: "application/json"
    });
  }
  /**
   * Calendar Events Run
   * POST /api/calendar/events/{event_id}/run — rehearse a pending event now.
   *
   * Fires the wake turn without advancing the schedule, so pressing this on a
   * weekly event does not skip that week (`CalendarManager.fire_now`).
   *
   * **Web route only — deliberately no agent tool.** Creation reserves the
   * preapproval grant to this authenticated surface (#1971): the agent tool sets
   * ``policy_granted=False``. A run trigger exposed as a tool would let the agent
   * re-fire an already-granted event on demand, start to finish, without waiting
   * for its schedule and without any visible change to the event.
   *
   * **What this does NOT buy you.** It is not a wholesale barrier against
   * agent-initiated unattended runs, and it must not be described as one. The
   * agent can reach the same turn through `calendar_update`:
   * ``fire_at = now + 60s`` makes the scheduler fire it a minute later. That path
   * is bounded, not closed — it is visible (the event's time changed), it is
   * one-shot for a recurring series (moving the anchor consumes the occurrence),
   * and #2018's grant invalidation means editing a granted event first strips the
   * preapprovals it would have run under. Only a `fire_now` tool would give
   * unlimited frictionless re-firing of a live grant, which is the specific thing
   * this route stays out of the catalog to preserve.
   *
   * Test cover in `test_calendar_routes.py` asserts no `calendar_run` tool is
   * registered; `test_calendar.py` pins the #2018 grant invalidation.
   * @param eventId
   * @returns CalendarEventResponse Successful Response
   * @throws ApiError
   */
  static calendarEventsRunApiCalendarEventsEventIdRunPost(eventId) {
    return request2(OpenAPI, {
      method: "POST",
      url: "/api/calendar/events/{event_id}/run",
      path: {
        "event_id": eventId
      }
    });
  }
  /**
   * Schedules List
   * GET /api/schedules — list resolved schedules with metadata.
   * @returns ScheduleListResponse Successful Response
   * @throws ApiError
   */
  static schedulesListApiSchedulesGet() {
    return request2(OpenAPI, {
      method: "GET",
      url: "/api/schedules"
    });
  }
  static schedulesRunApiSchedulesNameRunPost(name, discardResponse = false) {
    return request2(OpenAPI, {
      discardResponse,
      method: "POST",
      url: "/api/schedules/{name}/run",
      path: {
        "name": name
      }
    });
  }
  static schedulesResetApiSchedulesNameOverlayDelete(name, discardResponse = false) {
    return request2(OpenAPI, {
      discardResponse,
      method: "DELETE",
      url: "/api/schedules/{name}/overlay",
      path: {
        "name": name
      }
    });
  }
  /**
   * Schedules Get
   * GET /api/schedules/{name} — single schedule fetch.
   * @param name
   * @returns ScheduleDetailResponse Successful Response
   * @throws ApiError
   */
  static schedulesGetApiSchedulesNameGet(name) {
    return request2(OpenAPI, {
      method: "GET",
      url: "/api/schedules/{name}",
      path: {
        "name": name
      }
    });
  }
  static schedulesUpdateApiSchedulesNamePut(name, requestBody, discardResponse = false) {
    return request2(OpenAPI, {
      discardResponse,
      method: "PUT",
      url: "/api/schedules/{name}",
      path: {
        "name": name
      },
      body: requestBody,
      mediaType: "application/json"
    });
  }
  static vaultCreateApiVaultPost(requestBody, discardResponse = false) {
    return request2(OpenAPI, {
      discardResponse,
      method: "POST",
      url: "/api/vault",
      body: requestBody,
      mediaType: "application/json"
    });
  }
  /**
   * Vault List
   * List vault pages and subfolders for a specific folder.
   *
   * Returns ``{folder, folders, pages}`` where *folders* are immediate
   * child directories that contain at least one ``.md`` file and *pages*
   * are ``.md`` files directly in the requested folder.
   * @param folder
   * @returns VaultListingResponse Successful Response
   * @throws ApiError
   */
  static vaultListApiVaultGet(folder) {
    return request2(OpenAPI, {
      method: "GET",
      url: "/api/vault",
      query: {
        "folder": folder
      }
    });
  }
  static vaultCreateFolderApiVaultFoldersPost(requestBody, discardResponse = false) {
    return request2(OpenAPI, {
      discardResponse,
      method: "POST",
      url: "/api/vault/folders",
      body: requestBody,
      mediaType: "application/json"
    });
  }
  /**
   * Vault Recent
   * List recently modified agent vault pages sorted by mtime descending.
   *
   * Only scans the agent's folder within the vault — pages and journal,
   * not the user's personal vault files.
   * @returns VaultRecentResponse Successful Response
   * @throws ApiError
   */
  static vaultRecentApiVaultRecentGet() {
    return request2(OpenAPI, {
      method: "GET",
      url: "/api/vault/recent"
    });
  }
  /**
   * Vault Tags
   * List all tags in use across the vault with usage counts and pages.
   *
   * Sorted by count descending, tie-broken by (normalized) tag name
   * ascending — same ordering as the ``vault_tags`` tool.
   * @returns VaultTagsResponse Successful Response
   * @throws ApiError
   */
  static vaultTagsApiVaultTagsGet() {
    return request2(OpenAPI, {
      method: "GET",
      url: "/api/vault/tags"
    });
  }
  /**
   * Vault Search
   * Search vault content through the existing hybrid dense+FTS backend.
   *
   * Query params:
   * q — search phrase; blank returns no results (never the whole vault)
   * limit — maximum results, clamped to ``_VAULT_SEARCH_MAX_RESULTS``
   * source_type — optional backend source filter (page, user, journal)
   *
   * ``complete`` is false when the backend found more hits than ``limit``.
   * @param q
   * @param limit
   * @param sourceType
   * @returns VaultSearchResponse Successful Response
   * @throws ApiError
   */
  static vaultSearchApiVaultSearchGet(q, limit, sourceType) {
    return request2(OpenAPI, {
      method: "GET",
      url: "/api/vault/search",
      query: {
        "q": q,
        "limit": limit,
        "source_type": sourceType
      }
    });
  }
  static vaultWriteApiVaultPagePut(page, requestBody, discardResponse = false) {
    return request2(OpenAPI, {
      discardResponse,
      method: "PUT",
      url: "/api/vault/{page}",
      path: {
        "page": page
      },
      body: requestBody,
      mediaType: "application/json"
    });
  }
  /**
   * Vault Read
   * Read a single vault page as JSON.
   * @param page
   * @returns VaultPageResponse Successful Response
   * @throws ApiError
   */
  static vaultReadApiVaultPageGet(page) {
    return request2(OpenAPI, {
      method: "GET",
      url: "/api/vault/{page}",
      path: {
        "page": page
      }
    });
  }
  static vaultDeleteApiVaultPageDelete(page, discardResponse = false) {
    return request2(OpenAPI, {
      discardResponse,
      method: "DELETE",
      url: "/api/vault/{page}",
      path: {
        "page": page
      }
    });
  }
  /**
   * Serve Vault Page
   * Serve the vault page HTML shell.
   * @returns any Successful Response
   * @throws ApiError
   */
  static serveVaultPageVaultPageGet() {
    return request2(OpenAPI, {
      method: "GET",
      url: "/vault/{page}"
    });
  }
  /**
   * Bookmarks List
   * GET /api/bookmarks — the agent's current bookmarks.
   * @returns BookmarksResponse Successful Response
   * @throws ApiError
   */
  static bookmarksListApiBookmarksGet() {
    return request2(OpenAPI, {
      method: "GET",
      url: "/api/bookmarks"
    });
  }
  /**
   * Bookmarks Add
   * POST /api/bookmarks — add (or update) a bookmark.
   *
   * Body: ``{"target": "files"|"vault", "path": str, "label"?: str,
   * "kind": "file"|"dir"|"page"|"folder"}``. Returns the updated payload.
   * @param requestBody
   * @returns BookmarksResponse Successful Response
   * @throws ApiError
   */
  static bookmarksAddApiBookmarksPost(requestBody) {
    return request2(OpenAPI, {
      method: "POST",
      url: "/api/bookmarks",
      body: requestBody,
      mediaType: "application/json"
    });
  }
  /**
   * Bookmarks Delete
   * DELETE /api/bookmarks?target=...&path=... — remove a bookmark.
   *
   * ``target`` and ``path`` come from the query string; a JSON body with
   * the same keys is accepted as a fallback. Returns the updated payload;
   * 404 when the bookmark is not present.
   * @param target
   * @param path
   * @returns BookmarksResponse Successful Response
   * @throws ApiError
   */
  static bookmarksDeleteApiBookmarksDelete(target, path) {
    return request2(OpenAPI, {
      method: "DELETE",
      url: "/api/bookmarks",
      query: {
        "target": target,
        "path": path
      }
    });
  }
  /**
   * Vault List
   * List vault pages and subfolders for a specific folder.
   *
   * Returns ``{folder, folders, pages}`` where *folders* are immediate
   * child directories that contain at least one ``.md`` file and *pages*
   * are ``.md`` files directly in the requested folder.
   * @returns any Successful Response
   * @throws ApiError
   */
  static vaultListApiWikiGet() {
    return request2(OpenAPI, {
      method: "GET",
      url: "/api/wiki"
    });
  }
  /**
   * Vault Read
   * Read a single vault page as JSON.
   * @returns any Successful Response
   * @throws ApiError
   */
  static vaultReadApiWikiPageGet() {
    return request2(OpenAPI, {
      method: "GET",
      url: "/api/wiki/{page}"
    });
  }
  /**
   * List Widgets
   * Return the widget catalog with cache-busted js URLs.
   * @returns WidgetCatalogResponse Successful Response
   * @throws ApiError
   */
  static listWidgetsApiWidgetsGet() {
    return request2(OpenAPI, {
      method: "GET",
      url: "/api/widgets"
    });
  }
  /**
   * Serve Widget Js
   * Serve widget.js for a registered widget.
   *
   * Tier in the URL must match the widget's actual tier so bundled and
   * admin widgets of the same name don't leak across paths. The resolved
   * js path is also confirmed to live under the expected tier root so a
   * symlinked widget.js can't expose arbitrary files.
   * @returns any Successful Response
   * @throws ApiError
   */
  static serveWidgetJsWidgetsTierNameWidgetJsGet() {
    return request2(OpenAPI, {
      method: "GET",
      url: "/widgets/{tier}/{name}/widget.js"
    });
  }
  /**
   * Get Canvas State
   * Load current canvas state for a conversation.
   * @param convId
   * @returns CanvasStateResponse Successful Response
   * @throws ApiError
   */
  static getCanvasStateApiCanvasConvIdGet(convId) {
    return request2(OpenAPI, {
      method: "GET",
      url: "/api/canvas/{conv_id}",
      path: {
        "conv_id": convId
      },
      errors: {
        422: `Validation Error`
      }
    });
  }
  /**
   * Get Sticky State
   * Load current sticky-slot state for a conversation (reload recovery).
   * @param convId
   * @returns StickyResponse Successful Response
   * @throws ApiError
   */
  static getStickyStateApiStickyConvIdGet(convId) {
    return request2(OpenAPI, {
      method: "GET",
      url: "/api/sticky/{conv_id}",
      path: {
        "conv_id": convId
      },
      errors: {
        422: `Validation Error`
      }
    });
  }
  /**
   * Post Sticky State
   * Pin a widget into the conversation's sticky slot. Backs external
   * progress updates (e.g. long-running scripts posting live status).
   * @param convId
   * @param requestBody
   * @returns any Successful Response
   * @throws ApiError
   */
  static postStickyStateApiStickyConvIdPost(convId, requestBody) {
    return request2(OpenAPI, {
      method: "POST",
      url: "/api/sticky/{conv_id}",
      path: {
        "conv_id": convId
      },
      body: requestBody,
      mediaType: "application/json",
      errors: {
        422: `Validation Error`
      }
    });
  }
  /**
   * Delete Sticky State
   * Clear the conversation's sticky slot.
   * @param convId
   * @returns any Successful Response
   * @throws ApiError
   */
  static deleteStickyStateApiStickyConvIdDelete(convId) {
    return request2(OpenAPI, {
      method: "DELETE",
      url: "/api/sticky/{conv_id}",
      path: {
        "conv_id": convId
      },
      errors: {
        422: `Validation Error`
      }
    });
  }
  static postCanvasNewTabApiCanvasConvIdNewTabPost(convId, requestBody, discardResponse = false) {
    return request2(OpenAPI, {
      discardResponse,
      method: "POST",
      url: "/api/canvas/{conv_id}/new_tab",
      path: {
        "conv_id": convId
      },
      body: requestBody,
      mediaType: "application/json",
      errors: {
        422: `Validation Error`
      }
    });
  }
  static postCanvasActiveTabApiCanvasConvIdActiveTabPost(convId, requestBody, discardResponse = false) {
    return request2(OpenAPI, {
      discardResponse,
      method: "POST",
      url: "/api/canvas/{conv_id}/active_tab",
      path: {
        "conv_id": convId
      },
      body: requestBody,
      mediaType: "application/json",
      errors: {
        422: `Validation Error`
      }
    });
  }
  static postCanvasCloseTabApiCanvasConvIdCloseTabPost(convId, requestBody, discardResponse = false) {
    return request2(OpenAPI, {
      discardResponse,
      method: "POST",
      url: "/api/canvas/{conv_id}/close_tab",
      path: {
        "conv_id": convId
      },
      body: requestBody,
      mediaType: "application/json",
      errors: {
        422: `Validation Error`
      }
    });
  }
  /**
   * Post Canvas Delete Artifact
   * Delete an artifact; closes every tab viewing it (see canvas.delete_artifact).
   * @param convId
   * @param requestBody
   * @returns CanvasDeleteArtifactResponse Successful Response
   * @throws ApiError
   */
  static postCanvasDeleteArtifactApiCanvasConvIdDeleteArtifactPost(convId, requestBody) {
    return request2(OpenAPI, {
      method: "POST",
      url: "/api/canvas/{conv_id}/delete_artifact",
      path: {
        "conv_id": convId
      },
      body: requestBody,
      mediaType: "application/json",
      errors: {
        422: `Validation Error`
      }
    });
  }
  /**
   * Get Canvas Page
   * Serve the standalone canvas HTML (bare or tab-locked URL).
   * @returns any Successful Response
   * @throws ApiError
   */
  static getCanvasPageCanvasConvIdGet() {
    return request2(OpenAPI, {
      method: "GET",
      url: "/canvas/{conv_id}"
    });
  }
  /**
   * Get Canvas Page
   * Serve the standalone canvas HTML (bare or tab-locked URL).
   * @returns any Successful Response
   * @throws ApiError
   */
  static getCanvasPageCanvasConvIdTabIdGet() {
    return request2(OpenAPI, {
      method: "GET",
      url: "/canvas/{conv_id}/{tab_id}"
    });
  }
  /**
   * List Asides
   * Return aside records newest first, plus whether emission is snoozed.
   * @param status
   * @param limit
   * @returns AsideListResponse Successful Response
   * @throws ApiError
   */
  static listAsidesApiAsidesGet(status, limit) {
    return request2(OpenAPI, {
      method: "GET",
      url: "/api/asides",
      query: {
        "status": status,
        "limit": limit
      }
    });
  }
  /**
   * Aside Snooze
   * Snooze aside emission for ``seconds`` (shared state with the observer).
   * @param requestBody
   * @returns AsideSnoozeResponse Successful Response
   * @throws ApiError
   */
  static asideSnoozeApiAsidesSnoozePost(requestBody) {
    return request2(OpenAPI, {
      method: "POST",
      url: "/api/asides/snooze",
      body: requestBody,
      mediaType: "application/json",
      errors: {
        422: `Validation Error`
      }
    });
  }
  /**
   * Aside Dismiss
   * Dismiss an aside: it quietly evaporates.
   * @param id
   * @returns AsideResolveResponse Successful Response
   * @throws ApiError
   */
  static asideDismissApiAsidesIdDismissPost(id) {
    return request2(OpenAPI, {
      method: "POST",
      url: "/api/asides/{id}/dismiss",
      path: {
        "id": id
      },
      errors: {
        422: `Validation Error`
      }
    });
  }
  /**
   * Aside Answer
   * Micro-commit: evaluate the answer, execute any vault/journal action,
   * journal the note, and close the aside (#2667).
   *
   * The answer runs through the bounded 1-turn evaluator/executor in
   * :mod:`decafclaw.aside_actions`: an instruction like *"Yes, file a stub
   * tagged #metaphor"* creates or updates the appropriate vault page (via the
   * standard vault helpers, so it is indexed), while a plain factual reply —
   * or any execution failure — still journals cleanly. The primary
   * conversation's history and ``archive.jsonl`` are never touched.
   * @param id
   * @param requestBody
   * @returns AsideResolveResponse Successful Response
   * @throws ApiError
   */
  static asideAnswerApiAsidesIdAnswerPost(id, requestBody) {
    return request2(OpenAPI, {
      method: "POST",
      url: "/api/asides/{id}/answer",
      path: {
        "id": id
      },
      body: requestBody,
      mediaType: "application/json",
      errors: {
        422: `Validation Error`
      }
    });
  }
  /**
   * Aside Fork
   * Fork the aside topic into a fresh dedicated session.
   *
   * Creates the conversation through the shared :class:`ConversationIndex`
   * and queues a *framed kickoff* (#2668) as its first user turn when a
   * ConversationManager is available: the aside topic, the agent's
   * observation attributed as an aside (not verbatim as if the user typed
   * it), and a bounded excerpt of the recent exchange from the origin
   * conversation. The origin conversation and its ``origin_conv_id`` are
   * never modified; the response carries ``target_conv_id`` so the UI can
   * offer navigation.
   * @param id
   * @param requestBody
   * @returns AsideForkResponse Successful Response
   * @throws ApiError
   */
  static asideForkApiAsidesIdForkPost(id, requestBody) {
    return request2(OpenAPI, {
      method: "POST",
      url: "/api/asides/{id}/fork",
      path: {
        "id": id
      },
      body: requestBody,
      mediaType: "application/json",
      errors: {
        422: `Validation Error`
      }
    });
  }
  /**
   * Aside Stash
   * Stash an ambient ember (#2153): append the connection to today's
   * vault journal, then close the record (``status="stashed"``).
   *
   * Best-effort journaling mirrors :func:`decafclaw.asides.record_aside_answer`:
   * a vault write failure is logged, and the record still closes.
   * @param id
   * @returns AsideResolveResponse Successful Response
   * @throws ApiError
   */
  static asideStashApiAsidesIdStashPost(id) {
    return request2(OpenAPI, {
      method: "POST",
      url: "/api/asides/{id}/stash",
      path: {
        "id": id
      },
      errors: {
        422: `Validation Error`
      }
    });
  }
  /**
   * Mcp List Servers
   * List globally configured MCP servers with status, tools, and payload size.
   * @returns McpServerInfo Successful Response
   * @throws ApiError
   */
  static mcpListServers() {
    return request2(OpenAPI, {
      method: "GET",
      url: "/api/mcp/servers"
    });
  }
  /**
   * Mcp Set Server Enabled
   * Enable or disable one MCP server globally, persisted and applied live.
   * @param server
   * @param requestBody
   * @returns McpServerInfo Successful Response
   * @throws ApiError
   */
  static mcpSetServerEnabled(server, requestBody) {
    return request2(OpenAPI, {
      method: "PATCH",
      url: "/api/mcp/servers/{server}",
      path: {
        "server": server
      },
      body: requestBody,
      mediaType: "application/json"
    });
  }
  /**
   * Mcp Conversation List Servers
   * List MCP servers with this conversation's suppression state.
   * @param convId
   * @returns McpServerInfo Successful Response
   * @throws ApiError
   */
  static mcpConversationListServers(convId) {
    return request2(OpenAPI, {
      method: "GET",
      url: "/api/conversations/{conv_id}/mcp/servers",
      path: {
        "conv_id": convId
      }
    });
  }
  /**
   * Mcp Set Conversation Suppression
   * Suppress or restore one server's tools for a single conversation.
   * @param convId
   * @param server
   * @param requestBody
   * @returns McpServerInfo Successful Response
   * @throws ApiError
   */
  static mcpSetConversationSuppression(convId, server, requestBody) {
    return request2(OpenAPI, {
      method: "PATCH",
      url: "/api/conversations/{conv_id}/mcp/servers/{server}",
      path: {
        "conv_id": convId,
        "server": server
      },
      body: requestBody,
      mediaType: "application/json"
    });
  }
  /**
   * Get Mise Snapshot
   * Return the current Mise en Place snapshot for the inspector.
   * @param refresh
   * @returns MiseSnapshotResponse Successful Response
   * @throws ApiError
   */
  static getMiseSnapshotApiMiseGet(refresh) {
    return request2(OpenAPI, {
      method: "GET",
      url: "/api/mise",
      query: {
        "refresh": refresh
      }
    });
  }
  /**
   * Create Deploy Watch
   * POST /api/ops/deploy-watch — create the watch conversation + delayed wake.
   * @param requestBody
   * @returns DeployWatchResponse Successful Response
   * @throws ApiError
   */
  static createDeployWatchApiOpsDeployWatchPost(requestBody) {
    return request2(OpenAPI, {
      method: "POST",
      url: "/api/ops/deploy-watch",
      body: requestBody,
      mediaType: "application/json"
    });
  }
  /**
   * Trigger Webhook
   * POST /api/triggers/{trigger_id}/webhook — authenticated trigger delivery.
   * @param triggerId
   * @param requestBody
   * @param authorization Bearer token from the trigger definition (or use the X-Webhook-Token header).
   * @param xWebhookToken Alternative to Authorization: Bearer for hook runners that cannot set it.
   * @returns TriggerWebhookResponse Successful Response
   * @throws ApiError
   */
  static triggerWebhookApiTriggersTriggerIdWebhookPost(triggerId, requestBody, authorization, xWebhookToken) {
    return request2(OpenAPI, {
      method: "POST",
      url: "/api/triggers/{trigger_id}/webhook",
      path: {
        "trigger_id": triggerId
      },
      headers: {
        "Authorization": authorization,
        "X-Webhook-Token": xWebhookToken
      },
      body: requestBody,
      mediaType: "application/json",
      errors: {
        422: `Validation Error`
      }
    });
  }
  /**
   * Browser Tab
   * Ingest one tab fingerprint; emit an ember when the page resonates.
   * @param requestBody
   * @returns TabFingerprintResponse Successful Response
   * @throws ApiError
   */
  static browserTabApiBrowserTabPost(requestBody) {
    return request2(OpenAPI, {
      method: "POST",
      url: "/api/browser/tab",
      body: requestBody,
      mediaType: "application/json",
      errors: {
        422: `Validation Error`
      }
    });
  }
  /**
   * Browser Linkding Save
   * Create the Linkding bookmark and ingest the warm text into the vault.
   * @param requestBody
   * @returns LinkdingSaveResponse Successful Response
   * @throws ApiError
   */
  static browserLinkdingSaveApiBrowserLinkdingSavePost(requestBody) {
    return request2(OpenAPI, {
      method: "POST",
      url: "/api/browser/linkding/save",
      body: requestBody,
      mediaType: "application/json",
      errors: {
        422: `Validation Error`
      }
    });
  }
  /**
   * List Capture Verbs
   * Return the pre-composed chip catalog for the framed Web UI.
   * @returns VerbListResponse Successful Response
   * @throws ApiError
   */
  static listCaptureVerbsApiBrowserVerbsGet() {
    return request2(OpenAPI, {
      method: "GET",
      url: "/api/browser/verbs"
    });
  }
  /**
   * Trigger Capture Verb
   * Turn one chip tap into one agent turn on the framed conversation.
   * @param verb
   * @param requestBody
   * @returns CaptureVerbResponse Successful Response
   * @throws ApiError
   */
  static triggerCaptureVerbApiBrowserVerbsVerbPost(verb, requestBody) {
    return request2(OpenAPI, {
      method: "POST",
      url: "/api/browser/verbs/{verb}",
      path: {
        "verb": verb
      },
      body: requestBody,
      mediaType: "application/json",
      errors: {
        422: `Validation Error`
      }
    });
  }
  /**
   * Serve Index
   * @returns any Successful Response
   * @throws ApiError
   */
  static serveIndexGet() {
    return request2(OpenAPI, {
      method: "GET",
      url: "/"
    });
  }
};

// src/decafclaw/web/static/lib/api-client/index.ts
var buildNativeWorkspaceUrl = (path, mode = "segments") => {
  const pathText = String(path);
  const suffix = mode === "raw" ? pathText : pathText.split("/").map(encodeURIComponent).join("/");
  return `/api/workspace/${suffix}`;
};
export {
  ApiError,
  BookmarkEntry,
  CancelError,
  CancelablePromise,
  ConfigFileEntry,
  DefaultService,
  FileCompletion,
  McpCompletion,
  OpenAPI,
  ScheduleResponse,
  VaultCompletion,
  WorkspaceFileEntry,
  buildNativeWorkspaceUrl
};
