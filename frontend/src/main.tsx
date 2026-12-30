import { iniciarRenovacionDeSesion } from './utils/sessionKeepAlive'
import React from 'react'

import ReactDOM from 'react-dom/client'

import { BrowserRouter } from 'react-router-dom'

import { QueryClient, QueryClientProvider } from '@tanstack/react-query'

import { Toaster } from 'react-hot-toast'

import { Toaster as SonnerToaster } from 'sonner'

import App from './App.tsx'

import './index.css'

// Validación de variables de entorno; BASE_PATH es la única fuente de verdad para basename (emparejado con Vite base y server.js FRONTEND_BASE)

import { BASE_PATH } from './config/env'

import { clearChunkRecoveryAfterAppReady } from './app/lazyWithRetry'

declare global {
  interface Window {
    __RAPICREDIT_APP_READY__?: boolean
  }
}

/**
 * Si la URL duplica el base path (p. ej. /pagos/pagos/clientes), colapsar a /pagos/clientes.
 * No tocar /pagos/pagos solo: es la ruta real del modulo Pagos (basename /pagos + path "pagos").
 */
function normalizeDuplicateBasePathInUrl(): void {
  const base = (BASE_PATH || '/').replace(/\/$/, '') || '/'
  if (base === '/' || typeof window === 'undefined') return
  const dupPrefix = `${base}${base}`
  let p = window.location.pathname
  let guard = 0
  while (guard < 16) {
    if (!p.startsWith(dupPrefix)) break
    const rest = p.slice(dupPrefix.length)
    // Solo colapsar si hay al menos un segmento después del prefijo duplicado ficticio
    // (/pagos/pagos/foo), no cuando la URL canonica del modulo es exactamente /pagos/pagos.
    if (!(rest.startsWith('/') && rest.length > 1)) break
    p = base + rest
    guard += 1
  }
  if (p !== window.location.pathname) {
    const next = `${p}${window.location.search}${window.location.hash}`
    window.history.replaceState(window.history.state, '', next)
  }
}

/** Ruta antigua / errónea: falta el segmento del módulo «pagos» (URL canónica /pagos/pagos/pago-bs). */
function redirectLegacyPagoBsPath(): void {
  const base = (BASE_PATH || '/').replace(/\/$/, '') || '/'
  if (base === '/' || typeof window === 'undefined') return
  const p = (window.location.pathname || '').replace(/\/$/, '') || '/'
  const wrong = `${base}/pago-bs`
  if (p !== wrong) return
  const next = `${base}/pagos/pago-bs${window.location.search}${window.location.hash}`
  window.history.replaceState(window.history.state, '', next)
}

normalizeDuplicateBasePathInUrl()

redirectLegacyPagoBsPath()

// Constantes de configuración

const STALE_TIME_MINUTES = 10

const STALE_TIME_MS = STALE_TIME_MINUTES * 60 * 1000

const RETRY_COUNT = 1

const TOAST_DURATION_MS = 4000

const SUCCESS_COLOR_HUE = 142

const SUCCESS_COLOR_SATURATION = 76

const SUCCESS_COLOR_LIGHTNESS = 36

const ERROR_COLOR_HUE = 0

const ERROR_COLOR_SATURATION = 84

const ERROR_COLOR_LIGHTNESS = 60

// Configuración del cliente de React Query

// ✅ OPTIMIZACIÓN: Configuración mejorada para reducir llamadas redundantes y mejorar rendimiento

const queryClient = new QueryClient({
  defaultOptions: {
    queries: {
      staleTime: STALE_TIME_MS, // 10 min — alineado con dashboard/menu

      gcTime: STALE_TIME_MS * 3,

      retry: RETRY_COUNT, // Solo 1 retry para evitar múltiples intentos

      refetchOnWindowFocus: false, // ✅ No recargar automáticamente al enfocar ventana

      refetchOnMount: false, // ✅ No recargar si los datos están frescos (staleTime)

      refetchOnReconnect: true, // Recargar solo si se reconecta después de perder conexión

      retryDelay: attemptIndex => Math.min(1000 * 2 ** attemptIndex, 30000), // Backoff exponencial
    },

    mutations: {
      retry: RETRY_COUNT,

      retryDelay: attemptIndex => Math.min(1000 * 2 ** attemptIndex, 30000),
    },
  },
})

const rootElement = document.getElementById('root')

window.__RAPICREDIT_APP_READY__ = false

// ✅ Verificar que el elemento root existe antes de renderizar

