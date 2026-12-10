import { apiClient } from './client';
import { cachedGet, invalidate } from './cache';
import type { User, UserListResponse, UserRole } from '../types';

export interface UserCreatePayload {
  name: string;
  email: string;
  role?: UserRole;
}

export interface UserUpdatePayload {
  name?: string;
  email?: string;
  role?: UserRole;
}

export const usersApi = {
  list(params: { limit?: number; offset?: number } = {}, opts: { force?: boolean } = {}) {
    return cachedGet(
      'users:list:' + JSON.stringify(params),
      10_000,
      () => apiClient.get<UserListResponse>('/users', { params }).then((r) => r.data),
      opts.force,
    );
  },
  get(id: string) {
    return apiClient.get<User>(`/users/${id}`).then((r) => r.data);
  },
  create(payload: UserCreatePayload) {
    invalidate('users:');
    return apiClient.post<User>('/users', payload).then((r) => r.data);
  },
  update(id: string, payload: UserUpdatePayload) {
    invalidate('users:');
    return apiClient.patch<User>(`/users/${id}`, payload).then((r) => r.data);
  },
  remove(id: string) {
    invalidate('users:');
    return apiClient.delete(`/users/${id}`);
  },
};
