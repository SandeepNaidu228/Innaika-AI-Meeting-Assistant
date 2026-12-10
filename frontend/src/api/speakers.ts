import { apiClient } from './client';
import { cachedGet, invalidate } from './cache';
import type { SpeakerListResponse, SpeakerMapping } from '../types';

export const speakersApi = {
  list(meetingId: string, opts: { force?: boolean } = {}) {
    return cachedGet(
      'speakers:' + meetingId,
      5000,
      () => apiClient.get<SpeakerListResponse>(`/meetings/${meetingId}/speakers`).then((r) => r.data),
      opts.force,
    );
  },
  mapOne(meetingId: string, label: string, participantId: string | null) {
    // Mapping stamps names onto transcript segments — invalidate transcript.
    invalidate('speakers:' + meetingId, 'meetings:transcript:' + meetingId);
    return apiClient
      .put<SpeakerMapping>(`/meetings/${meetingId}/speakers/${encodeURIComponent(label)}`, {
        participant_id: participantId,
      })
      .then((r) => r.data);
  },
  mapBulk(meetingId: string, mapping: Record<string, string | null>) {
    invalidate('speakers:' + meetingId, 'meetings:transcript:' + meetingId);
    return apiClient
      .put<SpeakerMapping[]>(`/meetings/${meetingId}/speakers`, { mapping })
      .then((r) => r.data);
  },
};
