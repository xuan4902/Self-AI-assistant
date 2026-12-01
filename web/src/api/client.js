// api/client.js — 统一 fetch 封装：注入 Bearer token、401 回调、baseURL。
// 开发期 BASE 为空走 vite proxy；生产可用 VITE_API_BASE 直连后端。

const BASE = import.meta.env.VITE_API_BASE || ''
const TOKEN_KEY = 'agi_auth_token'
const REFRESH_KEY = 'agi_auth_refresh'

let unauthorizedHandler = null
let refreshPromise = null
export function setUnauthorizedHandler(fn) { unauthorizedHandler = fn }

export function getToken() { return localStorage.getItem(TOKEN_KEY) || '' }
export function getRefreshToken() { return localStorage.getItem(REFRESH_KEY) || '' }

async function refreshAccessToken() {
  const refresh = getRefreshToken()
  if (!refresh) return ''
  if (!refreshPromise) {
    refreshPromise = fetch(BASE + '/api/auth/refresh', {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ refresh_token: refresh }),
    }).then(async (resp) => {
      if (!resp.ok) return ''
      const data = await resp.json()
      localStorage.setItem(TOKEN_KEY, data.token)
      localStorage.setItem(REFRESH_KEY, data.refresh_token || '')
      if (typeof window !== 'undefined') {
        window.dispatchEvent(new CustomEvent('agi-token-refreshed', { detail: data }))
      }
      return data.token
    }).catch(() => '').finally(() => { refreshPromise = null })
  }
  return refreshPromise
}

async function send(path, options, token) {
  const headers = new Headers(options.headers || {})
  if (token) headers.set('Authorization', 'Bearer ' + token)
  return fetch(BASE + path, { ...options, headers })
}

export async function apiFetch(path, options = {}) {
  let resp = await send(path, options, getToken())
  if (resp.status === 401 && getRefreshToken() && !path.startsWith('/api/auth/')) {
    const token = await refreshAccessToken()
    if (token) resp = await send(path, options, token)
  }
  if (resp.status === 401) {
    if (unauthorizedHandler) unauthorizedHandler()
    throw new Error('unauthorized')
  }
  return resp
}

// fetchJSON — 读文本再解析，兼容空 body / 非 JSON 错误体。
export async function fetchJSON(path, options) {
  const resp = await apiFetch(path, options)
  const raw = await resp.text()
  let data = {}
  if (raw) { try { data = JSON.parse(raw) } catch { data = { error: raw } } }
  if (!resp.ok) throw new Error(data.error || raw || `HTTP ${resp.status}`)
  return data
}
