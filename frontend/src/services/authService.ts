import { apiClient, ApiResponse } from './api'

import { User, AuthTokens } from '../types'

import { BASE_PATH, STAFF_LOGIN_SEARCH } from '../config/env'

import {
  safeSetItem,
  safeGetItem,
  safeRemoveItem,
  safeSetSessionItem,
  safeGetSessionItem,
  safeRemoveSessionItem,
  clearAuthStorage,
} from '../utils/storage'

import { normalizeAuthUser } from '../utils/rol'

export interface LoginForm {
  email: string

  password: string

  remember?: boolean
}

export interface LoginResponse {
  access_token: string

  refresh_token: string

  token_type: string

  expires_in?: number // Tiempo de expiración en segundos (opcional para compatibilidad)

  user: User
}

export interface LoginChallenge {
  requiere_codigo: true
  desafio: string
  correo: string
  codigo_expira_en: number
  reenviar_en: number
}

export function isLoginChallenge(value: unknown): value is LoginChallenge {
  return (
    !!value &&
    typeof value === 'object' &&
    (value as LoginChallenge).requiere_codigo === true
  )
}

export interface RefreshTokenRequest {
  refresh_token: string
}

export interface ChangePasswordRequest {
  current_password: string

  new_password: string

  confirm_password: string
}

/** Acepta User plano o envoltorios legacy/proxy ({ data }, { user }). */
export function extractUserFromAuthMePayload(raw: unknown): User | null {
  if (raw == null || typeof raw === 'string') return null
  if (typeof raw !== 'object') return null

  const obj = raw as Record<string, unknown>
  let candidate: Record<string, unknown> | null = null

  if (obj.id != null && obj.email) {
    candidate = obj
  } else if (obj.user && typeof obj.user === 'object') {
    candidate = obj.user as Record<string, unknown>
  } else if (obj.data && typeof obj.data === 'object') {
    candidate = obj.data as Record<string, unknown>
  }

  if (!candidate || candidate.id == null || !candidate.email) return null
  return normalizeAuthUser(candidate as unknown as User)
}

export class AuthService {
  private _meInFlight: Promise<User> | null = null
  private _meCached: User | null = null
  private _meCachedAt = 0
  private static readonly ME_CLIENT_CACHE_MS = 30_000

  // Login de usuario - CON PERSISTENCIA SEGURA

  async login(credentials: LoginForm): Promise<LoginResponse | LoginChallenge> {
    const email = credentials.email.toLowerCase().trim()
    return this._requestSession(
      '/api/v1/auth/login',
      { ...credentials, email },
      credentials.remember === true
    )
  }

  async verifyLoginCode(
    desafio: string,
    codigo: string,
    remember = false
  ): Promise<LoginResponse> {
    const result = await this._requestSession(
      '/api/v1/auth/login/verificar',
      { desafio, codigo },
      remember
    )
    if (isLoginChallenge(result)) {
      throw new Error('No se pudo validar el código. Intenta de nuevo.')
    }
    return result
  }

  async resendLoginCode(desafio: string): Promise<LoginChallenge> {
    const raw = await apiClient.post<LoginChallenge>(
      '/api/v1/auth/login/reenviar',
      { desafio }
    )
    return (raw as any)?.data != null ? (raw as any).data : raw
  }

  private async _requestSession(
    url: string,
    payload: object,
    remember: boolean
  ): Promise<LoginResponse | LoginChallenge> {
    try {
      const raw = await apiClient.post<LoginResponse>(url, payload)

      // Aceptar respuesta directa o envuelta en .data (por proxy o middleware)

      const response: LoginResponse =
        (raw as any)?.data != null ? (raw as any).data : raw

      if (isLoginChallenge(response)) return response

      const accessToken = response?.access_token

      const refreshToken = response?.refresh_token

      const userRaw = response?.user
      const user = normalizeAuthUser(userRaw ?? null)

      if (!accessToken || typeof accessToken !== 'string') {
        console.error('Login: el servidor no devolvió access_token.', {
          hasUser: !!userRaw,
        })

        throw new Error(
          'El servidor no devolvió un token de sesión. Intenta de nuevo.'
        )
      }

      if (!user) {
        throw new Error(
          'El servidor no devolvió datos de usuario válidos. Intenta de nuevo.'
        )
      }

      // Limpiar sesión anterior para no mezclar localStorage y sessionStorage

      clearAuthStorage()

      // Recordarme: false por defecto. La sesión vive en sessionStorage salvo que el usuario lo marque.


      if (remember) {
        safeSetItem('access_token', accessToken)

        safeSetItem('refresh_token', refreshToken ?? '')

        safeSetItem('user', user)

        safeSetItem('remember_me', true)
      } else {
        safeSetSessionItem('access_token', accessToken)

        safeSetSessionItem('refresh_token', refreshToken ?? '')

        safeSetSessionItem('user', user)

        safeRemoveItem('remember_me')
      }

      // Resetear el flag de refresh token expirado después de login exitoso

      apiClient.resetRefreshTokenExpired()

      return {
        ...response,
        user,
      }
    } catch (error: any) {
      if (error.code === 'NETWORK_ERROR' || !error.response) {
        const networkError = new Error(
          'Error de conexión con el servidor'
        ) as any

        networkError.code = 'NETWORK_ERROR'

        throw networkError
      }

      throw error
    }
  }

