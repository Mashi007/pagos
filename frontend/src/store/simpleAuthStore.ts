/**





 * Store de autenticación simplificado usando Zustand





 * Gestiona el estado de autenticación del usuario con persistencia segura





 */

// frontend/src/store/simpleAuthStore.ts

import { create } from 'zustand'

import { User, LoginForm } from '../types'

import {
  authService,
  isLoginChallenge,
  type LoginChallenge,
  type LoginResponse,
} from '../services/authService'

import toast from 'react-hot-toast'

import {
  safeGetItem,
  safeSetItem,
  safeGetSessionItem,
  safeSetSessionItem,
  clearAuthStorage,
} from '../utils/storage'

import { normalizeAuthUser } from '../utils/rol'

interface SimpleAuthState {
  user: User | null

  isAuthenticated: boolean

  isLoading: boolean

  error: string | null

  login: (credentials: LoginForm) => Promise<LoginChallenge | null>

  verifyLoginCode: (
    desafio: string,
    codigo: string,
    remember?: boolean
  ) => Promise<void>

  logout: () => void

  clearError: () => void

  initializeAuth: () => Promise<void> // Cambio: ahora es async

  refreshUser: () => Promise<void>
}

// Función para verificar si hay datos de autenticación en almacenamiento

// (maneja contextos inseguros: iframe, storage deshabilitado, "operation is insecure")

const hasAuthData = (): boolean => {
  try {
    const rememberMe = safeGetItem('remember_me', false)

    const user = rememberMe
      ? safeGetItem('user', null)
      : safeGetSessionItem('user', null)

    const token = rememberMe
      ? safeGetItem('access_token', null)
      : safeGetSessionItem('access_token', null)

    return !!(user && token)
  } catch {
    return false
  }
}

const sleep = (ms: number) => new Promise<void>(r => setTimeout(r, ms))

/**
 * No bloquear toda la SPA más de esto esperando GET /auth/me (worker único en Render
 * puede tardar 30-60s si hay escáner Gemini, cascada o finiquitos en curso).
 */
const AUTH_VERIFY_UI_CAP_MS = 12_000

/** Red fría / Render: reintentar una vez antes de borrar sesión local. */
const isTransientAuthVerifyError = (error: unknown): boolean => {
  if (!error || typeof error !== 'object') return false
  const e = error as {
    code?: string
    message?: string
    response?: { status?: number }
  }
  const code = e.code
  const msg = String(e.message || '')
  const status = Number(e.response?.status || 0)
  return (
    status === 502 ||
    status === 503 ||
    status === 504 ||
    code === 'ECONNABORTED' ||
    code === 'ERR_NETWORK' ||
    msg.includes('Timeout') ||
    msg.toLowerCase().includes('timeout') ||
    msg.includes('Network Error') ||
    msg.toLowerCase().includes('bad gateway') ||
    msg.includes('Usuario no encontrado en la respuesta') ||
    msg.includes('Usuario no encontrado en backend')
  )
}

const fetchCurrentUserWithRetry = async (): Promise<User> => {
  try {
    return await authService.getCurrentUser()
  } catch (first) {
    if (!isTransientAuthVerifyError(first)) throw first
    await sleep(2500)
    return await authService.getCurrentUser()
  }
}

const applyVerifiedUser = (
  set: (partial: Partial<SimpleAuthState>) => void,
  freshUser: User
) => {
  set({
    user: freshUser,
    isAuthenticated: true,
    isLoading: false,
    error: null,
  })
}

const applyOptimisticLocalUser = (
  set: (partial: Partial<SimpleAuthState>) => void,
  storedUser: User
) => {
  set({
    user: normalizeAuthUser(storedUser) ?? storedUser,
    isAuthenticated: true,
    isLoading: false,
    error: null,
  })
}

/** Verifica sesión con el API; si tarda demasiado, desbloquea la UI con datos locales. */
const verifyStoredSessionWithUiCap = async (
  set: (partial: Partial<SimpleAuthState>) => void,
  storedUser: User
): Promise<void> => {
  let verifyDone = false
  const verifyPromise = fetchCurrentUserWithRetry()
    .then(freshUser => {
      verifyDone = true
      if (freshUser) applyVerifiedUser(set, freshUser)
      else throw new Error('Usuario no encontrado en backend')
    })
    .catch(error => {
      verifyDone = true
      if (isTransientAuthVerifyError(error)) {
        console.warn(
          'Auth/me temporalmente no disponible; se conserva sesión local:',
          error
        )
        applyOptimisticLocalUser(set, storedUser)
        return
      }
      console.warn('Error al verificar autenticación:', error)
      clearAuthStorage()
      set({
        user: null,
        isAuthenticated: false,
        isLoading: false,
        error: null,
      })
    })

  await Promise.race([
    verifyPromise,
    sleep(AUTH_VERIFY_UI_CAP_MS).then(() => {
      if (!verifyDone) {
        console.warn(
          `Auth/me superó ${AUTH_VERIFY_UI_CAP_MS}ms; UI con sesión local (verificación en segundo plano).`
        )
        applyOptimisticLocalUser(set, storedUser)
      }
    }),
  ])
}

