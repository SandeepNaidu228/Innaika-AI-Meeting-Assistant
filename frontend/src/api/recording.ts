import { apiClient } from './client';
import type { RecordingStartResponse, RecordingStopResponse } from '../types';

export const recordingApi = {
  start(title: string) {
    const data = new FormData();
    data.append('title', title);
    return apiClient
      .post<RecordingStartResponse>('/meetings/recording/start', data)
      .then((r) => r.data);
  },
  stop(meetingId: string, blob: Blob) {
    const data = new FormData();
    data.append('file', blob, 'recording.webm');
    return apiClient
      .post<RecordingStopResponse>(
        `/meetings/recording/${meetingId}/stop`,
        data,
      )
      .then((r) => r.data);
  },
};
