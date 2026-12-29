/**









 * Listado de pagos reportados (módulo Cobros). Filtros, tabla, acciones Ver detalle / Aprobar / Rechazar.
 * Cola manual: filas que no cumplen validadores; «Incluir ya exportados» vuelve a mostrar las marcadas en corrección.
 * Por defecto filtra por fecha de creación del reporte (últimos 90 días) para aligerar el barrido en API; «Sin límite de fechas» recupera el historial completo.
 * Cédula/banco/observación/fechas solo al pulsar «Buscar» (no GET por tecla). Caché cliente ~30 min; refresco suave cada 90 s sin `fresh`. «Actualizar ahora» fuerza servidor (cooldown 45 s). Buscar repetido con mismos filtros evita picos innecesarios.









 */

import React, {
  useState,
  useEffect,
  useLayoutEffect,
  useRef,
  useCallback,
  useMemo,
} from 'react'
import { createPortal } from 'react-dom'

import { useNavigate, useLocation } from 'react-router-dom'

import { REVISION_MANUAL_MODULE_ENABLED } from '../config/revisionManualModule'
import {
  esInstitucionBinance,
  MONTO_UMBRAL_REVISION_MANUAL_BINANCE,
  montoRequiereRevisionManual,
} from '../utils/umbralRevisionManualMonto'

import { useQueryClient } from '@tanstack/react-query'

import { invalidateListasNotificacionesMora } from '../constants/queryKeys'

import {
  listPagosReportadosConKpis,
  cambiarEstadoPago,
  eliminarPagoReportado,
  eliminarPagosReportadosSeleccionados,
  invalidateCobrosListadoKpisCache,
  patchListadoKpisCacheDropPagoReportado,
  peekListadoKpisCache,
  peekListadoKpisCacheStale,
  getRecentlyHiddenPagoReportadoIds,
  getPagoReportadoComprobanteBlob,
  escanerInfopagosExtraerComprobante,
  updatePagoReportado,
  COBROS_ACTUALIZAR_AHORA_COOLDOWN_MS,
  COBROS_BUSCAR_REPEAT_COOLDOWN_MS,
  COBROS_LISTADO_KPIS_BACKGROUND_REFRESH_MS,
  COBROS_LISTADO_KPIS_CACHE_TTL_MS,
  COBROS_ESCANER_EXTRAER_REESCANEO_TIMEOUT_MS,
  COBROS_EXPORT_PEAK_HOUR_CARACAS,
  COBROS_EXPORT_PEAK_MAX_ROWS_HINT,
  descargarPagosReportadosExcelCorreccion,
  type PagoReportadoItem,
  type ListPagosReportadosResponse,
  type PagosReportadosKpis,
  type CambiarEstadoPagoResponse,
} from '../services/cobrosService'
import {
  buildFormDataEscanerComprobante,
  mergeCamposFormularioDesdeSugerenciaOcr,
  mensajeFalloExtraccionEscaner,
  esFechaMarcadorRevisionCobros,
  fechaPagoDesdeBloqueDcmeMercantil,
} from '../utils/escanerComprobanteInfopagos'
import { hoyYmdCaracas } from '../utils/fechaZona'
import { blobComprobanteAFileParaEscaneo } from '../utils/comprobanteImagenAuth'
import { normalizarComprobanteArchivoParaEscaneo } from '../utils/normalizarComprobanteArchivo'
import { FUENTE_TASA_DEFAULT } from '../constants/fuenteTasaCambio'

import { Button } from '../components/ui/button'

import { Input } from '../components/ui/input'

import { Card, CardContent, CardHeader, CardTitle } from '../components/ui/card'

import { Badge } from '../components/ui/badge'

import toast from 'react-hot-toast'

import {
  DuplicadoCarteraAlertaInline,
  badgeDuplicadoBancoListado,
  debeMostrarComparacionPrestamosEnListado,
  esDuplicadoEnCartera,
  esDuplicadoEntrePrestamosDistintos,
  esDuplicadoMismoPrestamo,
  tituloTooltipObservacionDuplicado,
  tituloTooltipSerialDuplicado,
} from '../components/cobros/DuplicadoPrestamosComparacion'

import { getErrorMessage } from '../types/errors'

/** Toast según envío real del correo de rechazo (API devuelve mensaje + flags). */
function toastAfterRechazoCobros(data: CambiarEstadoPagoResponse) {
  const msg = data.mensaje ?? 'Estado actualizado a rechazado.'
  if (data.rechazo_correo_enviado === true) {
    toast.success(msg)
  } else if (data.rechazo_correo_enviado === false) {
    const err = data.rechazo_correo_error
    toast.error(
      err ? `${msg} (${err.length > 160 ? `${err.slice(0, 160)}…` : err})` : msg
    )
  } else {
    toast(msg, { duration: 7000 })
  }
}

/** Atajo «Últimos N días» (fecha local). Cola por defecto: sin fechas = todo el backlog. */
const COBROS_REPORTADOS_FILTRO_FECHA_DIAS = 21

function cobrosFechaLocalYMD(d: Date): string {
  const y = d.getFullYear()
  const m = String(d.getMonth() + 1).padStart(2, '0')
  const day = String(d.getDate()).padStart(2, '0')
  return `${y}-${m}-${day}`
}

function cobrosFechaDesdeHaceNDias(n: number): string {
  const d = new Date()
  d.setDate(d.getDate() - n)
  return cobrosFechaLocalYMD(d)
}

/** Formatea un monto con separador de miles del locale es-VE; 2 decimales si es BS, 2 también para USD. */
function formatMontoMoneda(monto: number, moneda: string): string {
  const n = Number(monto)
  if (!Number.isFinite(n)) return `${monto} ${moneda}`
  return `${n.toLocaleString('es-VE', {
    minimumFractionDigits: 2,
    maximumFractionDigits: 2,
  })} ${moneda}`
}

/** Umbral alineado al backend (`MONTO_UMBRAL_REVISION_MANUAL`). */
const COBROS_MONTO_UMBRAL_REVISION_MANUAL = 600

/**
 * Motivos de cola manual (100% = Gemini true + cero obs + monto < 600 + no duplicado).
 * Evita mostrar "-" cuando la fila está en cola por Gemini, umbral o en_revision sin obs de reglas.
 */
function motivosColaManualReportado(row: PagoReportadoItem): string[] {
  const motivos: string[] = []
  const gem = String(row.gemini_coincide_exacto || '')
    .trim()
    .toLowerCase()
  const esBinance = esInstitucionBinance(row.institucion_financiera)
  if (!esBinance && gem !== 'true' && gem !== '1') {
    motivos.push(`Gemini no coincide exacto (${gem || 'vacío'})`)
  }
  const monto = Number(row.monto)
  if (esBinance) {
    if (montoRequiereRevisionManual(monto, row.institucion_financiera)) {
      motivos.push(
        `monto > ${MONTO_UMBRAL_REVISION_MANUAL_BINANCE}: revisión manual`
      )
    }
  } else if (
    Number.isFinite(monto) &&
    monto >= COBROS_MONTO_UMBRAL_REVISION_MANUAL
  ) {
    motivos.push(
      `monto ≥ ${COBROS_MONTO_UMBRAL_REVISION_MANUAL}: revisión manual`
    )
  }
  const avisoDuplicadoInline =
    debeMostrarComparacionPrestamosEnListado(row, isMercantilBank) ||
    esDuplicadoMismoPrestamo(row)
  if (esDuplicadoEnCartera(row) && !avisoDuplicadoInline) {
    motivos.push('DUPLICADO en cartera')
  }
  for (const part of String(row.observacion || '')
    .split('/')
    .map(p => p.trim())
    .filter(Boolean)) {
    if (avisoDuplicadoInline && /DUPLICADO/i.test(part)) continue
    if (!motivos.some(m => m.toUpperCase().includes(part.toUpperCase()))) {
      motivos.push(part)
    }
  }
  // en_revision con Gemini OK y sin obs: suele ser demote por auto-import / calidad
  // (motivo quedó en gemini_comentario, no en observación).
  if (
    motivos.length === 0 &&
    String(row.estado || '')
      .trim()
      .toLowerCase() === 'en_revision'
  ) {
    motivos.push('en_revision: requiere decisión manual')
  }
  return motivos
}

/**
 * fecha_pago llega como "YYYY-MM-DD" desde el API; `new Date(...)` aplicaría TZ y podría
 * mostrar el día anterior. Mostramos DD/MM/YYYY directamente sin convertir a Date.
 */
function formatFechaPago(value: string): string {
  const m = String(value || '').match(/^(\d{4})-(\d{2})-(\d{2})/)
  if (!m) return value || ''
  return `${m[3]}/${m[2]}/${m[1]}`
}

/**
 * Fechas cortas mostradas en la tabla. fecha_reporte normalmente viene como
 * datetime ISO con `T`/`Z` (TZ explícita) y `toLocaleDateString` es correcto.
 * Pero si el backend la serializa como "YYYY-MM-DD" puro, `new Date(...)` en
 * `America/Caracas` (UTC-4) la interpreta como medianoche UTC y la muestra un
 * día menos. Detectamos ese caso y mostramos DD/MM/YYYY directo, sin Date.
 */
function formatFechaCorta(value: string): string {
  const raw = String(value || '')
  if (!raw) return ''
  if (/^\d{4}-\d{2}-\d{2}$/.test(raw)) {
    return formatFechaPago(raw)
  }
  const d = new Date(raw)
  if (Number.isNaN(d.getTime())) return raw
  return d.toLocaleDateString()
}

const COMPROBANTE_FLOAT_MIN_W = 260
const COMPROBANTE_FLOAT_MIN_H = 180
const COMPROBANTE_FLOAT_DEFAULT_W = 460
const COMPROBANTE_FLOAT_DEFAULT_H = 560

function clampComprobanteFloat(n: number, lo: number, hi: number): number {
  return Math.min(hi, Math.max(lo, n))
}

/** Duplicado contra cartera (`pagos`): API puede mandar flags y/o IDs/Nº documento. */
function esDuplicadoCarteraRow(row: PagoReportadoItem): boolean {
  return esDuplicadoEnCartera(row)
}

/** Tabla préstamo cartera → préstamo destino solo si son préstamos distintos. */
function debeMostrarComparacionPrestamos(row: PagoReportadoItem): boolean {
  return debeMostrarComparacionPrestamosEnListado(row, isMercantilBank)
}

type ComprobanteResizeCorner = 'nw' | 'ne' | 'sw' | 'se'
type ComprobantePreviewState = {
  open: boolean
  pagoId: number | null
  blobUrl: string | null
  contentType: string | null
  loading: boolean
  rotDeg: number
}

/**
 * Cuerpo del visor de comprobante reutilizado por la vista docked (≥1024px) y
 * la ventana flotante (mobile / <1024px). Solo cambia la clase del iframe (el
 * docked usa altura completa del aside, el flotante usa el alto del modal),
 * por eso es un prop. El resto (loader, imagen con rotación, fallback) es
 * idéntico en ambos contextos y antes vivía duplicado en dos puntos del JSX.
 */
function ComprobantePreviewBody({
  preview,
  iframeClassName,
}: {
  preview: ComprobantePreviewState
  iframeClassName: string
}) {
  if (preview.loading) {
    return <Loader2 className="h-10 w-10 animate-spin text-slate-500" />
  }
  if (preview.blobUrl && preview.contentType?.startsWith('image/')) {
    return (
      <div
        className="inline-flex max-h-full max-w-full origin-center transition-transform duration-200"
        style={{ transform: `rotate(${preview.rotDeg}deg)` }}
      >
        <img
          src={preview.blobUrl}
          alt="Comprobante"
          className="max-h-full max-w-full object-contain"
        />
      </div>
    )
  }
  if (preview.blobUrl) {
    return (
      <iframe
        title={`Comprobante ${preview.pagoId ?? ''}`}
        src={preview.blobUrl}
        className={iframeClassName}
      />
    )
  }
  return (
    <div className="px-3 text-sm text-muted-foreground">
      No se pudo cargar el comprobante.
    </div>
  )
}

import {
  Loader2,
  FileText,
  Settings,
  Clock,
  Search,
  CheckCircle,
  XCircle,
  Trash2,
  AlertCircle,
  AlertTriangle,
  Edit,
  Mail,
  Eye,
  RotateCcw,
  RefreshCw,
  Download,
  X,
} from 'lucide-react'

import { PUBLIC_REPORTE_PAGO_PATH } from '../config/env'

import { cn } from '../utils'

import {
  Dialog,
  DialogContent,
  DialogHeader,
  DialogTitle,
  DialogDescription,
  DialogFooter,
} from '../components/ui/dialog'

import {
  Popover,
  PopoverContent,
  PopoverTrigger,
} from '../components/ui/popover'

const MENSAJE_RECHAZO_POR_DEFECTO = `Buenas tardes



















La imagen no se aprecia detalles, agradezco enviar una imagen sin recortar a cobranza@rapicreditca.com



















Gracias`

const ESTADO_CONFIG: Record<
  string,
  {
    label: string
    short: string
    variant: 'default' | 'secondary' | 'destructive' | 'outline'
    Icon: typeof Clock
  }
> = {
  pendiente: {
    label: 'Pendiente',
    short: 'Pend.',
    variant: 'secondary',
    Icon: Clock,
  },

  en_revision: {
    label: 'En revisión (manual)',
    short: 'Revisión',
    variant: 'outline',
    Icon: Search,
  },

  aprobado: {
    label: 'Aprobado',
    short: 'Aprobado',
    variant: 'default',
    Icon: CheckCircle,
  },

  importado: {
    label: 'Importado a Pagos',
    short: 'Import.',
    variant: 'default',
    Icon: CheckCircle,
  },

  rechazado: {
    label: 'Rechazado',
    short: 'Rechazado',
    variant: 'destructive',
    Icon: XCircle,
  },
}

const normalizeEstadoValue = (value: string) =>
  String(value ?? '')
    .normalize('NFD')

    .replace(/[\u0300-\u036f]/g, '')

    .trim()

    .replace(/\s+/g, '_')

    .toLowerCase()

const isMercantilBank = (value?: string | null) =>
  String(value ?? '')
    .trim()
    .toLowerCase()
    .includes('mercantil')

function puedeSeleccionarRow(row: PagoReportadoItem): boolean {
  return row.estado === 'pendiente' || row.estado === 'en_revision'
}

/**
 * Filas seleccionables para aprobación masiva.
 *
 * El backend rechaza con 409 cualquier aprobación cuyo `numero_operacion` ya
 * exista en la tabla `pagos` (ver routes.py `_rechazar_aprobacion_si_documento_ya_en_pagos`).
 * Si se permiten dentro del lote, suman ruido al contador "fail" y desperdician
 * peticiones HTTP. Excluimos de la selección esas filas. La acción individual
 * por fila (botón "Aprobar" en el selector de estado) sigue disponible para que
 * el operador pueda forzar el flujo caso a caso si lo decide.
 */
function puedeAprobarMasivoRow(row: PagoReportadoItem): boolean {
  if (!puedeSeleccionarRow(row)) return false
  if (esDuplicadoCarteraRow(row)) return false
  return true
}