const runLogin = async (
  set: (partial: Partial<SimpleAuthState>) => void,
  request: () => Promise<LoginResponse | LoginChallenge>
): Promise<LoginChallenge | null> => {
  set({ isLoading: true, error: null })

  try {
    const response = await request()

    if (isLoginChallenge(response)) {
      set({ isLoading: false, error: null })
      return response
    }

    // El authService ya guarda los datos de forma segura
    set({
      user: response.user,
      isAuthenticated: true,
      isLoading: false,
      error: null,
    })

    toast.success(`¡Bienvenido, ${response.user.nombre}!`)
    return null
  } catch (error: any) {
    // Extraer mensaje de error del backend (puede estar en detail o message)
    let errorMessage = 'Error al iniciar sesión'

    if (error.response?.data) {
      // El backend FastAPI devuelve 'detail' para errores HTTP
      errorMessage =
        error.response.data.detail ||
        error.response.data.message ||
        errorMessage

      // Si es un array (errores de validación), tomar el primer mensaje
      if (Array.isArray(errorMessage)) {
        errorMessage = error.message[0]?.msg || errorMessage[0] || errorMessage
      }
    } else if (error.message) {
      errorMessage = error.message
    }

    set({
      user: null,
      isAuthenticated: false,
      isLoading: false,
      error: errorMessage,
    })

    throw error
  }
}

export const useSimpleAuthStore = create<SimpleAuthState>(set => {
  // Verificar si hay datos de auth de forma segura (no lanzar si storage no disponible

  // o en contextos "insecure": iframe, storage bloqueado, demasiadas llamadas a location/history)

  let hasAuth = false

  try {
    hasAuth = hasAuthData()
  } catch {
    hasAuth = false
  }

  return {
    // Estado inicial - si hay datos de auth, empezar como loading para evitar redirecciones

    user: null,

    isAuthenticated: false,

    isLoading: hasAuth, // ✅ Si hay datos de auth, empezar como loading

    error: null,

    // Inicializar autenticación desde almacenamiento seguro CON VERIFICACIÓN AUTOMÁTICA

    initializeAuth: async () => {
      // ✅ CRÍTICO: Marcar como loading al inicio para evitar redirecciones durante la verificación

      set({ isLoading: true })

      try {
        const rememberMe = safeGetItem('remember_me', false)

        const user = rememberMe
          ? safeGetItem('user', null)
          : safeGetSessionItem('user', null)

        // Verificar que también existe un token de acceso

        const token = rememberMe
          ? safeGetItem('access_token', null)
          : safeGetSessionItem('access_token', null)

        // Si hay usuario pero no hay token, limpiar todo

        if (user && !token) {
          set({
            user: null,

            isAuthenticated: false,

            isLoading: false,

            error: null,
          })

          clearAuthStorage()

          return
        }

        if (user && token) {
          await verifyStoredSessionWithUiCap(set, user)
        } else {
          // No hay usuario almacenado - establecer estado inmediatamente

          set({
            user: null,

            isAuthenticated: false,

            isLoading: false,

            error: null,
          })
        }
      } catch (error) {
        console.warn('Error al inicializar autenticación:', error)

        set({
          user: null,

          isAuthenticated: false,

          isLoading: false,

          error: null,
        })
      }
    },

    // Login con persistencia segura

    login: async (credentials: LoginForm): Promise<LoginChallenge | null> =>
      runLogin(set, () => authService.login(credentials)),

    verifyLoginCode: async (desafio, codigo, remember = false) => {
      await runLogin(set, () =>
        authService.verifyLoginCode(desafio, codigo, remember)
      )
    },

    // Logout con limpieza segura

    logout: async () => {
      try {
        await authService.logout()
      } catch (error) {
        // Error silencioso en logout
      } finally {
        set({
          user: null,

          isAuthenticated: false,

          isLoading: false,

          error: null,
        })

        toast.success('Sesión cerrada correctamente')
      }
    },

    // Limpiar error

    clearError: () => {
      set({ error: null })
    },

    // REFRESCAR USUARIO DESDE BACKEND - SOLUCIÓN DEFINITIVA AL CACHE

    refreshUser: async () => {
      try {
        const freshUser = await authService.getCurrentUser()

        if (!freshUser) {
          throw new Error('Usuario no encontrado en la respuesta del servidor')
        }

        set({
          user: freshUser,

          isAuthenticated: true,

          isLoading: false,

          error: null,
        })
      } catch (error: any) {
        // NO hacer logout automático, solo mostrar error

        set({
          error: error.message || 'Error al actualizar usuario',

          isLoading: false,
        })
      }
    },
  }
})

// Hook simplificado

export const useSimpleAuth = () => {
  const store = useSimpleAuthStore()

  return {
    user: store.user,

    isAuthenticated: store.isAuthenticated,

    isLoading: store.isLoading,

    error: store.error,

    login: store.login,

    verifyLoginCode: store.verifyLoginCode,

    logout: store.logout,

    clearError: store.clearError,

    initializeAuth: store.initializeAuth,

    refreshUser: store.refreshUser,
  }
}
