import { apiClient } from './client';
import type { SearchResponse } from '../types';

export const searchApi = {
  search(q: string, limit = 20, offset = 0) {
    return apiClient
      .get<SearchResponse>('/search', { params: { q, limit, offset } })
      .then((r) => r.data);
  },
};
