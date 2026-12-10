import type { AxiosProgressEvent } from 'axios';
import { apiClient } from './client';
import { cachedGet, invalidate } from './cache';
import type { Meeting, MeetingListResponse } from '../types';

export const meetingsApi = {
  list(params: { limit?: number; offset?: number; q?: string } = {}, opts: { force?: boolean } = {}) {
    // Short TTL: dedupes Dashboard↔Chat double fetches and poll overlap
    // without ever serving meaningfully stale data. Polls pass force:true.
    return cachedGet(
      'meetings:list:' + JSON.stringify(params),
      3000,
      () => apiClient.get<MeetingListResponse>('/meetings', { params }).then((r) => r.data),
      opts.force,
    );
  },
  get(id: string, opts: { force?: boolean } = {}) {
    return cachedGet(
      'meetings:get:' + id,
      5000,
      () => apiClient.get<Meeting>(`/meetings/${id}`).then((r) => r.data),
      opts.force,
    );
  },
  upload(file: File, title: string, onUploadProgress?: (e: AxiosProgressEvent) => void) {
    invalidate('meetings:');
    const data = new FormData();
    data.append('file', file);
    data.append('title', title);
    return apiClient
      .post<Meeting>('/meetings', data, {
        onUploadProgress,
      })
      .then((r) => r.data);
  },
  reprocess(id: string, full = false) {
    invalidate('meetings:', 'summary:', 'actions:', 'participants:', 'speakers:');
    return apiClient
      .post<{ status: string; meeting_id: string }>(`/meetings/${id}/reprocess`, null, {
        params: full ? { full: true } : undefined,
      })
      .then((r) => r.data);
  },
  remove(id: string) {
    invalidate('meetings:');
    return apiClient
      .delete<{ status: string; meeting_id: string }>(`/meetings/${id}`)
      .then((r) => r.data);
  },
  audioUrl(id: string) {
    return `/api/meetings/${id}/audio`;
  },
  transcript(id: string, opts: { force?: boolean } = {}) {
    // Transcript is large and immutable once READY — cache it so quick
    // navigation back to a meeting doesn't re-download it.
    return cachedGet(
      'meetings:transcript:' + id,
      30_000,
      () => apiClient.get(`/meetings/${id}/transcript`).then((r) => r.data),
      opts.force,
    );
  },
};
