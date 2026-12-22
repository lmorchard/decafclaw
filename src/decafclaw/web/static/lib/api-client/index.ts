/* generated using openapi-typescript-codegen -- do not edit */
/* istanbul ignore file */
/* tslint:disable */
/* eslint-disable */
export { ApiError } from './core/ApiError';
export { CancelablePromise, CancelError } from './core/CancelablePromise';
export { OpenAPI } from './core/OpenAPI';
export type { OpenAPIConfig } from './core/OpenAPI';

export type { AgentProfileEntry } from './models/AgentProfileEntry';
export type { AgentsResponse } from './models/AgentsResponse';
export type { AsideAnswerRequest } from './models/AsideAnswerRequest';
export type { AsideForkRequest } from './models/AsideForkRequest';
export type { AsideForkResponse } from './models/AsideForkResponse';
export type { AsideListResponse } from './models/AsideListResponse';
export type { AsideResolveResponse } from './models/AsideResolveResponse';
export type { AsideResponse } from './models/AsideResponse';
export type { AsideSnoozeRequest } from './models/AsideSnoozeRequest';
export type { AsideSnoozeResponse } from './models/AsideSnoozeResponse';
export type { AttachmentResponse } from './models/AttachmentResponse';
export type { AutocompleteResponse } from './models/AutocompleteResponse';
export { BookmarkEntry } from './models/BookmarkEntry';
export type { BookmarksResponse } from './models/BookmarksResponse';
export type { CalendarEventListResponse } from './models/CalendarEventListResponse';
export type { CalendarEventOut } from './models/CalendarEventOut';
export type { CalendarEventResponse } from './models/CalendarEventResponse';
export type { CalendarOccurrenceListResponse } from './models/CalendarOccurrenceListResponse';
export type { CalendarOccurrenceOut } from './models/CalendarOccurrenceOut';
export type { CanvasDeleteArtifactResponse } from './models/CanvasDeleteArtifactResponse';
export type { CanvasMutationResponse } from './models/CanvasMutationResponse';
export type { CanvasNewTabResponse } from './models/CanvasNewTabResponse';
export type { CanvasStateResponse } from './models/CanvasStateResponse';
export type { CanvasTabResponse } from './models/CanvasTabResponse';
export type { CaptureVerbRequest } from './models/CaptureVerbRequest';
export type { CaptureVerbResponse } from './models/CaptureVerbResponse';
export type { CatalogModelEntry } from './models/CatalogModelEntry';
export type { CatalogProviderEntry } from './models/CatalogProviderEntry';
export { ConfigFileEntry } from './models/ConfigFileEntry';
export type { ConfigFileResponse } from './models/ConfigFileResponse';
export type { ConfigWriteResponse } from './models/ConfigWriteResponse';
export type { ContextCandidate } from './models/ContextCandidate';
export type { ContextDiagnosticsResponse } from './models/ContextDiagnosticsResponse';
export type { ContextMatch } from './models/ContextMatch';
export type { ContextRawResponse } from './models/ContextRawResponse';
export type { ContextSource } from './models/ContextSource';
export type { ContextSourceDetails } from './models/ContextSourceDetails';
export type { ConversationCreateResponse } from './models/ConversationCreateResponse';
export type { ConversationFolderCreateResponse } from './models/ConversationFolderCreateResponse';
export type { ConversationFolderEntry } from './models/ConversationFolderEntry';
export type { ConversationFolderResponse } from './models/ConversationFolderResponse';
export type { ConversationForkResponse } from './models/ConversationForkResponse';
export type { ConversationLifecycleResponse } from './models/ConversationLifecycleResponse';
export type { ConversationListingItem } from './models/ConversationListingItem';
export type { ConversationListingResponse } from './models/ConversationListingResponse';
export type { ConversationPatchResponse } from './models/ConversationPatchResponse';
export type { ConversationSearchMatch } from './models/ConversationSearchMatch';
export type { ConversationSearchResponse } from './models/ConversationSearchResponse';
export type { ConversationSpawnResponse } from './models/ConversationSpawnResponse';
export type { DeployWatchResponse } from './models/DeployWatchResponse';
export { FileCompletion } from './models/FileCompletion';
export type { HostDiskGauge } from './models/HostDiskGauge';
export type { HostLoadGauge } from './models/HostLoadGauge';
export type { HostMemoryGauge } from './models/HostMemoryGauge';
export type { HostMetricsResponse } from './models/HostMetricsResponse';
export type { HTTPValidationError } from './models/HTTPValidationError';
export type { JsonValue } from './models/JsonValue';
export type { LinkdingSaveRequest } from './models/LinkdingSaveRequest';
export type { LinkdingSaveResponse } from './models/LinkdingSaveResponse';
export type { LoginResponse } from './models/LoginResponse';
export type { LogoutResponse } from './models/LogoutResponse';
export { McpCompletion } from './models/McpCompletion';
export type { McpServerInfo } from './models/McpServerInfo';
export type { MiseSectionResponse } from './models/MiseSectionResponse';
export type { MiseSnapshotResponse } from './models/MiseSnapshotResponse';
export type { ModelCatalogResponse } from './models/ModelCatalogResponse';
export type { ModelListResponse } from './models/ModelListResponse';
export type { NotificationCountResponse } from './models/NotificationCountResponse';
export type { NotificationListResponse } from './models/NotificationListResponse';
export type { NotificationReadResponse } from './models/NotificationReadResponse';
export type { NotificationResponse } from './models/NotificationResponse';
export type { ScheduleDetailResponse } from './models/ScheduleDetailResponse';
export type { ScheduleListResponse } from './models/ScheduleListResponse';
export type { ScheduleResetResponse } from './models/ScheduleResetResponse';
export { ScheduleResponse } from './models/ScheduleResponse';
export type { ScheduleRunResponse } from './models/ScheduleRunResponse';
export type { ScheduleUpdateResponse } from './models/ScheduleUpdateResponse';
export type { SessionConversationItem } from './models/SessionConversationItem';
export type { SessionConversationsResponse } from './models/SessionConversationsResponse';
export type { SessionEntry } from './models/SessionEntry';
export type { SessionListingResponse } from './models/SessionListingResponse';
export type { SessionPinResponse } from './models/SessionPinResponse';
export type { SideQuestionCancelResponse } from './models/SideQuestionCancelResponse';
export type { StickyResponse } from './models/StickyResponse';
export type { SystemConversationListingItem } from './models/SystemConversationListingItem';
export type { SystemConversationListingResponse } from './models/SystemConversationListingResponse';
export type { TabFingerprintRequest } from './models/TabFingerprintRequest';
export type { TabFingerprintResponse } from './models/TabFingerprintResponse';
export type { TriggerWebhookResponse } from './models/TriggerWebhookResponse';
export type { UserResponse } from './models/UserResponse';
export type { ValidationError } from './models/ValidationError';
export { VaultCompletion } from './models/VaultCompletion';
export type { VaultCreateResponse } from './models/VaultCreateResponse';
export type { VaultDeleteResponse } from './models/VaultDeleteResponse';
export type { VaultFolderCreateResponse } from './models/VaultFolderCreateResponse';
export type { VaultFolderEntry } from './models/VaultFolderEntry';
export type { VaultListingResponse } from './models/VaultListingResponse';
export type { VaultPageListEntry } from './models/VaultPageListEntry';
export type { VaultPageResponse } from './models/VaultPageResponse';
export type { VaultRecentResponse } from './models/VaultRecentResponse';
export type { VaultSearchResponse } from './models/VaultSearchResponse';
export type { VaultSearchResult } from './models/VaultSearchResult';
export type { VaultTagEntry } from './models/VaultTagEntry';
export type { VaultTagsResponse } from './models/VaultTagsResponse';
export type { VaultWriteResponse } from './models/VaultWriteResponse';
export type { VerbChip } from './models/VerbChip';
export type { VerbListResponse } from './models/VerbListResponse';
export type { VirtualConversationFolderEntry } from './models/VirtualConversationFolderEntry';
export type { WidgetCatalogResponse } from './models/WidgetCatalogResponse';
export type { WidgetDescriptorResponse } from './models/WidgetDescriptorResponse';
export type { WorkspaceDeleteResponse } from './models/WorkspaceDeleteResponse';
export { WorkspaceFileEntry } from './models/WorkspaceFileEntry';
export type { WorkspaceFolderEntry } from './models/WorkspaceFolderEntry';
export type { WorkspaceListingResponse } from './models/WorkspaceListingResponse';
export type { WorkspaceRecentResponse } from './models/WorkspaceRecentResponse';
export type { WorkspaceSearchResponse } from './models/WorkspaceSearchResponse';
export type { WorkspaceTextResponse } from './models/WorkspaceTextResponse';
export type { WorkspaceWriteResponse } from './models/WorkspaceWriteResponse';

export { DefaultService } from './services/DefaultService';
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