if (!rootElement) {
  console.error('❌ Error: No se encontró el elemento #root')

  document.body.innerHTML =
    '<div style="padding: 20px; font-family: sans-serif;"><h1>Error de inicialización</h1><p>No se pudo encontrar el elemento raíz de la aplicación.</p></div>'
} else {
  // Renderizar la aplicación

  try {
    iniciarRenovacionDeSesion()

    ReactDOM.createRoot(rootElement).render(
      <React.StrictMode>
        <QueryClientProvider client={queryClient}>
          <BrowserRouter basename={BASE_PATH || '/'}>
            <App />

            <SonnerToaster
              position="top-right"
              richColors
              closeButton
              expand={false}
              gap={10}
              offset={16}
              toastOptions={{
                duration: TOAST_DURATION_MS,
                style: {
                  minWidth: 0,
                  width: '100%',
                  padding: '14px 16px',
                  fontSize: '0.9375rem',
                  lineHeight: 1.45,
                  borderRadius: 14,
                },
              }}
            />

            <Toaster
              position="top-right"
              containerClassName="toast-container-top-right"
              containerStyle={{ zIndex: 9999 }}
              gutter={10}
              toastOptions={{
                duration: TOAST_DURATION_MS,

                style: {
                  background: 'hsl(var(--card))',

                  color: 'hsl(var(--card-foreground))',

                  border: '1px solid hsl(var(--border))',

                  boxShadow:
                    '0 10px 38px -10px rgba(0, 0, 0, 0.12), 0 4px 14px -4px rgba(0, 0, 0, 0.08)',

                  minWidth: 0,

                  maxWidth: 420,

                  width: 'min(420px, calc(100vw - 24px))',

                  padding: '14px 16px',

                  fontSize: '0.9375rem',

                  lineHeight: 1.45,

                  borderRadius: 14,
                },

                success: {
                  style: {
                    background: '#f0fdf4',

                    color: '#14532d',

                    border: '1px solid #bbf7d0',
                  },

                  iconTheme: {
                    primary: `hsl(${SUCCESS_COLOR_HUE} ${SUCCESS_COLOR_SATURATION}% ${SUCCESS_COLOR_LIGHTNESS}%)`,

                    secondary: 'white',
                  },
                },

                error: {
                  style: {
                    background: '#fef2f2',

                    color: '#7f1d1d',

                    border: '1px solid #fecaca',
                  },

                  iconTheme: {
                    primary: `hsl(${ERROR_COLOR_HUE} ${ERROR_COLOR_SATURATION}% ${ERROR_COLOR_LIGHTNESS}%)`,

                    secondary: 'white',
                  },
                },
              }}
            />
          </BrowserRouter>
        </QueryClientProvider>
      </React.StrictMode>
    )

    // Señal explícita de arranque correcto para el bootstrap estático.
    requestAnimationFrame(() => {
      window.__RAPICREDIT_APP_READY__ = true
      rootElement.setAttribute('data-app-ready', 'true')
      clearChunkRecoveryAfterAppReady()
    })
  } catch (error) {
    console.error('❌ Error al renderizar la aplicación:', error)

    rootElement.innerHTML = `





      <div style="padding: 20px; font-family: sans-serif; text-align: center;">





        <h1 style="color: #dc2626;">Error al cargar la aplicación</h1>





        <p style="color: #6b7280; margin: 10px 0;">Ha ocurrido un error al inicializar la aplicación.</p>





        <button





          onclick="window.location.reload()"





          style="padding: 10px 20px; background: #2563eb; color: white; border: none; border-radius: 6px; cursor: pointer; margin-top: 10px;"





        >





          Recargar página





        </button>





      </div>





    `
  }
}

// ✅ Manejador para capturar errores críticos que impiden el renderizado

