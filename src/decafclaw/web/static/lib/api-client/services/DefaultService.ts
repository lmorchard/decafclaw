import { textRequest as __textRequest } from '../core/request';
/* generated using openapi-typescript-codegen -- do not edit */
/* istanbul ignore file */
/* tslint:disable */
/* eslint-disable */
import type { AgentsResponse } from '../models/AgentsResponse';
import type { AsideAnswerRequest } from '../models/AsideAnswerRequest';
import type { AsideForkRequest } from '../models/AsideForkRequest';
import type { AsideForkResponse } from '../models/AsideForkResponse';
import type { AsideListResponse } from '../models/AsideListResponse';
import type { AsideResolveResponse } from '../models/AsideResolveResponse';
import type { AsideSnoozeRequest } from '../models/AsideSnoozeRequest';
import type { AsideSnoozeResponse } from '../models/AsideSnoozeResponse';
import type { AttachmentResponse } from '../models/AttachmentResponse';
import type { AutocompleteResponse } from '../models/AutocompleteResponse';
import type { BookmarksResponse } from '../models/BookmarksResponse';
import type { CalendarEventListResponse } from '../models/CalendarEventListResponse';
import type { CalendarEventResponse } from '../models/CalendarEventResponse';
import type { CalendarOccurrenceListResponse } from '../models/CalendarOccurrenceListResponse';
import type { CanvasDeleteArtifactResponse } from '../models/CanvasDeleteArtifactResponse';
import type { CanvasMutationResponse } from '../models/CanvasMutationResponse';
import type { CanvasNewTabResponse } from '../models/CanvasNewTabResponse';
import type { CanvasStateResponse } from '../models/CanvasStateResponse';
import type { CaptureVerbRequest } from '../models/CaptureVerbRequest';
import type { CaptureVerbResponse } from '../models/CaptureVerbResponse';
import type { ConfigFileEntry } from '../models/ConfigFileEntry';
import type { ConfigFileResponse } from '../models/ConfigFileResponse';
import type { ConfigWriteResponse } from '../models/ConfigWriteResponse';
import type { ContextDiagnosticsResponse } from '../models/ContextDiagnosticsResponse';
import type { ContextRawResponse } from '../models/ContextRawResponse';
import type { ConversationCreateResponse } from '../models/ConversationCreateResponse';
import type { ConversationFolderCreateResponse } from '../models/ConversationFolderCreateResponse';
import type { ConversationFolderResponse } from '../models/ConversationFolderResponse';
import type { ConversationForkResponse } from '../models/ConversationForkResponse';
import type { ConversationLifecycleResponse } from '../models/ConversationLifecycleResponse';
import type { ConversationListingResponse } from '../models/ConversationListingResponse';
import type { ConversationPatchResponse } from '../models/ConversationPatchResponse';
import type { ConversationSearchResponse } from '../models/ConversationSearchResponse';
import type { ConversationSpawnResponse } from '../models/ConversationSpawnResponse';
import type { DeployWatchResponse } from '../models/DeployWatchResponse';
import type { HostMetricsResponse } from '../models/HostMetricsResponse';
import type { JsonValue } from '../models/JsonValue';
import type { LinkdingSaveRequest } from '../models/LinkdingSaveRequest';
import type { LinkdingSaveResponse } from '../models/LinkdingSaveResponse';
import type { LoginResponse } from '../models/LoginResponse';
import type { LogoutResponse } from '../models/LogoutResponse';
import type { McpServerInfo } from '../models/McpServerInfo';
import type { MiseSnapshotResponse } from '../models/MiseSnapshotResponse';
import type { ModelCatalogResponse } from '../models/ModelCatalogResponse';
import type { ModelListResponse } from '../models/ModelListResponse';
import type { NotificationCountResponse } from '../models/NotificationCountResponse';
import type { NotificationListResponse } from '../models/NotificationListResponse';
import type { NotificationReadResponse } from '../models/NotificationReadResponse';
import type { ScheduleDetailResponse } from '../models/ScheduleDetailResponse';
import type { ScheduleListResponse } from '../models/ScheduleListResponse';
import type { ScheduleResetResponse } from '../models/ScheduleResetResponse';
import type { ScheduleRunResponse } from '../models/ScheduleRunResponse';
import type { ScheduleUpdateResponse } from '../models/ScheduleUpdateResponse';
import type { SessionConversationsResponse } from '../models/SessionConversationsResponse';
import type { SessionListingResponse } from '../models/SessionListingResponse';
import type { SessionPinResponse } from '../models/SessionPinResponse';
import type { SideQuestionCancelResponse } from '../models/SideQuestionCancelResponse';
import type { StickyResponse } from '../models/StickyResponse';
import type { SystemConversationListingResponse } from '../models/SystemConversationListingResponse';
import type { TabFingerprintRequest } from '../models/TabFingerprintRequest';
import type { TabFingerprintResponse } from '../models/TabFingerprintResponse';
import type { TriggerWebhookResponse } from '../models/TriggerWebhookResponse';
import type { UserResponse } from '../models/UserResponse';
import type { VaultCreateResponse } from '../models/VaultCreateResponse';
import type { VaultDeleteResponse } from '../models/VaultDeleteResponse';
import type { VaultFolderCreateResponse } from '../models/VaultFolderCreateResponse';
import type { VaultListingResponse } from '../models/VaultListingResponse';
import type { VaultPageResponse } from '../models/VaultPageResponse';
import type { VaultRecentResponse } from '../models/VaultRecentResponse';
import type { VaultSearchResponse } from '../models/VaultSearchResponse';
import type { VaultTagsResponse } from '../models/VaultTagsResponse';
import type { VaultWriteResponse } from '../models/VaultWriteResponse';
import type { VerbListResponse } from '../models/VerbListResponse';
import type { WidgetCatalogResponse } from '../models/WidgetCatalogResponse';
import type { WorkspaceDeleteResponse } from '../models/WorkspaceDeleteResponse';
import type { WorkspaceListingResponse } from '../models/WorkspaceListingResponse';
import type { WorkspaceRecentResponse } from '../models/WorkspaceRecentResponse';
import type { WorkspaceSearchResponse } from '../models/WorkspaceSearchResponse';
import type { WorkspaceTextResponse } from '../models/WorkspaceTextResponse';
import type { WorkspaceWriteResponse } from '../models/WorkspaceWriteResponse';
import type { CancelablePromise } from '../core/CancelablePromise';
import { OpenAPI } from '../core/OpenAPI';
import { request as __request } from '../core/request';
export class DefaultService {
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
    public static healthHealthGet(): CancelablePromise<any> {
        return __request(OpenAPI, {
            method: 'GET',
            url: '/health',
            errors: {
                503: `Degraded: one or more health sections failed`,
            },
        });
    }
    /**
     * Metrics Endpoint
     * Prometheus text format metrics endpoint.
     * @returns any Successful Response
     * @throws ApiError
     */
    public static metricsEndpointMetricsGet(): CancelablePromise<any> {
        return __request(OpenAPI, {
            method: 'GET',
            url: '/metrics',
        });
    }
    /**
     * Handle Confirm
     * Handle interactive button/link callbacks for tool confirmation.
     * @returns any Successful Response
     * @throws ApiError
     */
    public static confirmActionGet(): CancelablePromise<any> {
        return __request(OpenAPI, {
            method: 'GET',
            url: '/actions/confirm',
        });
    }
    /**
     * Handle Confirm
     * Handle interactive button/link callbacks for tool confirmation.
     * @returns any Successful Response
     * @throws ApiError
     */
    public static confirmActionPost(): CancelablePromise<any> {
        return __request(OpenAPI, {
            method: 'POST',
            url: '/actions/confirm',
        });
    }
    /**
     * Handle Cancel
     * Handle interactive button/link callback for stop/cancel.
     * @returns any Successful Response
     * @throws ApiError
     */
    public static cancelActionGet(): CancelablePromise<any> {
        return __request(OpenAPI, {
            method: 'GET',
            url: '/actions/cancel',
        });
    }
    /**
     * Handle Cancel
     * Handle interactive button/link callback for stop/cancel.
     * @returns any Successful Response
     * @throws ApiError
     */
    public static cancelActionPost(): CancelablePromise<any> {
        return __request(OpenAPI, {
            method: 'POST',
            url: '/actions/cancel',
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
    public static answerActionGet(): CancelablePromise<any> {
        return __request(OpenAPI, {
            method: 'GET',
            url: '/actions/answer',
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
    public static answerActionPost(): CancelablePromise<any> {
        return __request(OpenAPI, {
            method: 'POST',
            url: '/actions/answer',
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
    public static asksList(): CancelablePromise<any> {
        return __request(OpenAPI, {
            method: 'GET',
            url: '/api/asks',
        });
    }
    /**
     * Asks Get
     * GET /api/asks/{ask_id} — one ask's state.
     * @param askId
     * @returns any Successful Response
     * @throws ApiError
     */
    public static asksGet(
        askId: string,
    ): CancelablePromise<any> {
        return __request(OpenAPI, {
            method: 'GET',
            url: '/api/asks/{ask_id}',
            path: {
                'ask_id': askId,
            },
            errors: {
                422: `Validation Error`,
            },
        });
    }
    /**
     * Auth Login
     * Validate a one-time login token, then set the session cookie.
     * @param requestBody
     * @returns LoginResponse Successful Response
     * @throws ApiError
     */
    public static authLoginApiAuthLoginPost(
        requestBody: {
            token: string;
        },
    ): CancelablePromise<LoginResponse> {
        return __request(OpenAPI, {
            method: 'POST',
            url: '/api/auth/login',
            body: requestBody,
            mediaType: 'application/json',
        });
    }
    /**
     * Auth Logout
     * Clear the session cookie.
     * @returns LogoutResponse Successful Response
     * @throws ApiError
     */
    public static authLogoutApiAuthLogoutPost(
    ): CancelablePromise<LogoutResponse>;
    public static authLogoutApiAuthLogoutPost(
        discardResponse: true,
    ): CancelablePromise<void>;
    public static authLogoutApiAuthLogoutPost(
        discardResponse = false,
    ): CancelablePromise<LogoutResponse | void> {
        return __request(OpenAPI, {
            discardResponse,
            method: 'POST',
            url: '/api/auth/logout',
        });
    }
    /**
     * Auth Me
     * Return the current authenticated user.
     * @returns UserResponse Successful Response
     * @throws ApiError
     */
    public static authMeApiAuthMeGet(
    ): CancelablePromise<UserResponse>;
    public static authMeApiAuthMeGet(
        discardResponse: true,
    ): CancelablePromise<void>;
    public static authMeApiAuthMeGet(
        discardResponse = false,
    ): CancelablePromise<UserResponse | void> {
        return __request(OpenAPI, {
            discardResponse,
            method: 'GET',
            url: '/api/auth/me',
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
    public static listConversationsApiConversationsGet(
        folder: string = '',
    ): CancelablePromise<ConversationListingResponse> {
        return __request(OpenAPI, {
            method: 'GET',
            url: '/api/conversations',
            query: {
                'folder': folder,
            },
            errors: {
                422: `Validation Error`,
            },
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
    public static createConversationApiConversationsPost(
        requestBody: {
            title?: string;
            model?: string;
            folder?: string;
            effort?: string;
            agent?: string;
            ephemeral?: boolean;
        },
    ): CancelablePromise<ConversationCreateResponse> {
        return __request(OpenAPI, {
            method: 'POST',
            url: '/api/conversations',
            body: requestBody,
            mediaType: 'application/json',
        });
    }
    /**
     * Get Home Conversation
     * GET /api/conversations/home — get or lazily create the user's Home/Lobby conversation.
     * @returns any Successful Response
     * @throws ApiError
     */
    public static getHomeConversationApiConversationsHomeGet(): CancelablePromise<any> {
        return __request(OpenAPI, {
            method: 'GET',
            url: '/api/conversations/home',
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
    public static searchConversationsApiConversationsSearchGet(
        q: string = '',
        limit: number = 20,
        includeArchived: boolean = true,
    ): CancelablePromise<ConversationSearchResponse> {
        return __request(OpenAPI, {
            method: 'GET',
            url: '/api/conversations/search',
            query: {
                'q': q,
                'limit': limit,
                'include_archived': includeArchived,
            },
            errors: {
                422: `Validation Error`,
            },
        });
    }
    /**
     * List Archived Conversations
     * List archived conversations, optionally filtered by folder.
     * @param folder
     * @returns ConversationListingResponse Successful Response
     * @throws ApiError
     */
    public static listArchivedConversationsApiConversationsArchivedGet(
        folder: string = '',
    ): CancelablePromise<ConversationListingResponse> {
        return __request(OpenAPI, {
            method: 'GET',
            url: '/api/conversations/archived',
            query: {
                'folder': folder,
            },
            errors: {
                422: `Validation Error`,
            },
        });
    }
    /**
     * List System Conversations
     * List system conversations, grouped by type sub-folders.
     * @param folder
     * @returns SystemConversationListingResponse Successful Response
     * @throws ApiError
     */
    public static listSystemConversationsApiConversationsSystemGet(
        folder: string = '',
    ): CancelablePromise<SystemConversationListingResponse> {
        return __request(OpenAPI, {
            method: 'GET',
            url: '/api/conversations/system',
            query: {
                'folder': folder,
            },
            errors: {
                422: `Validation Error`,
            },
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
    public static listSessionsApiSessionsGet(
        folder: string = '',
    ): CancelablePromise<SessionListingResponse> {
        return __request(OpenAPI, {
            method: 'GET',
            url: '/api/sessions',
            query: {
                'folder': folder,
            },
            errors: {
                422: `Validation Error`,
            },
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
    public static listSessionConversationsApiSessionsSessionIdConversationsGet(
        sessionId: string,
    ): CancelablePromise<SessionConversationsResponse> {
        return __request(OpenAPI, {
            method: 'GET',
            url: '/api/sessions/{session_id}/conversations',
            path: {
                'session_id': sessionId,
            },
            errors: {
                422: `Validation Error`,
            },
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
    public static pinSessionApiSessionsSessionIdPinPost(
        sessionId: string,
    ): CancelablePromise<SessionPinResponse> {
        return __request(OpenAPI, {
            method: 'POST',
            url: '/api/sessions/{session_id}/pin',
            path: {
                'session_id': sessionId,
            },
            errors: {
                422: `Validation Error`,
            },
        });
    }
    /**
     * Unpin Session
     * Remove a session from the pinned section. Idempotent when not pinned.
     * @param sessionId
     * @returns SessionPinResponse Successful Response
     * @throws ApiError
     */
    public static unpinSessionApiSessionsSessionIdPinDelete(
        sessionId: string,
    ): CancelablePromise<SessionPinResponse> {
        return __request(OpenAPI, {
            method: 'DELETE',
            url: '/api/sessions/{session_id}/pin',
            path: {
                'session_id': sessionId,
            },
            errors: {
                422: `Validation Error`,
            },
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
    public static forkConversationApiConversationsIdForkPost(
        id: string,
        requestBody: {
            message_index?: (number | null);
            message_timestamp?: string;
        },
    ): CancelablePromise<ConversationForkResponse> {
        return __request(OpenAPI, {
            method: 'POST',
            url: '/api/conversations/{id}/fork',
            path: {
                'id': id,
            },
            body: requestBody,
            mediaType: 'application/json',
            errors: {
                422: `Validation Error`,
            },
        });
    }
    /**
     * Get Conversation
     * Get conversation metadata.
     * @returns any Successful Response
     * @throws ApiError
     */
    public static getConversationApiConversationsIdGet(): CancelablePromise<any> {
        return __request(OpenAPI, {
            method: 'GET',
            url: '/api/conversations/{id}',
        });
    }
    /**
     * Rename Conversation
     * Rename and/or move a conversation to a different folder.
     * @param id
     * @param requestBody
     * @returns ConversationPatchResponse Successful Response
     * @throws ApiError
     */
    public static renameConversationApiConversationsIdPatch(
        id: string,
        requestBody: {
            title?: (string | null);
            folder?: (string | null);
            compaction_threshold?: (number | null);
            compaction_threshold_ratio?: (number | null);
        },
    ): CancelablePromise<ConversationPatchResponse>;
    public static renameConversationApiConversationsIdPatch(
        id: string,
        requestBody: {
            title?: (string | null);
            folder?: (string | null);
            compaction_threshold?: (number | null);
            compaction_threshold_ratio?: (number | null);
        },
        discardResponse: true,
    ): CancelablePromise<void>;
    public static renameConversationApiConversationsIdPatch(
        id: string,
        requestBody: {
            title?: (string | null);
            folder?: (string | null);
            compaction_threshold?: (number | null);
            compaction_threshold_ratio?: (number | null);
        },
        discardResponse = false,
    ): CancelablePromise<ConversationPatchResponse | void> {
        return __request(OpenAPI, {
            discardResponse,
            method: 'PATCH',
            url: '/api/conversations/{id}',
            path: {
                'id': id,
            },
            body: requestBody,
            mediaType: 'application/json',
            errors: {
                422: `Validation Error`,
            },
        });
    }
    /**
     * Delete Conversation
     * Permanently delete a conversation and all associated files.
     * @param id
     * @returns ConversationLifecycleResponse Successful Response
     * @throws ApiError
     */
    public static deleteConversationApiConversationsIdDelete(
        id: string,
    ): CancelablePromise<ConversationLifecycleResponse>;
    public static deleteConversationApiConversationsIdDelete(
        id: string,
        discardResponse: true,
    ): CancelablePromise<void>;
    public static deleteConversationApiConversationsIdDelete(
        id: string,
        discardResponse = false,
    ): CancelablePromise<ConversationLifecycleResponse | void> {
        return __request(OpenAPI, {
            discardResponse,
            method: 'DELETE',
            url: '/api/conversations/{id}',
            path: {
                'id': id,
            },
            errors: {
                422: `Validation Error`,
            },
        });
    }
    /**
     * Get Conversation History
     * Load paginated conversation history.
     * @returns any Successful Response
     * @throws ApiError
     */
    public static getConversationHistoryApiConversationsIdHistoryGet(): CancelablePromise<any> {
        return __request(OpenAPI, {
            method: 'GET',
            url: '/api/conversations/{id}/history',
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
    public static handleSideQuestionApiConversationsIdSideQuestionPost(
        id: string,
        requestBody: {
            question: string;
            side_history?: (Array<Record<string, string>> | null);
            model?: (string | null);
        },
    ): CancelablePromise<any> {
        return __request(OpenAPI, {
            method: 'POST',
            url: '/api/conversations/{id}/side-question',
            path: {
                'id': id,
            },
            body: requestBody,
            mediaType: 'application/json',
            errors: {
                422: `Validation Error`,
            },
        });
    }
    /**
     * Handle Cancel Side Question
     * Cancel in-flight side questions for a conversation.
     * @param id
     * @returns SideQuestionCancelResponse Successful Response
     * @throws ApiError
     */
    public static handleCancelSideQuestionApiConversationsIdSideQuestionCancelPost(
        id: string,
    ): CancelablePromise<SideQuestionCancelResponse> {
        return __request(OpenAPI, {
            method: 'POST',
            url: '/api/conversations/{id}/side-question/cancel',
            path: {
                'id': id,
            },
            errors: {
                422: `Validation Error`,
            },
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
    public static handleSpawnSideQuestionApiConversationsIdSideQuestionSpawnPost(
        id: string,
        requestBody: {
            question?: string;
            answer?: string;
            side_history?: (Array<Record<string, string>> | null);
        },
    ): CancelablePromise<ConversationSpawnResponse> {
        return __request(OpenAPI, {
            method: 'POST',
            url: '/api/conversations/{id}/side-question/spawn',
            path: {
                'id': id,
            },
            body: requestBody,
            mediaType: 'application/json',
            errors: {
                422: `Validation Error`,
            },
        });
    }
    /**
     * Get Context Diagnostics
     * Return context composer diagnostics for a conversation.
     * @param id
     * @returns ContextDiagnosticsResponse Successful Response
     * @throws ApiError
     */
    public static getContextDiagnosticsApiConversationsIdContextGet(
        id: string,
    ): CancelablePromise<ContextDiagnosticsResponse> {
        return __request(OpenAPI, {
            method: 'GET',
            url: '/api/conversations/{id}/context',
            path: {
                'id': id,
            },
            errors: {
                422: `Validation Error`,
            },
        });
    }
    /**
     * Get Context Raw
     * Return raw last request payload for a conversation.
     * @param id
     * @returns ContextRawResponse Successful Response
     * @throws ApiError
     */
    public static getContextRawApiConversationsIdContextRawGet(
        id: string,
    ): CancelablePromise<ContextRawResponse> {
        return __request(OpenAPI, {
            method: 'GET',
            url: '/api/conversations/{id}/context/raw',
            path: {
                'id': id,
            },
            errors: {
                422: `Validation Error`,
            },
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
    public static exportConversationApiConversationsIdExportGet(
        id: string,
        format: 'jsonl' | 'markdown',
    ): CancelablePromise<string> {
        return __textRequest(OpenAPI, {
            method: 'GET',
            url: '/api/conversations/{id}/export',
            path: {
                'id': id,
            },
            query: {
                'format': format,
            },
            errors: {
                422: `Validation Error`,
            },
        });
    }
    /**
     * Create Conv Folder
     * Create a conversation folder.
     * @param requestBody
     * @returns ConversationFolderCreateResponse Successful Response
     * @throws ApiError
     */
    public static createConvFolderApiConversationsFoldersPost(
        requestBody: {
            path: string;
        },
    ): CancelablePromise<ConversationFolderCreateResponse>;
    public static createConvFolderApiConversationsFoldersPost(
        requestBody: {
            path: string;
        },
        discardResponse: true,
    ): CancelablePromise<void>;
    public static createConvFolderApiConversationsFoldersPost(
        requestBody: {
            path: string;
        },
        discardResponse = false,
    ): CancelablePromise<ConversationFolderCreateResponse | void> {
        return __request(OpenAPI, {
            discardResponse,
            method: 'POST',
            url: '/api/conversations/folders',
            body: requestBody,
            mediaType: 'application/json',
        });
    }
    /**
     * Delete Conv Folder
     * Delete an empty conversation folder.
     * @param path
     * @returns ConversationFolderResponse Successful Response
     * @throws ApiError
     */
    public static deleteConvFolderApiConversationsFoldersPathDelete(
        path: string,
    ): CancelablePromise<ConversationFolderResponse>;
    public static deleteConvFolderApiConversationsFoldersPathDelete(
        path: string,
        discardResponse: true,
    ): CancelablePromise<void>;
    public static deleteConvFolderApiConversationsFoldersPathDelete(
        path: string,
        discardResponse = false,
    ): CancelablePromise<ConversationFolderResponse | void> {
        return __request(OpenAPI, {
            discardResponse,
            method: 'DELETE',
            url: '/api/conversations/folders/{path}',
            path: {
                'path': path,
            },
            errors: {
                422: `Validation Error`,
            },
        });
    }
    /**
     * Rename Conv Folder
     * Rename/move a conversation folder. Merges if target exists.
     * @param path
     * @param requestBody
     * @returns ConversationFolderResponse Successful Response
     * @throws ApiError
     */
    public static renameConvFolderApiConversationsFoldersPathPut(
        path: string,
        requestBody: {
            path: string;
        },
    ): CancelablePromise<ConversationFolderResponse>;
    public static renameConvFolderApiConversationsFoldersPathPut(
        path: string,
        requestBody: {
            path: string;
        },
        discardResponse: true,
    ): CancelablePromise<void>;
    public static renameConvFolderApiConversationsFoldersPathPut(
        path: string,
        requestBody: {
            path: string;
        },
        discardResponse = false,
    ): CancelablePromise<ConversationFolderResponse | void> {
        return __request(OpenAPI, {
            discardResponse,
            method: 'PUT',
            url: '/api/conversations/folders/{path}',
            path: {
                'path': path,
            },
            body: requestBody,
            mediaType: 'application/json',
            errors: {
                422: `Validation Error`,
            },
        });
    }
    /**
     * Archive Conversation
     * Archive a conversation (hide from list, keep data).
     * @param id
     * @returns ConversationLifecycleResponse Successful Response
     * @throws ApiError
     */
    public static archiveConversationApiConversationsIdArchivePost(
        id: string,
    ): CancelablePromise<ConversationLifecycleResponse>;
    public static archiveConversationApiConversationsIdArchivePost(
        id: string,
        discardResponse: true,
    ): CancelablePromise<void>;
    public static archiveConversationApiConversationsIdArchivePost(
        id: string,
        discardResponse = false,
    ): CancelablePromise<ConversationLifecycleResponse | void> {
        return __request(OpenAPI, {
            discardResponse,
            method: 'POST',
            url: '/api/conversations/{id}/archive',
            path: {
                'id': id,
            },
            errors: {
                422: `Validation Error`,
            },
        });
    }
    /**
     * Unarchive Conversation
     * Unarchive a conversation (restore to active list).
     * @param id
     * @returns ConversationLifecycleResponse Successful Response
     * @throws ApiError
     */
    public static unarchiveConversationApiConversationsIdUnarchivePost(
        id: string,
    ): CancelablePromise<ConversationLifecycleResponse>;
    public static unarchiveConversationApiConversationsIdUnarchivePost(
        id: string,
        discardResponse: true,
    ): CancelablePromise<void>;
    public static unarchiveConversationApiConversationsIdUnarchivePost(
        id: string,
        discardResponse = false,
    ): CancelablePromise<ConversationLifecycleResponse | void> {
        return __request(OpenAPI, {
            discardResponse,
            method: 'POST',
            url: '/api/conversations/{id}/unarchive',
            path: {
                'id': id,
            },
            errors: {
                422: `Validation Error`,
            },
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
    public static listAgentsApiAgentsGet(): CancelablePromise<AgentsResponse> {
        return __request(OpenAPI, {
            method: 'GET',
            url: '/api/agents',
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
    public static listNotificationsApiNotificationsGet(
        limit: number = 20,
        before?: string,
    ): CancelablePromise<NotificationListResponse> {
        return __request(OpenAPI, {
            method: 'GET',
            url: '/api/notifications',
            query: {
                'limit': limit,
                'before': before,
            },
        });
    }
    /**
     * Notifications Unread Count
     * Return ``{"count": N}`` — called frequently, stays cheap.
     * @returns NotificationCountResponse Successful Response
     * @throws ApiError
     */
    public static notificationsUnreadCountApiNotificationsUnreadCountGet(): CancelablePromise<NotificationCountResponse> {
        return __request(OpenAPI, {
            method: 'GET',
            url: '/api/notifications/unread-count',
        });
    }
    /**
     * Notifications Mark All Read
     * Mark all currently-visible notifications read.
     * @returns NotificationReadResponse Successful Response
     * @throws ApiError
     */
    public static notificationsMarkAllReadApiNotificationsReadAllPost(
    ): CancelablePromise<NotificationReadResponse>;
    public static notificationsMarkAllReadApiNotificationsReadAllPost(
        discardResponse: true,
    ): CancelablePromise<void>;
    public static notificationsMarkAllReadApiNotificationsReadAllPost(
        discardResponse = false,
    ): CancelablePromise<NotificationReadResponse | void> {
        return __request(OpenAPI, {
            discardResponse,
            method: 'POST',
            url: '/api/notifications/read-all',
        });
    }
    /**
     * Notifications Mark Read
     * Mark a single notification read. Idempotent.
     * @param id
     * @returns NotificationReadResponse Successful Response
     * @throws ApiError
     */
    public static notificationsMarkReadApiNotificationsIdReadPost(
        id: string,
    ): CancelablePromise<NotificationReadResponse>;
    public static notificationsMarkReadApiNotificationsIdReadPost(
        id: string,
        discardResponse: true,
    ): CancelablePromise<void>;
    public static notificationsMarkReadApiNotificationsIdReadPost(
        id: string,
        discardResponse = false,
    ): CancelablePromise<NotificationReadResponse | void> {
        return __request(OpenAPI, {
            discardResponse,
            method: 'POST',
            url: '/api/notifications/{id}/read',
            path: {
                'id': id,
            },
            errors: {
                422: `Validation Error`,
            },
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
    public static handleUploadApiUploadConvIdPost(
        convId: string,
        formData: {
            file: Blob;
        },
    ): CancelablePromise<AttachmentResponse> {
        return __request(OpenAPI, {
            method: 'POST',
            url: '/api/upload/{conv_id}',
            path: {
                'conv_id': convId,
            },
            formData: formData,
            mediaType: 'multipart/form-data',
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
    public static workspaceListApiWorkspaceGet(
        folder?: string,
    ): CancelablePromise<WorkspaceListingResponse> {
        return __request(OpenAPI, {
            method: 'GET',
            url: '/api/workspace',
            query: {
                'folder': folder,
            },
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
    public static workspaceCreateApiWorkspacePost(): CancelablePromise<any> {
        return __request(OpenAPI, {
            method: 'POST',
            url: '/api/workspace',
        });
    }
    /**
     * Workspace Recent
     * Return up to ``_WORKSPACE_RECENT_MAX_FILES`` workspace files sorted by mtime descending.
     * @returns WorkspaceRecentResponse Successful Response
     * @throws ApiError
     */
    public static workspaceRecentApiWorkspaceRecentGet(): CancelablePromise<WorkspaceRecentResponse> {
        return __request(OpenAPI, {
            method: 'GET',
            url: '/api/workspace/recent',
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
    public static workspaceSearchApiWorkspaceSearchGet(
        q?: string,
        limit?: number,
    ): CancelablePromise<WorkspaceSearchResponse> {
        return __request(OpenAPI, {
            method: 'GET',
            url: '/api/workspace/search',
            query: {
                'q': q,
                'limit': limit,
            },
        });
    }
    /**
     * Autocomplete
     * Return autocomplete suggestions for files, MCP resources, and vault pages.
     * @param q
     * @returns AutocompleteResponse Successful Response
     * @throws ApiError
     */
    public static autocompleteApiAutocompleteGet(
        q: string,
    ): CancelablePromise<AutocompleteResponse> {
        return __request(OpenAPI, {
            method: 'GET',
            url: '/api/autocomplete',
            query: {
                'q': q,
            },
        });
    }
    /**
     * Workspace Read Json
     * Return text file content as JSON for the Files-tab editor.
     * @param path
     * @returns WorkspaceTextResponse Successful Response
     * @throws ApiError
     */
    public static workspaceReadJsonApiWorkspaceFilePathGet(
        path: string,
    ): CancelablePromise<WorkspaceTextResponse> {
        return __request(OpenAPI, {
            method: 'GET',
            url: '/api/workspace-file/{path}',
            path: {
                'path': path,
            },
        });
    }
    /**
     * Serve Workspace File
     * Serve a file from the agent workspace (authenticated, read-only).
     * @param path
     * @returns binary Workspace file bytes
     * @throws ApiError
     */
    public static serveWorkspaceFileApiWorkspacePathGet(
        path: string,
    ): CancelablePromise<Blob> {
        return __request(OpenAPI, {
            method: 'GET',
            url: '/api/workspace/{path}',
            path: {
                'path': path,
            },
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
    public static workspaceWriteApiWorkspacePathPut(
        path: string,
        renameTo?: string,
        requestBody?: {
            content: string;
            modified?: (number | null);
        },
    ): CancelablePromise<WorkspaceWriteResponse> {
        return __request(OpenAPI, {
            method: 'PUT',
            url: '/api/workspace/{path}',
            path: {
                'path': path,
            },
            query: {
                'rename_to': renameTo,
            },
            body: requestBody,
            mediaType: 'application/json',
        });
    }
    /**
     * Workspace Delete
     * Delete a workspace file or empty folder, prune empty parents.
     * @param path
     * @returns WorkspaceDeleteResponse Successful Response
     * @throws ApiError
     */
    public static workspaceDeleteApiWorkspacePathDelete(
        path: string,
    ): CancelablePromise<WorkspaceDeleteResponse>;
    public static workspaceDeleteApiWorkspacePathDelete(
        path: string,
        discardResponse: true,
    ): CancelablePromise<void>;
    public static workspaceDeleteApiWorkspacePathDelete(
        path: string,
        discardResponse = false,
    ): CancelablePromise<WorkspaceDeleteResponse | void> {
        return __request(OpenAPI, {
            discardResponse,
            method: 'DELETE',
            url: '/api/workspace/{path}',
            path: {
                'path': path,
            },
        });
    }
    /**
     * Config List Files
     * List editable config files (admin + workspace scopes + schedules).
     * @returns ConfigFileEntry Successful Response
     * @throws ApiError
     */
    public static configListFilesApiConfigFilesGet(): CancelablePromise<Array<ConfigFileEntry>> {
        return __request(OpenAPI, {
            method: 'GET',
            url: '/api/config/files',
        });
    }
    /**
     * Config Read File
     * Read a config file (falls through to bundled default if missing).
     * @param path
     * @returns ConfigFileResponse Successful Response
     * @throws ApiError
     */
    public static configReadFileApiConfigFilesPathGet(
        path: string,
    ): CancelablePromise<ConfigFileResponse> {
        return __request(OpenAPI, {
            method: 'GET',
            url: '/api/config/files/{path}',
            path: {
                'path': path,
            },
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
    public static configWriteFileApiConfigFilesPathPut(
        path: string,
        requestBody: {
            content: string;
            modified?: (number | null);
        },
    ): CancelablePromise<ConfigWriteResponse> {
        return __request(OpenAPI, {
            method: 'PUT',
            url: '/api/config/files/{path}',
            path: {
                'path': path,
            },
            body: requestBody,
            mediaType: 'application/json',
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
    public static modelsListApiModelsGet(): CancelablePromise<ModelListResponse> {
        return __request(OpenAPI, {
            method: 'GET',
            url: '/api/models',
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
    public static hostMetricsApiHostGet(): CancelablePromise<HostMetricsResponse> {
        return __request(OpenAPI, {
            method: 'GET',
            url: '/api/host',
        });
    }
    /**
     * Models Catalog Get
     * GET /api/models/catalog — full catalog for the management UI.
     * @returns ModelCatalogResponse Successful Response
     * @throws ApiError
     */
    public static modelsCatalogGetApiModelsCatalogGet(): CancelablePromise<ModelCatalogResponse> {
        return __request(OpenAPI, {
            method: 'GET',
            url: '/api/models/catalog',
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
    public static modelsCatalogDiscoverApiModelsCatalogDiscoverPost(): CancelablePromise<ModelCatalogResponse> {
        return __request(OpenAPI, {
            method: 'POST',
            url: '/api/models/catalog/discover',
        });
    }
    /**
     * Models Catalog Set Enabled
     * POST /api/models/catalog/model — enable/disable a discovered model.
     * @param requestBody
     * @returns ModelCatalogResponse Successful Response
     * @throws ApiError
     */
    public static modelsCatalogSetEnabledApiModelsCatalogModelPost(
        requestBody: {
            key?: (string | null);
            enabled?: (boolean | null);
            model?: (string | null);
        },
    ): CancelablePromise<ModelCatalogResponse> {
        return __request(OpenAPI, {
            method: 'POST',
            url: '/api/models/catalog/model',
            body: requestBody,
            mediaType: 'application/json',
        });
    }
    /**
     * Models Catalog Set Default
     * @param requestBody
     * @returns ModelCatalogResponse Successful Response
     * @throws ApiError
     */
    public static modelsCatalogSetDefaultApiModelsCatalogDefaultPost(
        requestBody: {
            key?: (string | null);
            enabled?: (boolean | null);
            model?: (string | null);
        },
    ): CancelablePromise<ModelCatalogResponse> {
        return __request(OpenAPI, {
            method: 'POST',
            url: '/api/models/catalog/default',
            body: requestBody,
            mediaType: 'application/json',
        });
    }
    /**
     * Models Catalog Set Aux Approval
     * @param requestBody
     * @returns ModelCatalogResponse Successful Response
     * @throws ApiError
     */
    public static modelsCatalogSetAuxApprovalApiModelsCatalogAuxApprovalPost(
        requestBody: {
            key?: (string | null);
            enabled?: (boolean | null);
            model?: (string | null);
        },
    ): CancelablePromise<ModelCatalogResponse> {
        return __request(OpenAPI, {
            method: 'POST',
            url: '/api/models/catalog/aux_approval',
            body: requestBody,
            mediaType: 'application/json',
        });
    }
    /**
     * Models Catalog Set Reflection
     * @param requestBody
     * @returns ModelCatalogResponse Successful Response
     * @throws ApiError
     */
    public static modelsCatalogSetReflectionApiModelsCatalogReflectionPost(
        requestBody: {
            key?: (string | null);
            enabled?: (boolean | null);
            model?: (string | null);
        },
    ): CancelablePromise<ModelCatalogResponse> {
        return __request(OpenAPI, {
            method: 'POST',
            url: '/api/models/catalog/reflection',
            body: requestBody,
            mediaType: 'application/json',
        });
    }
    /**
     * Models Catalog Set Verifier
     * @param requestBody
     * @returns ModelCatalogResponse Successful Response
     * @throws ApiError
     */
    public static modelsCatalogSetVerifierApiModelsCatalogVerifierPost(
        requestBody: {
            key?: (string | null);
            enabled?: (boolean | null);
            model?: (string | null);
        },
    ): CancelablePromise<ModelCatalogResponse> {
        return __request(OpenAPI, {
            method: 'POST',
            url: '/api/models/catalog/verifier',
            body: requestBody,
            mediaType: 'application/json',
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
    public static modelsCatalogSetProviderEnabledApiModelsCatalogProviderPost(
        requestBody: {
            provider: string;
            enabled: boolean;
        },
    ): CancelablePromise<ModelCatalogResponse> {
        return __request(OpenAPI, {
            method: 'POST',
            url: '/api/models/catalog/provider',
            body: requestBody,
            mediaType: 'application/json',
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
    public static calendarEventsListApiCalendarEventsGet(
        from?: string,
        to?: string,
        status?: string,
        convId?: string,
    ): CancelablePromise<CalendarEventListResponse> {
        return __request(OpenAPI, {
            method: 'GET',
            url: '/api/calendar/events',
            query: {
                'from': from,
                'to': to,
                'status': status,
                'conv_id': convId,
            },
        });
    }
    /**
     * Calendar Events Create
     * POST /api/calendar/events — create a one-shot or recurring event.
     * @param requestBody
     * @returns CalendarEventResponse Successful Response
     * @throws ApiError
     */
    public static calendarEventsCreateApiCalendarEventsPost(
        requestBody: {
            conv_id: string;
            title: string;
            reason: string;
            fire_at: string;
            timezone?: string;
            recurrence?: string;
            recurrence_until?: string;
            session_mode?: 'current' | 'dedicated';
            session_key?: string;
            session_title?: string;
            allowed_tools?: Array<string>;
            disallowed_tools?: Array<string>;
            shell_patterns?: Array<string>;
            required_skills?: Array<string>;
            model?: string;
        },
    ): CancelablePromise<CalendarEventResponse> {
        return __request(OpenAPI, {
            method: 'POST',
            url: '/api/calendar/events',
            body: requestBody,
            mediaType: 'application/json',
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
    public static calendarOccurrencesListApiCalendarOccurrencesGet(
        from?: string,
        to?: string,
        convId?: string,
        includeFired?: boolean,
    ): CancelablePromise<CalendarOccurrenceListResponse> {
        return __request(OpenAPI, {
            method: 'GET',
            url: '/api/calendar/occurrences',
            query: {
                'from': from,
                'to': to,
                'conv_id': convId,
                'include_fired': includeFired,
            },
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
    public static calendarEventsUpdateApiCalendarEventsEventIdPut(
        eventId: string,
        requestBody: {
            title?: (string | null);
            reason?: (string | null);
            fire_at?: (string | null);
            timezone?: (string | null);
            recurrence?: (string | null);
            recurrence_until?: (string | null);
            session_mode?: ('current' | 'dedicated' | null);
            session_key?: (string | null);
            session_title?: (string | null);
            allowed_tools?: (Array<string> | null);
            disallowed_tools?: (Array<string> | null);
            shell_patterns?: (Array<string> | null);
            required_skills?: (Array<string> | null);
            model?: (string | null);
        },
    ): CancelablePromise<CalendarEventResponse> {
        return __request(OpenAPI, {
            method: 'PUT',
            url: '/api/calendar/events/{event_id}',
            path: {
                'event_id': eventId,
            },
            body: requestBody,
            mediaType: 'application/json',
        });
    }
    /**
     * Calendar Events Cancel
     * DELETE /api/calendar/events/{event_id} — cancel the event or series.
     * @param eventId
     * @returns any Successful Response
     * @throws ApiError
     */
    public static calendarEventsCancelApiCalendarEventsEventIdDelete(
        eventId: string,
    ): CancelablePromise<Record<string, any>> {
        return __request(OpenAPI, {
            method: 'DELETE',
            url: '/api/calendar/events/{event_id}',
            path: {
                'event_id': eventId,
            },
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
    public static calendarEventsSnoozeApiCalendarEventsEventIdSnoozePost(
        eventId: string,
        requestBody: {
            duration_seconds?: (number | null);
            until?: (string | null);
        },
    ): CancelablePromise<CalendarEventResponse> {
        return __request(OpenAPI, {
            method: 'POST',
            url: '/api/calendar/events/{event_id}/snooze',
            path: {
                'event_id': eventId,
            },
            body: requestBody,
            mediaType: 'application/json',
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
    public static calendarEventsRunApiCalendarEventsEventIdRunPost(
        eventId: string,
    ): CancelablePromise<CalendarEventResponse> {
        return __request(OpenAPI, {
            method: 'POST',
            url: '/api/calendar/events/{event_id}/run',
            path: {
                'event_id': eventId,
            },
        });
    }
    /**
     * Schedules List
     * GET /api/schedules — list resolved schedules with metadata.
     * @returns ScheduleListResponse Successful Response
     * @throws ApiError
     */
    public static schedulesListApiSchedulesGet(): CancelablePromise<ScheduleListResponse> {
        return __request(OpenAPI, {
            method: 'GET',
            url: '/api/schedules',
        });
    }
    /**
     * Schedules Run
     * POST /api/schedules/{name}/run — fire a schedule immediately.
     *
     * Bypasses the `enabled` flag (manual click = explicit intent). Writes
     * last_run before firing so the cron timer doesn't double-fire shortly after.
     * Returns 202 Accepted with the generated conv_id.
     * @param name
     * @returns ScheduleRunResponse Successful Response
     * @throws ApiError
     */
    public static schedulesRunApiSchedulesNameRunPost(
        name: string,
    ): CancelablePromise<ScheduleRunResponse>;
    public static schedulesRunApiSchedulesNameRunPost(
        name: string,
        discardResponse: true,
    ): CancelablePromise<void>;
    public static schedulesRunApiSchedulesNameRunPost(
        name: string,
        discardResponse = false,
    ): CancelablePromise<ScheduleRunResponse | void> {
        return __request(OpenAPI, {
            discardResponse,
            method: 'POST',
            url: '/api/schedules/{name}/run',
            path: {
                'name': name,
            },
        });
    }
    /**
     * Schedules Reset
     * DELETE /api/schedules/{name}/overlay — revert to skill default.
     * @param name
     * @returns ScheduleResetResponse Successful Response
     * @throws ApiError
     */
    public static schedulesResetApiSchedulesNameOverlayDelete(
        name: string,
    ): CancelablePromise<ScheduleResetResponse>;
    public static schedulesResetApiSchedulesNameOverlayDelete(
        name: string,
        discardResponse: true,
    ): CancelablePromise<void>;
    public static schedulesResetApiSchedulesNameOverlayDelete(
        name: string,
        discardResponse = false,
    ): CancelablePromise<ScheduleResetResponse | void> {
        return __request(OpenAPI, {
            discardResponse,
            method: 'DELETE',
            url: '/api/schedules/{name}/overlay',
            path: {
                'name': name,
            },
        });
    }
    /**
     * Schedules Get
     * GET /api/schedules/{name} — single schedule fetch.
     * @param name
     * @returns ScheduleDetailResponse Successful Response
     * @throws ApiError
     */
    public static schedulesGetApiSchedulesNameGet(
        name: string,
    ): CancelablePromise<ScheduleDetailResponse> {
        return __request(OpenAPI, {
            method: 'GET',
            url: '/api/schedules/{name}',
            path: {
                'name': name,
            },
        });
    }
    /**
     * Schedules Update
     * PUT /api/schedules/{name} — apply patch and write/overlay.
     * @param name
     * @param requestBody
     * @returns ScheduleUpdateResponse Successful Response
     * @throws ApiError
     */
    public static schedulesUpdateApiSchedulesNamePut(
        name: string,
        requestBody: {
            content?: (string | null);
            body?: (string | null);
            modified?: (number | null);
            enabled?: (boolean | null);
            schedule?: (string | null);
            channel?: (string | null);
            model?: (string | null);
            run_mode?: (string | null);
            allowed_tools?: (Array<string> | null);
            disallowed_tools?: (Array<string> | null);
            required_skills?: (Array<string> | null);
            required_servers?: (Array<string> | null);
            server_timeout?: (number | null);
            shell_patterns?: (Array<string> | null);
            email_recipients?: (Array<string> | null);
            pre_script?: (string | null);
            heavy?: (boolean | null);
            requires_capacity?: (string | null);
            trigger?: (Record<string, string> | null);
            deadman?: (string | null);
            quiet_streak?: (number | null);
            stages?: (Array<JsonValue> | null);
        },
    ): CancelablePromise<ScheduleUpdateResponse>;
    public static schedulesUpdateApiSchedulesNamePut(
        name: string,
        requestBody: {
            content?: (string | null);
            body?: (string | null);
            modified?: (number | null);
            enabled?: (boolean | null);
            schedule?: (string | null);
            channel?: (string | null);
            model?: (string | null);
            run_mode?: (string | null);
            allowed_tools?: (Array<string> | null);
            disallowed_tools?: (Array<string> | null);
            required_skills?: (Array<string> | null);
            required_servers?: (Array<string> | null);
            server_timeout?: (number | null);
            shell_patterns?: (Array<string> | null);
            email_recipients?: (Array<string> | null);
            pre_script?: (string | null);
            heavy?: (boolean | null);
            requires_capacity?: (string | null);
            trigger?: (Record<string, string> | null);
            deadman?: (string | null);
            quiet_streak?: (number | null);
            stages?: (Array<JsonValue> | null);
        },
        discardResponse: true,
    ): CancelablePromise<void>;
    public static schedulesUpdateApiSchedulesNamePut(
        name: string,
        requestBody: {
            content?: (string | null);
            body?: (string | null);
            modified?: (number | null);
            enabled?: (boolean | null);
            schedule?: (string | null);
            channel?: (string | null);
            model?: (string | null);
            run_mode?: (string | null);
            allowed_tools?: (Array<string> | null);
            disallowed_tools?: (Array<string> | null);
            required_skills?: (Array<string> | null);
            required_servers?: (Array<string> | null);
            server_timeout?: (number | null);
            shell_patterns?: (Array<string> | null);
            email_recipients?: (Array<string> | null);
            pre_script?: (string | null);
            heavy?: (boolean | null);
            requires_capacity?: (string | null);
            trigger?: (Record<string, string> | null);
            deadman?: (string | null);
            quiet_streak?: (number | null);
            stages?: (Array<JsonValue> | null);
        },
        discardResponse = false,
    ): CancelablePromise<ScheduleUpdateResponse | void> {
        return __request(OpenAPI, {
            discardResponse,
            method: 'PUT',
            url: '/api/schedules/{name}',
            path: {
                'name': name,
            },
            body: requestBody,
            mediaType: 'application/json',
        });
    }
    /**
     * Vault Create
     * Create a new vault page.
     * @param requestBody
     * @returns VaultCreateResponse Successful Response
     * @throws ApiError
     */
    public static vaultCreateApiVaultPost(
        requestBody: {
            name: string;
            content?: (string | null);
        },
    ): CancelablePromise<VaultCreateResponse>;
    public static vaultCreateApiVaultPost(
        requestBody: {
            name: string;
            content?: (string | null);
        },
        discardResponse: true,
    ): CancelablePromise<void>;
    public static vaultCreateApiVaultPost(
        requestBody: {
            name: string;
            content?: (string | null);
        },
        discardResponse = false,
    ): CancelablePromise<VaultCreateResponse | void> {
        return __request(OpenAPI, {
            discardResponse,
            method: 'POST',
            url: '/api/vault',
            body: requestBody,
            mediaType: 'application/json',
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
    public static vaultListApiVaultGet(
        folder?: string,
    ): CancelablePromise<VaultListingResponse> {
        return __request(OpenAPI, {
            method: 'GET',
            url: '/api/vault',
            query: {
                'folder': folder,
            },
        });
    }
    /**
     * Vault Create Folder
     * Create a new empty folder in the vault.
     * @param requestBody
     * @returns VaultFolderCreateResponse Successful Response
     * @throws ApiError
     */
    public static vaultCreateFolderApiVaultFoldersPost(
        requestBody: {
            folder: string;
        },
    ): CancelablePromise<VaultFolderCreateResponse>;
    public static vaultCreateFolderApiVaultFoldersPost(
        requestBody: {
            folder: string;
        },
        discardResponse: true,
    ): CancelablePromise<void>;
    public static vaultCreateFolderApiVaultFoldersPost(
        requestBody: {
            folder: string;
        },
        discardResponse = false,
    ): CancelablePromise<VaultFolderCreateResponse | void> {
        return __request(OpenAPI, {
            discardResponse,
            method: 'POST',
            url: '/api/vault/folders',
            body: requestBody,
            mediaType: 'application/json',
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
    public static vaultRecentApiVaultRecentGet(): CancelablePromise<VaultRecentResponse> {
        return __request(OpenAPI, {
            method: 'GET',
            url: '/api/vault/recent',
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
    public static vaultTagsApiVaultTagsGet(): CancelablePromise<VaultTagsResponse> {
        return __request(OpenAPI, {
            method: 'GET',
            url: '/api/vault/tags',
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
    public static vaultSearchApiVaultSearchGet(
        q?: string,
        limit?: number,
        sourceType?: string,
    ): CancelablePromise<VaultSearchResponse> {
        return __request(OpenAPI, {
            method: 'GET',
            url: '/api/vault/search',
            query: {
                'q': q,
                'limit': limit,
                'source_type': sourceType,
            },
        });
    }
    /**
     * Vault Write
     * Create or update a vault page, or rename/move it.
     * @param page
     * @param requestBody
     * @returns VaultWriteResponse Successful Response
     * @throws ApiError
     */
    public static vaultWriteApiVaultPagePut(
        page: string,
        requestBody: {
            content?: (string | null);
            body?: (string | null);
            modified?: (number | null);
            frontmatter?: (Record<string, JsonValue> | null);
            frontmatter_raw?: (string | null);
            rename_to?: (string | null);
        },
    ): CancelablePromise<VaultWriteResponse>;
    public static vaultWriteApiVaultPagePut(
        page: string,
        requestBody: {
            content?: (string | null);
            body?: (string | null);
            modified?: (number | null);
            frontmatter?: (Record<string, JsonValue> | null);
            frontmatter_raw?: (string | null);
            rename_to?: (string | null);
        },
        discardResponse: true,
    ): CancelablePromise<void>;
    public static vaultWriteApiVaultPagePut(
        page: string,
        requestBody: {
            content?: (string | null);
            body?: (string | null);
            modified?: (number | null);
            frontmatter?: (Record<string, JsonValue> | null);
            frontmatter_raw?: (string | null);
            rename_to?: (string | null);
        },
        discardResponse = false,
    ): CancelablePromise<VaultWriteResponse | void> {
        return __request(OpenAPI, {
            discardResponse,
            method: 'PUT',
            url: '/api/vault/{page}',
            path: {
                'page': page,
            },
            body: requestBody,
            mediaType: 'application/json',
        });
    }
    /**
     * Vault Read
     * Read a single vault page as JSON.
     * @param page
     * @returns VaultPageResponse Successful Response
     * @throws ApiError
     */
    public static vaultReadApiVaultPageGet(
        page: string,
    ): CancelablePromise<VaultPageResponse> {
        return __request(OpenAPI, {
            method: 'GET',
            url: '/api/vault/{page}',
            path: {
                'page': page,
            },
        });
    }
    /**
     * Vault Delete
     * Delete a vault page.
     * @param page
     * @returns VaultDeleteResponse Successful Response
     * @throws ApiError
     */
    public static vaultDeleteApiVaultPageDelete(
        page: string,
    ): CancelablePromise<VaultDeleteResponse>;
    public static vaultDeleteApiVaultPageDelete(
        page: string,
        discardResponse: true,
    ): CancelablePromise<void>;
    public static vaultDeleteApiVaultPageDelete(
        page: string,
        discardResponse = false,
    ): CancelablePromise<VaultDeleteResponse | void> {
        return __request(OpenAPI, {
            discardResponse,
            method: 'DELETE',
            url: '/api/vault/{page}',
            path: {
                'page': page,
            },
        });
    }
    /**
     * Serve Vault Page
     * Serve the vault page HTML shell.
     * @returns any Successful Response
     * @throws ApiError
     */
    public static serveVaultPageVaultPageGet(): CancelablePromise<any> {
        return __request(OpenAPI, {
            method: 'GET',
            url: '/vault/{page}',
        });
    }
    /**
     * Bookmarks List
     * GET /api/bookmarks — the agent's current bookmarks.
     * @returns BookmarksResponse Successful Response
     * @throws ApiError
     */
    public static bookmarksListApiBookmarksGet(): CancelablePromise<BookmarksResponse> {
        return __request(OpenAPI, {
            method: 'GET',
            url: '/api/bookmarks',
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
    public static bookmarksAddApiBookmarksPost(
        requestBody: {
            target: 'files' | 'vault';
            path: string;
            label?: (string | null);
            kind: 'file' | 'dir' | 'page' | 'folder';
        },
    ): CancelablePromise<BookmarksResponse> {
        return __request(OpenAPI, {
            method: 'POST',
            url: '/api/bookmarks',
            body: requestBody,
            mediaType: 'application/json',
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
    public static bookmarksDeleteApiBookmarksDelete(
        target: 'files' | 'vault',
        path: string,
    ): CancelablePromise<BookmarksResponse> {
        return __request(OpenAPI, {
            method: 'DELETE',
            url: '/api/bookmarks',
            query: {
                'target': target,
                'path': path,
            },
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
    public static vaultListApiWikiGet(): CancelablePromise<any> {
        return __request(OpenAPI, {
            method: 'GET',
            url: '/api/wiki',
        });
    }
    /**
     * Vault Read
     * Read a single vault page as JSON.
     * @returns any Successful Response
     * @throws ApiError
     */
    public static vaultReadApiWikiPageGet(): CancelablePromise<any> {
        return __request(OpenAPI, {
            method: 'GET',
            url: '/api/wiki/{page}',
        });
    }
    /**
     * List Widgets
     * Return the widget catalog with cache-busted js URLs.
     * @returns WidgetCatalogResponse Successful Response
     * @throws ApiError
     */
    public static listWidgetsApiWidgetsGet(): CancelablePromise<WidgetCatalogResponse> {
        return __request(OpenAPI, {
            method: 'GET',
            url: '/api/widgets',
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
    public static serveWidgetJsWidgetsTierNameWidgetJsGet(): CancelablePromise<any> {
        return __request(OpenAPI, {
            method: 'GET',
            url: '/widgets/{tier}/{name}/widget.js',
        });
    }
    /**
     * Get Canvas State
     * Load current canvas state for a conversation.
     * @param convId
     * @returns CanvasStateResponse Successful Response
     * @throws ApiError
     */
    public static getCanvasStateApiCanvasConvIdGet(
        convId: string,
    ): CancelablePromise<CanvasStateResponse> {
        return __request(OpenAPI, {
            method: 'GET',
            url: '/api/canvas/{conv_id}',
            path: {
                'conv_id': convId,
            },
            errors: {
                422: `Validation Error`,
            },
        });
    }
    /**
     * Get Sticky State
     * Load current sticky-slot state for a conversation (reload recovery).
     * @param convId
     * @returns StickyResponse Successful Response
     * @throws ApiError
     */
    public static getStickyStateApiStickyConvIdGet(
        convId: string,
    ): CancelablePromise<StickyResponse> {
        return __request(OpenAPI, {
            method: 'GET',
            url: '/api/sticky/{conv_id}',
            path: {
                'conv_id': convId,
            },
            errors: {
                422: `Validation Error`,
            },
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
    public static postStickyStateApiStickyConvIdPost(
        convId: string,
        requestBody: {
            widget_type: string;
            data: Record<string, JsonValue>;
        },
    ): CancelablePromise<any> {
        return __request(OpenAPI, {
            method: 'POST',
            url: '/api/sticky/{conv_id}',
            path: {
                'conv_id': convId,
            },
            body: requestBody,
            mediaType: 'application/json',
            errors: {
                422: `Validation Error`,
            },
        });
    }
    /**
     * Delete Sticky State
     * Clear the conversation's sticky slot.
     * @param convId
     * @returns any Successful Response
     * @throws ApiError
     */
    public static deleteStickyStateApiStickyConvIdDelete(
        convId: string,
    ): CancelablePromise<any> {
        return __request(OpenAPI, {
            method: 'DELETE',
            url: '/api/sticky/{conv_id}',
            path: {
                'conv_id': convId,
            },
            errors: {
                422: `Validation Error`,
            },
        });
    }
    /**
     * Post Canvas New Tab
     * Create a new canvas tab. Backs the inline 'Open in Canvas' button.
     * @param convId
     * @param requestBody
     * @returns CanvasNewTabResponse Successful Response
     * @throws ApiError
     */
    public static postCanvasNewTabApiCanvasConvIdNewTabPost(
        convId: string,
        requestBody: {
            widget_type: string;
            data: Record<string, JsonValue>;
            label?: (string | null);
            background?: boolean;
        },
    ): CancelablePromise<CanvasNewTabResponse>;
    public static postCanvasNewTabApiCanvasConvIdNewTabPost(
        convId: string,
        requestBody: {
            widget_type: string;
            data: Record<string, JsonValue>;
            label?: (string | null);
            background?: boolean;
        },
        discardResponse: true,
    ): CancelablePromise<void>;
    public static postCanvasNewTabApiCanvasConvIdNewTabPost(
        convId: string,
        requestBody: {
            widget_type: string;
            data: Record<string, JsonValue>;
            label?: (string | null);
            background?: boolean;
        },
        discardResponse = false,
    ): CancelablePromise<CanvasNewTabResponse | void> {
        return __request(OpenAPI, {
            discardResponse,
            method: 'POST',
            url: '/api/canvas/{conv_id}/new_tab',
            path: {
                'conv_id': convId,
            },
            body: requestBody,
            mediaType: 'application/json',
            errors: {
                422: `Validation Error`,
            },
        });
    }
    /**
     * Post Canvas Active Tab
     * Set the active tab via user click in the panel.
     * @param convId
     * @param requestBody
     * @returns CanvasMutationResponse Successful Response
     * @throws ApiError
     */
    public static postCanvasActiveTabApiCanvasConvIdActiveTabPost(
        convId: string,
        requestBody: {
            tab_id: string;
        },
    ): CancelablePromise<CanvasMutationResponse>;
    public static postCanvasActiveTabApiCanvasConvIdActiveTabPost(
        convId: string,
        requestBody: {
            tab_id: string;
        },
        discardResponse: true,
    ): CancelablePromise<void>;
    public static postCanvasActiveTabApiCanvasConvIdActiveTabPost(
        convId: string,
        requestBody: {
            tab_id: string;
        },
        discardResponse = false,
    ): CancelablePromise<CanvasMutationResponse | void> {
        return __request(OpenAPI, {
            discardResponse,
            method: 'POST',
            url: '/api/canvas/{conv_id}/active_tab',
            path: {
                'conv_id': convId,
            },
            body: requestBody,
            mediaType: 'application/json',
            errors: {
                422: `Validation Error`,
            },
        });
    }
    /**
     * Post Canvas Close Tab
     * Close a tab via user [×] click.
     * @param convId
     * @param requestBody
     * @returns CanvasMutationResponse Successful Response
     * @throws ApiError
     */
    public static postCanvasCloseTabApiCanvasConvIdCloseTabPost(
        convId: string,
        requestBody: {
            tab_id: string;
        },
    ): CancelablePromise<CanvasMutationResponse>;
    public static postCanvasCloseTabApiCanvasConvIdCloseTabPost(
        convId: string,
        requestBody: {
            tab_id: string;
        },
        discardResponse: true,
    ): CancelablePromise<void>;
    public static postCanvasCloseTabApiCanvasConvIdCloseTabPost(
        convId: string,
        requestBody: {
            tab_id: string;
        },
        discardResponse = false,
    ): CancelablePromise<CanvasMutationResponse | void> {
        return __request(OpenAPI, {
            discardResponse,
            method: 'POST',
            url: '/api/canvas/{conv_id}/close_tab',
            path: {
                'conv_id': convId,
            },
            body: requestBody,
            mediaType: 'application/json',
            errors: {
                422: `Validation Error`,
            },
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
    public static postCanvasDeleteArtifactApiCanvasConvIdDeleteArtifactPost(
        convId: string,
        requestBody: {
            artifact_id: string;
        },
    ): CancelablePromise<CanvasDeleteArtifactResponse> {
        return __request(OpenAPI, {
            method: 'POST',
            url: '/api/canvas/{conv_id}/delete_artifact',
            path: {
                'conv_id': convId,
            },
            body: requestBody,
            mediaType: 'application/json',
            errors: {
                422: `Validation Error`,
            },
        });
    }
    /**
     * Get Canvas Page
     * Serve the standalone canvas HTML (bare or tab-locked URL).
     * @returns any Successful Response
     * @throws ApiError
     */
    public static getCanvasPageCanvasConvIdGet(): CancelablePromise<any> {
        return __request(OpenAPI, {
            method: 'GET',
            url: '/canvas/{conv_id}',
        });
    }
    /**
     * Get Canvas Page
     * Serve the standalone canvas HTML (bare or tab-locked URL).
     * @returns any Successful Response
     * @throws ApiError
     */
    public static getCanvasPageCanvasConvIdTabIdGet(): CancelablePromise<any> {
        return __request(OpenAPI, {
            method: 'GET',
            url: '/canvas/{conv_id}/{tab_id}',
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
    public static listAsidesApiAsidesGet(
        status?: string,
        limit?: number,
    ): CancelablePromise<AsideListResponse> {
        return __request(OpenAPI, {
            method: 'GET',
            url: '/api/asides',
            query: {
                'status': status,
                'limit': limit,
            },
        });
    }
    /**
     * Aside Snooze
     * Snooze aside emission for ``seconds`` (shared state with the observer).
     * @param requestBody
     * @returns AsideSnoozeResponse Successful Response
     * @throws ApiError
     */
    public static asideSnoozeApiAsidesSnoozePost(
        requestBody: AsideSnoozeRequest,
    ): CancelablePromise<AsideSnoozeResponse> {
        return __request(OpenAPI, {
            method: 'POST',
            url: '/api/asides/snooze',
            body: requestBody,
            mediaType: 'application/json',
            errors: {
                422: `Validation Error`,
            },
        });
    }
    /**
     * Aside Dismiss
     * Dismiss an aside: it quietly evaporates.
     * @param id
     * @returns AsideResolveResponse Successful Response
     * @throws ApiError
     */
    public static asideDismissApiAsidesIdDismissPost(
        id: string,
    ): CancelablePromise<AsideResolveResponse> {
        return __request(OpenAPI, {
            method: 'POST',
            url: '/api/asides/{id}/dismiss',
            path: {
                'id': id,
            },
            errors: {
                422: `Validation Error`,
            },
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
    public static asideAnswerApiAsidesIdAnswerPost(
        id: string,
        requestBody: AsideAnswerRequest,
    ): CancelablePromise<AsideResolveResponse> {
        return __request(OpenAPI, {
            method: 'POST',
            url: '/api/asides/{id}/answer',
            path: {
                'id': id,
            },
            body: requestBody,
            mediaType: 'application/json',
            errors: {
                422: `Validation Error`,
            },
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
    public static asideForkApiAsidesIdForkPost(
        id: string,
        requestBody: AsideForkRequest,
    ): CancelablePromise<AsideForkResponse> {
        return __request(OpenAPI, {
            method: 'POST',
            url: '/api/asides/{id}/fork',
            path: {
                'id': id,
            },
            body: requestBody,
            mediaType: 'application/json',
            errors: {
                422: `Validation Error`,
            },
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
    public static asideStashApiAsidesIdStashPost(
        id: string,
    ): CancelablePromise<AsideResolveResponse> {
        return __request(OpenAPI, {
            method: 'POST',
            url: '/api/asides/{id}/stash',
            path: {
                'id': id,
            },
            errors: {
                422: `Validation Error`,
            },
        });
    }
    /**
     * Mcp List Servers
     * List globally configured MCP servers with status, tools, and payload size.
     * @returns McpServerInfo Successful Response
     * @throws ApiError
     */
    public static mcpListServers(): CancelablePromise<Array<McpServerInfo>> {
        return __request(OpenAPI, {
            method: 'GET',
            url: '/api/mcp/servers',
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
    public static mcpSetServerEnabled(
        server: string,
        requestBody: {
            enabled: boolean;
        },
    ): CancelablePromise<McpServerInfo> {
        return __request(OpenAPI, {
            method: 'PATCH',
            url: '/api/mcp/servers/{server}',
            path: {
                'server': server,
            },
            body: requestBody,
            mediaType: 'application/json',
        });
    }
    /**
     * Mcp Conversation List Servers
     * List MCP servers with this conversation's suppression state.
     * @param convId
     * @returns McpServerInfo Successful Response
     * @throws ApiError
     */
    public static mcpConversationListServers(
        convId: string,
    ): CancelablePromise<Array<McpServerInfo>> {
        return __request(OpenAPI, {
            method: 'GET',
            url: '/api/conversations/{conv_id}/mcp/servers',
            path: {
                'conv_id': convId,
            },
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
    public static mcpSetConversationSuppression(
        convId: string,
        server: string,
        requestBody: {
            suppressed: boolean;
        },
    ): CancelablePromise<McpServerInfo> {
        return __request(OpenAPI, {
            method: 'PATCH',
            url: '/api/conversations/{conv_id}/mcp/servers/{server}',
            path: {
                'conv_id': convId,
                'server': server,
            },
            body: requestBody,
            mediaType: 'application/json',
        });
    }
    /**
     * Get Mise Snapshot
     * Return the current Mise en Place snapshot for the inspector.
     * @param refresh
     * @returns MiseSnapshotResponse Successful Response
     * @throws ApiError
     */
    public static getMiseSnapshotApiMiseGet(
        refresh?: string,
    ): CancelablePromise<MiseSnapshotResponse> {
        return __request(OpenAPI, {
            method: 'GET',
            url: '/api/mise',
            query: {
                'refresh': refresh,
            },
        });
    }
    /**
     * Create Deploy Watch
     * POST /api/ops/deploy-watch — create the watch conversation + delayed wake.
     * @param requestBody
     * @returns DeployWatchResponse Successful Response
     * @throws ApiError
     */
    public static createDeployWatchApiOpsDeployWatchPost(
        requestBody: {
            prev_sha?: string;
            new_sha?: string;
            deployed_at?: string;
            delay_seconds?: number;
            title?: string;
        },
    ): CancelablePromise<DeployWatchResponse> {
        return __request(OpenAPI, {
            method: 'POST',
            url: '/api/ops/deploy-watch',
            body: requestBody,
            mediaType: 'application/json',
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
    public static triggerWebhookApiTriggersTriggerIdWebhookPost(
        triggerId: string,
        requestBody: any,
        authorization?: string,
        xWebhookToken?: string,
    ): CancelablePromise<TriggerWebhookResponse> {
        return __request(OpenAPI, {
            method: 'POST',
            url: '/api/triggers/{trigger_id}/webhook',
            path: {
                'trigger_id': triggerId,
            },
            headers: {
                'Authorization': authorization,
                'X-Webhook-Token': xWebhookToken,
            },
            body: requestBody,
            mediaType: 'application/json',
            errors: {
                422: `Validation Error`,
            },
        });
    }
    /**
     * Browser Tab
     * Ingest one tab fingerprint; emit an ember when the page resonates.
     * @param requestBody
     * @returns TabFingerprintResponse Successful Response
     * @throws ApiError
     */
    public static browserTabApiBrowserTabPost(
        requestBody: TabFingerprintRequest,
    ): CancelablePromise<TabFingerprintResponse> {
        return __request(OpenAPI, {
            method: 'POST',
            url: '/api/browser/tab',
            body: requestBody,
            mediaType: 'application/json',
            errors: {
                422: `Validation Error`,
            },
        });
    }
    /**
     * Browser Linkding Save
     * Create the Linkding bookmark and ingest the warm text into the vault.
     * @param requestBody
     * @returns LinkdingSaveResponse Successful Response
     * @throws ApiError
     */
    public static browserLinkdingSaveApiBrowserLinkdingSavePost(
        requestBody: LinkdingSaveRequest,
    ): CancelablePromise<LinkdingSaveResponse> {
        return __request(OpenAPI, {
            method: 'POST',
            url: '/api/browser/linkding/save',
            body: requestBody,
            mediaType: 'application/json',
            errors: {
                422: `Validation Error`,
            },
        });
    }
    /**
     * List Capture Verbs
     * Return the pre-composed chip catalog for the framed Web UI.
     * @returns VerbListResponse Successful Response
     * @throws ApiError
     */
    public static listCaptureVerbsApiBrowserVerbsGet(): CancelablePromise<VerbListResponse> {
        return __request(OpenAPI, {
            method: 'GET',
            url: '/api/browser/verbs',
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
    public static triggerCaptureVerbApiBrowserVerbsVerbPost(
        verb: string,
        requestBody: CaptureVerbRequest,
    ): CancelablePromise<CaptureVerbResponse> {
        return __request(OpenAPI, {
            method: 'POST',
            url: '/api/browser/verbs/{verb}',
            path: {
                'verb': verb,
            },
            body: requestBody,
            mediaType: 'application/json',
            errors: {
                422: `Validation Error`,
            },
        });
    }
    /**
     * Serve Index
     * @returns any Successful Response
     * @throws ApiError
     */
    public static serveIndexGet(): CancelablePromise<any> {
        return __request(OpenAPI, {
            method: 'GET',
            url: '/',
        });
    }
}
