import { useSessionCutoff } from './hooks/useSessionCutoff'
import React, { useEffect, Suspense } from 'react'

import { Routes, Route, Navigate, useLocation, Outlet } from 'react-router-dom'

import { motion, AnimatePresence } from 'framer-motion'

import { Shield } from 'lucide-react'

// Layout

import { Layout } from './components/layout/Layout'

// Auth

import { SimpleProtectedRoute } from './components/auth/SimpleProtectedRoute'

import { useSimpleAuth } from './store/simpleAuthStore'

import { BASE_PATH, STAFF_LOGIN_SEARCH } from './config/env'

import { RUTAS_REPORTE_PAGO_PUBLICO } from './constants/rutasIngresoPago'

import { isAdminRole } from './utils/rol'
import {
  defaultHomePathForRol,
  isDelegatedPathForRol,
} from './config/roleRoutes'

/**
 * Acceso publico SIN login de personal: estas URLs siguen abiertas (formulario cobros, etc.).
 * No se impide entrar a /rapicredit-cobros ni a rapicredit-estadocuenta por URL directa.
 *
 * La raiz pathname '/' (URL real: /pagos o /pagos/) muestra solo enlaces de cliente; el acceso
 * de personal usa la ruta dedicada /acceso-personal (redirige a /login?personal=1).
 *
 * Un usuario en rapicredit-cobros no puede abrir dashboard, clientes, etc. sin autenticarse.
 */
const PUBLIC_PATHS = [
  '/',
  '/login',
  '/acceso-personal',
  '/acceso-limitado',
  ...RUTAS_REPORTE_PAGO_PUBLICO,
  '/rapicredit-estadocuenta',
]

/**
 * En rutas publicas solo muestra el Outlet (sin Layout). En el resto, si no hay token activo, redirige a /login
 * para pedir usuario y clave.
 *
 * Con basename="/pagos", useLocation().pathname ya viene sin el basename del host (p. ej. /pagos/pago-bs
 * para la URL real /pagos/pagos/pago-bs). No quitar BASE_PATH de ese valor para RBAC.
 * Solo normalizamos quitando BASE_PATH duplicado para detectar rutas pÃºblicas legacy.
 */

function RootLayoutWrapper() {
  const location = useLocation()

  const { isAuthenticated, isLoading, user } = useSimpleAuth()

  const pathnameFromRouter = (location.pathname || '').replace(/\/$/, '') || '/'

  let pathnameForPublic = pathnameFromRouter

  if (BASE_PATH && pathnameForPublic.startsWith(BASE_PATH)) {
    const rest = pathnameForPublic.slice(BASE_PATH.length)
    if (rest !== '' && rest !== '/') pathnameForPublic = rest
  }

  const isPublic = PUBLIC_PATHS.some(p => pathnameForPublic === p)

  if (isPublic) return <Outlet />

  // Si no estÃ¡ autenticado y NO estÃ¡ en una ruta pÃºblica:
  // enviar al login de personal para mostrar el formulario directamente.

  if (!isLoading && !isAuthenticated) {
    return (
      <Navigate
        to={`/login${STAFF_LOGIN_SEARCH}`}
        state={{ from: location }}
        replace
      />
    )
  }

  // Lista blanca por rol (admin: sin filtro). Fuera de rutas delegadas â†' inicio del rol.
  if (
    !isLoading &&
    isAuthenticated &&
    user &&
    !isAdminRole(user.rol) &&
    !isDelegatedPathForRol(user.rol, pathnameFromRouter)
  ) {
    return <Navigate to={defaultHomePathForRol(user.rol)} replace />
  }

  return (
    <SimpleProtectedRoute>
      <Layout />
    </SimpleProtectedRoute>
  )
}

// Constantes de configuraciÂn

const ANIMATION_DURATION = 0.3

// Login import estÃ¡tico (envuelto en motion.div aquÃ­); el resto de pÃ¡ginas en chunks lazy para menos JS inicial.