/** Aprobación individual: Mercantil si duplicado en otro préstamo (§CD auto al aprobar). */
function puedeAprobarIndividualRow(row: PagoReportadoItem): boolean {
  if (row.estado !== 'pendiente' && row.estado !== 'en_revision') return false
  if (esDuplicadoCarteraRow(row)) {
    if (esDuplicadoMismoPrestamo(row)) return false
    return (
      isMercantilBank(row.institucion_financiera) &&
      esDuplicadoEntrePrestamosDistintos(row)
    )
  }
  return true
}

/** Cédula del listado → tipo + número para el escáner. */
function parseCedulaListadoReportado(
  cedulaDisplay: string
): { tipo: string; numero: string } | null {
  const raw = String(cedulaDisplay || '')
    .replace(/[^0-9A-Za-z]/g, '')
    .toUpperCase()
    .trim()
  if (raw.length < 7) return null
  const tipo = raw.charAt(0)
  const numero = raw.slice(1).replace(/\D/g, '')
  if (!['V', 'E', 'J', 'G'].includes(tipo) || numero.length < 6) return null
  return { tipo, numero }
}

function puedeReescanearMasivoRow(row: PagoReportadoItem): boolean {
  if (!puedeSeleccionarRow(row)) return false
  return Boolean(row.tiene_comprobante)
}

/** Anchos por defecto (px) para la tabla de pagos reportados; el usuario puede redimensionar. */
const COBROS_REPORTADOS_COL_WIDTHS_KEY =
  'rapicredit:cobrosPagosReportados:colWidthsV1'

const COBROS_REPORTADOS_COL_COUNT = 11

const COBROS_REPORTADOS_DEFAULT_COL_WIDTHS: readonly number[] = [
  44, 96, 168, 88, 110, 150, 110, 100, 320, 108, 132,
]

function readCobrosReportadosColWidths(): number[] {
  if (typeof window === 'undefined') {
    return [...COBROS_REPORTADOS_DEFAULT_COL_WIDTHS]
  }
  try {
    const raw = window.localStorage.getItem(COBROS_REPORTADOS_COL_WIDTHS_KEY)
    if (!raw) return [...COBROS_REPORTADOS_DEFAULT_COL_WIDTHS]
    const parsed = JSON.parse(raw) as unknown
    if (
      !Array.isArray(parsed) ||
      parsed.length !== COBROS_REPORTADOS_COL_COUNT
    ) {
      return [...COBROS_REPORTADOS_DEFAULT_COL_WIDTHS]
    }
    const nums = parsed.map(x => Number(x))
    if (!nums.every(n => Number.isFinite(n) && n >= 48 && n <= 640)) {
      return [...COBROS_REPORTADOS_DEFAULT_COL_WIDTHS]
    }
    return nums
  } catch {
    return [...COBROS_REPORTADOS_DEFAULT_COL_WIDTHS]
  }
}

const COBROS_REPORTADOS_TABLE_HEAD: ReadonlyArray<{
  label: string
  align: 'left' | 'right' | 'center'
}> = [
  { label: 'Sel.', align: 'center' },
  { label: 'Cédula', align: 'left' },
  { label: 'Banco', align: 'left' },
  { label: 'Monto', align: 'right' },
  { label: 'Fecha pago', align: 'left' },
  { label: 'Nº operación', align: 'left' },
  { label: 'Fecha reporte', align: 'left' },
  { label: 'Comprobante', align: 'center' },
  { label: 'Observación', align: 'left' },
  { label: 'Estado', align: 'left' },
  { label: 'Acciones', align: 'right' },
]

