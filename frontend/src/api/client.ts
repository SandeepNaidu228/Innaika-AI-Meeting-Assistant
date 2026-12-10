import axios from 'axios';

export const apiClient = axios.create({
  baseURL: '/api',
  headers: { 'Content-Type': 'application/json' },
});

apiClient.interceptors.request.use((config) => {
  if (typeof FormData !== 'undefined' && config.data instanceof FormData) {
    const headers = config.headers as any;
    if (headers?.delete) {
      headers.delete('Content-Type');
      headers.delete('content-type');
    } else if (headers) {
      delete headers['Content-Type'];
      delete headers['content-type'];
    }
  }
  return config;
});

apiClient.interceptors.response.use(
  (response) => response,
  (error) => {
    if (error.response?.data?.error) {
      const err = new Error(error.response.data.error.message);
      (err as any).code = error.response.data.error.code;
      (err as any).details = error.response.data.error.details;
      (err as any).status = error.response.status;
      return Promise.reject(err);
    }
    return Promise.reject(error);
  },
);
