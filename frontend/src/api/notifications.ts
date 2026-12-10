import { apiClient } from './client';
import type { Notification, NotificationListResponse } from '../types';

export const notificationsApi = {
  list(params: {
    meeting_id?: string;
    user_id?: string;
    limit?: number;
    offset?: number;
  } = {}) {
    return apiClient
      .get<NotificationListResponse>('/notifications', { params })
      .then((r) => r.data);
  },
  get(id: string) {
    return apiClient.get<Notification>(`/notifications/${id}`).then((r) => r.data);
  },
};
