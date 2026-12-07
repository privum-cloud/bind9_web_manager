import axios from 'axios'

const API_URL = import.meta.env.VITE_API_URL || '/api'

const api = axios.create({
  baseURL: API_URL,
  headers: {
    'Content-Type': 'application/json',
  },
})

// Request interceptor to add auth token
api.interceptors.request.use(
  (config) => {
    const token = localStorage.getItem('token')
    if (token) {
      config.headers.Authorization = `Bearer ${token}`
    }
    return config
  },
  (error) => {
    return Promise.reject(error)
  }
)

// Response interceptor for error handling
api.interceptors.response.use(
  (response) => response,
  (error) => {
    // Don't redirect if this is a 2FA required response or login attempt
    const is2FARequired = error.response?.data?.requires_2fa
    const isLoginEndpoint = error.config?.url?.includes('/auth/login')

    // The server refuses everything but a password change while one is
    // pending. Mark the stored user so the change-password dialog shows.
    if (error.response?.status === 403 && error.response?.data?.must_change_password) {
      const stored = localStorage.getItem('user')
      if (stored) {
        try {
          const user = JSON.parse(stored)
          if (!user.must_change_password) {
            localStorage.setItem('user', JSON.stringify({ ...user, must_change_password: true }))
            window.location.reload()
          }
        } catch {
          // ignore a corrupt cached user
        }
      }
    }

    if (error.response?.status === 401 && !is2FARequired && !isLoginEndpoint) {
      localStorage.removeItem('token')
      localStorage.removeItem('user')
      window.location.href = '/login'
    }
    return Promise.reject(error)
  }
)

export default api

// Path segments come from zone and record names ("@", "*", names with dots):
// always encoded, so a name can never change which endpoint is called.
const seg = encodeURIComponent

// A password change (and a token refresh) invalidates the token that made the
// call; the server answers with its replacement.
const storeNewToken = <T extends { data?: { token?: string } }>(response: T): T => {
  if (response.data?.token) {
    localStorage.setItem('token', response.data.token)
  }
  return response
}

// Auth API
export const authAPI = {
  login: (username: string, password: string, totp_code?: string) =>
    api.post('/auth/login', { username, password, totp_code }),

  me: () => api.get('/auth/me'),

  refresh: () => api.post('/auth/refresh').then(storeNewToken),

  // The token is passed in, not read by the interceptor: the caller clears
  // localStorage right away, before an async interceptor would run.
  logout: (token: string) =>
    api.post('/auth/logout', null, { headers: { Authorization: `Bearer ${token}` } }),

  changePassword: (current_password: string, new_password: string) =>
    api.post('/auth/change-password', { current_password, new_password }).then(storeNewToken),

  // 2FA endpoints
  setup2FA: () => api.post('/auth/2fa/setup'),
  // Both end every other session of the user and return this one's new token.
  verify2FA: (code: string) => api.post('/auth/2fa/verify', { code }).then(storeNewToken),
  disable2FA: (password: string) => api.post('/auth/2fa/disable', { password }).then(storeNewToken),
  get2FAStatus: () => api.get('/auth/2fa/status'),
  regenerateBackupCodes: (password: string) => api.post('/auth/2fa/backup-codes', { password }),

  // SSO endpoints
  ssoConfig: () => api.get('/auth/sso/config'),
  ssoCallback: (token: string) => api.post('/auth/sso/callback', {
    token,
    redirect_uri: window.location.origin + '/login/callback'
  }),
}

// Dashboard API
export const dashboardAPI = {
  getStats: () => api.get('/dashboard/stats'),
  getServers: () => api.get('/dashboard/servers'),
  getActivity: () => api.get('/dashboard/activity'),
  getRecentZones: () => api.get('/dashboard/recent-zones'),
}

// Zones API
export const zonesAPI = {
  list: () => api.get('/zones'),
  get: (name: string) => api.get(`/zones/${seg(name)}`),
  create: (data: any) => api.post('/zones', data),
  update: (name: string, data: any) => api.put(`/zones/${seg(name)}`, data),
  delete: (name: string) => api.delete(`/zones/${seg(name)}`),
  sync: (name: string) => api.post(`/zones/${seg(name)}/sync`),

  // Records
  listRecords: (zoneName: string) => api.get(`/zones/${seg(zoneName)}/records`),
  createRecord: (zoneName: string, data: any) =>
    api.post(`/zones/${seg(zoneName)}/records`, data),
  // oldValue tells the server which record is meant when several share the
  // same name and type (round-robin A records, multiple MX or TXT).
  updateRecord: (
    zoneName: string,
    recordName: string,
    recordType: string,
    data: any,
    oldValue?: string
  ) =>
    api.put(
      `/zones/${seg(zoneName)}/records/${seg(recordName)}/${seg(recordType)}`,
      oldValue === undefined ? data : { ...data, old_value: oldValue }
    ),
  deleteRecord: (zoneName: string, recordName: string, recordType: string, value?: string) =>
    api.delete(`/zones/${seg(zoneName)}/records/${seg(recordName)}/${seg(recordType)}`, {
      params: value ? { value } : undefined
    }),
}

// Users API
export const usersAPI = {
  list: () => api.get('/users'),
  get: (id: number) => api.get(`/users/${id}`),
  create: (data: any) => api.post('/users', data),
  update: (id: number, data: any) => api.put(`/users/${id}`, data),
  delete: (id: number) => api.delete(`/users/${id}`),
}

// Backup API
export const backupAPI = {
  getSettings: () => api.get('/backup/settings'),
  updateSettings: (data: any) => api.put('/backup/settings', data),
  list: () => api.get('/backup/list'),
  run: () => api.post('/backup/run'),
  restore: (filename: string) => api.post(`/backup/${seg(filename)}/restore`),
  delete: (filename: string) => api.delete(`/backup/${seg(filename)}`),
  // Fetched with the Authorization header and saved from memory: a plain link
  // cannot authenticate, and a token in the URL would end up in logs.
  download: async (filename: string) => {
    const response = await api.get(`/backup/${seg(filename)}/download`, {
      responseType: 'blob',
    })
    const url = URL.createObjectURL(response.data)
    const link = document.createElement('a')
    link.href = url
    link.download = filename
    document.body.appendChild(link)
    link.click()
    link.remove()
    URL.revokeObjectURL(url)
  },
}

// Settings API
export const settingsAPI = {
  get: () => api.get('/settings'),
  updateDNS: (data: any) => api.put('/settings/dns', data),
  updateSecurity: (data: any) => api.put('/settings/security', data),
  updateNotifications: (data: any) => api.put('/settings/notifications', data),
  testEmail: () => api.post('/settings/test-email'),
  reloadBind: () => api.post('/settings/reload-bind'),
  flushCache: () => api.post('/settings/flush-cache'),
}
