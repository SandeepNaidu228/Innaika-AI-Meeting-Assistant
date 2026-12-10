import { apiClient } from './client';
import { cachedGet, invalidate } from './cache';
import type { Participant } from '../types';

export const participantsApi = {
  list(meetingId: string, opts: { force?: boolean } = {}) {
    return cachedGet(
      'participants:' + meetingId,
      5000,
      () => apiClient.get<Participant[]>(`/meetings/${meetingId}/participants`).then((r) => r.data),
      opts.force,
    );
  },
  create(meetingId: string, payload: { name: string; email?: string; role?: string; participant_link?: string }) {
    invalidate('participants:' + meetingId, 'speakers:' + meetingId);
    return apiClient
      .post<Participant>(`/meetings/${meetingId}/participants`, payload)
      .then((r) => r.data);
  },
  remove(meetingId: string, participantId: string) {
    invalidate('participants:' + meetingId, 'speakers:' + meetingId);
    return apiClient.delete(`/meetings/${meetingId}/participants/${participantId}`);
  },
};
