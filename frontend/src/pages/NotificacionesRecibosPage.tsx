import {
  useCallback,
  useEffect,
  useLayoutEffect,
  useMemo,
  useRef,
  useState,
  Fragment,
} from 'react'

import { createPortal } from 'react-dom'

import { useSearchParams } from 'react-router-dom'

import { useQuery, useQueryClient } from '@tanstack/react-query'

import {
  AlertTriangle,
  Download,
  Eye,
  FileText,
  LayoutList,
  Loader2,
  Mail,
  RefreshCw,
  RotateCcw,
  Settings,
  TestTube,
  X,
} from 'lucide-react'

import { Button } from '../components/ui/button'
import { Card, CardContent, CardHeader, CardTitle } from '../components/ui/card'
import { Input } from '../components/ui/input'
import { Label } from '../components/ui/label'
import { ModulePageHeader } from '../components/ui/ModulePageHeader'
import {
  EnvioNotificacionesProgressBar,
  type EnvioProgressState,
} from '../components/notificaciones/EnvioNotificacionesProgressBar'
import {
  ConfiguracionRecibos,
  RECIBOS_CONFIG_EMAIL_CUENTAS_QUERY_KEY,
} from '../components/recibos/ConfiguracionRecibos'
import {
  notificacionService,
  type ReciboConciliacionFila,
  type RecibosEjecutarEnvioResponse,
} from '../services/notificacionService'
import { apiClient } from '../services/api'
import { pathApiComprobanteImagenDesdeHref } from '../utils/comprobanteImagenAuth'
import { textoUltimoEnvioKpi } from '../utils/ultimoEnvioKpi'
import { prestamoService } from '../services/prestamoService'
import { NOTIFICACIONES_RECIBOS_LISTADO_QUERY_KEY_PREFIX } from '../constants/queryKeys'
import { toast } from 'sonner'
import { getErrorMessage, isAxiosError } from '../types/errors'
import {
  SortArrowsCuotas,
  filaCoincideFiltroCedulaNotif,
  type NotificacionesCuotasSortCol,
} from './notificaciones/notificacionesPageCells'
import {
  cuotasAtrasadasSortValue,
  fechaVencSortValue,
  numericTotalPendienteSort,
} from './notificaciones/notificacionesListSort'

function hrefComprobanteRecibo(row: ReciboConciliacionFila): string {
  return (
    String(row.link_comprobante ?? '').trim() ||
    String(row.documento_ruta ?? '').trim()
  )
}

function pareceUrlImagenComprobante(u: string): boolean {
  if (!u) return false
  const low = u.toLowerCase()
  if (
    /\/comprobante-imagen\//i.test(u) ||
    low.includes('/pagos/comprobante-imagen/')
  ) {
    return true
  }
  const path = u.split('?')[0].toLowerCase()
  if (/\.(jpe?g|png|gif|webp)$/i.test(path)) return true
  return low.includes('googleusercontent')
}