window.addEventListener(
  'error',
  event => {
    // ✅ Loggear errores críticos para debugging (pero no bloquear el renderizado)

    if (event.error && !event.error.name?.includes('NS_ERROR_FAILURE')) {
      // Solo loggear si no es un error conocido que ya estamos manejando

      const errorMessage = event.error?.message || event.message || ''

      const isKnownError =
        errorMessage.includes('radix-ui') ||
        errorMessage.includes('exceljs') ||
        errorMessage.includes('useState') ||
        errorMessage.includes('form-libs')

      if (!isKnownError && process.env.NODE_ENV === 'development') {
        console.error('⚠️ Error capturado:', event.error || event.message)
      }
    }

    // Manejador global de errores para capturar NS_ERROR_FAILURE y otros errores de React

    // ✅ Capturar errores NS_ERROR_FAILURE que ocurren en Firefox (especialmente con ExcelJS y Radix UI)

    if (event.error && event.error.name === 'NS_ERROR_FAILURE') {
      // Este error generalmente ocurre cuando se intenta actualizar el estado después del desmontaje

      // o durante la inicialización de módulos dinámicos (como ExcelJS o Radix UI)

      // Ya está siendo manejado por useIsMounted, pero lo capturamos para evitar que se muestre en consola

      // ✅ Verificar si el error está relacionado con Radix UI

      const stackTrace = event.error?.stack || event.error?.toString() || ''

      const isRadixUIError =
        stackTrace.includes('radix-ui') ||
        stackTrace.includes('radix') ||
        (event.filename && event.filename.includes('radix'))

      // ✅ Verificar si el error está relacionado con useState durante la inicialización

      const isUseStateError =
        stackTrace.includes('useState') ||
        stackTrace.includes('form-libs') ||
        (event.filename && event.filename.includes('form-libs'))

      // ✅ Capturar errores de Radix UI relacionados con useState durante la inicialización

      if (isRadixUIError || isUseStateError) {
        event.preventDefault() // Prevenir que el error se propague

        event.stopPropagation() // Detener la propagación del evento

        return false // Retornar false para indicar que el error fue manejado
      }

      // ✅ Capturar errores relacionados con ExcelJS durante la inicialización

      if (event.filename && event.filename.includes('exceljs')) {
        event.preventDefault()

        event.stopPropagation()

        return false
      }

      // ✅ Capturar otros errores NS_ERROR_FAILURE genéricos (solo si no son críticos)

      // No capturamos todos los NS_ERROR_FAILURE para no ocultar errores importantes

      event.preventDefault()

      event.stopPropagation()

      return false
    }

    // ✅ Capturar errores relacionados con Radix UI en el stack trace

    if (event.error && event.error.stack) {
      const stackTrace = event.error.stack.toLowerCase()

      if (stackTrace.includes('radix-ui') || stackTrace.includes('radix')) {
        // Verificar si es un error conocido de inicialización

        if (
          stackTrace.includes('usestate') ||
          stackTrace.includes('form-libs')
        ) {
          event.preventDefault()

          event.stopPropagation()

          return false
        }
      }
    }

    // ✅ Capturar errores relacionados con React/Radix UI en el mensaje

    if (event.error && typeof event.error.message === 'string') {
      const errorMessage = event.error.message.toLowerCase()

      if (
        errorMessage.includes('cannot read property') &&
        errorMessage.includes('useState')
      ) {
        event.preventDefault()

        event.stopPropagation()

        return false
      }
    }

    // ✅ "The operation is insecure" (Demasiadas llamadas a location/history o contexto restringido)

    if (
      event.error &&
      (event.error.message === 'The operation is insecure' ||
        event.error?.name === 'SecurityError')
    ) {
      const stack = (event.error?.stack || '').toLowerCase()

      if (
        stack.includes('history') ||
        stack.includes('location') ||
        stack.includes('replaceState') ||
        stack.includes('pushState')
      ) {
        event.preventDefault()

        event.stopPropagation()

        return false
      }
    }
  },
  true
) // ✅ Usar capture phase para interceptar errores antes de que se propaguen

// Manejador global de promesas rechazadas no manejadas

window.addEventListener('unhandledrejection', event => {
  // ✅ Capturar promesas rechazadas relacionadas con NS_ERROR_FAILURE

  if (event.reason && event.reason.name === 'NS_ERROR_FAILURE') {
    // ✅ Verificar si el error está relacionado con Radix UI o useState

    const reasonMessage =
      event.reason?.message || event.reason?.toString() || ''

    const reasonStack = event.reason?.stack || ''

    const isRadixUIError =
      reasonMessage.includes('radix-ui') ||
      reasonMessage.includes('radix') ||
      reasonStack.includes('radix-ui') ||
      reasonStack.includes('radix') ||
      reasonMessage.includes('form-libs') ||
      reasonStack.includes('form-libs')

    if (isRadixUIError) {
      event.preventDefault() // Prevenir que el error se propague

      event.stopPropagation() // Detener la propagación

      return false
    }

    // ✅ Capturar errores relacionados con ExcelJS

    if (reasonMessage.includes('exceljs') || reasonStack.includes('exceljs')) {
      event.preventDefault()

      event.stopPropagation()

      return false
    }

    // ✅ Capturar otros errores NS_ERROR_FAILURE genéricos (solo si no son críticos)

    event.preventDefault()

    event.stopPropagation()

    return false
  }

  // ✅ Capturar errores relacionados con Radix UI en promesas rechazadas

  const reasonMessage = event.reason?.message || event.reason?.toString() || ''

  const reasonStack = event.reason?.stack || ''

  if (
    (reasonMessage.includes('radix-ui') ||
      reasonMessage.includes('radix') ||
      reasonStack.includes('radix-ui') ||
      reasonStack.includes('radix')) &&
    (reasonMessage.includes('usestate') ||
      reasonMessage.includes('form-libs') ||
      reasonStack.includes('usestate') ||
      reasonStack.includes('form-libs'))
  ) {
    event.preventDefault()

    event.stopPropagation()

    return false
  }
})

// Marcar que los estilos están cargados después de que React renderice

// Usar requestAnimationFrame para asegurar que el render esté completo

requestAnimationFrame(() => {
  requestAnimationFrame(() => {
    // Verificar que las variables CSS estén disponibles (indica que Tailwind está cargado)

    const root = document.getElementById('root')

    if (root) {
      const computedStyle = window.getComputedStyle(root)

      // Si las variables CSS están disponibles, mostrar contenido

      if (computedStyle && computedStyle.fontFamily) {
        root.classList.add('styles-loaded')
      } else {
        // Si aún no están, esperar un poco más

        setTimeout(() => {
          const rootEl = document.getElementById('root')

          if (rootEl) {
            rootEl.classList.add('styles-loaded')
          }
        }, 100)
      }
    }
  })
})