import { Login } from './pages/Login'

import { RouteErrorBoundary } from './app/RouteErrorBoundary'

import {
  AccesoLimitadoPage,
  ActualizacionesPrestamosDrivePage,
  AdminTasaCambioPage,
  Analistas,
  Auditoria,
  AuditoriaEmailLayout,
  AuditoriaEmailPanelPage,
  AuditoriaEmailEscanearPage,
  AuditoriaEmailBandejaPage,
  AuditoriaEmailBandejaDetallePage,
  AuditoriaEmailRecibosPage,
  AuditoriaEmailPipelinesPage,
  AuditoriaEmailHallazgosPage,
  AuditoriaEmailAlineamientoPage,
  AuditoriaEmailBitacoraPage,
  ConciliacionBancosPage,
  ImportacionExtractoPage,
  ConciliacionFiniquitosPage,
  AuditoriaSerialesPage,
  ChatAI,
  Clientes,
  CobrosDetallePage,
  CobrosEditarPage,
  CobrosHistoricoPage,
  CobrosPagosReportadosPage,
  CobranzasPage,
  CobranzasGestionPage,
  CobranzasSerialesPage,
  Configuracion,
  Concesionarios,
  DashboardMenu,
  EditarRevisionManual,
  EstadoCuentaPublicoPage,
  FiniquitoGestionGatePage,
  InfopagosPage,
  EscanerInfopagosPage,
  EscanerInfopagosLotePage,
  ModelosVehiculos,
  Notificaciones,
  NotificacionesClientesDrive,
  NotificacionesRecibosPage,
  NotificacionesEvidenciasPage,
  PagoBsPage,
  PagosPage,
  Prestamos,
  Programador,
  PublicBasenameIndexPage,
  ReportePagoPage,
  Reportes,
  RevisionManual,
  TasaCambioPage,
  Usuarios,
  Validadores,
} from './app/routeLazyComponents'

const NotFound = () => (
  <div className="flex min-h-screen items-center justify-center">
    <div className="text-center">
      <h1 className="mb-4 text-6xl font-bold text-gray-300">404</h1>

      <h2 className="mb-4 text-2xl font-semibold text-gray-700">
        PÃ¡gina no encontrada
      </h2>

      <p className="mb-6 text-gray-500">
        La pÃ¡gina que buscas no existe o ha sido movida.
      </p>

      <button
        onClick={() => window.history.back()}
        className="rounded-lg bg-primary px-6 py-2 text-primary-foreground transition-colors hover:bg-primary/90"
      >
        Volver atrÃ¡s
      </button>
    </div>
  </div>
)

/** Centro de Reportes Excel: solo administradores; el resto va a Evidencias. */
function ReportesIndexRoute() {
  const { user } = useSimpleAuth()
  if (isAdminRole(user?.rol)) {
    return <Reportes />
  }
  return <Navigate to="/reportes/evidencias" replace />
}

// Componente de loading para Suspense / auth inicial