  // Olvido de contraseña: notifica a notificaciones@rapicreditca.com para envío de nueva contraseña

  async forgotPassword(email: string): Promise<{ message: string }> {
    const normalized = email.toLowerCase().trim()

    const raw = await apiClient.post<{ message: string }>(
      '/api/v1/auth/forgot-password',
      { email: normalized }
    )

    const data = (raw as any)?.data != null ? (raw as any).data : raw

    return data
  }

  // Logout de usuario - CON LIMPIEZA SEGURA

  async logout(): Promise<void> {
    try {
      const refreshToken =
        safeGetItem('refresh_token') || safeGetSessionItem('refresh_token')
      await apiClient.post('/api/v1/auth/logout', {
        refresh_token: refreshToken || null,
      })
    } catch (error) {
      // Error silencioso para evitar loops de logging
    } finally {
      // Limpiar todo el almacenamiento de autenticación

      this._meCached = null
      clearAuthStorage()
    }
  }

  // Refresh token

  async refreshToken(): Promise<AuthTokens> {
    try {
      const refreshToken =
        safeGetItem('refresh_token') || safeGetSessionItem('refresh_token')

      if (!refreshToken) {
        throw new Error('No hay refresh token disponible')
      }

      const response = await apiClient.post<AuthTokens>(
        '/api/v1/auth/refresh',
        {
          refresh_token: refreshToken,
        }
      )

      // Actualizar tokens en almacenamiento

      const rememberMe = safeGetItem('remember_me', false)

      if (rememberMe) {
        safeSetItem('access_token', response.access_token)

        safeSetItem('refresh_token', response.refresh_token)
      } else {
        safeSetSessionItem('access_token', response.access_token)

        safeSetSessionItem('refresh_token', response.refresh_token)
      }

      return response
    } catch (error: any) {
      // Si hay error, limpiar almacenamiento

      clearAuthStorage()

      throw error
    }
  }

  // Obtener información del usuario actual - CON PERSISTENCIA SEGURA

  async getCurrentUser(): Promise<User> {
    const now = Date.now()
    if (
      this._meCached &&
      now - this._meCachedAt < AuthService.ME_CLIENT_CACHE_MS
    ) {
      return this._meCached
    }
    if (this._meInFlight) {
      return this._meInFlight
    }

    this._meInFlight = this._fetchCurrentUserFromApi()
      .then(user => {
        this._meCached = user
        this._meCachedAt = Date.now()
        return user
      })
      .finally(() => {
        this._meInFlight = null
      })

    return this._meInFlight
  }

  private async _fetchCurrentUserFromApi(): Promise<User> {
    try {
      const response = await apiClient.get<unknown>('/api/v1/auth/me')

      const user = extractUserFromAuthMePayload(response)

      if (!user) {
        throw new Error('Usuario no encontrado en la respuesta')
      }

      const rememberMe = safeGetItem('remember_me', false)

      if (rememberMe) {
        safeSetItem('user', user)
      } else {
        safeSetSessionItem('user', user)
      }

      return user
    } catch (error: any) {
      throw error
    }
  }

  // Cambiar contraseña

  async changePassword(
    data: ChangePasswordRequest
  ): Promise<{ requires_reauth: boolean; message?: string }> {
    const response = await apiClient.post<{
      message: string
      requires_reauth?: boolean
    }>('/api/v1/auth/change-password', data)

    // ✅ Si el backend indica que se requiere reautenticación, cerrar sesión y redirigir

    if (response.requires_reauth) {
      // Limpiar almacenamiento de autenticación

      clearAuthStorage()

      // Redirigir al login (BASE_PATH para coherencia con basename /pagos)

      setTimeout(() => {
        window.location.href =
          `${BASE_PATH}/login${STAFF_LOGIN_SEARCH}`.replace(/\/+/g, '/')
      }, 500) // Aumentado a 500ms para dar tiempo a mostrar el mensaje
    }

    return {
      requires_reauth: response.requires_reauth || false,

      message: response.message,
    }
  }

  // Verificar si el usuario está autenticado

  isAuthenticated(): boolean {
    const token =
      safeGetItem('access_token') || safeGetSessionItem('access_token')

    return !!token
  }

  // Obtener token de acceso

  getAccessToken(): string | null {
    return safeGetItem('access_token') || safeGetSessionItem('access_token')
  }

  // Obtener usuario desde almacenamiento

  getStoredUser(): User | null {
    const rememberMe = safeGetItem('remember_me', false)

    return rememberMe
      ? safeGetItem('user', null)
      : safeGetSessionItem('user', null)
  }
}

// Instancia singleton

export const authService = new AuthService()
