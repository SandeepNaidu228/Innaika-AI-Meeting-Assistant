import type { AxiosProgressEvent } from 'axios';
import { apiClient } from './client';
import type {
  LiveMeeting,
  LiveMeetingUploadResponse,
  LiveParticipant,
} from '../types';

export interface StartLiveMeetingPayload {
  platform: string;
  /** Real platform meeting id or join link. No random ids are generated. */
  meeting_number?: string | null;
  topic?: string | null;
  host_name?: string | null;
}

export interface LiveParticipantPayload {
  display_name: string;
  participant_id?: string | null;
  participant_link?: string | null;
  email?: string | null;
}

export interface DetectResult {
  items: LiveMeeting[];
  /** Human-readable warnings about degraded detection (e.g. a Zoom
   * token whose scopes only allow cloud recordings). */
  notes: string[];
}

export const liveMeetingsApi = {
  list() {
    return apiClient
      .get<{ items: LiveMeeting[] }>('/live-meetings')
      .then((r) => r.data.items);
  },
  detect(platform?: string) {
    return apiClient
      .post<DetectResult>('/live-meetings/detect', platform ? { platform } : undefined)
      .then((r) => r.data);
  },
  get(id: string) {
    return apiClient.get<LiveMeeting>(`/live-meetings/${id}`).then((r) => r.data);
  },
  start(payload: StartLiveMeetingPayload) {
    return apiClient
      .post<LiveMeeting>('/live-meetings/start', payload)
      .then((r) => r.data);
  },
  addParticipant(liveId: string, payload: LiveParticipantPayload) {
    return apiClient
      .post<LiveParticipant>(`/live-meetings/${liveId}/participants`, payload)
      .then((r) => r.data);
  },
  removeParticipant(liveId: string, participantId: string) {
    return apiClient
      .delete(`/live-meetings/${liveId}/participants/${participantId}`)
      .then((r) => r.data);
  },
  fetchParticipants(liveId: string, meetingNumber?: string) {
    return apiClient
      .post<LiveMeeting>(`/live-meetings/${liveId}/fetch-participants`, {
        meeting_number: meetingNumber ?? null,
      })
      .then((r) => r.data);
  },
  end(liveId: string) {
    return apiClient
      .post<LiveMeeting>(`/live-meetings/${liveId}/end`)
      .then((r) => r.data);
  },
  upload(
    liveId: string,
    file: File,
    onUploadProgress?: (e: AxiosProgressEvent) => void,
  ) {
    const data = new FormData();
    data.append('file', file);
    return apiClient
      .post<LiveMeetingUploadResponse>(`/live-meetings/${liveId}/upload`, data, {
        onUploadProgress,
      })
      .then((r) => r.data);
  },
  discard(liveId: string) {
    return apiClient.delete(`/live-meetings/${liveId}`).then((r) => r.data);
  },
};