export default function CobrosPagosReportadosPage() {
  const navigate = useNavigate()
  const location = useLocation()
  const diagnosticoNoEmail = useMemo(() => {
    if (typeof window === 'undefined') return false
    const q = new URLSearchParams(window.location.search)
    return q.get('diag') === '1' || q.get('no_email') === '1'
  }, [])

  const queryClient = useQueryClient()

  const [page, setPage] = useState(1)

  const [estado, setEstado] = useState<string>('')

  // Sin fechas por defecto: la cola manual (en_revision/pendiente) incluye backlog
  // historico. El atajo «Últimos 21 días» acota si el operador lo pide.
  const [fechaDesde, setFechaDesde] = useState('')

  const [fechaHasta, setFechaHasta] = useState('')

  const [cedula, setCedula] = useState('')

  const [banco, setBanco] = useState('')

  const [observacion, setObservacion] = useState('')

  const [incluirExportados, setIncluirExportados] = useState(false)

  /**
   * Hidratacion sincrona desde el cache cliente al montar: si el operador acaba
   * de tratar un caso (aprobar/rechazar/eliminar) y vuelve al listado, el cache
   * fue parchado quirurgicamente con la fila removida y los KPIs decrementados.
   * Inicializar `data` y `kpis` con el snapshot cacheado evita el flash de spinner
   * full al re-montar. Si no hay cache, queda null y el useEffect dispara fetch.
   */
  const cachedListadoInicial = useMemo(
    () =>
      peekListadoKpisCache({
        page: 1,
        per_page: 20,
        estado: undefined,
        incluir_exportados: false,
        fecha_desde: undefined,
        fecha_hasta: undefined,
        cedula: undefined,
        banco: undefined,
        observacion: undefined,
      }),
    []
  )

  const [data, setData] = useState<ListPagosReportadosResponse | null>(
    () => cachedListadoInicial ?? null
  )

  const [loading, setLoading] = useState(cachedListadoInicial == null)

  /** Recarga con datos previos en pantalla (evita pantalla en blanco "Cargando..." durante listado-y-kpis lento). */
  const [refreshing, setRefreshing] = useState(false)

  const [changingEstadoId, setChangingEstadoId] = useState<number | null>(null)

  /** IDs seleccionados en la página actual para aprobación masiva (solo pendiente / en revisión). */
  const [selectedIds, setSelectedIds] = useState<number[]>([])

  const [bulkApproving, setBulkApproving] = useState(false)
  /** Progreso de aprobación masiva: {actual, total, ok, fail}; null cuando no hay lote en curso. */
  const [bulkProgress, setBulkProgress] = useState<{
    actual: number
    total: number
    ok: number
    fail: number
  } | null>(null)
  const bulkCancelRef = useRef(false)

  const [exportingExcel, setExportingExcel] = useState(false)

  const [bulkRescanning, setBulkRescanning] = useState(false)
  const [bulkRescanProgress, setBulkRescanProgress] = useState<{
    actual: number
    total: number
    ok: number
    fail: number
  } | null>(null)
  const bulkRescanCancelRef = useRef(false)
  const [bulkDeleting, setBulkDeleting] = useState(false)

  const headerCheckboxRef = useRef<HTMLInputElement>(null)

  const [viewingComprobanteId, setViewingComprobanteId] = useState<
    number | null
  >(null)
  const comprobanteAbortRef = useRef<AbortController | null>(null)
  const [previewComprobante, setPreviewComprobante] =
    useState<ComprobantePreviewState>({
      open: false,
      pagoId: null,
      blobUrl: null,
      contentType: null,
      loading: false,
      rotDeg: 0,
    })
  const [previewFloatLeft, setPreviewFloatLeft] = useState(0)
  const [previewFloatTop, setPreviewFloatTop] = useState(0)
  const [previewFloatW, setPreviewFloatW] = useState(
    COMPROBANTE_FLOAT_DEFAULT_W
  )
  const [previewFloatH, setPreviewFloatH] = useState(
    COMPROBANTE_FLOAT_DEFAULT_H
  )
  const previewFloatInitRef = useRef(false)
  const previewFloatLRef = useRef(0)
  const previewFloatTRef = useRef(0)
  const previewFloatWRef = useRef(COMPROBANTE_FLOAT_DEFAULT_W)
  const previewFloatHRef = useRef(COMPROBANTE_FLOAT_DEFAULT_H)
  const previewInteractRef = useRef<
    | {
        kind: 'drag'
        pointerId: number
        startX: number
        startY: number
        originL: number
        originT: number
      }
    | {
        kind: 'resize'
        pointerId: number
        corner: ComprobanteResizeCorner
        startX: number
        startY: number
        originL: number
        originT: number
        originW: number
        originH: number
      }
    | null
  >(null)

  const [deletingId, setDeletingId] = useState<number | null>(null)

  const [rechazarModal, setRechazarModal] = useState<{
    open: boolean
    row: PagoReportadoItem | null
  }>({ open: false, row: null })

  const [motivoRechazo, setMotivoRechazo] = useState('')

  const [kpis, setKpis] = useState<PagosReportadosKpis | null>(
    () => cachedListadoInicial?.kpis ?? null
  )

  const [ultimaCargaMs, setUltimaCargaMs] = useState<number | null>(null)

  /**
   * Tick para forzar re-evaluacion de `itemsTabla` cuando se agrega un id al set
   * de "ocultos recientemente" (aprobado / rechazado / eliminado): el Map global
   * de la capa de servicio no es reactivo, asi que cada mutacion bumpea este
   * contador para que el `useMemo` lo incluya en sus deps.
   */
  const [hiddenIdsTick, setHiddenIdsTick] = useState(0)
  const bumpHiddenIdsTick = useCallback(() => {
    setHiddenIdsTick(t => (t + 1) % 1_000_000)
  }, [])
  const loadSeqRef = useRef(0)
  const skipListadoEffectOnceRef = useRef(false)
  const postMutationSyncTimerRef = useRef<number | null>(null)
  const dataRef = useRef<ListPagosReportadosResponse | null>(null)
  dataRef.current = data

  /** Filtros vigentes para el API: se leen desde ref para que `fetchListado` sea estable y no dispare GET en cada tecla (cédula/institución/fechas hasta «Buscar» o atajo de fechas). */
  const listadoParamsRef = useRef({
    page,
    estado,
    fechaDesde,
    fechaHasta,
    cedula,
    banco,
    observacion,
    incluirExportados,
  })
  listadoParamsRef.current = {
    page,
    estado,
    fechaDesde,
    fechaHasta,
    cedula,
    banco,
    observacion,
    incluirExportados,
  }

  const lastManualFreshAtRef = useRef(0)
  const lastBuscarKeyRef = useRef('')
  const lastBuscarAtRef = useRef(0)

  const buildFilterKey = useCallback(
    (overrides?: {
      cedula?: string
      banco?: string
      observacion?: string
      fechaDesde?: string
      fechaHasta?: string
    }) => {
      const lp = listadoParamsRef.current
      return JSON.stringify({
        fd: overrides?.fechaDesde ?? lp.fechaDesde ?? '',
        fh: overrides?.fechaHasta ?? lp.fechaHasta ?? '',
        c: (overrides?.cedula ?? lp.cedula ?? '').trim(),
        b: (overrides?.banco ?? lp.banco ?? '').trim(),
        o: (overrides?.observacion ?? lp.observacion ?? '').trim(),
      })
    },
    []
  )

  const [colWidths, setColWidths] = useState<number[]>(
    readCobrosReportadosColWidths
  )

  /** En ≥1024px el comprobante se acopla a la izquierda y el listado a la derecha (sin ventana flotante). */
  const [lgViewport, setLgViewport] = useState(false)

  useEffect(() => {
    if (typeof window === 'undefined') return
    const mq = window.matchMedia('(min-width: 1024px)')
    const apply = () => setLgViewport(mq.matches)
    apply()
    mq.addEventListener('change', apply)
    return () => mq.removeEventListener('change', apply)
  }, [])

  const dockComprobante = previewComprobante.open && lgViewport

  useEffect(() => {
    try {
      window.localStorage.setItem(
        COBROS_REPORTADOS_COL_WIDTHS_KEY,
        JSON.stringify(colWidths)
      )
    } catch {
      /* ignore quota / private mode */
    }
  }, [colWidths])

  const handleColResizeStart = useCallback(
    (colIndex: number, e: React.MouseEvent) => {
      e.preventDefault()
      e.stopPropagation()
      const startX = e.clientX
      const startW = colWidths[colIndex] ?? 96
      const onMove = (ev: MouseEvent) => {
        const next = Math.max(
          48,
          Math.min(640, Math.round(startW + (ev.clientX - startX)))
        )
        setColWidths(prev => {
          if (prev[colIndex] === next) return prev
          const copy = [...prev]
          copy[colIndex] = next
          return copy
        })
      }
      const onUp = () => {
        document.body.style.cursor = ''
        document.body.style.userSelect = ''
        window.removeEventListener('mousemove', onMove)
        window.removeEventListener('mouseup', onUp)
      }
      document.body.style.cursor = 'col-resize'
      document.body.style.userSelect = 'none'
      window.addEventListener('mousemove', onMove)
      window.addEventListener('mouseup', onUp)
    },
    [colWidths]
  )

  const resetColWidths = useCallback(() => {
    try {
      window.localStorage.removeItem(COBROS_REPORTADOS_COL_WIDTHS_KEY)
    } catch {
      /* ignore */
    }
    setColWidths([...COBROS_REPORTADOS_DEFAULT_COL_WIDTHS])
  }, [])

  const fetchListado = useCallback(
    async (opts?: {
      bypassCache?: boolean
      /** GET al servidor sin `fresh`, ignorando solo la caché del navegador (Redis backend). */
      revalidate?: boolean
      silent?: boolean
      page?: number
      estado?: string
    }) => {
      const lp = listadoParamsRef.current
      const startedAt = performance.now()
      const requestSeq = ++loadSeqRef.current
      const pageToFetch = opts?.page != null ? opts.page : lp.page
      const estadoToFetch =
        opts?.estado !== undefined ? opts.estado : lp.estado || undefined

      const filterParams = {
        fecha_desde: lp.fechaDesde || undefined,
        fecha_hasta: lp.fechaHasta || undefined,
        cedula: lp.cedula.trim() || undefined,
        banco: lp.banco.trim() || undefined,
        observacion: lp.observacion.trim() || undefined,
      }
      const queryParams = {
        page: pageToFetch,
        per_page: 20,
        estado: estadoToFetch || undefined,
        incluir_exportados: lp.incluirExportados,
        ...filterParams,
      }

      // Politica de cache: si hay cache cliente VIVO (TTL 15 min) y no se forzo
      // `bypassCache`, hidratamos data/kpis SINCRONO. El operador que vuelve al
      // listado tras tratar un caso ve la pantalla principal AL INSTANTE (sin
      // spinner full ni round trip al backend) con los KPIs ya alineados por el
      // parche quirurgico aplicado al cache durante la mutacion. Como
      // `listPagosReportadosConKpis` tambien lee ese cache, no se dispara fetch
      // de red duplicado: simplemente reusamos los datos antes del await.
      const cached =
        !opts?.bypassCache && !opts?.revalidate
          ? peekListadoKpisCache(queryParams)
          : null
      if (cached) {
        setData(cached)
        setKpis(cached.kpis)
        setLoading(false)
        setRefreshing(false)
        setUltimaCargaMs(Math.round(performance.now() - startedAt))
        return
      }

      const staleSnapshot =
        !opts?.bypassCache && !opts?.revalidate
          ? peekListadoKpisCacheStale(queryParams)
          : null
      if (staleSnapshot && dataRef.current === null) {
        setData(staleSnapshot)
        setKpis(staleSnapshot.kpis)
        setLoading(false)
      }

      const initialLoad = dataRef.current === null && staleSnapshot === null
      const silent = Boolean(opts?.silent) && dataRef.current !== null
      setLoading(initialLoad)
      // Sin overlay "Actualizando listado…" en refrescos silenciosos (p. ej. tras aprobar o intervalo automático).
      setRefreshing(!initialLoad && !silent)

      try {
        const res = await listPagosReportadosConKpis(queryParams, {
          bypassCache: opts?.bypassCache,
          skipClientCache: opts?.revalidate,
        })
        if (requestSeq !== loadSeqRef.current) return

        setData(res)

        setKpis(res.kpis)
        setUltimaCargaMs(Math.round(performance.now() - startedAt))
      } catch (e: any) {
        toast.error(e?.message || 'Error al cargar.')
      } finally {
        if (requestSeq === loadSeqRef.current) {
          setLoading(false)
          setRefreshing(false)
        }
      }
    },
    []
  )

  const handleActualizarAhora = useCallback(() => {
    const now = Date.now()
    const elapsed = now - lastManualFreshAtRef.current
    if (
      lastManualFreshAtRef.current > 0 &&
      elapsed < COBROS_ACTUALIZAR_AHORA_COOLDOWN_MS
    ) {
      const sec = Math.ceil(
        (COBROS_ACTUALIZAR_AHORA_COOLDOWN_MS - elapsed) / 1000
      )
      toast(
        `Espere ${sec} s antes de forzar otro recálculo completo (protege la BD con varios operadores).`,
        { duration: 5000 }
      )
      return
    }
    lastManualFreshAtRef.current = now
    invalidateCobrosListadoKpisCache()
    void fetchListado({
      bypassCache: true,
      silent: false,
    })
  }, [fetchListado])

  /** Disparado por el botón Buscar y por Enter en cédula/institución/fechas. */
  const handleBuscar = useCallback(() => {
    const filterKey = buildFilterKey()
    const now = Date.now()
    const heavy =
      Boolean(cedula.trim()) ||
      Boolean(banco.trim()) ||
      Boolean(observacion.trim())
    if (
      filterKey === lastBuscarKeyRef.current &&
      now - lastBuscarAtRef.current < COBROS_BUSCAR_REPEAT_COOLDOWN_MS
    ) {
      toast(
        heavy
          ? 'Mismos filtros hace un momento. Use «Actualizar ahora» solo si necesita forzar servidor.'
          : 'Mismos filtros. El listado se refresca solo cada ~90 s en esta pestaña.',
        { duration: 5000 }
      )
      return
    }
    if (filterKey === lastBuscarKeyRef.current) {
      void fetchListado({ revalidate: true, silent: true, page: 1 })
      lastBuscarAtRef.current = now
      setPage(1)
      return
    }
    lastBuscarKeyRef.current = filterKey
    lastBuscarAtRef.current = now
    setPage(1)
    invalidateCobrosListadoKpisCache()
    void fetchListado({
      bypassCache: heavy,
      revalidate: !heavy,
      page: 1,
    })
  }, [buildFilterKey, banco, cedula, fetchListado, observacion])

  /** Carga al montar, al «Buscar», al cambiar página/estado/exportados y al mismo ritmo que el TTL de caché (no en cada tecla de cédula/fechas). */
  useEffect(() => {
    const skipOnce = Boolean(
      (location.state as { skipListadoFetchOnce?: boolean } | null)
        ?.skipListadoFetchOnce
    )
    if (skipOnce) {
      skipListadoEffectOnceRef.current = true
      navigate(
        { pathname: location.pathname, search: location.search },
        { replace: true, state: null }
      )
    }
  }, [location.pathname, location.search, location.state, navigate])

  useEffect(() => {
    if (skipListadoEffectOnceRef.current) {
      skipListadoEffectOnceRef.current = false
      return
    }
    void fetchListado()
  }, [fetchListado, page, estado, incluirExportados])

  useEffect(() => {
    setSelectedIds([])
  }, [
    page,
    estado,
    fechaDesde,
    fechaHasta,
    cedula,
    banco,
    observacion,
    incluirExportados,
  ])

  /**
   * Refresco suave cada ~90 s: pide listado sin `fresh` (Redis backend) y sin
   * bloquear en caché del navegador si expiró el TTL cliente.
   */
  useEffect(() => {
    const tick = () => {
      if (
        typeof document !== 'undefined' &&
        document.visibilityState !== 'visible'
      ) {
        return
      }
      const lp = listadoParamsRef.current
      if (
        lp.cedula.trim() ||
        lp.banco.trim() ||
        lp.observacion.trim()
      ) {
        return
      }
      void fetchListado({ silent: true, revalidate: true })
    }
    const id = window.setInterval(
      tick,
      COBROS_LISTADO_KPIS_BACKGROUND_REFRESH_MS
    )
    return () => window.clearInterval(id)
  }, [fetchListado])

  useLayoutEffect(() => {
    previewFloatLRef.current = previewFloatLeft
    previewFloatTRef.current = previewFloatTop
    previewFloatWRef.current = previewFloatW
    previewFloatHRef.current = previewFloatH
  }, [previewFloatLeft, previewFloatTop, previewFloatW, previewFloatH])

  useEffect(() => {
    if (!previewComprobante.open) {
      previewFloatInitRef.current = false
      return
    }
    if (lgViewport) {
      previewFloatInitRef.current = false
      return
    }
    if (previewFloatInitRef.current) return
    const vw = window.innerWidth
    const vh = window.innerHeight
    const w = clampComprobanteFloat(
      COMPROBANTE_FLOAT_DEFAULT_W,
      COMPROBANTE_FLOAT_MIN_W,
      vw - 20
    )
    const h = clampComprobanteFloat(
      COMPROBANTE_FLOAT_DEFAULT_H,
      COMPROBANTE_FLOAT_MIN_H,
      vh - 24
    )
    setPreviewFloatW(w)
    setPreviewFloatH(h)
    setPreviewFloatLeft(clampComprobanteFloat(vw - w - 12, 8, vw - w - 8))
    setPreviewFloatTop(clampComprobanteFloat((vh - h) / 2, 8, vh - h - 8))
    previewFloatInitRef.current = true
  }, [previewComprobante.open, lgViewport])

  useEffect(() => {
    return () => {
      if (previewComprobante.blobUrl)
        URL.revokeObjectURL(previewComprobante.blobUrl)
    }
  }, [previewComprobante.blobUrl])

  useEffect(() => {
    return () => {
      if (comprobanteAbortRef.current) {
        comprobanteAbortRef.current.abort()
        comprobanteAbortRef.current = null
      }
      bulkCancelRef.current = true
    }
  }, [])

  const closeComprobantePreview = useCallback(() => {
    if (comprobanteAbortRef.current) {
      comprobanteAbortRef.current.abort()
      comprobanteAbortRef.current = null
    }
    setPreviewComprobante(prev => {
      if (prev.blobUrl) URL.revokeObjectURL(prev.blobUrl)
      return {
        open: false,
        pagoId: null,
        blobUrl: null,
        contentType: null,
        loading: false,
        rotDeg: 0,
      }
    })
    setViewingComprobanteId(null)
    // Si el usuario cierra a media interacción de drag/resize, anulamos el ref para que
    // pointermove/up no actúen sobre la ventana ya cerrada.
    previewInteractRef.current = null
  }, [])

  const attachPreviewPointerListeners = useCallback(() => {
    const onMove = (e: PointerEvent) => {
      const s = previewInteractRef.current
      if (!s || e.pointerId !== s.pointerId) return
      const dx = e.clientX - s.startX
      const dy = e.clientY - s.startY
      const vw = window.innerWidth
      const vh = window.innerHeight
      if (s.kind === 'drag') {
        const w = previewFloatWRef.current
        const h = previewFloatHRef.current
        setPreviewFloatLeft(
          clampComprobanteFloat(s.originL + dx, 8 - w + 64, vw - 64)
        )
        setPreviewFloatTop(clampComprobanteFloat(s.originT + dy, 8, vh - h - 8))
        return
      }
      const right = s.originL + s.originW
      const bottom = s.originT + s.originH
      if (s.corner === 'se') {
        setPreviewFloatW(
          clampComprobanteFloat(
            s.originW + dx,
            COMPROBANTE_FLOAT_MIN_W,
            vw - s.originL - 8
          )
        )
        setPreviewFloatH(
          clampComprobanteFloat(
            s.originH + dy,
            COMPROBANTE_FLOAT_MIN_H,
            vh - s.originT - 8
          )
        )
      } else if (s.corner === 'ne') {
        const nextW = clampComprobanteFloat(
          s.originW + dx,
          COMPROBANTE_FLOAT_MIN_W,
          vw - s.originL - 8
        )
        const nextTop = clampComprobanteFloat(
          s.originT + dy,
          8,
          bottom - COMPROBANTE_FLOAT_MIN_H
        )
        setPreviewFloatW(nextW)
        setPreviewFloatTop(nextTop)
        setPreviewFloatH(bottom - nextTop)
      } else if (s.corner === 'sw') {
        const nextLeft = clampComprobanteFloat(
          s.originL + dx,
          8,
          right - COMPROBANTE_FLOAT_MIN_W
        )
        setPreviewFloatLeft(nextLeft)
        setPreviewFloatW(right - nextLeft)
        setPreviewFloatH(
          clampComprobanteFloat(
            s.originH + dy,
            COMPROBANTE_FLOAT_MIN_H,
            vh - s.originT - 8
          )
        )
      } else {
        const nextLeft = clampComprobanteFloat(
          s.originL + dx,
          8,
          right - COMPROBANTE_FLOAT_MIN_W
        )
        const nextTop = clampComprobanteFloat(
          s.originT + dy,
          8,
          bottom - COMPROBANTE_FLOAT_MIN_H
        )
        setPreviewFloatLeft(nextLeft)
        setPreviewFloatTop(nextTop)
        setPreviewFloatW(right - nextLeft)
        setPreviewFloatH(bottom - nextTop)
      }
    }
    const onUp = (e: PointerEvent) => {
      const s = previewInteractRef.current
      if (!s || e.pointerId !== s.pointerId) return
      previewInteractRef.current = null
      window.removeEventListener('pointermove', onMove)
      window.removeEventListener('pointerup', onUp)
      window.removeEventListener('pointercancel', onUp)
    }
    window.addEventListener('pointermove', onMove)
    window.addEventListener('pointerup', onUp)
    window.addEventListener('pointercancel', onUp)
  }, [])

  const beginPreviewDrag = useCallback(
    (e: React.PointerEvent) => {
      if (e.button !== 0) return
      e.preventDefault()
      previewInteractRef.current = {
        kind: 'drag',
        pointerId: e.pointerId,
        startX: e.clientX,
        startY: e.clientY,
        originL: previewFloatLRef.current,
        originT: previewFloatTRef.current,
      }
      attachPreviewPointerListeners()
    },
    [attachPreviewPointerListeners]
  )

  const beginPreviewResize = useCallback(
    (corner: ComprobanteResizeCorner) => (e: React.PointerEvent) => {
      if (e.button !== 0) return
      e.preventDefault()
      previewInteractRef.current = {
        kind: 'resize',
        pointerId: e.pointerId,
        corner,
        startX: e.clientX,
        startY: e.clientY,
        originL: previewFloatLRef.current,
        originT: previewFloatTRef.current,
        originW: previewFloatWRef.current,
        originH: previewFloatHRef.current,
      }
      attachPreviewPointerListeners()
    },
    [attachPreviewPointerListeners]
  )

  const handleKpiClick = (estadoKey: string) => {
    setEstado(estadoKey)
    setPage(1)
    skipListadoEffectOnceRef.current = true
    void fetchListado({
      page: 1,
      estado: estadoKey,
    })
  }

  const schedulePostMutationSync = useCallback(() => {
    if (postMutationSyncTimerRef.current != null) {
      window.clearTimeout(postMutationSyncTimerRef.current)
    }
    postMutationSyncTimerRef.current = window.setTimeout(() => {
      postMutationSyncTimerRef.current = null
      if (
        typeof document !== 'undefined' &&
        document.visibilityState !== 'visible'
      ) {
        return
      }
      // bypassCache: el listado-y-kpis tiene caché en cliente; sin esto el refetch
      // puede devolver la página anterior y reinsertar filas ya aprobadas/rechazadas/eliminadas.
      void fetchListado({ bypassCache: true, silent: true })
    }, 1800)
  }, [fetchListado])

  const handleCambiarEstado = async (
    id: number,
    nuevoEstado: string,
    motivo?: string
  ) => {
    if (diagnosticoNoEmail && nuevoEstado === 'rechazado') {
      toast.error(
        'Modo diagnóstico activo: rechazo bloqueado para evitar envío de correo.'
      )
      return
    }
    setChangingEstadoId(id)

    try {
      const estadoAnteriorEnLista =
        data?.items.find(r => r.id === id)?.estado ?? ''
      const resp = await cambiarEstadoPago(id, nuevoEstado, motivo)

      if (nuevoEstado === 'rechazado') {
        toastAfterRechazoCobros(resp)
      } else {
        toast.success(resp.mensaje || 'Estado actualizado.')
      }

      // Al aprobar: el backend crea el pago en pagos, lo concilia y aplica a cuotas en cascada.
      // Invalidar queries para que prestamos, cuotas y notificaciones de mora se actualicen.
      if (nuevoEstado === 'aprobado') {
        queryClient.invalidateQueries({ queryKey: ['pagos'] })
        queryClient.invalidateQueries({ queryKey: ['cuotas-prestamo'] })
        queryClient.invalidateQueries({ queryKey: ['prestamos'] })
        void invalidateListasNotificacionesMora(queryClient)
      }

      // Parche quirurgico al cache cliente: una sola fila cambio de estado.
      // Decrementa kpis[estadoAnterior] y filtra el id de los items cacheados, sin
      // borrar todo el cache (que forzaria refetch full al volver a esta pagina).
      patchListadoKpisCacheDropPagoReportado(id, estadoAnteriorEnLista)
      // Bumpear tick: cambiarEstadoPago marca el id como oculto reciente cuando
      // pasa a aprobado/rechazado/importado; el useMemo de `itemsTabla` necesita
      // este bump para re-evaluar y filtrar la fila al instante.
      bumpHiddenIdsTick()

      // Quitar la fila al instante si ya no pertenece al filtro actual.
      // Vista por defecto ("") muestra solo por gestionar: pendiente/en_revision.
      const quedaEnVistaActual =
        estado === ''
          ? nuevoEstado === 'pendiente' || nuevoEstado === 'en_revision'
          : nuevoEstado === estado

      if (!quedaEnVistaActual) {
        setData(prev => {
          if (!prev) return prev

          return {
            ...prev,
            items: prev.items.filter(r => r.id !== id),
            total: Math.max(0, prev.total - 1),
          }
        })
      }
      setKpis(prev => {
        if (!prev) return prev
        const from = String(
          estadoAnteriorEnLista || ''
        ).trim() as keyof PagosReportadosKpis
        const to = String(nuevoEstado || '').trim() as keyof PagosReportadosKpis
        const next: PagosReportadosKpis = { ...prev }
        if (from in next && typeof next[from] === 'number') {
          ;(next[from] as number) = Math.max(0, Number(next[from]) - 1)
        }
        if (to in next && typeof next[to] === 'number') {
          ;(next[to] as number) = Number(next[to]) + 1
        }
        return next
      })
      schedulePostMutationSync()

      if (nuevoEstado === 'rechazado') {
        setRechazarModal({ open: false, row: null })

        setMotivoRechazo('')
      }
    } catch (e: any) {
      const detail =
        e?.response?.data?.detail ||
        e?.response?.data?.message ||
        e?.message ||
        'Error al actualizar.'
      toast.error(detail)
    } finally {
      setChangingEstadoId(null)
    }
  }

  const handleAbrirModalRechazo = (row: PagoReportadoItem) => {
    setMotivoRechazo(MENSAJE_RECHAZO_POR_DEFECTO)

    const rowToOpen = { ...row }

    setTimeout(() => setRechazarModal({ open: true, row: rowToOpen }), 0)
  }

  const handleConfirmarRechazo = () => {
    if (!rechazarModal.row || !motivoRechazo.trim()) {
      toast.error('El motivo de rechazo es obligatorio.')

      return
    }

    handleCambiarEstado(rechazarModal.row.id, 'rechazado', motivoRechazo.trim())
  }

  const handleEliminar = async (id: number, ref: string) => {
    const refLabel = (ref || '').trim() || '#' + String(id)
    if (
      !window.confirm(
        'Eliminar el pago reportado ' +
          refLabel +
          '? Esta acción no se puede deshacer.'
      )
    )
      return

    setDeletingId(id)

    try {
      const res = await eliminarPagoReportado(id)
      if (res && res.ok === false) {
        toast.error(res.mensaje || 'No se pudo eliminar.')
        return
      }
      // Si el visor de comprobante esta abierto justamente con este id, cerrarlo:
      // el blob ya cargado puede quedar visible pero un refetch o cualquier
      // efecto colateral pediria /comprobante para el id eliminado y devolveria
      // 404 con detail "Pago reportado no encontrado." (toast indeseado).
      setPreviewComprobante(prev => {
        if (prev.pagoId !== id) return prev
        if (comprobanteAbortRef.current) {
          comprobanteAbortRef.current.abort()
          comprobanteAbortRef.current = null
        }
        if (prev.blobUrl) URL.revokeObjectURL(prev.blobUrl)
        return {
          open: false,
          pagoId: null,
          blobUrl: null,
          contentType: null,
          loading: false,
          rotDeg: 0,
        }
      })
      // Quitar la fila al instante aunque el refresh posterior falle (p. ej. 502 temporal).
      setData(prev => {
        if (!prev) return prev
        const nextItems = prev.items.filter(r => r.id !== id)
        if (nextItems.length === prev.items.length) return prev
        return {
          ...prev,
          items: nextItems,
          total: Math.max(0, prev.total - 1),
        }
      })
      setSelectedIds(prev => prev.filter(x => x !== id))
      setKpis(prev => {
        if (!prev) return prev
        const anterior =
          (data?.items ?? []).find(r => r.id === id)?.estado ?? ''
        const from = String(anterior || '').trim() as keyof PagosReportadosKpis
        const next: PagosReportadosKpis = {
          ...prev,
          total: Math.max(0, Number(prev.total || 0) - 1),
        }
        if (from in next && typeof next[from] === 'number') {
          ;(next[from] as number) = Math.max(0, Number(next[from]) - 1)
        }
        return next
      })
      toast.success(res?.mensaje || 'Pago reportado eliminado.')
      // Parche quirurgico al cache cliente: en lugar de borrar todo, decrementa
      // counters y filtra el id de las entries vivas. Asi al volver a la pagina,
      // los KPIs ya estan alineados sin spinner ni round trip al backend.
      const estadoPrevio =
        (data?.items ?? []).find(r => r.id === id)?.estado ?? ''
      patchListadoKpisCacheDropPagoReportado(id, estadoPrevio)
      // eliminarPagoReportado() ya marca el id como oculto reciente; bumpear el
      // tick para que el useMemo del listado lo filtre al instante en cualquier
      // pagina/filtro abierta (no solo la actual con optimistic ya aplicado).
      bumpHiddenIdsTick()
      // Sin refetch en background: el parche optimista + cache cliente ya alinean
      // la fila y los KPIs; un sync tardío reemplazaba toda la tabla ("actualizando").
    } catch (e: unknown) {
      const errAny = e as { silent?: boolean }
      if (errAny?.silent) return
      const detail = (e as { response?: { data?: { detail?: string } } })
        ?.response?.data?.detail
      toast.error(
        typeof detail === 'string'
          ? detail
          : getErrorMessage(e) || 'Error al eliminar.'
      )
    } finally {
      setDeletingId(null)
    }
  }

  const handleVerComprobante = async (id: number) => {
    // Si había una carga en curso para otra fila/comprobante, cancelarla antes de pedir la nueva.
    if (comprobanteAbortRef.current) {
      comprobanteAbortRef.current.abort()
    }
    const controller = new AbortController()
    comprobanteAbortRef.current = controller

    setViewingComprobanteId(id)
    setPreviewComprobante(prev => {
      if (prev.blobUrl) URL.revokeObjectURL(prev.blobUrl)
      return {
        open: true,
        pagoId: id,
        blobUrl: null,
        contentType: null,
        loading: true,
        rotDeg: 0,
      }
    })

    try {
      const data = await getPagoReportadoComprobanteBlob(id, {
        signal: controller.signal,
      })
      // Si entre tanto se canceló o se abrió otro, no aplicar el resultado.
      if (controller.signal.aborted) {
        return
      }
      const blobUrl = URL.createObjectURL(data)
      setPreviewComprobante({
        open: true,
        pagoId: id,
        blobUrl,
        contentType: data.type || null,
        loading: false,
        rotDeg: 0,
      })
    } catch (e: any) {
      // Cancelación del usuario al cerrar/abrir otro: silenciar.
      const name = (e as { name?: string; code?: string })?.name || ''
      const code = (e as { code?: string })?.code || ''
      if (
        controller.signal.aborted ||
        name === 'AbortError' ||
        name === 'CanceledError' ||
        code === 'ERR_CANCELED'
      ) {
        return
      }
      // Silenciar: si el pago se acaba de eliminar/aprobar/rechazar en este tab,
      // `getPagoReportadoComprobanteBlob` lanza error marcado `silent: true`
      // para no superponer "Pago reportado no encontrado." al toast de exito.
      if (!e?.silent) {
        toast.error(e?.message || 'No se pudo abrir el comprobante.')
      }
      setPreviewComprobante(prev => ({ ...prev, loading: false, open: false }))
    } finally {
      if (comprobanteAbortRef.current === controller) {
        comprobanteAbortRef.current = null
      }
      setViewingComprobanteId(prev => (prev === id ? null : prev))
    }
  }

  const itemsTabla = React.useMemo(() => {
    let base = [...(data?.items ?? [])]
    if (!base.length) return base

    // Cola manual = sólo lo que requiere revisión humana (pendiente + en revisión).
    // En el filtro por defecto («Por gestionar») nunca mostramos aprobados ni
    // importados ni rechazados aunque el backend los devuelva por compatibilidad.
    if (!estado) {
      base = base.filter(
        row => row.estado === 'pendiente' || row.estado === 'en_revision'
      )
      if (!base.length) return base
    }

    // Filtrar IDs marcados como ocultos recientemente (deleted/aprobado/rechazado en
    // los ultimos ~60s). Permite que la fila desaparezca AL INSTANTE tras la
    // mutacion aunque el siguiente refetch aun devuelva la fila por cache
    // backend / Redis fuera de banda. `hiddenIdsTick` esta en deps para
    // reactivamente recalcular cuando el set cambia desde un handler de mutacion.
    const hiddenIds = getRecentlyHiddenPagoReportadoIds()
    if (hiddenIds.size > 0) {
      base = base.filter(row => !hiddenIds.has(row.id))
      if (!base.length) return base
    }

    const normalizarCedula = (value: string) =>
      String(value ?? '')
        .replace(/[^0-9A-Za-z]/g, '')
        .toUpperCase()
        .trim()

    // Cola operativa: primero la entrada más vieja.
    // Pre-decoramos cada fila con `_ts` y `_ck` para que el comparador no instancie
    // `Date` ni normalice cédulas O(n log n) veces durante el sort.
    type DecoratedRow = {
      row: PagoReportadoItem
      ts: number
      ck: string
    }
    const decorated: DecoratedRow[] = base.map(row => {
      const t = new Date(row.fecha_reporte).getTime()
      return {
        row,
        ts: Number.isFinite(t) ? t : 0,
        ck: normalizarCedula(row.cedula_display),
      }
    })
    decorated.sort((a, b) => {
      if (a.ts !== b.ts) return a.ts - b.ts
      const cmp = a.ck.localeCompare(b.ck, 'es', {
        numeric: true,
        sensitivity: 'base',
      })
      if (cmp !== 0) return cmp
      return Number(a.row.id) - Number(b.row.id)
    })

    return decorated.map(d => d.row)
  }, [data?.items, estado, hiddenIdsTick])

  const porGestionarKpi = useMemo(() => {
    if (!kpis) return 0
    return Number(kpis.pendiente ?? 0) + Number(kpis.en_revision ?? 0)
  }, [kpis])

  const enRevisionKpi = useMemo(() => {
    if (!kpis) return 0
    return Number(kpis.en_revision ?? 0)
  }, [kpis])

  const seleccionablesEnPagina = useMemo(
    () => itemsTabla.filter(puedeSeleccionarRow).map(r => r.id),
    [itemsTabla]
  )

  const allSeleccionadosEnPagina = useMemo(
    () =>
      seleccionablesEnPagina.length > 0 &&
      seleccionablesEnPagina.every(id => selectedIds.includes(id)),
    [seleccionablesEnPagina, selectedIds]
  )

  useEffect(() => {
    const el = headerCheckboxRef.current
    if (!el) return
    const algunos =
      seleccionablesEnPagina.some(id => selectedIds.includes(id)) &&
      !allSeleccionadosEnPagina
    el.indeterminate = algunos
  }, [seleccionablesEnPagina, selectedIds, allSeleccionadosEnPagina])

  const toggleSeleccionarTodosPagina = useCallback(() => {
    setSelectedIds(prev => {
      const next = new Set(prev)
      const todosMarcados =
        seleccionablesEnPagina.length > 0 &&
        seleccionablesEnPagina.every(id => next.has(id))
      if (todosMarcados) {
        seleccionablesEnPagina.forEach(id => next.delete(id))
      } else {
        seleccionablesEnPagina.forEach(id => next.add(id))
      }
      return Array.from(next)
    })
  }, [seleccionablesEnPagina])

  const toggleRowSelected = useCallback((id: number, checked: boolean) => {
    setSelectedIds(prev => {
      if (checked) return prev.includes(id) ? prev : [...prev, id]
      return prev.filter(x => x !== id)
    })
  }, [])

  const handleCancelarBulk = useCallback(() => {
    bulkCancelRef.current = true
    bulkRescanCancelRef.current = true
  }, [])

  const handleReescanearMasivo = async () => {
    const ids = [...selectedIds]
    if (!ids.length) return
    const byId = new Map(itemsTabla.map(r => [r.id, r]))
    const elegibles = ids
      .map(id => byId.get(id))
      .filter((r): r is PagoReportadoItem =>
        Boolean(r && puedeReescanearMasivoRow(r))
      )
    if (!elegibles.length) {
      toast.error(
        'Ningún seleccionado tiene comprobante para reescanear (solo pendiente / en revisión).'
      )
      return
    }
    if (
      !window.confirm(
        '¿Reescanear ' +
          String(elegibles.length) +
          ' comprobante(s) seleccionado(s)? Se actualizarán fecha, banco, monto y número de operación con lo que lea el OCR. ' +
          'Puede cancelar el lote; lo ya guardado permanece.'
      )
    ) {
      return
    }
    bulkRescanCancelRef.current = false
    setBulkRescanning(true)
    setBulkRescanProgress({
      actual: 0,
      total: elegibles.length,
      ok: 0,
      fail: 0,
    })
    let ok = 0
    let fail = 0
    let primerError = ''
    let cancelado = false
    const patchById = new Map<number, Partial<PagoReportadoItem>>()

    for (let i = 0; i < elegibles.length; i += 1) {
      if (bulkRescanCancelRef.current) {
        cancelado = true
        break
      }
      const row = elegibles[i]!
      setBulkRescanProgress({
        actual: i + 1,
        total: elegibles.length,
        ok,
        fail,
      })
      try {
        const ced = parseCedulaListadoReportado(row.cedula_display)
        if (!ced) {
          throw new Error('Cédula inválida en el listado.')
        }
        const blob = await getPagoReportadoComprobanteBlob(row.id)
        const archivo = await normalizarComprobanteArchivoParaEscaneo(
          await blobComprobanteAFileParaEscaneo(blob, blob.type)
        )
        const fd = buildFormDataEscanerComprobante({
          tipoCedula: ced.tipo,
          numeroCedula: ced.numero,
          comprobante: archivo,
          fuenteTasaCambio: FUENTE_TASA_DEFAULT,
          institucionPlantillaHint: row.institucion_financiera,
          prestamoObjetivoId: row.prestamo_objetivo_id ?? undefined,
        })
        const res = await escanerInfopagosExtraerComprobante(fd, {
          timeoutMs: COBROS_ESCANER_EXTRAER_REESCANEO_TIMEOUT_MS,
        })
        if (!res.ok) {
          throw new Error(mensajeFalloExtraccionEscaner(res))
        }
        if (!res.sugerencia) {
          throw new Error('Sin sugerencias del modelo.')
        }
        const monRow = (row.moneda || 'USD').toUpperCase()
        const merged = mergeCamposFormularioDesdeSugerenciaOcr(
          {
            fechaPago: (row.fecha_pago || '').toString().slice(0, 10),
            institucion: row.institucion_financiera || '',
            otroInstitucion: '',
            numeroOperacion: row.numero_operacion || '',
            monto: row.monto != null ? String(row.monto) : '',
            moneda: monRow === 'BS' ? 'BS' : 'USD',
          },
          res.sugerencia,
          { reemplazarSinConservarPrevios: true }
        )
        const montoNum = merged.monto ? Number(merged.monto) : NaN
        const payload: {
          fecha_pago?: string
          institucion_financiera?: string
          numero_operacion?: string
          monto?: number
          moneda?: string
        } = {}
        let fechaParaPatch = (merged.fechaPago || '').trim().slice(0, 10)
        if (!fechaParaPatch || esFechaMarcadorRevisionCobros(fechaParaPatch)) {
          const desdeDcme = fechaPagoDesdeBloqueDcmeMercantil(
            `${merged.numeroOperacion}\n${res.sugerencia.notas_modelo || ''}`
          )
          if (desdeDcme && !esFechaMarcadorRevisionCobros(desdeDcme)) {
            fechaParaPatch = desdeDcme
          } else if (esFechaMarcadorRevisionCobros(row.fecha_pago)) {
            // Reescan no debe dejar 1970: provisional hoy Caracas.
            fechaParaPatch = hoyYmdCaracas()
          } else {
            fechaParaPatch = ''
          }
        }
        if (fechaParaPatch && !esFechaMarcadorRevisionCobros(fechaParaPatch)) {
          payload.fecha_pago = fechaParaPatch
        }
        if (merged.institucion.trim()) {
          payload.institucion_financiera = merged.institucion.trim()
        }
        if (merged.numeroOperacion.trim()) {
          payload.numero_operacion = merged.numeroOperacion.trim()
        }
        if (Number.isFinite(montoNum) && montoNum >= 0) {
          payload.monto = montoNum
        }
        if (merged.moneda === 'BS' || merged.moneda === 'USD') {
          payload.moneda = merged.moneda
        }
        if (!Object.keys(payload).length) {
          throw new Error('OCR sin campos útiles para guardar.')
        }
        await updatePagoReportado(row.id, payload)
        patchById.set(row.id, {
          fecha_pago: payload.fecha_pago ?? row.fecha_pago,
          institucion_financiera:
            payload.institucion_financiera ?? row.institucion_financiera,
          numero_operacion: payload.numero_operacion ?? row.numero_operacion,
          monto: payload.monto ?? row.monto,
          moneda: payload.moneda ?? row.moneda,
        })
        ok += 1
      } catch (e: unknown) {
        fail += 1
        if (!primerError) {
          primerError =
            e instanceof Error
              ? e.message
              : getErrorMessage(e) || 'Error al reescanear'
        }
      }
      setBulkRescanProgress({
        actual: i + 1,
        total: elegibles.length,
        ok,
        fail,
      })
    }

    if (patchById.size > 0) {
      setData(prev => {
        if (!prev) return prev
        return {
          ...prev,
          items: prev.items.map(r => {
            const patch = patchById.get(r.id)
            return patch ? { ...r, ...patch } : r
          }),
        }
      })
      invalidateCobrosListadoKpisCache()
    }

    setBulkRescanning(false)
    setBulkRescanProgress(null)
    bulkRescanCancelRef.current = false

    if (cancelado) {
      toast(
        'Reescaneo cancelado. OK: ' +
          String(ok) +
          '. Fallidos: ' +
          String(fail) +
          '. Pendientes: ' +
          String(Math.max(0, elegibles.length - ok - fail)) +
          '.',
        { duration: 8000 }
      )
    } else if (fail === 0 && ok > 0) {
      toast.success('Reescaneo masivo: ' + String(ok) + ' correcto(s).')
    } else if (ok > 0 && fail > 0) {
      toast(
        'Reescaneados: ' +
          String(ok) +
          '. Fallidos: ' +
          String(fail) +
          (primerError ? '. Ej.: ' + primerError.slice(0, 120) : ''),
        { duration: 9000 }
      )
    } else if (fail > 0) {
      toast.error(
        'No se pudo reescanear. ' +
          (primerError ? primerError.slice(0, 180) : 'Revise comprobantes.')
      )
    }
  }

  const handleAprobarMasivo = async () => {
    const ids = [...selectedIds]
    if (!ids.length) return
    const byId = new Map(itemsTabla.map(r => [r.id, r]))
    const elegibles = ids.filter(id => {
      const row = byId.get(id)
      return Boolean(row && puedeAprobarMasivoRow(row))
    })
    if (!elegibles.length) {
      toast.error(
        'Ningún seleccionado se puede aprobar en lote (solo pendiente / en revisión sin duplicado en cartera). Use Eliminar si desea quitar duplicados de la cola.'
      )
      return
    }
    if (
      !window.confirm(
        '¿Aprobar ' +
          String(elegibles.length) +
          ' pago(s) reportado(s) seleccionado(s)? Se creará el pago en cartera y se aplicará a cuotas por cada uno. ' +
          'Los que fallen (duplicado, sin tasa Bs., etc.) se mostrarán en un resumen. ' +
          'Puede cancelar el lote en cualquier momento; los ya procesados quedan aprobados.'
      )
    ) {
      return
    }
    bulkCancelRef.current = false
    setBulkApproving(true)
    setBulkProgress({ actual: 0, total: elegibles.length, ok: 0, fail: 0 })
    let ok = 0
    let fail = 0
    let primerError = ''
    let cancelado = false
    const okIds: number[] = []
    for (let i = 0; i < elegibles.length; i += 1) {
      if (bulkCancelRef.current) {
        cancelado = true
        break
      }
      const id = elegibles[i]
      setBulkProgress({ actual: i + 1, total: elegibles.length, ok, fail })
      try {
        await cambiarEstadoPago(id, 'aprobado')
        ok += 1
        okIds.push(id)
      } catch (e: unknown) {
        fail += 1
        if (!primerError) {
          const d = (e as { response?: { data?: { detail?: string } } })
            ?.response?.data?.detail
          primerError =
            typeof d === 'string'
              ? d
              : (e as Error)?.message || 'Error desconocido'
        }
      }
      setBulkProgress({ actual: i + 1, total: elegibles.length, ok, fail })
    }
    if (ok > 0) {
      queryClient.invalidateQueries({ queryKey: ['pagos'] })
      queryClient.invalidateQueries({ queryKey: ['cuotas-prestamo'] })
      queryClient.invalidateQueries({ queryKey: ['prestamos'] })
      void invalidateListasNotificacionesMora(queryClient)
      if (estado !== 'aprobado') {
        const quit = new Set(okIds)
        setData(prev => {
          if (!prev) return prev
          return {
            ...prev,
            items: prev.items.filter(r => !quit.has(r.id)),
            total: Math.max(0, prev.total - okIds.length),
          }
        })
      }
      invalidateCobrosListadoKpisCache()
      // Cada cambiarEstadoPago(..., 'aprobado') marca el id como oculto reciente
      // en la capa de servicio; bumpear el tick una sola vez al final del lote
      // refresca el useMemo y filtra todas las filas aprobadas al instante.
      bumpHiddenIdsTick()
      void fetchListado({ bypassCache: true, silent: true })
    }
    setSelectedIds(prev => prev.filter(id => !okIds.includes(id)))
    setBulkApproving(false)
    setBulkProgress(null)
    bulkCancelRef.current = false
    if (cancelado) {
      toast(
        'Lote cancelado. Aprobados: ' +
          String(ok) +
          '. Fallidos: ' +
          String(fail) +
          '. Pendientes (no procesados): ' +
          String(Math.max(0, elegibles.length - ok - fail)) +
          '.',
        { duration: 8000 }
      )
    } else if (fail === 0 && ok > 0) {
      toast.success('Aprobación masiva: ' + String(ok) + ' correcto(s).')
    } else if (ok > 0 && fail > 0) {
      toast(
        'Aprobados: ' +
          String(ok) +
          '. Fallidos: ' +
          String(fail) +
          '.' +
          (primerError ? ' Ejemplo: ' + primerError.slice(0, 200) : ''),
        { duration: 9000 }
      )
    } else if (fail > 0) {
      toast.error(
        'Ninguna aprobación masiva exitosa (' +
          String(fail) +
          ' error(es)). ' +
          (primerError ? primerError.slice(0, 220) : '')
      )
    }
  }

  const handleEliminarMasivo = async () => {
    const ids = [...selectedIds]
    if (!ids.length) return
    const byId = new Map(itemsTabla.map(r => [r.id, r]))
    const elegibles = ids.filter(id => {
      const row = byId.get(id)
      return Boolean(row && puedeSeleccionarRow(row))
    })
    if (!elegibles.length) {
      toast.error(
        'Solo se pueden eliminar reportes en pendiente o en revisión.'
      )
      return
    }
    if (elegibles.length > 80) {
      toast.error('Máximo 80 reportes por lote. Reduzca la selección.')
      return
    }
    if (
      !window.confirm(
        '¿Eliminar ' +
          String(elegibles.length) +
          ' pago(s) reportado(s) de cobros? Esta acción no se puede deshacer. ' +
          'Los pagos ya cargados en el préstamo / estado de cuenta NO se borran.'
      )
    ) {
      return
    }
    setBulkDeleting(true)
    try {
      const res = await eliminarPagosReportadosSeleccionados(elegibles)
      const doneIds = (res.eliminados || [])
        .map(x => Number(x.id))
        .filter(id => id > 0)
      const doneSet = new Set(doneIds)
      if (previewComprobante.pagoId != null && doneSet.has(previewComprobante.pagoId)) {
        setPreviewComprobante(prev => {
          if (prev.pagoId == null || !doneSet.has(prev.pagoId)) return prev
          if (comprobanteAbortRef.current) {
            comprobanteAbortRef.current.abort()
            comprobanteAbortRef.current = null
          }
          if (prev.blobUrl) URL.revokeObjectURL(prev.blobUrl)
          return {
            open: false,
            pagoId: null,
            blobUrl: null,
            contentType: null,
            loading: false,
            rotDeg: 0,
          }
        })
      }
      if (doneIds.length > 0) {
        const estadoById = new Map(
          (data?.items ?? []).map(r => [r.id, r.estado])
        )
        setData(prev => {
          if (!prev) return prev
          const nextItems = prev.items.filter(r => !doneSet.has(r.id))
          return {
            ...prev,
            items: nextItems,
            total: Math.max(0, prev.total - doneIds.length),
          }
        })
        setSelectedIds(prev => prev.filter(x => !doneSet.has(x)))
        setKpis(prev => {
          if (!prev) return prev
          const next: PagosReportadosKpis = {
            ...prev,
            total: Math.max(0, Number(prev.total || 0) - doneIds.length),
          }
          for (const id of doneIds) {
            const from = String(estadoById.get(id) || '').trim() as keyof PagosReportadosKpis
            if (from in next && typeof next[from] === 'number') {
              ;(next[from] as number) = Math.max(0, Number(next[from]) - 1)
            }
          }
          return next
        })
        for (const id of doneIds) {
          patchListadoKpisCacheDropPagoReportado(id, estadoById.get(id) ?? '')
        }
        bumpHiddenIdsTick()
      }
      const omitn = (res.omitidos || []).length
      if (doneIds.length > 0 && omitn === 0) {
        toast.success(res.mensaje || 'Pagos reportados eliminados.')
      } else if (doneIds.length > 0) {
        toast(
          (res.mensaje || 'Eliminados: ' + String(doneIds.length)) +
            '. Omitidos: ' +
            String(omitn) +
            '.',
          { duration: 8000 }
        )
      } else {
        toast.error(res.mensaje || 'No se pudo eliminar la selección.')
      }
    } catch (e: unknown) {
      const errAny = e as { silent?: boolean }
      if (errAny?.silent) return
      const detail = (e as { response?: { data?: { detail?: string } } })
        ?.response?.data?.detail
      toast.error(
        typeof detail === 'string'
          ? detail
          : getErrorMessage(e) || 'Error al eliminar la selección.'
      )
    } finally {
      setBulkDeleting(false)
    }
  }

  const handleExportarExcelCorreccion = async () => {
    const lp = listadoParamsRef.current
    setExportingExcel(true)
    try {
      const res = await descargarPagosReportadosExcelCorreccion({
        cedula: lp.cedula.trim() || undefined,
        banco: lp.banco.trim() || undefined,
        observacion: lp.observacion.trim() || undefined,
      })
      const extra =
        res.marcados != null ? ` (${String(res.marcados)} fila(s) marcadas).` : '.'
      toast.success(`Excel descargado: ${res.filename}${extra}`)
      void fetchListado({ bypassCache: true, silent: true })
    } catch (e: unknown) {
      toast.error(getErrorMessage(e) || 'No se pudo exportar el Excel.')
    } finally {
      setExportingExcel(false)
    }
  }

  return (
    <div
      className={cn(
        !dockComprobante && 'space-y-6 p-6',
        dockComprobante &&
          '-mx-4 flex w-[calc(100%+2rem)] max-w-none flex-col gap-0 border-y border-slate-200/70 bg-white p-0 lg:grid lg:h-[calc(100dvh-7.5rem)] lg:max-h-[calc(100dvh-7.5rem)] lg:grid-cols-2 lg:items-stretch lg:divide-x lg:divide-slate-200/70 lg:overflow-hidden'
      )}
    >
      {dockComprobante ? (
        <aside className="flex min-h-[min(36vh,320px)] min-w-0 flex-col bg-slate-100 lg:h-full lg:max-h-full lg:min-h-0 lg:overflow-y-auto lg:overscroll-y-contain">
          <div className="flex shrink-0 items-center gap-2 border-b border-slate-200/80 bg-slate-50/95 px-3 py-2">
            <span className="min-w-0 flex-1 truncate text-xs font-semibold text-slate-800">
              Comprobante #{previewComprobante.pagoId ?? ''}
            </span>
            {previewComprobante.contentType?.startsWith('image/') && (
              <>
                <Button
                  type="button"
                  variant="ghost"
                  size="sm"
                  className="h-7 w-7 shrink-0 p-0"
                  title="Rotar 90° a la izquierda"
                  aria-label="Rotar 90 grados a la izquierda"
                  onClick={() =>
                    setPreviewComprobante(prev => ({
                      ...prev,
                      rotDeg: (prev.rotDeg - 90 + 360) % 360,
                    }))
                  }
                >
                  <RotateCcw className="h-4 w-4" />
                </Button>
                <Button
                  type="button"
                  variant="ghost"
                  size="sm"
                  className="h-7 w-7 shrink-0 p-0"
                  title="Rotar 90° a la derecha"
                  aria-label="Rotar 90 grados a la derecha"
                  onClick={() =>
                    setPreviewComprobante(prev => ({
                      ...prev,
                      rotDeg: (prev.rotDeg + 90) % 360,
                    }))
                  }
                >
                  <span className="inline-flex" aria-hidden>
                    <RotateCcw className="h-4 w-4 scale-x-[-1]" />
                  </span>
                </Button>
              </>
            )}
            <Button
              type="button"
              variant="ghost"
              size="sm"
              className="h-7 w-7 shrink-0 p-0"
              title="Cerrar comprobante"
              onClick={closeComprobantePreview}
            >
              <X className="h-4 w-4" />
            </Button>
          </div>
          <div className="relative flex min-h-0 flex-1 flex-col overflow-hidden p-2 lg:pl-0 lg:pr-2">
            <div className="flex min-h-0 flex-1 items-center justify-center overflow-auto rounded-md border border-slate-200/80 bg-white lg:rounded-l-none lg:border-l-0">
              <ComprobantePreviewBody
                preview={previewComprobante}
                iframeClassName="h-[min(36vh,320px)] min-h-[200px] w-full flex-1 border-0 lg:h-full lg:min-h-[min(50vh,520px)]"
              />
            </div>
          </div>
        </aside>
      ) : null}

      <div
        className={cn(
          dockComprobante &&
            'min-h-0 min-w-0 space-y-6 overflow-y-auto overscroll-y-contain px-3 py-4 sm:px-4 lg:py-4 lg:pl-5 lg:pr-0',
          !dockComprobante && 'contents'
        )}
      >
        <div className="flex flex-col gap-2 sm:flex-row sm:items-start sm:justify-between">
          <div className="min-w-0">
            <h1 className="text-2xl font-semibold">Pagos Reportados</h1>
            <p className="mt-1 text-xs text-muted-foreground">
              {ultimaCargaMs != null
                ? `Última petición: ${ultimaCargaMs} ms · caché local ~${Math.round(COBROS_LISTADO_KPIS_CACHE_TTL_MS / 60000)} min · auto ~${Math.round(COBROS_LISTADO_KPIS_BACKGROUND_REFRESH_MS / 1000)} s (sin forzar servidor)`
                : 'Preparando listado...'}
            </p>
            {diagnosticoNoEmail ? (
              <p className="mt-1 text-xs font-medium text-amber-700">
                Modo diagnóstico activo: no se permite rechazar desde esta
                pantalla para evitar correos.
              </p>
            ) : null}
          </div>

          <a
            href={
              (typeof window !== 'undefined' ? window.location.origin : '') +
              (import.meta.env.BASE_URL || '/').replace(/\/$/, '') +
              '/' +
              PUBLIC_REPORTE_PAGO_PATH
            }
            target="_blank"
            rel="noopener noreferrer"
            className="shrink-0 text-sm text-blue-600 hover:underline"
          >
            Link al formulario público
          </a>
        </div>

        <Card>
          <CardHeader>
            <CardTitle>Filtros</CardTitle>
          </CardHeader>

          <CardContent className="flex flex-wrap gap-4">
            <div className="flex min-w-[min(100%,280px)] flex-col gap-1">
              <select
                className="rounded-md border px-3 py-2"
                value={estado}
                onChange={e => setEstado(e.target.value)}
                aria-label="Filtrar por estado del reporte"
              >
                <option value="">Por gestionar</option>

                <option value="en_revision">En revisión</option>

                <option value="rechazado">Rechazado</option>

                <option value="importado">Importado a Pagos</option>
              </select>
            </div>

            <div className="flex min-w-[min(100%,320px)] flex-col gap-1">
              <div className="flex flex-wrap items-end gap-2">
                <Input
                  type="date"
                  aria-label="Fecha desde (creación del reporte)"
                  value={fechaDesde}
                  onChange={e => setFechaDesde(e.target.value)}
                  onKeyDown={e => {
                    if (e.key === 'Enter') {
                      e.preventDefault()
                      handleBuscar()
                    }
                  }}
                  className="w-40"
                />

                <Input
                  type="date"
                  aria-label="Fecha hasta (creación del reporte)"
                  value={fechaHasta}
                  onChange={e => setFechaHasta(e.target.value)}
                  onKeyDown={e => {
                    if (e.key === 'Enter') {
                      e.preventDefault()
                      handleBuscar()
                    }
                  }}
                  className="w-40"
                />

                <Button
                  type="button"
                  variant="outline"
                  size="sm"
                  className="shrink-0"
                  onClick={() => {
                    const hoy = cobrosFechaLocalYMD(new Date())
                    setFechaDesde(hoy)
                    setFechaHasta(hoy)
                    handleBuscar()
                  }}
                  title="Filtra por reportes creados hoy."
                >
                  Hoy
                </Button>

                <Button
                  type="button"
                  variant="outline"
                  size="sm"
                  className="shrink-0"
                  onClick={() => {
                    setFechaDesde(
                      cobrosFechaDesdeHaceNDias(
                        COBROS_REPORTADOS_FILTRO_FECHA_DIAS
                      )
                    )
                    setFechaHasta(cobrosFechaLocalYMD(new Date()))
                    handleBuscar()
                  }}
                >
                  Últimos {COBROS_REPORTADOS_FILTRO_FECHA_DIAS} días
                </Button>

                <Button
                  type="button"
                  variant="ghost"
                  size="sm"
                  className="shrink-0"
                  onClick={() => {
                    setFechaDesde('')
                    setFechaHasta('')
                    handleBuscar()
                  }}
                >
                  Sin límite de fechas
                </Button>
              </div>
            </div>

            <div className="flex w-40 flex-col gap-1">
              <span className="text-xs font-medium text-muted-foreground">
                Cédula
              </span>
              <Input
                placeholder="Ej. 12345678"
                aria-label="Filtrar por cédula del cliente (presione Enter para buscar)"
                value={cedula}
                onChange={e => setCedula(e.target.value)}
                onKeyDown={e => {
                  if (e.key === 'Enter') {
                    e.preventDefault()
                    handleBuscar()
                  }
                }}
              />
            </div>

            <div className="flex w-44 flex-col gap-1">
              <span className="text-xs font-medium text-muted-foreground">
                Banco
              </span>
              <Input
                placeholder="Ej. Mercantil"
                aria-label="Filtrar por banco / institución financiera (presione Enter para buscar)"
                value={banco}
                onChange={e => setBanco(e.target.value)}
                onKeyDown={e => {
                  if (e.key === 'Enter') {
                    e.preventDefault()
                    handleBuscar()
                  }
                }}
              />
            </div>

            <div className="flex w-52 flex-col gap-1">
              <span className="text-xs font-medium text-muted-foreground">
                Observación
              </span>
              <Input
                placeholder="Ej. DUPLICADO"
                aria-label="Filtrar por texto en observación (presione Enter para buscar)"
                value={observacion}
                onChange={e => setObservacion(e.target.value)}
                onKeyDown={e => {
                  if (e.key === 'Enter') {
                    e.preventDefault()
                    handleBuscar()
                  }
                }}
              />
            </div>

            <label
              htmlFor="cobros-incluir-exportados"
              className="flex max-w-xs cursor-pointer items-start gap-2 text-xs text-muted-foreground"
            >
              <input
                id="cobros-incluir-exportados"
                type="checkbox"
                className="mt-0.5 shrink-0 rounded border-input"
                checked={incluirExportados}
                onChange={e => {
                  setIncluirExportados(e.target.checked)
                  setPage(1)
                }}
              />
              <span>
                Incluir filas ya marcadas como exportadas a corrección (ocultas
                en la vista normal hasta activar esta opción).
              </span>
            </label>

            <p className="text-[11px] leading-snug text-muted-foreground">
              Buscar aplica filtros (cédula, banco u observación recalculan en servidor).
              No hace falta «Actualizar ahora» salvo duda; la pestaña se refresca
              sola cada ~90 s sin recálculo forzado.
            </p>
            <div className="flex flex-wrap items-center gap-2">
              <Button type="button" onClick={handleBuscar}>
                Buscar
              </Button>
              <Button
                type="button"
                variant="outline"
                disabled={loading || refreshing}
                title="Fuerza recálculo en servidor (fresh). Cooldown 45 s entre clics. Use solo si el auto-refresh no basta."
                onClick={() => void handleActualizarAhora()}
              >
                {refreshing ? (
                  <>
                    <Loader2
                      className="mr-2 h-4 w-4 shrink-0 animate-spin"
                      aria-hidden
                    />
                    Actualizando…
                  </>
                ) : (
                  <>
                    <RefreshCw
                      className="mr-2 h-4 w-4 shrink-0 opacity-80"
                      aria-hidden
                    />
                    Actualizar ahora
                  </>
                )}
              </Button>
              <Button
                type="button"
                variant="secondary"
                disabled={loading || refreshing || exportingExcel}
                title={
                  `Descarga Excel de filas que no validan (carga masiva) y las oculta de la cola. ` +
                  `En horario ${COBROS_EXPORT_PEAK_HOUR_CARACAS.start}:00–${COBROS_EXPORT_PEAK_HOUR_CARACAS.end}:00 Caracas, máximo ${COBROS_EXPORT_PEAK_MAX_ROWS_HINT} filas por descarga; use cédula/institución para acotar.`
                }
                onClick={() => void handleExportarExcelCorreccion()}
              >
                {exportingExcel ? (
                  <>
                    <Loader2 className="mr-2 h-4 w-4 shrink-0 animate-spin" />
                    Generando Excel…
                  </>
                ) : (
                  <>
                    <Download className="mr-2 h-4 w-4 shrink-0 opacity-90" />
                    Excel corrección masiva
                  </>
                )}
              </Button>
            </div>
          </CardContent>
        </Card>

        {kpis != null && (
          <div className="flex flex-wrap gap-2">
            <button
              type="button"
              onClick={() => handleKpiClick('')}
              title="Pendiente + en revisión. KPIs se actualizan con el refresco automático (~90 s) o «Actualizar ahora» si hace falta."
              className={
                'min-w-28 rounded-lg border-2 px-4 py-3 text-left transition-colors ' +
                (estado === ''
                  ? 'border-primary bg-primary/10 font-semibold'
                  : 'border-muted hover:bg-muted/50')
              }
            >
              <span className="block text-xs uppercase tracking-wide text-muted-foreground">
                Por gestionar
              </span>

              <span className="text-2xl font-bold">{porGestionarKpi}</span>
            </button>

            {/*
              "Pendiente" individual se retiro de la fila de KPIs: la cola real
              es "Por gestionar" (pendiente + en_revision) y el contador
              pendiente puro quedaba inconsistente cuando una mutacion afectaba
              una fila fuera de la pagina cacheada (el parche quirurgico solo
              decrementaba kpis si el item estaba en la pagina actual del
              cache). Mantener "En revision" como subset operativo util y
              "Rechazado" para auditoria.
            */}
            {(['en_revision', 'rechazado'] as const).map(key => {
              const cfg = ESTADO_CONFIG[key]

              const Icon = cfg.Icon

              const selected = estado === key

              const valor =
                key === 'en_revision' ? enRevisionKpi : Number(kpis[key] ?? 0)

              return (
                <button
                  key={key}
                  type="button"
                  onClick={() => handleKpiClick(key)}
                  className={
                    'flex min-w-28 flex-col gap-0.5 rounded-lg border-2 px-4 py-3 text-left transition-colors ' +
                    (selected
                      ? 'border-primary bg-primary/10 font-semibold'
                      : 'border-muted hover:bg-muted/50')
                  }
                >
                  <span className="flex items-center gap-1.5 text-xs uppercase tracking-wide text-muted-foreground">
                    <Icon className="h-3.5 w-3.5" />

                    {cfg.label}
                  </span>

                  <span className="text-2xl font-bold">{valor}</span>
                </button>
              )
            })}
          </div>
        )}

        <Card>
          <CardContent className="pt-6">
            {loading && data === null ? (
              <div
                className="flex flex-col items-center justify-center gap-3 py-16 text-muted-foreground"
                role="status"
                aria-live="polite"
              >
                <Loader2 className="h-10 w-10 animate-spin text-primary" />
                <p className="text-base font-medium text-foreground">
                  Consultando cola de reportes…
                </p>
                <p className="max-w-md text-center text-sm">
                  La primera consulta puede tardar hasta 2 minutos mientras el
                  servidor analiza la cola; las siguientes cargas con los mismos
                  filtros suelen ser mucho más rápidas.
                </p>
              </div>
            ) : !itemsTabla.length ? (
              (() => {
                const hayFiltrosActivos =
                  Boolean(estado) ||
                  Boolean(cedula.trim()) ||
                  Boolean(banco.trim()) ||
                  Boolean(observacion.trim()) ||
                  Boolean(fechaDesde) ||
                  Boolean(fechaHasta) ||
                  incluirExportados
                return (
                  <div className="flex flex-col items-center gap-2 py-10 text-center text-muted-foreground">
                    <p className="text-sm">
                      {hayFiltrosActivos
                        ? 'No hay registros con los filtros aplicados. Pruebe a quitar restricciones (estado, cédula, banco, observación o ampliar el rango de fechas).'
                        : 'No hay registros.'}
                    </p>
                    {hayFiltrosActivos ? (
                      <Button
                        type="button"
                        variant="outline"
                        size="sm"
                        onClick={() => {
                          setEstado('')
                          setCedula('')
                          setBanco('')
                          setObservacion('')
                          setFechaDesde('')
                          setFechaHasta('')
                          setIncluirExportados(false)
                          handleBuscar()
                        }}
                      >
                        Limpiar todos los filtros
                      </Button>
                    ) : null}
                  </div>
                )
              })()
            ) : (
              <>
                <div className="mb-2 flex flex-col gap-1.5 sm:flex-row sm:items-center sm:justify-between">
                  <p className="text-xs text-muted-foreground">
                    Arrastre el borde derecho del encabezado de cada columna
                    para ajustar el ancho. Se guarda en este navegador.
                  </p>
                  <Button
                    type="button"
                    variant="outline"
                    size="sm"
                    className="h-8 shrink-0 self-start text-xs sm:self-auto"
                    onClick={resetColWidths}
                  >
                    Restaurar anchos
                  </Button>
                </div>
                {(selectedIds.length > 0 ||
                  bulkApproving ||
                  bulkRescanning ||
                  bulkDeleting) && (
                  <div className="mb-2 flex flex-wrap items-center gap-2 rounded-md border border-emerald-200 bg-emerald-50/90 px-3 py-2 text-sm text-emerald-950 dark:bg-emerald-950/30 dark:text-emerald-50">
                    <span className="font-medium">
                      {bulkDeleting
                        ? 'Eliminando seleccionados…'
                        : bulkRescanning && bulkRescanProgress
                        ? `Reescaneando ${bulkRescanProgress.actual} de ${bulkRescanProgress.total}…` +
                          (bulkRescanProgress.fail > 0
                            ? ` (${bulkRescanProgress.fail} con error)`
                            : '')
                        : bulkApproving && bulkProgress
                          ? `Aprobando ${bulkProgress.actual} de ${bulkProgress.total}…` +
                            (bulkProgress.fail > 0
                              ? ` (${bulkProgress.fail} con error)`
                              : '')
                          : bulkRescanning
                            ? 'Reescaneando…'
                            : bulkApproving
                              ? 'Aprobando…'
                              : String(selectedIds.length) + ' seleccionado(s)'}
                    </span>
                    {bulkApproving && bulkProgress && bulkProgress.total > 0 ? (
                      <span
                        className="h-2 w-32 overflow-hidden rounded-full bg-emerald-200/60"
                        role="progressbar"
                        aria-valuemin={0}
                        aria-valuemax={bulkProgress.total}
                        aria-valuenow={bulkProgress.actual}
                        aria-label="Progreso de aprobación masiva"
                      >
                        <span
                          className="block h-full bg-emerald-600 transition-all"
                          style={{
                            width: `${Math.min(
                              100,
                              Math.round(
                                (bulkProgress.actual / bulkProgress.total) * 100
                              )
                            )}%`,
                          }}
                        />
                      </span>
                    ) : null}
                    {bulkRescanning &&
                    bulkRescanProgress &&
                    bulkRescanProgress.total > 0 ? (
                      <span
                        className="h-2 w-32 overflow-hidden rounded-full bg-sky-200/60"
                        role="progressbar"
                        aria-valuemin={0}
                        aria-valuemax={bulkRescanProgress.total}
                        aria-valuenow={bulkRescanProgress.actual}
                        aria-label="Progreso de reescaneo masivo"
                      >
                        <span
                          className="block h-full bg-sky-600 transition-all"
                          style={{
                            width: `${Math.min(
                              100,
                              Math.round(
                                (bulkRescanProgress.actual /
                                  bulkRescanProgress.total) *
                                  100
                              )
                            )}%`,
                          }}
                        />
                      </span>
                    ) : null}
                    <Button
                      type="button"
                      size="sm"
                      variant="outline"
                      className="h-8 border-sky-400 bg-white text-sky-900 hover:bg-sky-50"
                      disabled={
                        bulkApproving ||
                        bulkRescanning ||
                        bulkDeleting ||
                        selectedIds.length === 0
                      }
                      onClick={() => void handleReescanearMasivo()}
                      title="Relee el comprobante de cada seleccionado (OCR) y guarda fecha, banco, monto y operación."
                    >
                      {bulkRescanning ? (
                        <>
                          <Loader2 className="mr-1.5 inline h-3.5 w-3.5 animate-spin" />
                          Reescaneando
                        </>
                      ) : (
                        <>
                          <RefreshCw className="mr-1.5 inline h-3.5 w-3.5" />
                          Reescanear seleccionados
                        </>
                      )}
                    </Button>
                    <Button
                      type="button"
                      size="sm"
                      className="h-8 bg-emerald-600 text-white hover:bg-emerald-700"
                      disabled={
                        bulkApproving ||
                        bulkRescanning ||
                        bulkDeleting ||
                        selectedIds.length === 0
                      }
                      onClick={() => void handleAprobarMasivo()}
                    >
                      {bulkApproving ? (
                        <>
                          <Loader2 className="mr-1.5 inline h-3.5 w-3.5 animate-spin" />
                          Procesando
                        </>
                      ) : (
                        'Aprobar seleccionados'
                      )}
                    </Button>
                    <Button
                      type="button"
                      size="sm"
                      variant="outline"
                      className="h-8 border-destructive/40 bg-white text-destructive hover:bg-destructive/10"
                      disabled={
                        bulkApproving ||
                        bulkRescanning ||
                        bulkDeleting ||
                        selectedIds.length === 0
                      }
                      onClick={() => void handleEliminarMasivo()}
                      title="Quita los reportes de la cola. No borra pagos ya cargados en el préstamo."
                    >
                      {bulkDeleting ? (
                        <>
                          <Loader2 className="mr-1.5 inline h-3.5 w-3.5 animate-spin" />
                          Eliminando
                        </>
                      ) : (
                        <>
                          <Trash2 className="mr-1.5 inline h-3.5 w-3.5" />
                          Eliminar seleccionados
                        </>
                      )}
                    </Button>
                    {bulkApproving || bulkRescanning ? (
                      <Button
                        type="button"
                        variant="outline"
                        size="sm"
                        className="h-8 border-amber-400 text-amber-800 hover:bg-amber-50"
                        onClick={handleCancelarBulk}
                        title="Detiene el lote tras el ítem actual. Lo ya procesado queda guardado."
                      >
                        Cancelar lote
                      </Button>
                    ) : (
                      <Button
                        type="button"
                        variant="ghost"
                        size="sm"
                        className="h-8"
                        onClick={() => setSelectedIds([])}
                        disabled={bulkDeleting}
                      >
                        Quitar selección
                      </Button>
                    )}
                  </div>
                )}
                <div className="relative w-full min-w-0 max-w-full overflow-x-auto rounded-lg border">
                  {refreshing ? (
                    <div
                      className="absolute inset-0 z-10 flex items-start justify-center bg-background/70 pt-10 backdrop-blur-[1px]"
                      role="status"
                      aria-live="polite"
                    >
                      <span className="flex items-center gap-2 rounded-md border bg-card px-3 py-2 text-sm shadow-sm">
                        <Loader2 className="h-4 w-4 animate-spin" />
                        Actualizando listado…
                      </span>
                    </div>
                  ) : null}
                  <table className="w-max min-w-full table-fixed border-collapse text-sm">
                    <colgroup>
                      {colWidths.map((w, i) => (
                        <col key={`col-${i}`} style={{ width: w }} />
                      ))}
                    </colgroup>

                    <thead>
                      <tr className="border-b bg-muted/50">
                        {COBROS_REPORTADOS_TABLE_HEAD.map((h, i) => (
                          <th
                            key={h.label}
                            className={cn(
                              'relative whitespace-nowrap py-2 pl-2 pr-3 text-xs font-semibold sm:text-sm',
                              i < COBROS_REPORTADOS_TABLE_HEAD.length - 1 &&
                                'border-r border-border/60',
                              h.align === 'left' && 'text-left',
                              h.align === 'right' && 'text-right',
                              h.align === 'center' && 'text-center'
                            )}
                            style={{
                              width: colWidths[i],
                              minWidth: colWidths[i],
                            }}
                          >
                            <span
                              className={cn(
                                'block min-w-0 overflow-hidden text-ellipsis pr-2',
                                h.align === 'right' && 'pr-3',
                                h.align === 'center' && 'px-1'
                              )}
                            >
                              {h.label === 'Sel.' ? (
                                <span className="flex justify-center py-0.5">
                                  <input
                                    ref={headerCheckboxRef}
                                    type="checkbox"
                                    className="h-4 w-4 cursor-pointer accent-primary"
                                    checked={allSeleccionadosEnPagina}
                                    onChange={toggleSeleccionarTodosPagina}
                                    disabled={
                                      bulkApproving ||
                                      bulkRescanning ||
                                      bulkDeleting ||
                                      seleccionablesEnPagina.length === 0
                                    }
                                    aria-label="Seleccionar en esta página pendientes y en revisión"
                                    title="Solo pendiente o en revisión en esta página"
                                  />
                                </span>
                              ) : (
                                h.label
                              )}
                            </span>
                            <button
                              type="button"
                              className="absolute right-0 top-0 z-20 h-full w-2 cursor-col-resize touch-none border-0 bg-transparent p-0 hover:bg-primary/15 active:bg-primary/25"
                              aria-label={`Redimensionar columna ${h.label}`}
                              title="Arrastrar para cambiar ancho"
                              onMouseDown={e => handleColResizeStart(i, e)}
                            />
                          </th>
                        ))}
                      </tr>
                      <tr className="border-b bg-muted/30">
                        {COBROS_REPORTADOS_TABLE_HEAD.map((h, i) => (
                          <th
                            key={`filter-${h.label}`}
                            className={cn(
                              'px-1 py-1.5 font-normal',
                              i < COBROS_REPORTADOS_TABLE_HEAD.length - 1 &&
                                'border-r border-border/60'
                            )}
                          >
                            {h.label === 'Banco' ? (
                              <Input
                                placeholder="Filtrar banco…"
                                aria-label="Filtrar tabla por banco"
                                value={banco}
                                onChange={e => setBanco(e.target.value)}
                                onKeyDown={e => {
                                  if (e.key === 'Enter') {
                                    e.preventDefault()
                                    handleBuscar()
                                  }
                                }}
                                className="h-8 text-xs"
                              />
                            ) : h.label === 'Observación' ? (
                              <Input
                                placeholder="Filtrar observación…"
                                aria-label="Filtrar tabla por observación"
                                value={observacion}
                                onChange={e => setObservacion(e.target.value)}
                                onKeyDown={e => {
                                  if (e.key === 'Enter') {
                                    e.preventDefault()
                                    handleBuscar()
                                  }
                                }}
                                className="h-8 text-xs"
                              />
                            ) : h.label === 'Cédula' ? (
                              <Input
                                placeholder="Filtrar cédula…"
                                aria-label="Filtrar tabla por cédula"
                                value={cedula}
                                onChange={e => setCedula(e.target.value)}
                                onKeyDown={e => {
                                  if (e.key === 'Enter') {
                                    e.preventDefault()
                                    handleBuscar()
                                  }
                                }}
                                className="h-8 text-xs"
                              />
                            ) : null}
                          </th>
                        ))}
                      </tr>
                    </thead>

                    <tbody>
                      {itemsTabla.map((row: PagoReportadoItem) => (
                        <tr
                          key={row.id}
                          className="border-b transition-colors hover:bg-muted/20"
                        >
                          <td className="px-1 py-2 text-center align-middle">
                            {puedeSeleccionarRow(row) ? (
                              <input
                                type="checkbox"
                                className="h-4 w-4 cursor-pointer accent-primary"
                                checked={selectedIds.includes(row.id)}
                                onChange={e =>
                                  toggleRowSelected(row.id, e.target.checked)
                                }
                                disabled={
                                  bulkApproving ||
                                  bulkRescanning ||
                                  bulkDeleting ||
                                  changingEstadoId === row.id
                                }
                                aria-label={
                                  'Seleccionar reporte ' +
                                  String(row.referencia_interna || row.id)
                                }
                              />
                            ) : (
                              <span
                                className="text-muted-foreground"
                                title="Solo se puede marcar pendiente o en revisión"
                              >
                                -
                              </span>
                            )}
                          </td>
                          <td
                            className={
                              'whitespace-nowrap px-2 py-2 align-middle text-xs sm:text-sm ' +
                              (motivosColaManualReportado(row).length > 0
                                ? 'bg-destructive/10 font-medium text-destructive'
                                : '')
                            }
                            title={
                              motivosColaManualReportado(row).length > 0
                                ? motivosColaManualReportado(row).join(' / ')
                                : undefined
                            }
                          >
                            {motivosColaManualReportado(row).length > 0 && (
                              <AlertCircle
                                className="mr-1 inline-block h-4 w-4 align-middle"
                                aria-hidden
                              />
                            )}

                            <span className="block truncate">
                              {row.cedula_display}
                            </span>
                          </td>

                          <td className="min-w-0 px-2 py-2 align-middle">
                            {(() => {
                              const badgeDup = badgeDuplicadoBancoListado(
                                row,
                                isMercantilBank
                              )
                              return (
                                <>
                                  <span
                                    className="block truncate text-xs sm:text-sm"
                                    title={row.institucion_financiera}
                                  >
                                    {row.institucion_financiera}
                                  </span>
                                  {badgeDup ? (
                                    <span
                                      className={badgeDup.className}
                                      title={badgeDup.title}
                                    >
                                      {badgeDup.text}
                                    </span>
                                  ) : null}
                                </>
                              )
                            })()}
                          </td>

                          <td className="whitespace-nowrap px-2 py-2 text-right align-middle text-xs sm:text-sm">
                            <span
                              className="tabular-nums"
                              title={`${row.monto} ${row.moneda}`}
                            >
                              {formatMontoMoneda(row.monto, row.moneda)}
                            </span>
                            {row.moneda === 'BS' &&
                              row.equivalente_usd != null && (
                                <span
                                  className="mt-0.5 block text-xs text-emerald-700"
                                  title={
                                    row.tasa_cambio_bs_usd != null
                                      ? `Tasa: ${row.tasa_cambio_bs_usd.toLocaleString('es-VE')} Bs/USD`
                                      : 'Equivalente en USD'
                                  }
                                >
                                  {'≈ '}
                                  {row.equivalente_usd.toLocaleString('es-VE', {
                                    minimumFractionDigits: 2,
                                    maximumFractionDigits: 2,
                                  })}{' '}
                                  USD
                                </span>
                              )}
                            {row.moneda === 'BS' &&
                              row.equivalente_usd == null && (
                                <span
                                  className="mt-0.5 block text-xs text-amber-600"
                                  title="No hay tasa registrada para esta fecha. Registre la tasa en Pagos antes de aprobar."
                                >
                                  Sin tasa
                                </span>
                              )}
                          </td>

                          <td className="whitespace-nowrap px-2 py-2 align-middle text-xs sm:text-sm">
                            <span
                              className="block truncate tabular-nums"
                              title={row.fecha_pago}
                            >
                              {formatFechaPago(row.fecha_pago)}
                            </span>
                          </td>

                          <td
                            className={
                              'min-w-0 px-2 py-2 align-middle ' +
                              (/DUPLICADO/i.test(row.observacion || '') ||
                              esDuplicadoEnCartera(row)
                                ? 'bg-destructive/10 font-medium text-destructive'
                                : '')
                            }
                            title={
                              tituloTooltipSerialDuplicado(row) ||
                              row.numero_operacion
                            }
                          >
                            <span className="block truncate font-mono text-[11px] sm:text-xs">
                              {row.numero_operacion}
                            </span>
                          </td>

                          <td className="whitespace-nowrap px-2 py-2 align-middle text-xs sm:text-sm">
                            <span
                              className="block truncate"
                              title={row.fecha_reporte}
                            >
                              {formatFechaCorta(row.fecha_reporte)}
                            </span>
                          </td>

                          <td className="px-2 py-2 align-middle">
                            {row.tiene_comprobante ? (
                              <button
                                type="button"
                                onClick={() => handleVerComprobante(row.id)}
                                disabled={viewingComprobanteId === row.id}
                                className="mx-auto inline-flex min-w-0 max-w-full items-center justify-center gap-1 rounded-md border border-border bg-muted/30 px-2 py-1 text-[11px] font-medium text-foreground shadow-none transition-colors hover:bg-muted/60 focus:outline-none focus:ring-2 focus:ring-ring/40 disabled:opacity-60"
                                title="Abrir imagen o PDF del comprobante"
                              >
                                {viewingComprobanteId === row.id ? (
                                  <Loader2
                                    className="h-3.5 w-3.5 shrink-0 animate-spin"
                                    aria-hidden
                                  />
                                ) : (
                                  <Eye
                                    className="h-3.5 w-3.5 shrink-0 opacity-80"
                                    aria-hidden
                                  />
                                )}
                                <span className="truncate underline decoration-muted-foreground/40 underline-offset-2">
                                  Ver
                                </span>
                              </button>
                            ) : (
                              <div
                                className="mx-auto flex max-w-[5.5rem] items-center justify-center rounded-md border border-dashed border-muted-foreground/30 bg-muted/15 px-1.5 py-1 text-center"
                                title="Sin archivo adjunto en este reporte"
                              >
                                <span className="text-[10px] font-medium uppercase tracking-wide text-muted-foreground">
                                  Sin archivo
                                </span>
                              </div>
                            )}
                          </td>

                          <td
                            className={
                              'min-w-0 px-2 py-2 align-middle ' +
                              (esDuplicadoEntrePrestamosDistintos(row)
                                ? 'bg-orange-50/90 dark:bg-orange-950/25'
                                : motivosColaManualReportado(row).length > 0
                                  ? 'bg-destructive/10'
                                  : '')
                            }
                            title={
                              tituloTooltipObservacionDuplicado(
                                row,
                                isMercantilBank
                              ) ||
                              (/NO CLIENTES/i.test(row.observacion || '')
                                ? 'NO CLIENTES: la cédula del reporte (' +
                                  row.cedula_display +
                                  ') no figura en la tabla clientes. Se compara normalizada (sin guión, sin ceros a la izquierda). Verifique en Préstamos > Clientes o registre al cliente.'
                                : /DUPLICADO COLA/i.test(row.observacion || '')
                                  ? 'DUPLICADO COLA: hay otro reporte de cobros con el mismo serial. No es excepción Mercantil/Visto.'
                                  : /DUPLICADO/i.test(row.observacion || '')
                                    ? row.observacion ||
                                      'Serial coincidente. Revise si ya está aplicado; no asuma excepción Mercantil.'
                                    : /No pag Bs|solo Bs|Bolívares/i.test(
                                          row.observacion || ''
                                        )
                                      ? 'No pag Bs.: la cédula no está en la lista autorizada para bolívares (cedulas_reportar_bs). Use USD o agregue la cédula en Configuración > Pagos.'
                                      : motivosColaManualReportado(row).join(
                                          ' / '
                                        ) || undefined)
                            }
                          >
                            {debeMostrarComparacionPrestamos(row) ||
                            esDuplicadoEnCartera(row) ? (
                              <DuplicadoCarteraAlertaInline
                                duplicado_en_pagos={row.duplicado_en_pagos}
                                pago_existente_id={row.pago_existente_id}
                                numero_documento_pago_existente={
                                  row.numero_documento_pago_existente
                                }
                                prestamo_existente_id={
                                  row.prestamo_existente_id
                                }
                                prestamo_objetivo_id={row.prestamo_objetivo_id}
                                prestamo_duplicado_es_objetivo={
                                  row.prestamo_duplicado_es_objetivo
                                }
                                prestamoObjetivoMotivo={
                                  row.prestamo_objetivo_motivo
                                }
                                prestamoReferenciaId={
                                  row.prestamo_referencia_id
                                }
                                prestamoObjetivoMultiple={
                                  row.prestamo_objetivo_multiple
                                }
                                fechaPagoReporteIso={row.fecha_pago}
                                institucion_financiera={
                                  row.institucion_financiera
                                }
                                observacion={row.observacion}
                                esMercantil={isMercantilBank(
                                  row.institucion_financiera
                                )}
                              />
                            ) : null}
                            {(() => {
                              const motivos = motivosColaManualReportado(row)
                              if (motivos.length === 0) {
                                if (
                                  !debeMostrarComparacionPrestamos(row) &&
                                  !esDuplicadoEnCartera(row)
                                ) {
                                  return (
                                    <span className="text-xs text-muted-foreground">
                                      -
                                    </span>
                                  )
                                }
                                return null
                              }
                              return (
                                <div className="text-xs font-medium text-destructive">
                                  {motivos.map((part, idx) => (
                                    <span
                                      key={`${row.id}-motivo-${idx}`}
                                      className="block leading-5"
                                    >
                                      {part}
                                    </span>
                                  ))}
                                </div>
                              )
                            })()}
                          </td>

                          <td className="whitespace-nowrap px-2 py-2 align-middle">
                            {(() => {
                              const cfg = ESTADO_CONFIG[row.estado] ?? {
                                label: row.estado,
                                short: row.estado,
                                variant: 'outline' as const,
                                Icon: Clock,
                              }

                              const Icon = cfg.Icon

                              return (
                                <Badge
                                  variant={cfg.variant}
                                  className="inline-flex max-w-full items-center gap-0.5 px-1.5 py-0.5 text-[11px] font-normal leading-tight"
                                  title={cfg.label}
                                >
                                  <Icon
                                    className="h-3 w-3 shrink-0"
                                    aria-hidden
                                  />

                                  <span className="truncate">{cfg.short}</span>
                                </Badge>
                              )
                            })()}
                          </td>

                          <td className="px-2 py-2 align-middle">
                            <div className="grid grid-cols-2 justify-items-center gap-1">
                              {/* Estado envío recibo: X = no enviado, visto = entregado, triángulo = en revisión */}

                              <span
                                className="flex h-7 w-7 shrink-0 items-center justify-center text-muted-foreground"
                                title={
                                  row.estado === 'aprobado'
                                    ? row.tiene_recibo_pdf &&
                                      row.correo_enviado_a
                                      ? 'Recibo enviado por correo'
                                      : 'No se envió recibo por correo'
                                    : 'En revisión'
                                }
                              >
                                {row.estado === 'aprobado' ? (
                                  row.tiene_recibo_pdf &&
                                  row.correo_enviado_a ? (
                                    <CheckCircle
                                      className="h-3.5 w-3.5 text-green-600"
                                      aria-hidden
                                    />
                                  ) : (
                                    <XCircle
                                      className="h-3.5 w-3.5 text-muted-foreground"
                                      aria-hidden
                                    />
                                  )
                                ) : (
                                  <AlertTriangle
                                    className="h-3.5 w-3.5 text-blue-600"
                                    aria-hidden
                                  />
                                )}
                              </span>

                              <Button
                                type="button"
                                variant="ghost"
                                size="icon"
                                className="h-7 w-7 shrink-0"
                                title="Ver detalle"
                                onClick={() =>
                                  navigate(
                                    '/cobros/pagos-reportados/' + String(row.id)
                                  )
                                }
                              >
                                <FileText className="h-3.5 w-3.5" />
                              </Button>

                              {(row.estado === 'pendiente' ||
                                row.estado === 'en_revision' ||
                                row.estado === 'rechazado') && (
                                <Button
                                  type="button"
                                  variant="ghost"
                                  size="icon"
                                  className="h-7 w-7 shrink-0"
                                  title="Editar (monto, referencia, cédula, etc.)"
                                  onClick={() =>
                                    navigate(
                                      '/cobros/pagos-reportados/' +
                                        String(row.id) +
                                        '/editar'
                                    )
                                  }
                                >
                                  <Edit className="h-3.5 w-3.5" />
                                </Button>
                              )}

                              {REVISION_MANUAL_MODULE_ENABLED &&
                              typeof (row.prestamo_existente_id ??
                                row.prestamo_objetivo_id) === 'number' ? (
                                <Button
                                  type="button"
                                  variant="ghost"
                                  size="icon"
                                  className="h-7 w-7 shrink-0"
                                  title={
                                    'Abrir revisión manual #' +
                                    String(
                                      row.prestamo_existente_id ??
                                        row.prestamo_objetivo_id
                                    )
                                  }
                                  onClick={() =>
                                    navigate(
                                      '/revision-manual/editar/' +
                                        String(
                                          row.prestamo_existente_id ??
                                            row.prestamo_objetivo_id
                                        )
                                    )
                                  }
                                >
                                  <FileText className="h-3.5 w-3.5" />
                                </Button>
                              ) : null}

                              <div className="relative inline-block h-7 w-7 shrink-0 overflow-hidden rounded-md">
                                <select
                                  className="absolute inset-0 box-border h-full max-h-full w-full min-w-0 max-w-full cursor-pointer opacity-0 disabled:cursor-not-allowed"
                                  value=""
                                  title="Estado"
                                  aria-label="Cambiar estado del reporte"
                                  onChange={e => {
                                    const v = e.target.value

                                    e.target.value = ''

                                    if (!v) return

                                    if (v === 'rechazado') {
                                      handleAbrirModalRechazo(row)

                                      return
                                    }

                                    handleCambiarEstado(row.id, v)
                                  }}
                                  disabled={changingEstadoId === row.id}
                                >
                                  <option value="">Seleccionar estado</option>

                                  <option value="en_revision">
                                    En revisión
                                  </option>

                                  {puedeAprobarIndividualRow(row) ? (
                                    <option value="aprobado">Aprobar</option>
                                  ) : null}

                                  {!diagnosticoNoEmail ? (
                                    <option value="rechazado">Rechazar</option>
                                  ) : null}
                                </select>

                                <span
                                  className="pointer-events-none flex h-7 w-7 items-center justify-center rounded-md border border-input bg-background"
                                  title="Estado"
                                >
                                  {changingEstadoId === row.id ? (
                                    <Loader2 className="h-3.5 w-3.5 animate-spin" />
                                  ) : (
                                    <Settings className="h-3.5 w-3.5" />
                                  )}
                                </span>
                              </div>

                              <Button
                                type="button"
                                variant="ghost"
                                size="icon"
                                className="relative z-10 h-7 w-7 shrink-0 text-destructive hover:bg-destructive/10 hover:text-destructive"
                                title="Eliminar"
                                onClick={() =>
                                  handleEliminar(row.id, row.referencia_interna)
                                }
                                disabled={deletingId === row.id}
                              >
                                {deletingId === row.id ? (
                                  <Loader2 className="h-3.5 w-3.5 animate-spin" />
                                ) : (
                                  <Trash2 className="h-3.5 w-3.5" />
                                )}
                              </Button>
                            </div>
                          </td>
                        </tr>
                      ))}
                    </tbody>
                  </table>
                </div>
              </>
            )}

            {data && data.total > data.per_page && (
              <div className="mt-4 flex flex-wrap items-center justify-between gap-2">
                {(() => {
                  const totalPaginas = Math.max(
                    1,
                    Math.ceil(data.total / data.per_page)
                  )
                  const paginaActual = Math.min(Math.max(1, page), totalPaginas)
                  const inicio = (paginaActual - 1) * data.per_page + 1
                  const fin = Math.min(paginaActual * data.per_page, data.total)
                  return (
                    <p className="text-sm text-gray-600">
                      Página{' '}
                      <span className="font-semibold">{paginaActual}</span> de{' '}
                      <span className="font-semibold">{totalPaginas}</span>{' '}
                      <span className="text-muted-foreground">
                        · mostrando {inicio}-{fin} de {data.total}
                      </span>
                    </p>
                  )
                })()}

                <div className="flex gap-2">
                  <Button
                    variant="outline"
                    size="sm"
                    disabled={page <= 1 || loading || refreshing}
                    onClick={() => setPage(p => Math.max(1, p - 1))}
                  >
                    Anterior
                  </Button>

                  <Button
                    variant="outline"
                    size="sm"
                    disabled={
                      page * data.per_page >= data.total ||
                      loading ||
                      refreshing
                    }
                    onClick={() => setPage(p => p + 1)}
                  >
                    Siguiente
                  </Button>
                </div>
              </div>
            )}
          </CardContent>
        </Card>

        {previewComprobante.open &&
          !lgViewport &&
          typeof document !== 'undefined' &&
          createPortal(
            <div
              className="fixed inset-0 z-[240] bg-black/20"
              onClick={closeComprobantePreview}
              role="presentation"
            >
              <div
                className="fixed z-[241] flex select-none flex-col overflow-hidden rounded-xl border border-slate-200 bg-white shadow-2xl ring-1 ring-black/10"
                style={{
                  left: previewFloatLeft,
                  top: previewFloatTop,
                  width: previewFloatW,
                  height: previewFloatH,
                }}
                onClick={e => e.stopPropagation()}
                role="dialog"
                aria-label="Visor temporal de comprobante"
              >
                <div
                  className="flex shrink-0 cursor-grab items-center gap-2 border-b border-slate-100 bg-slate-50/95 px-2 py-2 active:cursor-grabbing"
                  onPointerDown={beginPreviewDrag}
                >
                  <span
                    className="flex shrink-0 flex-col justify-center gap-0.5 py-0.5"
                    aria-hidden
                  >
                    <span className="h-0.5 w-4 rounded-full bg-slate-500" />
                    <span className="h-0.5 w-4 rounded-full bg-slate-500" />
                    <span className="h-0.5 w-4 rounded-full bg-slate-500" />
                  </span>
                  <span className="min-w-0 flex-1 truncate text-xs font-medium text-slate-700">
                    Comprobante #{previewComprobante.pagoId ?? ''}
                  </span>
                  {previewComprobante.contentType?.startsWith('image/') && (
                    <>
                      <Button
                        type="button"
                        variant="ghost"
                        size="sm"
                        className="h-7 w-7 p-0"
                        title="Rotar 90° a la izquierda"
                        aria-label="Rotar 90 grados a la izquierda"
                        onClick={() =>
                          setPreviewComprobante(prev => ({
                            ...prev,
                            rotDeg: (prev.rotDeg - 90 + 360) % 360,
                          }))
                        }
                      >
                        <RotateCcw className="h-4 w-4" />
                      </Button>
                      <Button
                        type="button"
                        variant="ghost"
                        size="sm"
                        className="h-7 w-7 p-0"
                        title="Rotar 90° a la derecha"
                        aria-label="Rotar 90 grados a la derecha"
                        onClick={() =>
                          setPreviewComprobante(prev => ({
                            ...prev,
                            rotDeg: (prev.rotDeg + 90) % 360,
                          }))
                        }
                      >
                        <span className="inline-flex" aria-hidden>
                          <RotateCcw className="h-4 w-4 scale-x-[-1]" />
                        </span>
                      </Button>
                    </>
                  )}
                  <Button
                    type="button"
                    variant="ghost"
                    size="sm"
                    className="h-7 w-7 p-0"
                    title="Cerrar visor"
                    onClick={closeComprobantePreview}
                  >
                    <X className="h-4 w-4" />
                  </Button>
                </div>
                <div className="relative min-h-0 flex-1 overflow-hidden p-1">
                  <div className="flex h-full min-h-0 w-full items-center justify-center overflow-auto rounded-md bg-slate-50">
                    <ComprobantePreviewBody
                      preview={previewComprobante}
                      iframeClassName="h-full min-h-0 w-full border-0"
                    />
                  </div>
                  <button
                    type="button"
                    aria-label="Redimensionar esquina superior izquierda"
                    className="absolute left-0 top-8 z-30 h-5 w-5 cursor-nwse-resize bg-transparent p-0"
                    onPointerDown={beginPreviewResize('nw')}
                  />
                  <button
                    type="button"
                    aria-label="Redimensionar esquina superior derecha"
                    className="absolute right-0 top-8 z-30 h-5 w-5 cursor-nesw-resize bg-transparent p-0"
                    onPointerDown={beginPreviewResize('ne')}
                  />
                  <button
                    type="button"
                    aria-label="Redimensionar esquina inferior izquierda"
                    className="absolute bottom-0 left-0 z-30 h-5 w-5 cursor-nesw-resize bg-transparent p-0"
                    onPointerDown={beginPreviewResize('sw')}
                  />
                  <button
                    type="button"
                    aria-label="Redimensionar esquina inferior derecha"
                    className="absolute bottom-0 right-0 z-30 h-5 w-5 cursor-nwse-resize bg-transparent p-0"
                    onPointerDown={beginPreviewResize('se')}
                  />
                </div>
              </div>
            </div>,
            document.body
          )}

        {/* Modal: interfaz rápida para escribir mensaje de rechazo y enviar correo al cliente */}

        <Dialog
          open={rechazarModal.open}
          onOpenChange={open => {
            if (!open) {
              setRechazarModal({ open: false, row: null })

              setMotivoRechazo('')
            }
          }}
        >
          <DialogContent className="max-w-md">
            <DialogHeader>
              <DialogTitle className="flex items-center gap-2 text-destructive">
                <XCircle className="h-5 w-5" /> Rechazar pago reportado
              </DialogTitle>

              <DialogDescription>
                {rechazarModal.row && (
                  <>
                    Referencia:{' '}
                    <strong>
                      {rechazarModal.row.referencia_interna?.startsWith('#')
                        ? rechazarModal.row.referencia_interna
                        : '#' + String(rechazarModal.row.referencia_interna)}
                    </strong>
                    {rechazarModal.row.correo_enviado_a && (
                      <span className="mt-1 block">
                        Se enviará un correo automáticamente a{' '}
                        <strong>{rechazarModal.row.correo_enviado_a}</strong>{' '}
                        desde <strong>notificaciones@rapicreditca.com</strong>{' '}
                        con el mensaje y el comprobante adjunto.
                      </span>
                    )}
                  </>
                )}
              </DialogDescription>
            </DialogHeader>

            <div className="space-y-2">
              <label className="block text-sm font-medium">
                Mensaje para el cliente (obligatorio)
              </label>

              <textarea
                className="min-h-[100px] w-full resize-y rounded-md border px-3 py-2 text-sm"
                placeholder="Indique el motivo del rechazo. Este texto se enviará por correo al cliente."
                value={motivoRechazo}
                onChange={e => setMotivoRechazo(e.target.value)}
                autoFocus
              />
            </div>

            <DialogFooter>
              <Button
                variant="outline"
                onClick={() => {
                  setRechazarModal({ open: false, row: null })

                  setMotivoRechazo('')
                }}
              >
                Cancelar
              </Button>

              <Button
                variant="destructive"
                onClick={handleConfirmarRechazo}
                disabled={
                  diagnosticoNoEmail ||
                  !motivoRechazo.trim() ||
                  changingEstadoId === rechazarModal.row?.id
                }
              >
                {changingEstadoId === rechazarModal.row?.id ? (
                  <Loader2 className="mr-2 h-4 w-4 animate-spin" />
                ) : (
                  <Mail className="mr-2 h-4 w-4" />
                )}
                {diagnosticoNoEmail
                  ? 'Bloqueado en diagnóstico (sin correo)'
                  : 'Rechazar y enviar correo'}
              </Button>
            </DialogFooter>
          </DialogContent>
        </Dialog>
      </div>
    </div>
  )
}