function esComprobantePdfRow(
  row: ReciboConciliacionFila,
  href: string
): boolean {
  const t = String(row.documento_tipo ?? '').toLowerCase()
  if (t.includes('pdf')) return true
  const n = String(row.documento_nombre ?? '').toLowerCase()
  if (n.endsWith('.pdf')) return true
  if (/\.pdf(\?|#|$)/i.test(String(href).split('?')[0])) return true
  return false
}

const PREVIEW_FLOAT_MIN_W = 240

const PREVIEW_FLOAT_MIN_H = 180

const PREVIEW_FLOAT_DEFAULT_W = 400

const PREVIEW_FLOAT_DEFAULT_H = 520

function clampPreviewFloat(n: number, lo: number, hi: number): number {
  return Math.min(hi, Math.max(lo, n))
}

type PreviewResizeCorner = 'nw' | 'ne' | 'sw' | 'se'

type PreviewInteractState =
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
      corner: PreviewResizeCorner
      startX: number
      startY: number
      originL: number
      originT: number
      originW: number
      originH: number
    }

const fmtMontoPagadoRecibo = new Intl.NumberFormat('es-VE', {
  minimumFractionDigits: 2,
  maximumFractionDigits: 2,
})

function textoMontoPagadoRecibo(n: number | undefined | null): string {
  const v = Number(n)
  if (!Number.isFinite(v)) return '-'
  return fmtMontoPagadoRecibo.format(v)
}

function textoFechaRegistroListado(s: string | null | undefined): string {
  const t = String(s ?? '').trim()
  if (!t) return '-'
  return t.length >= 16 ? t.slice(0, 16).replace('T', ' ') : t
}

function mensajeRecibosRespuestaError(codigo: string): string {
  switch (codigo) {
    case 'email_activo_recibos_desactivado':
      return 'Recibos está desactivado en Configuración > Correo (servicio recibos). Actívelo para envío real o use «Simular» (con modo pruebas puede enviarse muestra SMTP).'
    case 'envio_real_solo_fecha_recepcion_hoy_caracas':
      return 'El envío real solo aplica al día de hoy en Caracas, salvo «Enviar lote pasado (real)» con confirmación.'
    default:
      return codigo
        ? `Respuesta del servidor: ${codigo}`
        : 'Error al ejecutar Recibos.'
  }
}

function respuestaRecibosTieneErrorNegocio(
  out: RecibosEjecutarEnvioResponse
): boolean {
  return typeof out.error === 'string' && out.error.trim().length > 0
}

function destinosPendientesRecibos(
  data:
    | { cedulas_distintas?: number }
    | null
    | undefined
): number {
  return Math.max(0, Number(data?.cedulas_distintas ?? 0))
}

function claveCedulaRecibo(row: ReciboConciliacionFila): string {
  return String(row.cedula_normalizada || row.cedula || '').trim()
}

type GrupoReciboCedula = {
  key: string
  cedula: string
  nombre: string
  filas: ReciboConciliacionFila[]
  montoTotal: number
}

/** Agrupa filas ya ordenadas por cédula (orden de primera aparición = orden de envío). */
function agruparRecibosPorCedula(
  filas: ReciboConciliacionFila[]
): GrupoReciboCedula[] {
  const orden: string[] = []
  const map = new Map<string, GrupoReciboCedula>()
  for (const r of filas) {
    const key = claveCedulaRecibo(r) || `pago-${r.pago_id}`
    let g = map.get(key)
    if (!g) {
      g = {
        key,
        cedula: String(r.cedula ?? key),
        nombre: String(r.nombre ?? ''),
        filas: [],
        montoTotal: 0,
      }
      map.set(key, g)
      orden.push(key)
    }
    g.filas.push(r)
    const m = Number(r.monto_pagado)
    if (Number.isFinite(m)) g.montoTotal += m
  }
  return orden.map(k => map.get(k)!)
}

function filaCoincideFiltroRecibosListado(
  row: ReciboConciliacionFila,
  filtro: string
): boolean {
  const t = filtro.trim()
  if (!t) return true
  if (filaCoincideFiltroCedulaNotif(row, t)) return true
  return String(row.nombre ?? '')
    .toLowerCase()
    .includes(t.toLowerCase())
}

const RECIBOS_PAGE_SIZE_OPTIONS = [25, 50, 100] as const
type RecibosPageSize = (typeof RECIBOS_PAGE_SIZE_OPTIONS)[number]
const RECIBOS_PAGE_SIZE_STORAGE_KEY = 'recibos-listado-page-size'

function leerPageSizeRecibos(): RecibosPageSize {
  try {
    const raw = localStorage.getItem(RECIBOS_PAGE_SIZE_STORAGE_KEY)
    const n = Number(raw)
    if ((RECIBOS_PAGE_SIZE_OPTIONS as readonly number[]).includes(n)) {
      return n as RecibosPageSize
    }
  } catch {
    /* ignore */
  }
  return 50
}

function progressRecibosDesdeEjecutar(
  out: RecibosEjecutarEnvioResponse,
  totalEstimado: number,
  estado: 'enviando' | 'finalizado'
): EnvioProgressState {
  const omit =
    Number(out.omitidos_sin_email ?? 0) +
    Number(out.omitidos_ya_enviado ?? 0) +
    Number(out.omitidos_desistimiento ?? 0) +
    Number(out.omitidos_sin_datos ?? 0) +
    Number(out.omitidos_error_estado_cuenta ?? 0) +
    Number(out.omitidos_cedula_desalineada ?? 0)
  const enviados = Number(out.enviados ?? 0)
  const fallidos = Number(out.fallidos ?? 0)
  const destinos = Number(out.cedulas_distintas ?? 0)
  const proc = enviados + fallidos + omit
  const hasta = Math.max(destinos, proc, totalEstimado, 0)
  return {
    procesados: estado === 'finalizado' ? Math.max(proc, destinos) : proc,
    total: hasta,
    enviados,
    fallidos,
    sin_email: Number(out.omitidos_sin_email ?? 0),
    omitidos: omit,
    hasta,
    tipo_caso: 'RECIBOS',
    estado,
    variante: 'recibos',
    en_curso: 0,
  }
}

function nuevoTokenSeguimientoRecibos(): string {
  if (typeof crypto !== 'undefined' && typeof crypto.randomUUID === 'function') {
    return crypto.randomUUID()
  }
  return `recibos-${Date.now()}-${Math.random().toString(16).slice(2)}`
}

function progressRecibosDesdeSondeo(
  p: {
    procesados?: number
    total?: number
    enviados?: number
    fallidos?: number
    sin_email?: number
    omitidos?: number
    en_curso?: number
    estado?: string
  },
  totalEstimado: number
): EnvioProgressState {
  const total = Math.max(Number(p.total ?? 0), totalEstimado, 0)
  const procesados = Math.max(0, Number(p.procesados ?? 0))
  const estadoRaw = String(p.estado || '')
    .trim()
    .toLowerCase()
  return {
    procesados,
    total,
    enviados: Math.max(0, Number(p.enviados ?? 0)),
    fallidos: Math.max(0, Number(p.fallidos ?? 0)),
    sin_email: Math.max(0, Number(p.sin_email ?? 0)),
    omitidos: Math.max(0, Number(p.omitidos ?? 0)),
    hasta: total,
    tipo_caso: 'RECIBOS',
    estado: estadoRaw === 'finalizado' ? 'finalizado' : 'enviando',
    variante: 'recibos',
    en_curso: Math.max(0, Number(p.en_curso ?? 0)),
  }
}

function CeldaFotografiaPagoRecibo({ row }: { row: ReciboConciliacionFila }) {
  const href = hrefComprobanteRecibo(row)
  const [thumbOk, setThumbOk] = useState(true)
  const [blobUrl, setBlobUrl] = useState<string | null>(null)
  const [blobCargando, setBlobCargando] = useState(false)
  const [blobError, setBlobError] = useState(false)
  const [hoverPreview, setHoverPreview] = useState(false)
  const [panelLeft, setPanelLeft] = useState(0)
  const [panelTop, setPanelTop] = useState(0)
  const [panelW, setPanelW] = useState(PREVIEW_FLOAT_DEFAULT_W)
  const [panelH, setPanelH] = useState(PREVIEW_FLOAT_DEFAULT_H)
  /** Solo vista previa tipo imagen (no PDF/iframe): 0, 90, 180 o 270. */
  const [rotacionVistaPreviaImg, setRotacionVistaPreviaImg] = useState(0)
  const closePreviewTimerRef = useRef<ReturnType<typeof setTimeout> | null>(
    null
  )
  const previewLayoutInitRef = useRef(false)
  const panelLRef = useRef(0)
  const panelTRef = useRef(0)
  const panelWRef = useRef(PREVIEW_FLOAT_DEFAULT_W)
  const panelHRef = useRef(PREVIEW_FLOAT_DEFAULT_H)
  const interactRef = useRef<PreviewInteractState | null>(null)

  const pathAuth = href ? pathApiComprobanteImagenDesdeHref(href) : null
  const requiereAuth = Boolean(pathAuth)
  const esPdf = esComprobantePdfRow(row, href)

  useLayoutEffect(() => {
    panelLRef.current = panelLeft
    panelTRef.current = panelTop
    panelWRef.current = panelW
    panelHRef.current = panelH
  }, [panelLeft, panelTop, panelW, panelH])

  const clearClosePreviewTimer = useCallback(() => {
    if (closePreviewTimerRef.current) {
      clearTimeout(closePreviewTimerRef.current)
      closePreviewTimerRef.current = null
    }
  }, [])

  const openPreview = useCallback(() => {
    clearClosePreviewTimer()
    setHoverPreview(true)
  }, [clearClosePreviewTimer])

  const scheduleClosePreview = useCallback(() => {
    clearClosePreviewTimer()
    closePreviewTimerRef.current = setTimeout(() => {
      closePreviewTimerRef.current = null
      if (interactRef.current) return
      setHoverPreview(false)
    }, 160)
  }, [clearClosePreviewTimer])

  useEffect(() => () => clearClosePreviewTimer(), [clearClosePreviewTimer])

  useEffect(() => {
    previewLayoutInitRef.current = false
  }, [href])

  useEffect(() => {
    setRotacionVistaPreviaImg(0)
  }, [href])

  useEffect(() => {
    if (!hoverPreview) setRotacionVistaPreviaImg(0)
  }, [hoverPreview])

  useEffect(() => {
    if (!hoverPreview) {
      previewLayoutInitRef.current = false
      return
    }
    if (previewLayoutInitRef.current) return
    const vw = window.innerWidth
    const vh = window.innerHeight
    const w = clampPreviewFloat(
      PREVIEW_FLOAT_DEFAULT_W,
      PREVIEW_FLOAT_MIN_W,
      vw - 16
    )
    const h = clampPreviewFloat(
      PREVIEW_FLOAT_DEFAULT_H,
      PREVIEW_FLOAT_MIN_H,
      vh - 24
    )
    const left = clampPreviewFloat(vw - w - 12, 8, vw - w - 8)
    const top = clampPreviewFloat((vh - h) / 2, 10, vh - h - 10)
    setPanelW(w)
    setPanelH(h)
    setPanelLeft(left)
    setPanelTop(top)
    previewLayoutInitRef.current = true
  }, [hoverPreview])

  useEffect(() => {
    if (!href || !pathAuth) {
      setBlobUrl(u => {
        if (u) URL.revokeObjectURL(u)
        return null
      })
      setBlobCargando(false)
      setBlobError(false)
      return
    }
    let cancelado = false
    ;(async () => {
      try {
        setBlobCargando(true)
        setBlobError(false)
        const blob = await apiClient.getBlob(pathAuth)
        if (cancelado) return
        const objectUrl = URL.createObjectURL(blob)
        setBlobUrl(prev => {
          if (prev) URL.revokeObjectURL(prev)
          return objectUrl
        })
      } catch {
        if (!cancelado) {
          setBlobError(true)
          setThumbOk(false)
        }
      } finally {
        if (!cancelado) setBlobCargando(false)
      }
    })()
    return () => {
      cancelado = true
      setBlobUrl(u => {
        if (u) URL.revokeObjectURL(u)
        return null
      })
    }
  }, [href, pathAuth])

  const attachGlobalPointerListeners = useCallback(() => {
    const onMove = (e: PointerEvent) => {
      const s = interactRef.current
      if (!s || e.pointerId !== s.pointerId) return
      const dx = e.clientX - s.startX
      const dy = e.clientY - s.startY
      const vw = window.innerWidth
      const vh = window.innerHeight
      if (s.kind === 'drag') {
        const w = panelWRef.current
        const h = panelHRef.current
        const vis = 56
        setPanelLeft(clampPreviewFloat(s.originL + dx, vis - w, vw - vis))
        setPanelTop(clampPreviewFloat(s.originT + dy, 8, vh - h - 8))
        return
      }
      const { originL: ol, originT: ot, originW: ow, originH: oh, corner } = s
      const right = ol + ow
      const bottom = ot + oh
      if (corner === 'se') {
        setPanelLeft(ol)
        setPanelTop(ot)
        setPanelW(clampPreviewFloat(ow + dx, PREVIEW_FLOAT_MIN_W, vw - ol - 8))
        setPanelH(clampPreviewFloat(oh + dy, PREVIEW_FLOAT_MIN_H, vh - ot - 8))
      } else if (corner === 'ne') {
        const nw = clampPreviewFloat(ow + dx, PREVIEW_FLOAT_MIN_W, vw - ol - 8)
        const nt = clampPreviewFloat(ot + dy, 8, bottom - PREVIEW_FLOAT_MIN_H)
        const nh = bottom - nt
        setPanelLeft(ol)
        setPanelTop(nt)
        setPanelW(nw)
        setPanelH(nh)
      } else if (corner === 'sw') {
        const nl = clampPreviewFloat(ol + dx, 8, right - PREVIEW_FLOAT_MIN_W)
        const nw = right - nl
        const nh = clampPreviewFloat(oh + dy, PREVIEW_FLOAT_MIN_H, vh - ot - 8)
        setPanelLeft(nl)
        setPanelTop(ot)
        setPanelW(nw)
        setPanelH(nh)
      } else if (corner === 'nw') {
        const nl = clampPreviewFloat(ol + dx, 8, right - PREVIEW_FLOAT_MIN_W)
        const nw = right - nl
        const nt = clampPreviewFloat(ot + dy, 8, bottom - PREVIEW_FLOAT_MIN_H)
        const nh = bottom - nt
        setPanelLeft(nl)
        setPanelTop(nt)
        setPanelW(nw)
        setPanelH(nh)
      }
    }
    const onUp = (e: PointerEvent) => {
      const s = interactRef.current
      if (!s || e.pointerId !== s.pointerId) return
      interactRef.current = null
      window.removeEventListener('pointermove', onMove)
      window.removeEventListener('pointerup', onUp)
      window.removeEventListener('pointercancel', onUp)
    }
    window.addEventListener('pointermove', onMove)
    window.addEventListener('pointerup', onUp)
    window.addEventListener('pointercancel', onUp)
  }, [])

  const beginDragPanel = useCallback(
    (e: React.PointerEvent) => {
      if (e.button !== 0) return
      e.preventDefault()
      e.stopPropagation()
      clearClosePreviewTimer()
      interactRef.current = {
        kind: 'drag',
        pointerId: e.pointerId,
        startX: e.clientX,
        startY: e.clientY,
        originL: panelLRef.current,
        originT: panelTRef.current,
      }
      attachGlobalPointerListeners()
    },
    [attachGlobalPointerListeners, clearClosePreviewTimer]
  )

  const beginResizePanel = useCallback(
    (corner: PreviewResizeCorner) => (e: React.PointerEvent) => {
      if (e.button !== 0) return
      e.preventDefault()
      e.stopPropagation()
      clearClosePreviewTimer()
      interactRef.current = {
        kind: 'resize',
        pointerId: e.pointerId,
        corner,
        startX: e.clientX,
        startY: e.clientY,
        originL: panelLRef.current,
        originT: panelTRef.current,
        originW: panelWRef.current,
        originH: panelHRef.current,
      }
      attachGlobalPointerListeners()
    },
    [attachGlobalPointerListeners, clearClosePreviewTimer]
  )

  if (!href) {
    return <span className="text-sm text-gray-400">-</span>
  }

  const imgSrc = requiereAuth ? blobUrl : href
  const miniaturaEsImagen = Boolean(imgSrc) && !esPdf && thumbOk

  const vistaPreviaImagenConRotacion = (src: string) => (
    <div className="relative flex h-full min-h-0 w-full flex-col">
      <div className="pointer-events-auto absolute right-2 top-2 z-20 flex gap-1 rounded-lg border border-slate-200 bg-white/95 p-1 shadow-md">
        <Button
          type="button"
          variant="ghost"
          size="sm"
          className="h-8 w-8 shrink-0 p-0"
          title="Girar 90° a la izquierda"
          aria-label="Girar imagen 90 grados a la izquierda"
          onClick={e => {
            e.stopPropagation()
            e.preventDefault()
            setRotacionVistaPreviaImg(r => (r - 90 + 360) % 360)
          }}
        >
          <RotateCcw className="h-4 w-4" aria-hidden />
        </Button>
        <Button
          type="button"
          variant="ghost"
          size="sm"
          className="h-8 w-8 shrink-0 p-0"
          title="Girar 90° a la derecha"
          aria-label="Girar imagen 90 grados a la derecha"
          onClick={e => {
            e.stopPropagation()
            e.preventDefault()
            setRotacionVistaPreviaImg(r => (r + 90) % 360)
          }}
        >
          <span className="inline-flex" aria-hidden>
            <RotateCcw className="h-4 w-4 scale-x-[-1]" />
          </span>
        </Button>
        <Button
          type="button"
          variant="ghost"
          size="sm"
          className="h-8 w-8 shrink-0 p-0"
          title="Restablecer orientación"
          aria-label="Restablecer rotación de la imagen"
          disabled={rotacionVistaPreviaImg === 0}
          onClick={e => {
            e.stopPropagation()
            e.preventDefault()
            setRotacionVistaPreviaImg(0)
          }}
        >
          <RefreshCw className="h-4 w-4" aria-hidden />
        </Button>
      </div>
      <div className="flex min-h-0 flex-1 items-center justify-center overflow-auto p-2">
        <div
          className="inline-flex max-h-full max-w-full origin-center transition-transform duration-200 ease-out"
          style={{ transform: `rotate(${rotacionVistaPreviaImg}deg)` }}
        >
          <img
            src={src}
            alt=""
            className="max-h-full max-w-full object-contain"
          />
        </div>
      </div>
    </div>
  )

  const cuerpoVistaPrevia =
    blobCargando && requiereAuth ? (
      <div className="flex min-h-[160px] flex-1 items-center justify-center">
        <Loader2
          className="h-10 w-10 animate-spin text-slate-500"
          aria-hidden
        />
      </div>
    ) : requiereAuth && blobUrl && esPdf ? (
      <iframe
        title={String(row.documento_nombre ?? 'Comprobante PDF')}
        src={blobUrl}
        className="h-full min-h-0 w-full flex-1 rounded-md border-0 bg-slate-50"
      />
    ) : miniaturaEsImagen && imgSrc ? (
      vistaPreviaImagenConRotacion(imgSrc)
    ) : requiereAuth && blobUrl ? (
      <iframe
        title={String(row.documento_nombre ?? 'Comprobante')}
        src={blobUrl}
        className="h-full min-h-0 w-full flex-1 rounded-md border-0 bg-slate-50"
      />
    ) : !requiereAuth && !esPdf ? (
      vistaPreviaImagenConRotacion(href)
    ) : (
      <div className="flex min-h-[120px] flex-col items-center justify-center gap-2 px-3 text-center text-sm text-slate-600">
        <FileText className="h-10 w-10 text-slate-400" aria-hidden />
        <span>Vista previa no disponible para este archivo.</span>
        {!requiereAuth && (
          <a
            href={href}
            target="_blank"
            rel="noopener noreferrer"
            className="text-violet-700 underline hover:text-violet-900"
          >
            Abrir enlace
          </a>
        )}
      </div>
    )

  const panelVistaPrevia =
    hoverPreview &&
    typeof document !== 'undefined' &&
    createPortal(
      <div
        className="pointer-events-auto fixed z-[220] flex select-none flex-col overflow-hidden rounded-xl border border-slate-200 bg-white shadow-2xl ring-1 ring-black/5"
        style={{
          left: panelLeft,
          top: panelTop,
          width: panelW,
          height: panelH,
        }}
        onMouseEnter={openPreview}
        onMouseLeave={scheduleClosePreview}
        role="dialog"
        aria-label="Vista previa del comprobante"
      >
        <div
          className="flex shrink-0 cursor-grab items-center gap-2 border-b border-slate-100 bg-slate-50/95 px-2 py-2 active:cursor-grabbing"
          onPointerDown={beginDragPanel}
        >
          <span
            className="flex shrink-0 flex-col justify-center gap-0.5 py-0.5"
            aria-hidden
          >
            <span className="h-0.5 w-4 rounded-full bg-slate-500" />
            <span className="h-0.5 w-4 rounded-full bg-slate-500" />
            <span className="h-0.5 w-4 rounded-full bg-slate-500" />
          </span>
          <span className="min-w-0 flex-1 text-xs font-medium text-slate-700">
            Arrastrar aquí · esquinas para tamaño
          </span>
        </div>
        <div className="relative min-h-0 flex-1 overflow-hidden p-1">
          <div className="flex h-full min-h-0 w-full items-center justify-center overflow-auto">
            {cuerpoVistaPrevia}
          </div>
          <button
            type="button"
            aria-label="Redimensionar esquina superior izquierda"
            className="absolute left-0 top-10 z-30 h-5 w-5 cursor-nwse-resize touch-none bg-transparent p-0"
            onPointerDown={beginResizePanel('nw')}
          />
          <button
            type="button"
            aria-label="Redimensionar esquina superior derecha"
            className="absolute right-0 top-10 z-30 h-5 w-5 cursor-nesw-resize touch-none bg-transparent p-0"
            onPointerDown={beginResizePanel('ne')}
          />
          <button
            type="button"
            aria-label="Redimensionar esquina inferior izquierda"
            className="absolute bottom-0 left-0 z-30 h-5 w-5 cursor-nesw-resize touch-none bg-transparent p-0"
            onPointerDown={beginResizePanel('sw')}
          />
          <button
            type="button"
            aria-label="Redimensionar esquina inferior derecha"
            className="absolute bottom-0 right-0 z-30 h-5 w-5 cursor-nwse-resize touch-none bg-transparent p-0"
            onPointerDown={beginResizePanel('se')}
          />
        </div>
      </div>,
      document.body
    )

  return (
    <>
      <div
        className="inline-flex max-w-[14rem] cursor-default select-none items-center gap-2 rounded-md text-violet-700 hover:text-violet-900"
        onMouseEnter={openPreview}
        onMouseLeave={scheduleClosePreview}
        role="group"
        title={
          String(row.documento_nombre ?? '').trim() ||
          'Pase el cursor: vista previa flotante (arrastrar y redimensionar)'
        }
      >
        {blobCargando && requiereAuth ? (
          <span className="inline-flex h-12 w-12 shrink-0 items-center justify-center rounded border border-gray-200 bg-slate-50">
            <Loader2
              className="h-5 w-5 animate-spin text-slate-500"
              aria-hidden
            />
          </span>
        ) : esPdf && (requiereAuth ? Boolean(blobUrl) : true) ? (
          <span className="inline-flex h-12 w-12 shrink-0 items-center justify-center rounded border border-gray-200 bg-slate-50">
            <FileText className="h-6 w-6 text-slate-500" aria-hidden />
          </span>
        ) : miniaturaEsImagen && imgSrc ? (
          <img
            src={imgSrc}
            alt=""
            className="h-12 w-12 shrink-0 rounded border border-gray-200 bg-white object-cover"
            onError={() => setThumbOk(false)}
          />
        ) : (
          <span className="inline-flex h-12 w-12 shrink-0 items-center justify-center rounded border border-gray-200 bg-slate-50">
            <Eye className="h-6 w-6 text-slate-500" aria-hidden />
          </span>
        )}
        <span className="text-xs font-medium">Abrir</span>
      </div>
      {panelVistaPrevia}
    </>
  )
}

type TabId = 'listado' | 'configuracion'

/** Hasta ``maxButtons`` números de página centrados alrededor de ``current`` (ej. 1-5 en página 1 de 14). */
function numerosPaginaVisibles(
  current: number,
  total: number,
  maxButtons = 5
): number[] {
  if (total <= 0) return []
  if (total <= maxButtons) {
    return Array.from({ length: total }, (_, i) => i + 1)
  }
  let start = Math.max(1, current - Math.floor(maxButtons / 2))
  let end = start + maxButtons - 1
  if (end > total) {
    end = total
    start = Math.max(1, end - maxButtons + 1)
  }
  return Array.from({ length: end - start + 1 }, (_, i) => start + i)
}

/** Día calendario America/Caracas en YYYY-MM-DD (alineado al backend). */
function fechaHoyIsoCaracas(): string {
  return new Intl.DateTimeFormat('en-CA', {
    timeZone: 'America/Caracas',
    year: 'numeric',
    month: '2-digit',
    day: '2-digit',
  }).format(new Date())
}

/** ``creado_en`` de ``recibos_email_envio`` (ISO) mostrado en Caracas. */
function fmtInstanteRegistroRecibosCaracas(isoUtc: string): string {
  const t = String(isoUtc || '').trim()
  if (!t) return '-'
  const ms = Date.parse(t)
  if (Number.isNaN(ms)) return t
  return new Intl.DateTimeFormat('es-VE', {
    timeZone: 'America/Caracas',
    dateStyle: 'short',
    timeStyle: 'medium',
  }).format(new Date(ms))
}

/** Rótulo legible para cada lote (orden cronológico del backend). */
function etiquetaOrdinalEnvioRecibos(n: number): string {
  if (!Number.isFinite(n) || n < 1) return `Envío ${String(n)}`
  if (n === 2) return '2.o envío'
  const mod10 = n % 10
  const mod100 = n % 100
  if (mod10 === 1 && mod100 !== 11) return `${n}.er envío`
  if (mod10 === 3 && mod100 !== 13) return `${n}.er envío`
  return `${n}.º envío`
}

export default function NotificacionesRecibosPage() {
  const qc = useQueryClient()
  const [searchParams, setSearchParams] = useSearchParams()
  const [recibosCfgResetSeq, setRecibosCfgResetSeq] = useState(0)
  const tabRaw = (searchParams.get('tab') || '').trim().toLowerCase()
  const activeTab: TabId =
    tabRaw === 'configuracion' ? 'configuracion' : 'listado'

  const setActiveTab = useCallback(
    (id: TabId) => {
      setSearchParams(
        p => {
          const n = new URLSearchParams(p)
          if (id === 'listado') n.delete('tab')
          else n.set('tab', 'configuracion')
          return n
        },
        { replace: true }
      )
    },
    [setSearchParams]
  )

  useEffect(() => {
    const prev = document.title
    document.title = 'Recibos | Notificaciones | RapiCredit'
    return () => {
      document.title = prev
    }
  }, [])

  const [fechaCaracas, setFechaCaracas] = useState('')
  const [filtroCedula, setFiltroCedula] = useState('')
  const [pageSizeRecibos, setPageSizeRecibos] = useState<RecibosPageSize>(() =>
    leerPageSizeRecibos()
  )
  const [sortCol, setSortCol] = useState<NotificacionesCuotasSortCol | null>(
    null
  )
  const [sortDir, setSortDir] = useState<'asc' | 'desc'>('asc')
  const [descargandoEstadoCuentaId, setDescargandoEstadoCuentaId] = useState<
    number | null
  >(null)
  const [paginaRecibosListado, setPaginaRecibosListado] = useState(1)
  const [envioManualEnCurso, setEnvioManualEnCurso] = useState(false)
  const [envioProgress, setEnvioProgress] =
    useState<EnvioProgressState | null>(null)
  const [envioLotePasadoEnCurso, setEnvioLotePasadoEnCurso] = useState(false)
  const [simulacionEnCurso, setSimulacionEnCurso] = useState(false)
  const progresoRecibosPollRef = useRef<number | null>(null)
  const progresoRecibosSondeoActivoRef = useRef(false)

  const detenerSondeoProgresoRecibos = () => {
    progresoRecibosSondeoActivoRef.current = false
    if (progresoRecibosPollRef.current != null) {
      window.clearInterval(progresoRecibosPollRef.current)
      progresoRecibosPollRef.current = null
    }
  }

  const iniciarSondeoProgresoRecibos = (
    token: string,
    totalEstimado: number
  ) => {
    detenerSondeoProgresoRecibos()
    progresoRecibosSondeoActivoRef.current = true
    let enVuelo = false
    const consultar = async () => {
      if (enVuelo || !progresoRecibosSondeoActivoRef.current) return
      enVuelo = true
      try {
        const p = await notificacionService.obtenerProgresoRecibosEnvio()
        if (!progresoRecibosSondeoActivoRef.current) return
        if (String(p?.token || '') !== token) return
        const estado = String(p?.estado || '')
          .trim()
          .toLowerCase()
        if (estado !== 'enviando' && estado !== 'finalizado') return
        setEnvioProgress(progressRecibosDesdeSondeo(p, totalEstimado))
      } catch {
        /* El POST sigue; el siguiente sondeo reintenta. */
      } finally {
        enVuelo = false
      }
    }
    void consultar()
    progresoRecibosPollRef.current = window.setInterval(() => {
      void consultar()
    }, 800)
  }

  useEffect(() => {
    return () => {
      detenerSondeoProgresoRecibos()
    }
  }, [])

  const listadoKey = useMemo(
    () => [
      ...NOTIFICACIONES_RECIBOS_LISTADO_QUERY_KEY_PREFIX,
      fechaCaracas || 'hoy',
    ],
    [fechaCaracas]
  )

  const {
    data,
    isFetching,
    isError,
    isPlaceholderData,
    error: listadoError,
    refetch,
  } = useQuery({
    queryKey: listadoKey,
    queryFn: () =>
      notificacionService.listarRecibosConciliacion({
        fecha_caracas: fechaCaracas.trim() || undefined,
      }),
    enabled: activeTab === 'listado',
    placeholderData: previousData => previousData,
    retry: (failureCount, err) => {
      if (isAxiosError(err)) {
        const s = err.response?.status
        if (typeof s === 'number' && s >= 400 && s < 500) return false
      }
      return failureCount < 2
    },
  })

  const totalPagosListado = data?.total_pagos ?? 0
  const list: ReciboConciliacionFila[] = data?.pagos ?? []
  const kpiEnviados = data?.kpis?.correos_enviados ?? 0
  const kpiRebotados = data?.kpis?.correos_rebotados ?? 0
  const kpiUltimoEnvio = textoUltimoEnvioKpi(data?.kpis?.ultimo_envio)
  const kpiRegDia = data?.kpis?.cedulas_registradas_envio_dia ?? 0
  const kpiCedVentana = data?.kpis?.cedulas_en_ventana_total ?? 0
  const kpiPagosVentana = data?.kpis?.pagos_en_ventana_total ?? 0
  const kpiRegistrosTotal = data?.kpis?.registros_envio_dia_total ?? 0
  const olasEnvio = data?.kpis?.olas_envio_recibos_dia ?? []

  useEffect(() => {
    setFiltroCedula('')
    setSortCol(null)
    setSortDir('asc')
    setPaginaRecibosListado(1)
  }, [fechaCaracas])

  useEffect(() => {
    setPaginaRecibosListado(1)
  }, [filtroCedula, sortCol, sortDir, pageSizeRecibos])

  const cambiarPageSizeRecibos = useCallback((n: RecibosPageSize) => {
    setPageSizeRecibos(n)
    try {
      localStorage.setItem(RECIBOS_PAGE_SIZE_STORAGE_KEY, String(n))
    } catch {
      /* ignore */
    }
  }, [])

  const aplicarOrdenAsc = useCallback((c: NotificacionesCuotasSortCol) => {
    setSortCol(c)
    setSortDir('asc')
  }, [])

  const aplicarOrdenDesc = useCallback((c: NotificacionesCuotasSortCol) => {
    setSortCol(c)
    setSortDir('desc')
  }, [])

  const sortedList = useMemo(() => {
    if (!sortCol || list.length === 0) return list

    const cmp = (
      a: ReciboConciliacionFila,
      b: ReciboConciliacionFila
    ): number => {
      switch (sortCol) {
        case 'nombre':
          return String(a.nombre ?? '').localeCompare(
            String(b.nombre ?? ''),
            'es',
            {
              sensitivity: 'base',
            }
          )
        case 'cedula':
          return String(a.cedula ?? '').localeCompare(
            String(b.cedula ?? ''),
            'es',
            {
              sensitivity: 'base',
            }
          )
        case 'fecha_registro':
          return String(a.fecha_registro ?? '').localeCompare(
            String(b.fecha_registro ?? '')
          )
        case 'monto_pagado': {
          const ma = Number(a.monto_pagado)
          const mb = Number(b.monto_pagado)
          const va = Number.isFinite(ma) ? ma : 0
          const vb = Number.isFinite(mb) ? mb : 0
          return va - vb
        }
        case 'numero_cuota': {
          const na = a.numero_cuota
          const nb = b.numero_cuota
          const va =
            na == null || Number.isNaN(Number(na))
              ? Number.POSITIVE_INFINITY
              : Number(na)
          const vb =
            nb == null || Number.isNaN(Number(nb))
              ? Number.POSITIVE_INFINITY
              : Number(nb)
          return va - vb
        }
        case 'fecha_vencimiento':
          return (
            fechaVencSortValue(a.fecha_vencimiento) -
            fechaVencSortValue(b.fecha_vencimiento)
          )
        case 'cuotas_atrasadas':
          return cuotasAtrasadasSortValue(a) - cuotasAtrasadasSortValue(b)
        case 'total_pendiente': {
          const va = numericTotalPendienteSort(a)
          const vb = numericTotalPendienteSort(b)
          const na = va == null ? Number.POSITIVE_INFINITY : va
          const nb = vb == null ? Number.POSITIVE_INFINITY : vb
          return na - nb
        }
        default:
          return 0
      }
    }

    const out = [...list]
    out.sort((a, b) => {
      const p = sortDir === 'asc' ? cmp(a, b) : -cmp(a, b)
      if (p !== 0) return p
      return a.pago_id - b.pago_id
    })
    return out
  }, [list, sortCol, sortDir])

  const listaFiltradaCedula = useMemo(() => {
    const q = filtroCedula.trim()
    if (!q) return sortedList
    return sortedList.filter(row => filaCoincideFiltroRecibosListado(row, q))
  }, [sortedList, filtroCedula])

  const gruposPorCedula = useMemo(
    () => agruparRecibosPorCedula(listaFiltradaCedula),
    [listaFiltradaCedula]
  )

  const totalFilasListado = listaFiltradaCedula.length
  const totalCorreosListado = gruposPorCedula.length
  const totalPaginasListado = Math.max(
    1,
    Math.ceil(totalCorreosListado / pageSizeRecibos)
  )

  useEffect(() => {
    if (paginaRecibosListado > totalPaginasListado) {
      setPaginaRecibosListado(totalPaginasListado)
    }
  }, [paginaRecibosListado, totalPaginasListado])

  const gruposPaginaRecibos = useMemo(() => {
    const start = (paginaRecibosListado - 1) * pageSizeRecibos
    return gruposPorCedula.slice(start, start + pageSizeRecibos)
  }, [gruposPorCedula, paginaRecibosListado, pageSizeRecibos])

  const rangoCorreosPagina = useMemo(() => {
    if (totalCorreosListado === 0) return { desde: 0, hasta: 0 }
    const desde = (paginaRecibosListado - 1) * pageSizeRecibos + 1
    const hasta = Math.min(
      paginaRecibosListado * pageSizeRecibos,
      totalCorreosListado
    )
    return { desde, hasta }
  }, [paginaRecibosListado, pageSizeRecibos, totalCorreosListado])

  const numerosPaginaRecibos = useMemo(
    () => numerosPaginaVisibles(paginaRecibosListado, totalPaginasListado, 5),
    [paginaRecibosListado, totalPaginasListado]
  )

  const handleDescargarEstadoCuentaPdf = async (prestamoId: number) => {
    setDescargandoEstadoCuentaId(prestamoId)
    try {
      await prestamoService.descargarEstadoCuentaPDF(prestamoId)
      toast.success('Estado de cuenta PDF descargado exitosamente')
    } catch (e) {
      console.error(e)
      toast.error('Error al exportar estado de cuenta PDF')
    } finally {
      setDescargandoEstadoCuentaId(null)
    }
  }

  const estadoCuentaPdfCell = (prestamoId: number | undefined) => {
    if (prestamoId == null) {
      return (
        <span className="text-xs text-gray-400" title="Sin id de préstamo">
          -
        </span>
      )
    }
    return (
      <Button
        type="button"
        variant="ghost"
        size="icon"
        className="h-9 w-9 shrink-0 text-blue-600 hover:bg-blue-50 hover:text-blue-800"
        disabled={descargandoEstadoCuentaId === prestamoId}
        onClick={() => void handleDescargarEstadoCuentaPdf(prestamoId)}
        title="Exportar estado de cuenta en PDF (mismo que en tabla de amortización)"
        aria-label="Exportar estado de cuenta en PDF"
      >
        <Download
          className={`h-4 w-4 ${
            descargandoEstadoCuentaId === prestamoId ? 'animate-pulse' : ''
          }`}
          aria-hidden
        />
      </Button>
    )
  }

  const tabNav = (
    <div className="border-b border-gray-200">
      <nav
        role="tablist"
        aria-label="Recibos: listado y configuración"
        className="flex flex-wrap gap-2"
      >
        <button
          type="button"
          role="tab"
          id="recibos-cfg-tab-listado"
          aria-selected={activeTab === 'listado'}
          aria-controls="recibos-cfg-panel-listado"
          onClick={() => setActiveTab('listado')}
          className={`flex items-center gap-2 rounded-t px-3 py-2 text-sm font-medium ${
            activeTab === 'listado'
              ? 'border border-b-0 border-gray-200 bg-white text-blue-600'
              : 'text-gray-500 hover:text-gray-700'
          }`}
        >
          <LayoutList className="h-4 w-4" aria-hidden />
          Listado y envío
        </button>
        <button
          type="button"
          role="tab"
          id="recibos-cfg-tab-configuracion"
          aria-selected={activeTab === 'configuracion'}
          aria-controls="recibos-cfg-panel-config"
          onClick={() => setActiveTab('configuracion')}
          className={`flex items-center gap-2 rounded-t px-3 py-2 text-sm font-medium ${
            activeTab === 'configuracion'
              ? 'border border-b-0 border-gray-200 bg-white text-blue-600'
              : 'text-gray-500 hover:text-gray-700'
          }`}
        >
          <Settings className="h-4 w-4" aria-hidden />
          Configuración
        </button>
      </nav>
    </div>
  )

  if (activeTab === 'configuracion') {
    return (
      <div className="space-y-6">
        <ModulePageHeader
          icon={FileText}
          title="Recibos"
          description="Correo con PDF de estado de cuenta tras pagos conciliados (tabla pagos, vínculo cuotas). Zona America/Caracas."
          actions={
            <div className="flex flex-wrap items-center gap-2">
              <Button
                type="button"
                variant="outline"
                onClick={() => {
                  void qc.invalidateQueries({
                    queryKey: [...RECIBOS_CONFIG_EMAIL_CUENTAS_QUERY_KEY],
                  })
                }}
              >
                <RefreshCw className="mr-2 h-4 w-4" aria-hidden />
                Actualización manual
              </Button>

              <Button
                type="button"
                variant="outline"
                size="sm"
                className="border-red-400 text-red-800 hover:bg-red-50"
                onClick={() => setRecibosCfgResetSeq(s => s + 1)}
                title="Restablece la interfaz si Guardar o Prueba queda colgado (no cancela el servidor)."
              >
                <X className="mr-2 h-4 w-4" aria-hidden />
                Cancelar
              </Button>
            </div>
          }
        />

        {tabNav}

        <div
          role="tabpanel"
          id="recibos-cfg-panel-config"
          aria-labelledby="recibos-cfg-tab-configuracion"
        >
          <ConfiguracionRecibos emergencyResetSeq={recibosCfgResetSeq} />
        </div>
      </div>
    )
  }

  const hoyCaracasIso = fechaHoyIsoCaracas()
  const fechaCaracasTrim = fechaCaracas.trim()

  const ejecutar = async () => {
    if (data !== undefined && totalPagosListado === 0) {
      toast.warning(
        'No hay pagos en la ventana para la fecha indicada: no se envía correo a nadie. Actualice el listado o cambie la fecha (ventana 00:00-23:59 Caracas).'
      )
      return
    }
    if (fechaCaracasTrim && fechaCaracasTrim > hoyCaracasIso) {
      toast.error('No se permite envío real para una fecha futura (Caracas).')
      return
    }
    if (fechaCaracasTrim && fechaCaracasTrim < hoyCaracasIso) {
      toast.warning(
        'Para un día pasado use «Enviar lote pasado (real)» (confirmación explícita).'
      )
      return
    }
    setEnvioManualEnCurso(true)
    const totalEstimado = destinosPendientesRecibos(data)
    const tokenSeguimiento = nuevoTokenSeguimientoRecibos()
    setEnvioProgress({
      procesados: 0,
      total: totalEstimado,
      enviados: 0,
      fallidos: 0,
      sin_email: 0,
      omitidos: 0,
      hasta: totalEstimado,
      tipo_caso: 'RECIBOS',
      estado: 'enviando',
      variante: 'recibos',
      en_curso: 0,
    })
    iniciarSondeoProgresoRecibos(tokenSeguimiento, totalEstimado)
    try {
      const out = await notificacionService.ejecutarRecibosEnvio({
        fecha_caracas: fechaCaracasTrim || undefined,
        solo_simular: false,
        forzar_envio_fecha_pasada: false,
        token_seguimiento: tokenSeguimiento,
      })
      if (respuestaRecibosTieneErrorNegocio(out)) {
        toast.error(mensajeRecibosRespuestaError(String(out.error)))
        await refetch()
        return
      }
      if (out.sin_casos_en_ventana === true) {
        toast('Sin casos en la ventana: no se envió ningún correo.')
        await refetch()
        return
      }
      const resumen = `enviados=${String(out.enviados)} fallidos=${String(out.fallidos)} cedulas=${String(out.cedulas_distintas)} omitidos_sin_email=${String(out.omitidos_sin_email)}`
      setEnvioProgress(progressRecibosDesdeEjecutar(out, totalEstimado, 'finalizado'))
      toast.success(`Envío manual: ${resumen}`)
      await refetch()
    } catch (e) {
      toast.error(getErrorMessage(e))
    } finally {
      detenerSondeoProgresoRecibos()
      setEnvioManualEnCurso(false)
      window.setTimeout(() => setEnvioProgress(null), 4000)
    }
  }

  const ejecutarLotePasadoReal = async () => {
    if (data !== undefined && totalPagosListado === 0) {
      toast.warning(
        'No hay pagos en la ventana para la fecha indicada: no se envía correo a nadie. Actualice el listado o cambie la fecha (ventana 00:00-23:59 Caracas).'
      )
      return
    }
    if (!fechaCaracasTrim) {
      toast.warning('Indique la fecha Caracas (YYYY-MM-DD) del lote pasado.')
      return
    }
    if (fechaCaracasTrim >= hoyCaracasIso) {
      toast.warning(
        'El envío manual de lote pasado solo aplica a fechas anteriores a hoy (Caracas).'
      )
      return
    }
    const ok = window.confirm(
      `¿Enviar correo REAL de Recibos?\n\nDía de corte (Caracas): ${fechaCaracasTrim}\nVentana: pagos registrados o conciliados ese día 00:00-23:59 (America/Caracas); hoy incluye pendientes de ayer.\n\n` +
        'Se respeta idempotencia (recibos_email_envio por cédula y día). Los destinatarios son los del cliente.'
    )
    if (!ok) return
    setEnvioLotePasadoEnCurso(true)
    const totalEstimadoLp = destinosPendientesRecibos(data)
    const tokenSeguimientoLp = nuevoTokenSeguimientoRecibos()
    setEnvioProgress({
      procesados: 0,
      total: totalEstimadoLp,
      enviados: 0,
      fallidos: 0,
      sin_email: 0,
      omitidos: 0,
      hasta: totalEstimadoLp,
      tipo_caso: 'RECIBOS',
      estado: 'enviando',
      variante: 'recibos',
      en_curso: 0,
    })
    iniciarSondeoProgresoRecibos(tokenSeguimientoLp, totalEstimadoLp)
    try {
      const out = await notificacionService.ejecutarRecibosEnvio({
        fecha_caracas: fechaCaracasTrim,
        solo_simular: false,
        forzar_envio_fecha_pasada: true,
        token_seguimiento: tokenSeguimientoLp,
      })
      if (respuestaRecibosTieneErrorNegocio(out)) {
        toast.error(mensajeRecibosRespuestaError(String(out.error)))
        await refetch()
        return
      }
      if (out.sin_casos_en_ventana === true) {
        toast('Sin casos en la ventana: no se envió ningún correo.')
        await refetch()
        return
      }
      const resumen = `enviados=${String(out.enviados)} fallidos=${String(out.fallidos)} cedulas=${String(out.cedulas_distintas)} omitidos_sin_email=${String(out.omitidos_sin_email)}`
      setEnvioProgress(
        progressRecibosDesdeEjecutar(out, totalEstimadoLp, 'finalizado')
      )
      toast.success(`Lote pasado: ${resumen}`)
      await refetch()
    } catch (e) {
      toast.error(getErrorMessage(e))
    } finally {
      detenerSondeoProgresoRecibos()
      setEnvioLotePasadoEnCurso(false)
      window.setTimeout(() => setEnvioProgress(null), 4000)
    }
  }

  const simularEnvio = async () => {
    setSimulacionEnCurso(true)
    const totalEstimadoSim = destinosPendientesRecibos(data)
    const tokenSeguimientoSim = nuevoTokenSeguimientoRecibos()
    setEnvioProgress({
      procesados: 0,
      total: totalEstimadoSim,
      enviados: 0,
      fallidos: 0,
      sin_email: 0,
      omitidos: 0,
      hasta: totalEstimadoSim,
      tipo_caso: 'RECIBOS',
      estado: 'enviando',
      variante: 'recibos',
      en_curso: 0,
    })
    iniciarSondeoProgresoRecibos(tokenSeguimientoSim, totalEstimadoSim)
    try {
      const out = await notificacionService.ejecutarRecibosEnvio({
        fecha_caracas: fechaCaracasTrim || undefined,
        solo_simular: true,
        forzar_envio_fecha_pasada: false,
        token_seguimiento: tokenSeguimientoSim,
      })
      if (respuestaRecibosTieneErrorNegocio(out)) {
        toast.error(mensajeRecibosRespuestaError(String(out.error)))
        return
      }
      if (out.sin_casos_en_ventana === true) {
        toast(
          'Simulación: sin casos en la ventana (ningún pago en la franja o ninguna cédula procesable).'
        )
        return
      }
      setEnvioProgress(
        progressRecibosDesdeEjecutar(out, totalEstimadoSim, 'finalizado')
      )
      toast.success(
        `Simulación: ${String(out.cedulas_distintas)} cédula(s), ${String(out.pagos_en_ventana)} pago(s) en ventana. No se escribe recibos_email_envio; con modo pruebas activo puede enviarse muestra SMTP por cédula.`
      )
    } catch (e) {
      toast.error(getErrorMessage(e))
    } finally {
      detenerSondeoProgresoRecibos()
      setSimulacionEnCurso(false)
      window.setTimeout(() => setEnvioProgress(null), 4000)
    }
  }

  const esFechaPasadaReal = Boolean(
    fechaCaracasTrim && fechaCaracasTrim < hoyCaracasIso
  )
  const accionRecibosEnCurso =
    envioManualEnCurso || envioLotePasadoEnCurso || simulacionEnCurso

  return (
    <div className="space-y-6">
      <ModulePageHeader
        icon={FileText}
        title="Recibos"
        description="Correo con PDF de estado de cuenta tras pagos conciliados (tabla pagos, vínculo cuotas). Zona America/Caracas."
      />

      {tabNav}

      <div
        role="tabpanel"
        id="recibos-cfg-panel-listado"
        aria-labelledby="recibos-cfg-tab-listado"
      >
        <>
          <Card>
            <CardHeader>
              <CardTitle>Pendientes de envío</CardTitle>
            </CardHeader>
            <CardContent className="space-y-4">
              <div className="max-w-md space-y-2">
                <Label htmlFor="fecha-rec">Día de corte Caracas</Label>
                <Input
                  id="fecha-rec"
                  type="date"
                  className="max-w-[11.5rem]"
                  value={fechaCaracas}
                  title="Pagos registrados o conciliados ese día en America/Caracas, 00:00-23:59 inclusive. Vacío = hoy."
                  onChange={e => setFechaCaracas(e.target.value)}
                  disabled={accionRecibosEnCurso}
                  helperText="Vacío = hoy. Ventana: 00:00-23:59 Caracas del día elegido; hoy incluye pendientes de ayer."
                />
                <p className="text-xs text-muted-foreground">
                  Hoy (Caracas):{' '}
                  <span className="font-mono">{hoyCaracasIso}</span>
                </p>
                <details className="rounded-md border border-slate-200 bg-slate-50/80 px-3 py-2 text-xs text-slate-700">
                  <summary className="cursor-pointer font-medium text-slate-900">
                    Ayuda: listado, ventana y envíos
                  </summary>
                  <div className="mt-2 space-y-2 leading-relaxed">
                    <p>
                      El listado muestra pagos manuales y automáticos pendientes
                      de Recibos: registrados, conciliados o editados después del
                      último recibo enviado a esa cédula. El día de hoy también
                      incluye los pendientes de ayer.
                    </p>
                    <p>
                      <strong>Envío manual</strong> es SMTP real para{' '}
                      <strong>hoy</strong> Caracas o fecha vacía. Para un día
                      anterior use <strong>Enviar lote pasado (real)</strong>{' '}
                      (confirmación).
                    </p>
                    <p>
                      <strong>Simular</strong> recorre la misma lógica sin
                      persistir envíos; con modo pruebas en Configuración &gt;
                      Correo puede enviarse muestra SMTP por cédula.
                    </p>
                    <p>
                      Los KPIs de <strong>envíos por lote</strong> listan cada
                      ejecución manual que registró filas en{' '}
                      <code className="text-[11px]">recibos_email_envio</code>{' '}
                      para el día de corte elegido (misma ventana de{' '}
                      <strong>registro o conciliación</strong> 00:00-23:59 Caracas).
                      Otro día de corte en el calendario empieza la serie de
                      nuevo.
                    </p>
                  </div>
                </details>
              </div>

              {isError ? (
                <div
                  className="flex flex-col gap-2 rounded-md border border-red-200 bg-red-50 px-3 py-2 text-sm text-red-950 sm:flex-row sm:items-center sm:justify-between"
                  role="alert"
                >
                  <span>
                    No se pudo cargar el listado:{' '}
                    {getErrorMessage(listadoError)}
                    {isPlaceholderData ? (
                      <>
                        {' '}
                        <span className="block pt-1 text-xs font-normal text-red-900/90">
                          La tabla debajo puede corresponder a la última fecha
                          cargada con éxito; corrija el día de corte o pulse
                          Reintentar.
                        </span>
                      </>
                    ) : null}
                  </span>
                  <Button
                    type="button"
                    variant="outline"
                    size="sm"
                    className="shrink-0 border-red-300 bg-white text-red-900 hover:bg-red-100"
                    onClick={() => void refetch()}
                  >
                    Reintentar
                  </Button>
                </div>
              ) : null}

              <div className="flex flex-wrap gap-2">
                <Button
                  type="button"
                  variant="outline"
                  onClick={() => void refetch()}
                  disabled={isFetching || accionRecibosEnCurso}
                >
                  <RefreshCw
                    className={`mr-2 h-4 w-4 ${isFetching ? 'animate-spin' : ''}`}
                  />
                  Actualizar listado
                </Button>
              {envioProgress ? (
                <div className="mb-3 w-full max-w-2xl">
                  <EnvioNotificacionesProgressBar progress={envioProgress} />
                </div>
              ) : null}
                <Button
                  type="button"
                  onClick={() => void ejecutar()}
                  disabled={
                    isFetching ||
                    isError ||
                    accionRecibosEnCurso ||
                    (data !== undefined && totalPagosListado === 0)
                  }
                  aria-busy={envioManualEnCurso}
                  title={
                    data !== undefined && totalPagosListado === 0
                      ? 'No hay pagos pendientes en esta ventana para la fecha indicada.'
                      : esFechaPasadaReal
                        ? 'Para SMTP real con fecha anterior a hoy use «Enviar lote pasado (real)» (confirmación). Este botón solo envía el día de hoy (o fecha vacía = hoy).'
                        : envioManualEnCurso
                          ? 'Enviando correos y actualizando listado…'
                          : undefined
                  }
                >
                  {envioManualEnCurso ? (
                    <Loader2
                      className="mr-2 h-4 w-4 shrink-0 animate-spin"
                      aria-hidden
                    />
                  ) : (
                    <Mail className="mr-2 h-4 w-4 shrink-0" aria-hidden />
                  )}
                  {envioManualEnCurso ? 'Enviando…' : 'Envío manual'}
                </Button>
                <Button
                  type="button"
                  variant="outline"
                  onClick={() => void simularEnvio()}
                  disabled={isFetching || isError || accionRecibosEnCurso}
                  aria-busy={simulacionEnCurso}
                  title="Misma lógica que el envío real sin registrar recibos_email_envio. Permite cualquier fecha válida; con modo pruebas puede enviarse muestra SMTP."
                >
                  {simulacionEnCurso ? (
                    <Loader2
                      className="mr-2 h-4 w-4 shrink-0 animate-spin"
                      aria-hidden
                    />
                  ) : (
                    <TestTube className="mr-2 h-4 w-4 shrink-0" aria-hidden />
                  )}
                  {simulacionEnCurso ? 'Simulando…' : 'Simular'}
                </Button>
                <Button
                  type="button"
                  variant="secondary"
                  className="border-amber-300 bg-amber-50 text-amber-950 hover:bg-amber-100"
                  onClick={() => void ejecutarLotePasadoReal()}
                  disabled={
                    isFetching ||
                    isError ||
                    accionRecibosEnCurso ||
                    (data !== undefined && totalPagosListado === 0) ||
                    !fechaCaracasTrim ||
                    fechaCaracasTrim >= hoyCaracasIso
                  }
                  aria-busy={envioLotePasadoEnCurso}
                  title={
                    envioLotePasadoEnCurso
                      ? 'Enviando lote y actualizando listado…'
                      : 'SMTP real para la fecha y franja seleccionadas (día anterior a hoy en Caracas).'
                  }
                >
                  {envioLotePasadoEnCurso ? (
                    <Loader2
                      className="mr-2 h-4 w-4 shrink-0 animate-spin"
                      aria-hidden
                    />
                  ) : (
                    <Mail className="mr-2 h-4 w-4 shrink-0" aria-hidden />
                  )}
                  {envioLotePasadoEnCurso
                    ? 'Enviando lote…'
                    : 'Enviar lote pasado (real)'}
                </Button>
              </div>

              {accionRecibosEnCurso ? (
                <p
                  className="flex items-center gap-2 rounded-md border border-blue-200 bg-blue-50 px-3 py-2 text-sm text-blue-950"
                  role="status"
                  aria-live="polite"
                >
                  <Loader2
                    className="h-4 w-4 shrink-0 animate-spin text-blue-700"
                    aria-hidden
                  />
                  <span>
                    {envioManualEnCurso
                      ? 'Ejecutando envío manual Recibos (SMTP + registro en BD). Luego se actualiza el listado…'
                      : envioLotePasadoEnCurso
                        ? 'Ejecutando envío de lote pasado Recibos. Luego se actualiza el listado…'
                        : 'Ejecutando simulación Recibos (sin persistir envíos en BD)…'}
                  </span>
                </p>
              ) : null}

              {esFechaPasadaReal && totalPagosListado > 0 ? (
                <p className="rounded-md border border-amber-200 bg-amber-50 px-3 py-2 text-sm text-amber-950">
                  La fecha indicada es <strong>anterior a hoy</strong>{' '}
                  (Caracas). Para enviar correos reales de ese día use{' '}
                  <strong>«Enviar lote pasado (real)»</strong> (confirmación).{' '}
                  «Envío manual» solo corresponde al día de hoy o fecha vacía.
                </p>
              ) : null}

              {data !== undefined && totalPagosListado === 0 && !isFetching ? (
                <p className="rounded-md border border-slate-200 bg-slate-50 px-3 py-2 text-sm text-slate-700">
                  No hay pagos pendientes en la ventana para esta fecha: «Envío
                  manual» permanece deshabilitado hasta que el listado muestre
                  al menos un pago.
                </p>
              ) : null}

              {data ? (
                <p className="text-sm text-muted-foreground">
                  <strong>Fecha:</strong> {data.fecha_dia} ·{' '}
                  <strong>Id. ventana (BD):</strong> {data.slot} ·{' '}
                  <strong>Correos a enviar:</strong> {data.cedulas_distintas} ·{' '}
                  <strong>Pagos cubiertos:</strong> {data.total_pagos}
                  <span className="block mt-1 text-xs">
                    La barra y el lote usan cédulas, no filas. Varios pagos del
                    mismo préstamo = un correo. Los pagos de revisión manual
                    entran en el siguiente lote. Ventana: registro o
                    conciliación 00:00–23:59 Caracas.
                  </span>
                </p>
              ) : null}

              <div className="mb-2 space-y-4">
                <details
                  className="rounded-lg border border-indigo-200 bg-indigo-50/90 p-4"
                >
                  <summary className="flex cursor-pointer list-none flex-wrap items-start gap-2 [&::-webkit-details-marker]:hidden">
                    <Mail
                      className="mt-0.5 h-6 w-6 shrink-0 text-indigo-600"
                      aria-hidden
                    />
                    <div className="min-w-0 flex-1">
                      <p className="text-sm font-semibold text-indigo-950">
                        Envíos por ejecución (día de corte{' '}
                        {data?.fecha_dia ?? '-'})
                        {olasEnvio.length > 0 ? (
                          <span className="ml-2 font-normal text-indigo-800">
                            · {olasEnvio.length} lote
                            {olasEnvio.length === 1 ? '' : 's'} ·{' '}
                            {kpiRegistrosTotal} filas BD
                          </span>
                        ) : (
                          <span className="ml-2 font-normal text-indigo-800">
                            · sin lotes aún
                          </span>
                        )}
                      </p>
                      <p className="mt-0.5 text-[11px] text-indigo-900/80">
                        Pulse para ver o ocultar el detalle de olas.
                      </p>
                    </div>
                  </summary>
                  <div className="mt-3">
                    <p className="mb-3 text-[11px] leading-snug text-indigo-900/90">
                      Cada ítem es un lote registrado en{' '}
                      <code className="text-[10px]">recibos_email_envio</code>{' '}
                      al completar un envío manual: 1.er envío, 2.o envío, …
                      según el instante de registro en BD (un commit por
                      ejecución, PostgreSQL). La ventana es el día de{' '}
                      <strong>registro o conciliación</strong> 00:00–23:59 Caracas.
                    </p>
                    {olasEnvio.length === 0 ? (
                      <p className="text-sm text-indigo-900/80">
                        Sin envíos registrados aún para este día de corte.
                      </p>
                    ) : (
                      <ul
                        className="divide-y divide-indigo-100/90 text-sm text-indigo-950"
                        role="list"
                        aria-label="Envíos por lote en orden cronológico"
                      >
                        {olasEnvio.map(o => (
                          <li
                            key={`ola-${o.orden}-${o.creado_en}`}
                            className="flex flex-col gap-1 py-2.5 first:pt-0 last:pb-0 sm:flex-row sm:items-baseline sm:justify-between sm:gap-6"
                          >
                            <span className="shrink-0 font-semibold text-indigo-950">
                              {etiquetaOrdinalEnvioRecibos(o.orden)}
                            </span>
                            <span className="min-w-0 text-indigo-900 sm:text-right">
                              <span className="font-semibold tabular-nums text-indigo-950">
                                {o.correos_registrados_lote ?? 0}
                              </span>{' '}
                              correo(s) registrado(s){' '}
                              <span className="text-indigo-700/85">·</span>{' '}
                              <span className="text-indigo-800/90">
                                {fmtInstanteRegistroRecibosCaracas(o.creado_en)}{' '}
                                (Caracas)
                              </span>
                            </span>
                          </li>
                        ))}
                      </ul>
                    )}
                    <p className="mt-3 border-t border-indigo-200/80 pt-2 text-xs text-indigo-900/90">
                      <span className="font-medium">Resumen día de corte:</span>{' '}
                      <span className="font-semibold tabular-nums">
                        {kpiRegistrosTotal}
                      </span>{' '}
                      filas en BD (suma de lotes){' '}
                      <span className="text-indigo-800/80">·</span>{' '}
                      <span className="font-semibold tabular-nums">
                        {kpiRegDia}
                      </span>{' '}
                      cédulas distintas con registro /{' '}
                      <span className="font-semibold tabular-nums">
                        {kpiCedVentana}
                      </span>{' '}
                      cédulas distintas en ventana de pagos
                    </p>
                  </div>
                </details>
                <div className="flex items-center gap-3 rounded-lg border border-slate-200 bg-slate-50 p-4">
                  <LayoutList
                    className="h-8 w-8 shrink-0 text-slate-600"
                    aria-hidden
                  />
                  <div className="min-w-0">
                    <p className="text-2xl font-bold tabular-nums text-slate-900">
                      {kpiPagosVentana}
                      <span className="text-lg font-semibold text-slate-600">
                        {' '}
                        · {totalPagosListado} pend.
                      </span>
                    </p>
                    <p className="text-xs font-medium text-slate-800">
                      Pagos en ventana (00:00–23:59)
                    </p>
                    <p className="mt-1 text-[11px] leading-snug text-slate-600">
                      Total pagos con <strong>fecha de registro</strong> en la
                      franja vs. pendientes de envío Recibos en la tabla.
                    </p>
                  </div>
                </div>
              </div>
              <p className="mb-2 text-center text-xs text-muted-foreground">
                Histórico global Recibos (todos los días):{' '}
                <span className="font-semibold tabular-nums text-foreground">
                  {kpiEnviados}
                </span>{' '}
                envíos exitosos ·{' '}
                <span className="font-semibold tabular-nums text-foreground">
                  {kpiRebotados}
                </span>{' '}
                fallidos en{' '}
                <code className="text-[10px]">envios_notificacion</code>.
              </p>
              <p className="mb-2 text-center text-xs text-muted-foreground">
                Último envío Recibos: planificado{' '}
                <span className="font-semibold tabular-nums text-foreground">
                  {kpiUltimoEnvio.planificados}
                </span>
                {' · '}
                enviados{' '}
                <span className="font-semibold tabular-nums text-foreground">
                  {kpiUltimoEnvio.enviados}
                </span>{' '}
                · {kpiUltimoEnvio.cuando}
              </p>

              <div className="flex flex-col gap-3 sm:flex-row sm:items-end sm:justify-between">
                <div className="max-w-md flex-1 space-y-2">
                  <Label htmlFor="filtro-ced-rec">Buscar cédula o nombre</Label>
                  <Input
                    id="filtro-ced-rec"
                    placeholder="Ej. V12345678, dígitos o apellido"
                    value={filtroCedula}
                    onChange={e => setFiltroCedula(e.target.value)}
                  />
                </div>
                <div className="flex flex-wrap items-end gap-3">
                  <div className="space-y-2">
                    <Label htmlFor="page-size-rec">Correos por página</Label>
                    <select
                      id="page-size-rec"
                      className="h-10 rounded-md border border-input bg-background px-3 text-sm"
                      value={pageSizeRecibos}
                      onChange={e =>
                        cambiarPageSizeRecibos(
                          Number(e.target.value) as RecibosPageSize
                        )
                      }
                    >
                      {RECIBOS_PAGE_SIZE_OPTIONS.map(n => (
                        <option key={n} value={n}>
                          {n}
                        </option>
                      ))}
                    </select>
                  </div>
                  {totalFilasListado > 0 ? (
                    <p className="pb-2 text-xs text-muted-foreground">
                      <span className="font-semibold tabular-nums text-foreground">
                        {totalCorreosListado}
                      </span>{' '}
                      correo
                      {totalCorreosListado === 1 ? '' : 's'} ·{' '}
                      <span className="font-semibold tabular-nums text-foreground">
                        {totalFilasListado}
                      </span>{' '}
                      pago{totalFilasListado === 1 ? '' : 's'}
                      {filtroCedula.trim() && list.length > 0 ? (
                        <>
                          {' '}
                          (de{' '}
                          <span className="tabular-nums">{list.length}</span>{' '}
                          filas)
                        </>
                      ) : null}
                    </p>
                  ) : filtroCedula.trim() && list.length > 0 ? (
                    <p className="pb-2 text-xs text-muted-foreground">
                      Ninguna coincidencia de{' '}
                      <span className="tabular-nums">{list.length}</span> filas
                    </p>
                  ) : null}
                </div>
              </div>

              {isFetching && !data ? (
                <div className="flex items-center gap-2 rounded border border-blue-200 bg-blue-50 px-4 py-2 text-sm text-blue-700">
                  <RefreshCw className="h-4 w-4 animate-spin" />
                  <span>Cargando datos…</span>
                </div>
              ) : null}

              <Fragment>
                <div className="max-h-[min(70vh,52rem)] overflow-auto rounded-md border border-slate-200">
                  <table className="w-full min-w-[720px] text-sm">
                    <thead className="sticky top-0 z-10">
                      <tr className="border-b bg-gray-50 shadow-sm">
                        <th className="whitespace-nowrap px-3 py-2 text-left font-semibold">
                          <div className="inline-flex items-center gap-1">
                            <span>Nombre</span>
                            <SortArrowsCuotas
                              column="nombre"
                              labelAsc="Orden ascendente: nombre"
                              labelDesc="Orden descendente: nombre"
                              sortCol={sortCol}
                              sortDir={sortDir}
                              onAsc={aplicarOrdenAsc}
                              onDesc={aplicarOrdenDesc}
                            />
                          </div>
                        </th>
                        <th className="whitespace-nowrap px-3 py-2 text-left font-semibold">
                          Envío
                        </th>
                        <th className="whitespace-nowrap px-3 py-2 text-left font-semibold">
                          <div className="inline-flex items-center gap-1">
                            <span>Cédula</span>
                            <SortArrowsCuotas
                              column="cedula"
                              labelAsc="Orden ascendente: cédula"
                              labelDesc="Orden descendente: cédula"
                              sortCol={sortCol}
                              sortDir={sortDir}
                              onAsc={aplicarOrdenAsc}
                              onDesc={aplicarOrdenDesc}
                            />
                          </div>
                        </th>
                        <th className="whitespace-nowrap px-3 py-2 text-left font-semibold">
                          <div className="inline-flex items-center gap-1">
                            <span>Fecha de registro</span>
                            <SortArrowsCuotas
                              column="fecha_registro"
                              labelAsc="Orden ascendente: fecha de registro"
                              labelDesc="Orden descendente: fecha de registro"
                              sortCol={sortCol}
                              sortDir={sortDir}
                              onAsc={aplicarOrdenAsc}
                              onDesc={aplicarOrdenDesc}
                            />
                          </div>
                        </th>
                        <th className="whitespace-nowrap px-3 py-2 text-right font-semibold">
                          <div className="inline-flex items-center justify-end gap-1">
                            <span>Monto pagado</span>
                            <SortArrowsCuotas
                              column="monto_pagado"
                              labelAsc="Orden ascendente: monto pagado"
                              labelDesc="Orden descendente: monto pagado"
                              sortCol={sortCol}
                              sortDir={sortDir}
                              onAsc={aplicarOrdenAsc}
                              onDesc={aplicarOrdenDesc}
                            />
                          </div>
                        </th>
                        <th className="min-w-[10rem] px-3 py-2 text-left font-semibold">
                          Fotografía de pago
                        </th>
                        <th className="w-14 whitespace-nowrap px-2 py-2 text-center font-semibold">
                          <span title="Descargar PDF de estado de cuenta">
                            Estado de cuenta
                          </span>
                        </th>
                      </tr>
                    </thead>
                    <tbody>
                      {listaFiltradaCedula.length === 0 ? (
                        <tr>
                          <td
                            colSpan={7}
                            className="py-8 text-center text-gray-500"
                          >
                            <span className="block font-medium text-gray-600">
                              {list.length === 0
                                ? 'Ningún registro en este criterio.'
                                : 'Ninguna fila coincide con la búsqueda.'}
                            </span>
                          </td>
                        </tr>
                      ) : (
                        gruposPaginaRecibos.map(grupo => {
                          const nPagos = grupo.filas.length
                          const multi = nPagos > 1
                          return (
                            <Fragment key={`grp-${grupo.key}`}>
                              <tr className="border-b border-indigo-100 bg-indigo-50/80">
                                <td
                                  colSpan={7}
                                  className="px-3 py-2 text-xs text-indigo-950"
                                >
                                  <div className="flex flex-wrap items-baseline gap-x-3 gap-y-1">
                                    <span className="font-semibold text-sm text-indigo-950">
                                      {grupo.nombre || 'Sin nombre'}
                                    </span>
                                    <span className="font-mono tabular-nums">
                                      {grupo.cedula}
                                    </span>
                                    <span className="rounded bg-indigo-100 px-1.5 py-0.5 font-medium text-indigo-900">
                                      {multi
                                        ? `1 correo · ${nPagos} pagos`
                                        : '1 correo · 1 pago'}
                                    </span>
                                    {multi ? (
                                      <span className="tabular-nums text-indigo-800">
                                        Total grupo:{' '}
                                        <strong>
                                          {textoMontoPagadoRecibo(
                                            grupo.montoTotal
                                          )}
                                        </strong>
                                      </span>
                                    ) : null}
                                  </div>
                                </td>
                              </tr>
                              {grupo.filas.map((row, idx) => (
                                <tr
                                  key={`rec-${row.pago_id}`}
                                  className="border-b border-gray-200 bg-white hover:bg-gray-50"
                                >
                                  <td className="px-3 py-3 font-medium text-slate-700">
                                    {multi ? (
                                      <span className="text-xs font-normal text-slate-500">
                                        Pago {idx + 1} de {nPagos}
                                      </span>
                                    ) : (
                                      row.nombre
                                    )}
                                  </td>
                                  <td className="px-3 py-3 text-xs text-slate-700">
                                    {multi ? `#${idx + 1}` : '1 correo'}
                                  </td>
                                  <td className="px-3 py-3 tabular-nums">
                                    {multi ? (
                                      <span className="text-slate-400">·</span>
                                    ) : (
                                      row.cedula
                                    )}
                                  </td>
                                  <td className="px-3 py-3 tabular-nums text-gray-800">
                                    {textoFechaRegistroListado(
                                      row.fecha_registro
                                    )}
                                  </td>
                                  <td className="px-3 py-3 text-right font-medium tabular-nums text-gray-900">
                                    {textoMontoPagadoRecibo(row.monto_pagado)}
                                  </td>
                                  <td className="px-3 py-3 align-middle">
                                    <CeldaFotografiaPagoRecibo row={row} />
                                  </td>
                                  <td className="px-2 py-3 text-center align-middle">
                                    {estadoCuentaPdfCell(row.prestamo_id)}
                                  </td>
                                </tr>
                              ))}
                            </Fragment>
                          )
                        })
                      )}
                    </tbody>
                  </table>
                </div>

                {totalCorreosListado > 0 ? (
                  <nav
                    className="mt-6 flex flex-col items-center gap-3"
                    aria-label="Paginación del listado Recibos"
                  >
                    <div className="flex flex-wrap items-center justify-center gap-2">
                      <Button
                        type="button"
                        variant="outline"
                        size="sm"
                        className="rounded-md border-gray-300"
                        disabled={paginaRecibosListado <= 1}
                        onClick={() => setPaginaRecibosListado(1)}
                        title="Primera página"
                      >
                        «
                      </Button>
                      <Button
                        type="button"
                        variant="outline"
                        size="sm"
                        className="rounded-md border-gray-300"
                        disabled={paginaRecibosListado <= 1}
                        onClick={() =>
                          setPaginaRecibosListado(p => Math.max(1, p - 1))
                        }
                      >
                        ← Anterior
                      </Button>
                      {numerosPaginaRecibos.map(n => (
                        <Button
                          key={`rec-pag-${n}`}
                          type="button"
                          variant="outline"
                          size="sm"
                          className={
                            n === paginaRecibosListado
                              ? 'min-w-[2.25rem] rounded-md border-blue-600 bg-blue-600 text-white shadow-none hover:bg-blue-700 hover:text-white'
                              : 'min-w-[2.25rem] rounded-md border-gray-300 bg-white text-gray-900 hover:bg-gray-50'
                          }
                          aria-current={
                            n === paginaRecibosListado ? 'page' : undefined
                          }
                          onClick={() => setPaginaRecibosListado(n)}
                        >
                          {n}
                        </Button>
                      ))}
                      <Button
                        type="button"
                        variant="outline"
                        size="sm"
                        className="rounded-md border-gray-300"
                        disabled={paginaRecibosListado >= totalPaginasListado}
                        onClick={() =>
                          setPaginaRecibosListado(p =>
                            Math.min(totalPaginasListado, p + 1)
                          )
                        }
                      >
                        Siguiente →
                      </Button>
                      <Button
                        type="button"
                        variant="outline"
                        size="sm"
                        className="rounded-md border-gray-300"
                        disabled={paginaRecibosListado >= totalPaginasListado}
                        onClick={() =>
                          setPaginaRecibosListado(totalPaginasListado)
                        }
                        title="Última página"
                      >
                        »
                      </Button>
                    </div>
                    <p className="text-center text-sm text-muted-foreground">
                      Correos {rangoCorreosPagina.desde}–
                      {rangoCorreosPagina.hasta} de {totalCorreosListado} ·
                      Página {paginaRecibosListado} de {totalPaginasListado}
                    </p>
                  </nav>
                ) : null}
              </Fragment>
            </CardContent>
          </Card>
        </>
      </div>
    </div>
  )
}