function PageLoader({ hint }: { hint?: 'auth' | 'route' }) {
  const [slowPhase, setSlowPhase] = React.useState(false)

  React.useEffect(() => {
    const t = window.setTimeout(() => setSlowPhase(true), 8000)
    return () => window.clearTimeout(t)
  }, [])

  // Texto ASCII (sin tildes ni puntos suspensivos unicode) para evitar mojibake.
  const title = hint === 'auth' ? 'RapiCredit' : 'Cargando'
  const subtitle =
    hint === 'auth'
      ? slowPhase
        ? 'Verificando sesion... el servidor puede estar ocupado; en unos segundos se usara la sesion guardada.'
        : 'Verificando sesion...'
      : slowPhase
        ? 'Descargando modulo... si tarda mucho, recargue la pagina (arranque en Render).'
        : 'Cargando pagina...'

  return (
    <div className="flex min-h-screen items-center justify-center bg-gradient-to-b from-slate-50 via-white to-sky-50 px-4">
      <div className="max-w-sm text-center">
        <div
          className="relative mx-auto mb-7 h-28 w-28"
          role="status"
          aria-label={subtitle}
        >
          <span className="absolute inset-0 animate-ping rounded-full bg-sky-400/25" />
          <span className="absolute inset-0 rounded-full bg-gradient-to-br from-sky-500/15 to-indigo-500/20 shadow-lg shadow-sky-200/60" />
          <span className="absolute inset-0 animate-spin rounded-full border-[6px] border-sky-100 border-t-sky-600 border-r-indigo-500" />
          <span
            className="absolute inset-4 animate-spin rounded-full border-[3px] border-transparent border-b-emerald-500 border-l-emerald-400"
            style={{ animationDirection: 'reverse', animationDuration: '0.9s' }}
          />
          <span className="absolute inset-0 flex items-center justify-center">
            <span className="flex h-14 w-14 items-center justify-center rounded-2xl bg-white shadow-md ring-1 ring-sky-100">
              <Shield
                className="h-8 w-8 text-sky-700"
                strokeWidth={2.4}
                aria-hidden
              />
            </span>
          </span>
        </div>
        <p className="text-lg font-bold tracking-tight text-slate-900">{title}</p>
        <p className="mt-2 text-sm font-medium leading-relaxed text-slate-600">
          {subtitle}
        </p>
      </div>
    </div>
  )
}

// Una sola ejecuciÂn de init auth por sesiÂn (evita doble llamada en StrictMode

// y reduce "demasiadas llamadas a location/history" ? "The operation is insecure")

let _authInitDone = false

