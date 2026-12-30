/**
 * Renueva el token de acceso antes de que venza. Las llamadas con fetch() no pasan
 * por el interceptor de axios, así que no se renuevan solas.
 */
import { apiClient } from '../services/api'
import {
  safeGetItem,
  safeGetSessionItem,
  safeSetItem,
  safeSetSessionItem,
} from './storage'

const MARGEN_MS = 5 * 60 * 1000
const INTERVALO_MS = 60 * 1000

function venceEnMs(token: string): number {
  try {
    const b64 = token.split('.')[1].replace(/-/g, '+').replace(/_/g, '/')
    const { exp } = JSON.parse(atob(b64 + '='.repeat((4 - (b64.length % 4)) % 4)))
    return exp * 1000 - Date.now()
  } catch {
    return Infinity
  }
}

async function renovarSiHaceFalta(): Promise<void> {
  const remember = Boolean(safeGetItem('remember_me', false))
  const token = remember
    ? safeGetItem('access_token', '')
    : safeGetSessionItem('access_token', '')
  if (!token || venceEnMs(token) > MARGEN_MS) return
  try {
    const r = await apiClient.post<{ access_token: string }>('/api/v1/auth/refresh', {
      refresh_token: null,
    })
    if (remember) safeSetItem('access_token', r.access_token)
    else safeSetSessionItem('access_token', r.access_token)
  } catch {
    // El interceptor de axios gestiona la sesión vencida en la siguiente petición.
  }
}

export function iniciarRenovacionDeSesion(): void {
  window.setInterval(() => void renovarSiHaceFalta(), INTERVALO_MS)
  document.addEventListener('visibilitychange', () => {
    if (!document.hidden) void renovarSiHaceFalta()
  })
}
