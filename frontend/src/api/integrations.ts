import { apiClient } from './client';

export type IntegrationPlatform = 'zoom' | 'teams' | 'google_meet';

export interface IntegrationStatus {
  platform: string;
  configured: boolean;
  missing: string[];
}

export interface IntegrationRecordingsResponse {
  available: boolean;
  reason?: string | null;
  recordings: Array<{
    id: string;
    meeting_title: string;
    start_time?: string | null;
    download_url?: string | null;
    file_type?: string | null;
    mime_type?: string | null;
    end_time?: string | null;
  }>;
}

export interface TestResult {
  ok: boolean;
  count: number;
}

function _prefixFor(platform: IntegrationPlatform): string {
  if (platform === 'google_meet') return '/integrations/google_meet';
  return `/integrations/${platform}`;
}

export const integrationsApi = {
  status(platform: IntegrationPlatform) {
    return apiClient
      .get<IntegrationStatus>(`${_prefixFor(platform)}/status`)
      .then((r) => r.data);
  },
  listRecordings(platform: IntegrationPlatform) {
    return apiClient
      .get<IntegrationRecordingsResponse>(`${_prefixFor(platform)}/recordings`)
      .then((r) => r.data);
  },
  importRecording(
    platform: IntegrationPlatform,
    recordingId: string,
    meetingTitle?: string,
  ) {
    return apiClient
      .post(
        `${_prefixFor(platform)}/recordings/${recordingId}/import`,
        { meeting_title: meetingTitle ?? null },
      )
      .then((r) => r.data);
  },
  async test(platform: IntegrationPlatform): Promise<TestResult> {
    const result = await this.listRecordings(platform);
    return { ok: result.available, count: result.recordings.length };
  },
};