function App() {
  const location = useLocation()

  const { isAuthenticated, isLoading, initializeAuth, user } = useSimpleAuth()
  useSessionCutoff(isAuthenticated)
  const loginSearch = new URLSearchParams(location.search || '')
  const staffLoginIntent =
    loginSearch.get('personal') === '1' || loginSearch.get('staff') === '1'

  useEffect(() => {
    if (_authInitDone) return

    _authInitDone = true

    initializeAuth()
  }, [initializeAuth])

  // Mostrar loader solo si estÂ cargando Y hay datos de auth (para evitar flash)

  let pathname = (location.pathname || '').replace(/\/$/, '') || '/'

  if (BASE_PATH && pathname.startsWith(BASE_PATH)) {
    const r = pathname.slice(BASE_PATH.length)
    pathname = r === '' ? '/' : r
  }

  const isPublicPath = PUBLIC_PATHS.some((p: string) => pathname === p)

  if (isLoading && !isPublicPath) {
    return <PageLoader hint="auth" />
  }

  return (
    <AnimatePresence mode="wait">
      <RouteErrorBoundary>
        <Suspense fallback={<PageLoader />}>
          <Routes>
            {/* Una sola raÂz path="/" para que Layout reciba correctamente las rutas hijas (dashboard, clientes, etc.) */}

            <Route path="/" element={<RootLayoutWrapper />}>
              {/* RaÃ­z /pagos: clientes eligen servicio pÃºblico; personal usa /login?personal=1 */}

              <Route
                index
                element={
                  isAuthenticated ? (
                    <Navigate to={defaultHomePathForRol(user?.rol)} replace />
                  ) : (
                    <PublicBasenameIndexPage />
                  )
                }
              />

              {/* Formulario publico de reporte de pago (sin login). Link canonico: /rapicredit-cobros */}

              <Route path="rapicredit-cobros" element={<ReportePagoPage />} />

              {/* Alias pÃºblicos legacy/amigables para evitar caÃ­da a login por rutas antiguas. */}
              <Route
                path="reportar"
                element={<Navigate to="/rapicredit-cobros" replace />}
              />
              <Route
                path="reportar-pago"
                element={<Navigate to="/rapicredit-cobros" replace />}
              />

              {/* Consulta publica de estado de cuenta (sin login). Solo esta consulta, sin acceso a otros servicios. */}

              <Route
                path="rapicredit-estadocuenta"
                element={<EstadoCuentaPublicoPage />}
              />
              <Route
                path="estado-cuenta"
                element={<Navigate to="/rapicredit-estadocuenta" replace />}
              />
              <Route
                path="estado-de-cuenta"
                element={<Navigate to="/rapicredit-estadocuenta" replace />}
              />

              {/* Acceso limitado: ruta pÃºblica (p. ej. historial); "Volver a Infopagos" exige login y redirige con state.from */}

              <Route path="acceso-limitado" element={<AccesoLimitadoPage />} />

              {/* Entrada dedicada para personal (evita confusion con /login solo). */}
              <Route
                path="acceso-personal"
                element={
                  isAuthenticated ? (
                    <Navigate to={defaultHomePathForRol(user?.rol)} replace />
                  ) : (
                    <Navigate to={`/login${STAFF_LOGIN_SEARCH}`} replace />
                  )
                }
              />

              {/* Finiquitos: mÃ³dulo interno protegido (admin, operador, gerente). */}

              {/* Login: misma pantalla que index cuando no autenticado */}

              <Route
                path="login"
                element={
                  isAuthenticated ? (
                    <Navigate to={defaultHomePathForRol(user?.rol)} replace />
                  ) : (
                    <motion.div
                      key="login"
                      initial={{ opacity: 0 }}
                      animate={{ opacity: 1 }}
                      exit={{ opacity: 0 }}
                      transition={{ duration: ANIMATION_DURATION }}
                    >
                      <Login />
                    </motion.div>
                  )
                }
              />

              {/* Dashboard - ruta mÂs especÂfica primero */}

              <Route path="dashboard/menu" element={<DashboardMenu />} />

              <Route
                path="dashboard"
                element={<Navigate to="/dashboard/menu" replace />}
              />

              {/* Clientes */}

              <Route path="clientes" element={<Clientes />} />

              <Route path="clientes/nuevo" element={<Clientes />} />

              <Route path="clientes/:id" element={<Clientes />} />

              {/* PrÂstamos */}

              <Route path="prestamos" element={<Prestamos />} />

              {/* Finiquitos: entrada interna solo desde Sidebar -> /finiquitos/gestion. */}

              <Route
                path="finiquitos"
                element={<Navigate to="/acceso-limitado" replace />}
              />

              <Route
                path="finiquitos/acceso"
                element={<Navigate to="/acceso-limitado" replace />}
              />

              <Route
                path="finiquitos/panel"
                element={<Navigate to="/acceso-limitado" replace />}
              />

              <Route
                path="finiquitos/gestion"
                element={<FiniquitoGestionGatePage />}
              />

              {/* Pagos (URL: /pagos/pagos con basename /pagos) */}

              <Route path="pagos">
                <Route index element={<PagosPage />} />

                <Route path="pago-bs" element={<PagoBsPage />} />

                <Route path=":id" element={<PagosPage />} />
              </Route>

              <Route
                path="tasa-cambio"
                element={
                  <SimpleProtectedRoute requireAdmin={true}>
                    <TasaCambioPage />
                  </SimpleProtectedRoute>
                }
              />

              {/* Infopagos: dentro del layout con sidebar (requiere login) */}

              <Route path="infopagos" element={<InfopagosPage />} />

              <Route path="escaner" element={<EscanerInfopagosPage />} />

              <Route
                path="escaner-lote"
                element={
                  <SimpleProtectedRoute>
                    <EscanerInfopagosLotePage />
                  </SimpleProtectedRoute>
                }
              />

              <Route path="amortizacion" element={<Navigate to="/prestamos" replace />} />

              {/* ConciliaciÂn */}

              {/* Cobros (Pagos Reportados, Detalle, HistÂrico) */}

              <Route
                path="cobros/pagos-reportados"
                element={<CobrosPagosReportadosPage />}
              />

              <Route
                path="cobros/pagos-reportados/:id/editar"
                element={<CobrosEditarPage />}
              />

              <Route
                path="cobros/pagos-reportados/:id"
                element={<CobrosDetallePage />}
              />

              <Route
                path="cobros/historico-cliente"
                element={<CobrosHistoricoPage />}
              />

              <Route path="cobranzas" element={<CobranzasPage />} />

              <Route
                path="cobranzas/gestion"
                element={
                  <SimpleProtectedRoute>
                    <CobranzasGestionPage />
                  </SimpleProtectedRoute>
                }
              />

              <Route
                path="cobranzas/seriales"
                element={
                  <SimpleProtectedRoute requireItMaster>
                    <CobranzasSerialesPage />
                  </SimpleProtectedRoute>
                }
              />

              {/* Reportes Excel: solo admin; otros roles → Evidencias */}
              <Route path="reportes" element={<ReportesIndexRoute />} />

              <Route
                path="reportes/evidencias"
                element={
                  <SimpleProtectedRoute>
                    <NotificacionesEvidenciasPage />
                  </SimpleProtectedRoute>
                }
              />

              <Route path="revision-manual" element={<RevisionManual />} />

              <Route
                path="revision-manual/editar/:prestamoId"
                element={<EditarRevisionManual />}
              />

              <Route path="auditoria" element={<Auditoria />} />

              <Route
                path="auditoria/email"
                element={
                  <SimpleProtectedRoute requireAdmin={true}>
                    <AuditoriaEmailLayout />
                  </SimpleProtectedRoute>
                }
              >
                <Route index element={<AuditoriaEmailPanelPage />} />
                <Route path="escanear" element={<AuditoriaEmailEscanearPage />} />
                <Route path="bandeja" element={<AuditoriaEmailBandejaPage />} />
                <Route
                  path="bandeja/:id"
                  element={<AuditoriaEmailBandejaDetallePage />}
                />
                <Route path="recibos" element={<AuditoriaEmailRecibosPage />} />
                <Route
                  path="pipelines"
                  element={<AuditoriaEmailPipelinesPage />}
                />
                <Route
                  path="hallazgos"
                  element={<AuditoriaEmailHallazgosPage />}
                />
                <Route
                  path="conexion"
                  element={<Navigate to="/auditoria/email" replace />}
                />
                <Route
                  path="alineamiento"
                  element={<AuditoriaEmailAlineamientoPage />}
                />
                <Route
                  path="bitacora"
                  element={<AuditoriaEmailBitacoraPage />}
                />
              </Route>

              <Route
                path="auditoria/conciliacion-bancos"
                element={
                  <SimpleProtectedRoute requireAdmin={true}>
                    <ConciliacionBancosPage />
                  </SimpleProtectedRoute>
                }
              />

              <Route
                path="auditoria/importacion-extracto"
                element={
                  <SimpleProtectedRoute requireItMaster>
                    <ImportacionExtractoPage />
                  </SimpleProtectedRoute>
                }
              />

              <Route
                path="auditoria/conciliacion-finiquitos"
                element={
                  <SimpleProtectedRoute requireAdmin={true}>
                    <ConciliacionFiniquitosPage />
                  </SimpleProtectedRoute>
                }
              />

              <Route
                path="auditoria/Seriales"
                element={
                  <SimpleProtectedRoute requireAdmin={true}>
                    <AuditoriaSerialesPage />
                  </SimpleProtectedRoute>
                }
              />
              <Route
                path="auditoria/seriales"
                element={<Navigate to="/auditoria/Seriales" replace />}
              />

              {/* Notificaciones (dentro de CRM en sidebar) */}

              <Route
                path="notificaciones"
                element={<Navigate to="/notificaciones/a-2-cuotas" replace />}
              />

              <Route
                path="notificaciones/a-2-cuotas"
                element={
                  <SimpleProtectedRoute requireAdmin={true}>
                    <Notificaciones key="a2cuotas" modulo="a2cuotas" />
                  </SimpleProtectedRoute>
                }
              />

              <Route
                path="notificaciones/cobranzas"
                element={<Navigate to="/notificaciones/a-2-cuotas" replace />}
              />

              <Route
                path="notificaciones/4-cuotas"
                element={<Navigate to="/notificaciones/a-2-cuotas" replace />}
              />

              <Route
                path="notificaciones/a-3-cuotas"
                element={<Navigate to="/notificaciones/a-2-cuotas" replace />}
              />

              <Route
                path="notificaciones/d-2-antes"
                element={<Navigate to="/notificaciones/a-2-cuotas" replace />}
              />

              <Route
                path="notificaciones/d-1-dia"
                element={
                  <SimpleProtectedRoute requireAdmin={true}>
                    <Notificaciones key="a1dia" modulo="a1dia" />
                  </SimpleProtectedRoute>
                }
              />

              <Route
                path="notificaciones/atraso-45-dias"
                element={
                  <Navigate to="/notificaciones/atraso-10-dias" replace />
                }
              />

              <Route
                path="notificaciones/atraso-10-dias"
                element={
                  <SimpleProtectedRoute requireAdmin={true}>
                    <Notificaciones key="a10dias" modulo="a10dias" />
                  </SimpleProtectedRoute>
                }
              />

              <Route
                path="notificaciones/estado-cuenta"
                element={
                  <SimpleProtectedRoute requireAdmin={true}>
                    <Notificaciones key="estadoCuenta" modulo="estadoCuenta" />
                  </SimpleProtectedRoute>
                }
              />

              {/* Compatibilidad: pantalla General (listas mora + ABONOS) retirada; herramientas ABONOS viven en Actualizaciones → Clientes. */}
              <Route
                path="notificaciones/general"
                element={
                  <Navigate to="/notificaciones/clientes-drive" replace />
                }
              />

              {/* Compatibilidad: pantalla Fechas (Q vs BD) retirada; jobs/cache Q y aplicar Q en listas siguen activos. */}
              <Route
                path="notificaciones/fecha"
                element={
                  <Navigate to="/notificaciones/clientes-drive" replace />
                }
              />
              <Route
                path="notificaciones/fecha-auditoria-total"
                element={
                  <Navigate to="/notificaciones/clientes-drive" replace />
                }
              />

              <Route
                path="notificaciones/clientes-drive"
                element={
                  <SimpleProtectedRoute requireAdmin={true}>
                    <NotificacionesClientesDrive />
                  </SimpleProtectedRoute>
                }
              />

              <Route
                path="notificaciones/recibos"
                element={
                  <SimpleProtectedRoute requireAdmin={true}>
                    <NotificacionesRecibosPage />
                  </SimpleProtectedRoute>
                }
              />

              <Route
                path="notificaciones/evidencias"
                element={<Navigate to="/reportes/evidencias" replace />}
              />


              <Route
                path="actualizaciones/prestamos"
                element={
                  <SimpleProtectedRoute requireAdmin={true}>
                    <ActualizacionesPrestamosDrivePage />
                  </SimpleProtectedRoute>
                }
              />

              {/* Compatibilidad: pantallas Cuotas vs fecha base y Fechas (Q vs BD) retiradas. */}
              <Route
                path="actualizaciones/cuotas-fecha-base"
                element={
                  <Navigate to="/notificaciones/clientes-drive" replace />
                }
              />
              {/* Compatibilidad: Actualizaciones > Gmail → Cobranzas → Gestión */}
              <Route
                path="actualizaciones/gmail"
                element={<Navigate to="/cobranzas/gestion" replace />}
              />

              {/* Compatibilidad: «Fechas 2» retirada con /notificaciones/fecha. */}
              <Route
                path="actualizaciones/fechas-2"
                element={
                  <Navigate to="/notificaciones/clientes-drive" replace />
                }
              />

              {/* Redirecciones: plantillas viven en ConfiguraciÂn */}

              <Route
                path="notificaciones/plantillas"
                element={
                  <Navigate to="/configuracion?tab=plantillas" replace />
                }
              />

              <Route
                path="herramientas/notificaciones"
                element={<Navigate to="/notificaciones" replace />}
              />

              <Route
                path="herramientas/plantillas"
                element={
                  <Navigate to="/configuracion?tab=plantillas" replace />
                }
              />

              {/* Comunicaciones retirado: redirige a Clientes */}

              <Route
                path="comunicaciones"
                element={<Navigate to="/clientes" replace />}
              />

              <Route
                path="conversaciones-whatsapp"
                element={<Navigate to="/configuracion" replace />}
              />

              {/* Scheduler */}

              <Route
                path="scheduler"
                element={
                  <SimpleProtectedRoute requireAdmin={true}>
                    <Programador />
                  </SimpleProtectedRoute>
                }
              />

              {/* ConfiguraciÂn */}

              <Route
                path="configuracion"
                element={
                  <SimpleProtectedRoute requireAdmin={true}>
                    <Configuracion />
                  </SimpleProtectedRoute>
                }
              />

              {/* Analistas */}

              <Route
                path="analistas"
                element={
                  <SimpleProtectedRoute requireAdmin={true}>
                    <Analistas />
                  </SimpleProtectedRoute>
                }
              />

              {/* Validadores */}

              <Route
                path="validadores"
                element={
                  <SimpleProtectedRoute requireAdmin={true}>
                    <Validadores />
                  </SimpleProtectedRoute>
                }
              />

              {/* Analistas (ruta alternativa - redirige a /analistas) */}

              <Route
                path="analistaes"
                element={<Navigate to="/analistas" replace />}
              />

              {/* Concesionarios */}

              <Route
                path="concesionarios"
                element={
                  <SimpleProtectedRoute requireAdmin={true}>
                    <Concesionarios />
                  </SimpleProtectedRoute>
                }
              />

              {/* Modelos de VehÂculos */}

              <Route
                path="modelos-vehiculos"
                element={
                  <SimpleProtectedRoute requireAdmin={true}>
                    <ModelosVehiculos />
                  </SimpleProtectedRoute>
                }
              />

              {/* Chat AI Â accesible por cualquier usuario autenticado (no solo admin) */}

              <Route
                path="chat-ai"
                element={
                  <SimpleProtectedRoute>
                    <ChatAI />
                  </SimpleProtectedRoute>
                }
              />

              {/* Usuarios */}

              <Route
                path="usuarios"
                element={
                  <SimpleProtectedRoute requireAdmin={true}>
                    <Usuarios />
                  </SimpleProtectedRoute>
                }
              />

              <Route
                path="administracion/autorizaciones-revision-manual"
                element={
                  <SimpleProtectedRoute requireAdmin={true}>
                    <Navigate to="/revision-manual" replace />
                  </SimpleProtectedRoute>
                }
              />

              <Route
                path="solicitudes"
                element={<Navigate to="/clientes" replace />}
              />

              {/* Ventas: en pausa - redirige a inicio para no cargar procesos */}

              <Route path="ventas" element={<Navigate to="/pagos" replace />} />

              {/* CRM: solo Clientes; rutas legacy redirigen al listado */}
              <Route
                path="crm/*"
                element={<Navigate to="/clientes" replace />}
              />

              <Route
                path="tickets-atencion"
                element={<Navigate to="/clientes" replace />}
              />

              <Route
                path="embudo-clientes"
                element={<Navigate to="/clientes" replace />}
              />

              <Route
                path="embudo-concesionarios"
                element={<Navigate to="/clientes" replace />}
              />

              {/* 404 para rutas no encontradas */}

              <Route path="*" element={<NotFound />} />
            </Route>

            <Route
              path="/admin/tasas-cambio"
              element={<AdminTasaCambioPage />}
            />
          </Routes>
        </Suspense>
      </RouteErrorBoundary>
    </AnimatePresence>
  )
}

export default App

