import { apiClient } from './client';
import { cachedGet, invalidate } from './cache';
import type {
  SummaryResponse,
  ActionItem,
  ActionItemCreatePayload,
  ActionItemListResponse,
  ActionItemPatchPayload,
  JiraLinkListResponse,
  JiraPushPayload,
  JiraPushResponse,
  ChatRequest,
  ChatResponse,
  EmailRequest,
  EmailResponse,
  HealthResponse,
  JobRun,
  SearchResponse,
} from '../types';

export const summaryApi = {
  get(meetingId: string, opts: { force?: boolean } = {}) {
    return cachedGet(
      'summary:' + meetingId,
      5000,
      () => apiClient.get<SummaryResponse>(`/meetings/${meetingId}/summary`).then((r) => r.data),
      opts.force,
    );
  },
  regenerate(meetingId: string) {
    invalidate('summary:' + meetingId);
    return apiClient
      .post<SummaryResponse>(`/meetings/${meetingId}/summary/regenerate`)
      .then((r) => r.data);
  },
};

export const actionItemsApi = {
  list(meetingId: string, opts: { force?: boolean } = {}) {
    return cachedGet(
      'actions:' + meetingId,
      5000,
      () => apiClient.get<ActionItemListResponse>(`/meetings/${meetingId}/action-items`).then((r) => r.data),
      opts.force,
    );
  },
  create(meetingId: string, payload: ActionItemCreatePayload) {
    invalidate('actions:' + meetingId);
    return apiClient
      .post<ActionItem>(`/meetings/${meetingId}/action-items`, payload)
      .then((r) => r.data);
  },
  patch(meetingId: string, itemId: string, payload: ActionItemPatchPayload) {
    invalidate('actions:' + meetingId);
    return apiClient
      .patch<ActionItem>(
        `/meetings/${meetingId}/action-items/${itemId}`,
        payload,
      )
      .then((r) => r.data);
  },
};

export const jiraApi = {
  push(meetingId: string, payload: JiraPushPayload = {}) {
    invalidate('jira:' + meetingId);
    return apiClient
      .post<JiraPushResponse>(`/meetings/${meetingId}/jira/push`, payload)
      .then((r) => r.data);
  },
  listLinks(meetingId: string, opts: { force?: boolean } = {}) {
    return cachedGet(
      'jira:' + meetingId,
      10_000,
      () => apiClient.get<JiraLinkListResponse>(`/meetings/${meetingId}/jira/links`).then((r) => r.data),
      opts.force,
    );
  },
};

export const emailApi = {
  send(meetingId: string, payload: EmailRequest) {
    return apiClient
      .post<EmailResponse>(`/meetings/${meetingId}/email`, payload)
      .then((r) => r.data);
  },
};

export const chatApi = {
  ask(payload: ChatRequest) {
    return apiClient.post<ChatResponse>('/chat', payload).then((r) => r.data);
  },
};

export const searchChromaApi = {
  search(q: string, limit = 10, meeting_id?: string) {
    const params: Record<string, string | number> = { q, limit };
    if (meeting_id) {
      params.meeting_id = meeting_id;
    }
    return apiClient
      .get<SearchResponse>('/search', { params })
      .then((r) => r.data);
  },
};

export const healthApi = {
  get(opts: { force?: boolean } = {}) {
    // Health/config rarely changes; cache briefly so revisiting Settings
    // (and the initial dashboard) doesn't re-probe everything.
    return cachedGet(
      'health',
      30_000,
      () => apiClient.get<HealthResponse>('/health').then((r) => r.data),
      opts.force,
    );
  },
};

export const jobsApi = {
  list(meetingId: string, opts: { force?: boolean } = {}) {
    return cachedGet(
      'jobs:' + meetingId,
      10_000,
      () => apiClient.get<JobRun[]>(`/jobs/${meetingId}`).then((r) => r.data),
      opts.force,
    );
  },
};
