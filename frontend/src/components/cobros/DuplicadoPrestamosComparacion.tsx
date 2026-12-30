import React from 'react'

function formatoFechaDdMmYyyy(iso: string | null | undefined): string {
  if (iso == null || String(iso).trim() === '') return '-'
  const d = String(iso).trim().slice(0, 10)
  const parts = d.split('-')
  if (parts.length === 3 && parts[0].length === 4) {
    const [y, m, day] = parts
    return `${day}-${m}-${y}`
  }
  return d
}

function esMismaFechaQueHoyLocal(iso: string | null | undefined): boolean {
  if (!iso) return false
  const d = String(iso).trim().slice(0, 10)
  const hoy = new Date()
  const y = hoy.getFullYear()
  const m = String(hoy.getMonth() + 1).padStart(2, '0')
  const day = String(hoy.getDate()).padStart(2, '0')
  return d === `${y}-${m}-${day}`
}

export type PrestamoObjetivoMotivoSinAprobado =
  | 'liquidado'
  | 'sin_aprobado'
  | 'cedula_no_registrada'

/** Etiqueta de observación / catálogo cuando el serial ya está en el mismo préstamo. */
export const OBSERVACION_DUPLICADO_MISMO_PRESTAMO = 'DUPLICADO MISMO PRESTAMO'

/** La cola no puede aplicar Visto ni otra validación sobre este detalle. */
export function observacionEsDuplicadoMismoPrestamo(
  observacion: string | null | undefined
): boolean {
  return String(observacion || '')
    .toUpperCase()
    .includes(OBSERVACION_DUPLICADO_MISMO_PRESTAMO)
}

export function mensajeDuplicadoMismoPrestamoCorto(
  prestamoId?: number | null,
  pagoId?: number | null
): string {
  const prest = prestamoId != null ? ` #${prestamoId}` : ''
  const pago = pagoId != null ? ` (pago #${pagoId})` : ''
  return `${OBSERVACION_DUPLICADO_MISMO_PRESTAMO}: serial ya aplicado en este préstamo${prest}${pago}. No se admite reaplicar. Mercantil/Visto no aplica en el mismo crédito.`
}

/** Campos mínimos para decidir si el duplicado es entre préstamos distintos. */
export type PrestamoDuplicadoCampos = {
  duplicado_en_pagos?: boolean | null
  pago_existente_id?: number | null
  numero_documento_pago_existente?: string | null
  prestamo_existente_id?: number | null
  prestamo_objetivo_id?: number | null
  prestamo_duplicado_es_objetivo?: boolean | null
  observacion?: string | null
}

/** El comprobante ya existe en tabla `pagos`. */
export function esDuplicadoEnCartera(row: PrestamoDuplicadoCampos): boolean {
  if (row.duplicado_en_pagos === true) return true
  const pid = row.pago_existente_id
  if (pid != null && Number(pid) > 0) return true
  return Boolean(String(row.numero_documento_pago_existente ?? '').trim())
}

/** Serial en cartera y destino del reporte apuntan al mismo préstamo. */
export function esDuplicadoMismoPrestamo(
  row: PrestamoDuplicadoCampos
): boolean {
  if (!esDuplicadoEnCartera(row)) return false
  const obs = String(row.observacion ?? '').toUpperCase()
  if (obs.includes('DUPLICADO MISMO PRESTAMO')) return true
  if (row.prestamo_duplicado_es_objetivo === true) return true
  const pe = row.prestamo_existente_id
  const po = row.prestamo_objetivo_id
  if (pe != null && po != null) return Number(pe) === Number(po)
  return false
}

/**
 * Duplicado con conflicto real: el serial está en un préstamo y el reporte iría a otro.
 * Ahí sí corresponde la tabla comparativa (Visto Mercantil / bloqueo otros bancos).
 */
export function esDuplicadoEntrePrestamosDistintos(
  row: PrestamoDuplicadoCampos
): boolean {
  if (!esDuplicadoEnCartera(row)) return false
  if (esDuplicadoMismoPrestamo(row)) return false
  if (row.prestamo_duplicado_es_objetivo === false) return true
  const obs = String(row.observacion ?? '').toUpperCase()
  if (obs.includes('DUPLICADO OTRO PRESTAMO')) return true
  const pe = row.prestamo_existente_id
  const po = row.prestamo_objetivo_id
  if (pe != null && po != null) return Number(pe) !== Number(po)
  return false
}

export type BadgeDuplicadoBancoListado = {
  text: string
  title: string
  className: string
}

/** Etiqueta junto al banco: no sugerir Visto si el serial ya está en este crédito. */
export function badgeDuplicadoBancoListado(
  row: PrestamoDuplicadoCampos & {
    institucion_financiera?: string | null
    observacion?: string | null
  },
  esMercantil: (institucion?: string | null) => boolean
): BadgeDuplicadoBancoListado | null {
  const mercantil = esMercantil(row.institucion_financiera)
  if (esDuplicadoMismoPrestamo(row)) {
    return {
      text: 'Ya aplicado en este crédito',
      title:
        'El serial ya está en ESTE préstamo. No reaplicar. La excepción Mercantil/Visto no aplica.',
      className:
        'mt-1 inline-flex rounded border border-slate-300 bg-slate-50 px-1.5 py-0.5 text-[10px] font-semibold uppercase tracking-wide text-slate-700',
    }
  }
  if (esDuplicadoEntrePrestamosDistintos(row)) {
    if (mercantil) {
      return {
        text: 'Mercantil: otro préstamo · Aprobar',
        title:
          'Serial en otro préstamo. Confirme la tabla comparativa y use Aprobar en el listado; el sistema asigna §CD:D####. No aprobar si es el mismo crédito.',
        className:
          'mt-1 inline-flex rounded border border-amber-300 bg-amber-50 px-1.5 py-0.5 text-[10px] font-semibold uppercase tracking-wide text-amber-700',
      }
    }
    return {
      text: 'Ya en otro préstamo · sin Visto',
      title:
        'Serial ya en cartera (otro préstamo). BNC/BNV/Binance: no se repite serial en BD. Elimine el reporte.',
      className:
        'mt-1 inline-flex rounded border border-rose-300 bg-rose-50 px-1.5 py-0.5 text-[10px] font-semibold uppercase tracking-wide text-rose-800',
    }
  }
  if (esDuplicadoEnCartera(row)) {
    return {
      text: mercantil ? 'En cartera · no asuma Visto' : 'En cartera · sin Visto',
      title:
        'Serial ya en pagos. Revise si es este crédito u otro cliente. No asuma excepción Mercantil.',
      className:
        'mt-1 inline-flex rounded border border-orange-300 bg-orange-50 px-1.5 py-0.5 text-[10px] font-semibold uppercase tracking-wide text-orange-800',
    }
  }
  if (/DUPLICADO COLA/i.test(String(row.observacion ?? ''))) {
    return {
      text: 'Duplicado en cola',
      title:
        'Mismo serial en otro reporte de cobros. No es excepción Mercantil/Visto.',
      className:
        'mt-1 inline-flex rounded border border-slate-300 bg-slate-50 px-1.5 py-0.5 text-[10px] font-semibold uppercase tracking-wide text-slate-700',
    }
  }
  return null
}

export function tituloTooltipSerialDuplicado(
  row: PrestamoDuplicadoCampos & { observacion?: string | null }
): string | undefined {
  if (esDuplicadoMismoPrestamo(row)) {
    return 'Serial ya aplicado en ESTE préstamo. No reaplicar; Mercantil/Visto no aplica.'
  }
  if (esDuplicadoEntrePrestamosDistintos(row)) {
    return 'Serial en otro préstamo. Mercantil: Aprobar tras confirmar tabla (§CD automático). Otros bancos: no reaplicar.'
  }
  if (esDuplicadoEnCartera(row)) {
    return 'Serial ya en cartera. No asuma excepción Mercantil hasta confirmar préstamo y cliente.'
  }
  if (/DUPLICADO COLA/i.test(String(row.observacion ?? ''))) {
    return 'Mismo serial en otro reporte de cobros (cola).'
  }
  if (/DUPLICADO/i.test(String(row.observacion ?? ''))) {
    return String(row.observacion)
  }
  return undefined
}

export function tituloTooltipObservacionDuplicado(
  row: PrestamoDuplicadoCampos & {
    observacion?: string | null
    institucion_financiera?: string | null
    numero_documento_pago_existente?: string | null
  },
  esMercantil: (institucion?: string | null) => boolean
): string | undefined {
  if (esDuplicadoMismoPrestamo(row)) {
    return [
      'Ya aplicado en ESTE préstamo. No reaplicar.',
      'Mercantil/Visto no aplica en el mismo crédito.',
      row.numero_documento_pago_existente
        ? `Nº en cartera: ${row.numero_documento_pago_existente}.`
        : '',
      row.pago_existente_id != null ? `Pago ID: ${row.pago_existente_id}.` : '',
      row.prestamo_existente_id != null
        ? `Préstamo ID: ${row.prestamo_existente_id}.`
        : '',
    ]
      .filter(Boolean)
      .join(' ')
  }
  if (esDuplicadoEntrePrestamosDistintos(row)) {
    const mercantil = esMercantil(row.institucion_financiera)
    return [
      'PAGO DUPLICADO: ya existe en cartera (tabla pagos).',
      mercantil
        ? 'Mercantil: Aprobar si confirma OTRO crédito (código §CD:D#### automático).'
        : 'BNC/BNV/Binance: serial único en cartera; no reaplicar.',
      row.numero_documento_pago_existente
        ? `Nº en cartera: ${row.numero_documento_pago_existente}.`
        : '',
      row.pago_existente_id != null ? `Pago ID: ${row.pago_existente_id}.` : '',
      row.prestamo_existente_id != null
        ? `Préstamo ID: ${row.prestamo_existente_id}.`
        : '',
    ]
      .filter(Boolean)
      .join(' ')
  }
  return undefined
}

export function debeMostrarComparacionPrestamosEnListado(
  row: PrestamoDuplicadoCampos & {
    institucion_financiera?: string | null
    observacion?: string | null
  },
  esMercantil: (institucion?: string | null) => boolean
): boolean {
  if (esDuplicadoEntrePrestamosDistintos(row)) return true
  if (
    esMercantil(row.institucion_financiera) &&
    /DUPLICADO/i.test(String(row.observacion ?? '')) &&
    !/DUPLICADO COLA/i.test(String(row.observacion ?? '')) &&
    !esDuplicadoMismoPrestamo(row)
  ) {
    return true
  }
  return false
}

/** Campos de duplicado desde fila de revisión manual (pagos registrados). */
export function camposDuplicadoDesdePagoRevision(pago: {
  duplicado_en_cartera_pago_id?: number | null
  duplicado_en_cartera_prestamo_id?: number | null
  duplicado_en_cartera_numero_documento?: string | null
  prestamo_id?: number | null
}): PrestamoDuplicadoCampos {
  const prestEx = pago.duplicado_en_cartera_prestamo_id ?? null
  const prestObj =
    typeof pago.prestamo_id === 'number' ? pago.prestamo_id : null
  return {
    duplicado_en_pagos: true,
    pago_existente_id: pago.duplicado_en_cartera_pago_id,
    numero_documento_pago_existente: pago.duplicado_en_cartera_numero_documento,
    prestamo_existente_id: prestEx,
    prestamo_objetivo_id: prestObj,
    prestamo_duplicado_es_objetivo:
      prestEx != null && prestObj != null ? prestEx === prestObj : null,
  }
}

export type DuplicadoCarteraAlertaInlineProps = PrestamoDuplicadoCampos & {
  /** Nº documento en cartera (alias usado en revisión manual). */
  numeroDocumentoEnCartera?: string | null
  prestamoObjetivoMotivo?: PrestamoObjetivoMotivoSinAprobado | string | null
  prestamoReferenciaId?: number | null
  prestamoObjetivoMultiple?: boolean | null
  fechaPagoReporteIso?: string | null
  institucion_financiera?: string | null
  observacion?: string | null
  esMercantil?: boolean
  /** Notas del pago debajo del aviso (revisión manual). */
  notas?: string | null
}

function numeroDocumentoCarteraDesdeProps(
  props: DuplicadoCarteraAlertaInlineProps
): string {
  return String(
    props.numeroDocumentoEnCartera ??
      props.numero_documento_pago_existente ??
      ''
  ).trim()
}

/**
 * Recuadro naranja + tabla comparativa en celdas de listado (Cobros, revisión manual).
 * No renderiza nada si el serial ya está en el mismo préstamo destino.
 */
export function DuplicadoCarteraAlertaInline(
  props: DuplicadoCarteraAlertaInlineProps
) {
  const campos: PrestamoDuplicadoCampos = {
    duplicado_en_pagos: props.duplicado_en_pagos,
    pago_existente_id: props.pago_existente_id,
    numero_documento_pago_existente:
      props.numeroDocumentoEnCartera ?? props.numero_documento_pago_existente,
    prestamo_existente_id: props.prestamo_existente_id,
    prestamo_objetivo_id: props.prestamo_objetivo_id,
    prestamo_duplicado_es_objetivo: props.prestamo_duplicado_es_objetivo,
  }

  if (
    !esDuplicadoEnCartera(campos) &&
    !/DUPLICADO/i.test(props.observacion ?? '')
  ) {
    return props.notas?.trim() ? (
      <span className="truncate text-muted-foreground">{props.notas}</span>
    ) : null
  }

  if (esDuplicadoMismoPrestamo(campos)) {
    return props.notas?.trim() ? (
      <div className="space-y-1">
        <p className="text-[11px] font-medium leading-snug text-slate-700">
          {mensajeDuplicadoMismoPrestamoCorto(
            props.prestamo_existente_id ?? props.prestamo_objetivo_id,
            props.pago_existente_id
          )}
        </p>
        <span className="truncate text-muted-foreground">{props.notas}</span>
      </div>
    ) : (
      <p className="text-[11px] font-medium leading-snug text-slate-700">
        {mensajeDuplicadoMismoPrestamoCorto(
          props.prestamo_existente_id ?? props.prestamo_objetivo_id,
          props.pago_existente_id
        )}
      </p>
    )
  }

  const mostrar = debeMostrarComparacionPrestamosEnListado(
    {
      ...campos,
      institucion_financiera: props.institucion_financiera,
      observacion: props.observacion,
    },
    inst =>
      typeof props.esMercantil === 'boolean'
        ? props.esMercantil
        : String(inst ?? props.institucion_financiera ?? '')
            .toLowerCase()
            .includes('mercantil')
  )

  if (!mostrar) {
    if (esDuplicadoEnCartera(campos)) {
      const prest =
        props.prestamo_existente_id != null
          ? ` préstamo #${props.prestamo_existente_id}`
          : ''
      const pago =
        props.pago_existente_id != null ? ` (pago #${props.pago_existente_id})` : ''
      const mercantil =
        typeof props.esMercantil === 'boolean'
          ? props.esMercantil
          : String(props.institucion_financiera ?? '')
              .toLowerCase()
              .includes('mercantil')
      return (
        <div className="space-y-1">
          <p className="text-[11px] font-medium leading-snug text-slate-700">
            {`DUPLICADO EN CARTERA:${prest}${pago}. `}
            {mercantil
              ? 'No es evidencia de excepción Mercantil/Visto; confirme si es este crédito u otro cliente.'
              : 'Analizado: este banco no reaplica ni usa Visto. Elimine el reporte si ya está en el estado de cuenta.'}
          </p>
          {props.notas?.trim() ? (
            <span className="truncate text-muted-foreground">{props.notas}</span>
          ) : null}
        </div>
      )
    }
    return props.notas?.trim() ? (
      <span className="truncate text-muted-foreground">{props.notas}</span>
    ) : null
  }

  const numDoc = numeroDocumentoCarteraDesdeProps(props)
  const enCartera = esDuplicadoEnCartera(campos)

  return (
    <div className="space-y-1.5">
      <div
        className={
          'rounded border px-2 py-1.5 text-[11px] leading-snug ' +
          (enCartera
            ? 'border-orange-300 bg-orange-50 font-semibold text-orange-950 dark:border-orange-800 dark:bg-orange-950/40 dark:text-orange-100'
            : 'border-amber-300 bg-amber-50 font-semibold text-amber-950')
        }
      >
        {enCartera ? (
          <>
            PAGO DUPLICADO - En cartera Nº{' '}
            <span className="break-all font-mono font-normal">
              {numDoc || '-'}
            </span>
            {props.pago_existente_id != null
              ? ` · pago #${props.pago_existente_id}`
              : ''}
          </>
        ) : (
          <span>DUPLICADO Mercantil - compare préstamos</span>
        )}
        <DuplicadoPrestamosResumen
          prestamoExistenteId={props.prestamo_existente_id}
          pagoExistenteId={props.pago_existente_id}
          prestamoObjetivoId={props.prestamo_objetivo_id}
          prestamoObjetivoMotivo={props.prestamoObjetivoMotivo}
          prestamoReferenciaId={props.prestamoReferenciaId}
          prestamoDuplicadoEsObjetivo={props.prestamo_duplicado_es_objetivo}
          prestamoObjetivoMultiple={props.prestamoObjetivoMultiple}
          fechaPagoReporteIso={props.fechaPagoReporteIso}
          esMercantil={props.esMercantil}
          observacion={props.observacion}
        />
      </div>
      {props.notas?.trim() ? (
        <p className="truncate text-muted-foreground">{props.notas}</p>
      ) : null}
    </div>
  )
}

/** Etiqueta de la columna «Este reporte iría a» cuando no hay APROBADO objetivo. */
export function etiquetaPrestamoObjetivoReportado(opts: {
  prestamoObjetivoId?: number | null
  prestamoObjetivoMotivo?: PrestamoObjetivoMotivoSinAprobado | string | null
  prestamoReferenciaId?: number | null
}): string {
  const prestObj =
    typeof opts.prestamoObjetivoId === 'number' ? opts.prestamoObjetivoId : null
  if (prestObj != null) return `#${prestObj}`

  const motivo = (opts.prestamoObjetivoMotivo || '').trim().toLowerCase()
  const ref =
    typeof opts.prestamoReferenciaId === 'number'
      ? opts.prestamoReferenciaId
      : null

  if (motivo === 'liquidado') {
    return ref != null
      ? `No aplica: LIQUIDADO #${ref}`
      : 'No aplica: préstamo LIQUIDADO'
  }
  if (motivo === 'cedula_no_registrada') {
    return 'Cédula no registrada'
  }
  if (motivo === 'sin_aprobado') {
    return 'Sin APROBADO'
  }
  return 'Sin APROBADO'
}

export type DuplicadoPrestamosResumenProps = {
  prestamoExistenteId?: number | null
  pagoExistenteId?: number | null
  prestamoObjetivoId?: number | null
  prestamoDuplicadoEsObjetivo?: boolean | null
  prestamoObjetivoMultiple?: boolean | null
  prestamoObjetivoMotivo?: PrestamoObjetivoMotivoSinAprobado | string | null
  prestamoReferenciaId?: number | null
  fechaPagoReporteIso?: string | null
  esMercantil?: boolean
  observacion?: string | null
}

/**
 * Tabla compacta en listado Cobros: préstamo donde ya está el serial vs préstamo
 * al que iría este reporte (decisión Visto).
 */
export function DuplicadoPrestamosResumen({
  prestamoExistenteId,
  pagoExistenteId,
  prestamoObjetivoId,
  prestamoDuplicadoEsObjetivo,
  prestamoObjetivoMultiple,
  prestamoObjetivoMotivo,
  prestamoReferenciaId,
  fechaPagoReporteIso,
  esMercantil = false,
  observacion,
}: DuplicadoPrestamosResumenProps) {
  const campos: PrestamoDuplicadoCampos = {
    duplicado_en_pagos: true,
    pago_existente_id: pagoExistenteId,
    prestamo_existente_id: prestamoExistenteId,
    prestamo_objetivo_id: prestamoObjetivoId,
    prestamo_duplicado_es_objetivo: prestamoDuplicadoEsObjetivo,
    observacion,
  }
  const entrePrestamosDistintos = esDuplicadoEntrePrestamosDistintos(campos)
  if (esDuplicadoMismoPrestamo(campos)) {
    return null
  }
  const prestEx =
    typeof prestamoExistenteId === 'number' ? prestamoExistenteId : null
  const prestObj =
    typeof prestamoObjetivoId === 'number' ? prestamoObjetivoId : null
  const etiquetaObjetivo = etiquetaPrestamoObjetivoReportado({
    prestamoObjetivoId: prestObj,
    prestamoObjetivoMotivo,
    prestamoReferenciaId,
  })
  const esLiquidado =
    (prestamoObjetivoMotivo || '').trim().toLowerCase() === 'liquidado'
  const fechaReporteFmt = formatoFechaDdMmYyyy(fechaPagoReporteIso || undefined)

  if (prestEx == null && prestObj == null && !prestamoObjetivoMotivo) {
    return (
      <p className="mt-1.5 text-[11px] text-orange-900">
        No se pudo resolver préstamos (revise cédula en Editar).
      </p>
    )
  }

  return (
    <div className="mt-2 space-y-1.5">
      <div className="overflow-x-auto rounded border border-orange-400/60 bg-white/90">
        <table className="w-full min-w-[240px] border-collapse text-left text-[11px]">
          <caption className="caption-top border-b border-orange-200 bg-orange-100/80 px-2 py-1 text-left font-semibold text-orange-950">
            {esMercantil
              ? 'Mercantil — compare préstamos antes de Aprobar'
              : 'Serial en cartera — este banco no admite reaplicar'}
          </caption>
          <thead>
            <tr className="border-b border-orange-100 bg-orange-50/80">
              <th className="p-1.5 font-semibold">Situación</th>
              <th className="p-1.5 font-semibold">Préstamo</th>
              <th className="hidden p-1.5 font-semibold sm:table-cell">Pago</th>
            </tr>
          </thead>
          <tbody>
            <tr className="border-b border-orange-50">
              <td className="p-1.5 align-top font-medium text-orange-950">
                Serial ya en cartera
              </td>
              <td className="p-1.5 align-top font-mono font-semibold">
                {prestEx != null ? `#${prestEx}` : '-'}
              </td>
              <td className="hidden p-1.5 align-top font-mono sm:table-cell">
                {typeof pagoExistenteId === 'number'
                  ? `#${pagoExistenteId}`
                  : '-'}
              </td>
            </tr>
            <tr>
              <td className="p-1.5 align-top font-medium text-orange-950">
                Este reporte iría a
              </td>
              <td
                className={`p-1.5 align-top font-mono font-semibold ${
                  esLiquidado ? 'text-rose-800' : 'text-emerald-800'
                }`}
              >
                {etiquetaObjetivo}
              </td>
              <td className="hidden whitespace-nowrap p-1.5 align-top sm:table-cell">
                {fechaReporteFmt}
              </td>
            </tr>
          </tbody>
        </table>
      </div>

      {prestamoObjetivoMultiple ? (
        <p className="text-[10px] text-amber-800">
          Varias cédulas con préstamo APROBADO: se usa el más reciente.
        </p>
      ) : null}

      {esLiquidado ? (
        <p className="text-[11px] font-semibold text-rose-800">
          No se aplica a cartera: el crédito del cliente está LIQUIDADO en BD
          {typeof prestamoReferenciaId === 'number'
            ? ` (#${prestamoReferenciaId})`
            : ''}
          .
        </p>
      ) : null}

      {entrePrestamosDistintos ? (
        <p className="text-[11px] font-semibold leading-snug">
          {esMercantil ? (
            <span className="text-emerald-800">
              Créditos distintos: si confirma que no es el mismo préstamo, use{' '}
              <strong>Aprobar</strong> en el listado. El sistema añade{' '}
              <span className="font-mono">§CD:D####</span> al serial (no hace
              falta Editar/Visto).
            </span>
          ) : (
            <span className="text-rose-800">
              Créditos distintos: en BNC, BNV y Binance el serial no puede
              repetirse en cartera. Elimine el reporte; no hay Aprobar.
            </span>
          )}
        </p>
      ) : prestEx != null && prestObj != null && prestEx !== prestObj ? (
        <p className="text-[11px] font-semibold text-muted-foreground">
          Préstamos distintos — confirme antes de decidir.
        </p>
      ) : null}

      {esMercantil ? (
        <p className="text-[10px] leading-snug text-amber-900">
          Regla: mismo préstamo = nunca el mismo serial. Mercantil en otro
          préstamo = Aprobar con código automático. Mismo crédito = eliminar
          reporte, sin excepción.
        </p>
      ) : (
        <p className="text-[10px] font-semibold leading-snug text-rose-800">
          Regla: no repetir serial en el mismo préstamo ni en toda la cartera
          (BNC, BNV, Binance).
        </p>
      )}
    </div>
  )
}

export type DuplicadoPrestamosComparacionProps = {
  prestamoExistenteId?: number | null
  pagoExistenteId?: number | null
  pagoExistenteEstado?: string | null
  pagoExistenteFechaPago?: string | null
  prestamoObjetivoId?: number | null
  prestamoObjetivoMotivo?: PrestamoObjetivoMotivoSinAprobado | string | null
  prestamoReferenciaId?: number | null
  fechaPagoReporteIso?: string | null
  prestamoDuplicadoEsObjetivo?: boolean | null
  prestamoObjetivoMultiple?: boolean | null
}

/**
 * Tabla comparativa: pago ya en cartera vs préstamo/fecha de este reporte.
 * Texto guía alineado con ejemplos tipo «#647 / 12-10-2025» vs «#5432 / hoy».
 */
export function DuplicadoPrestamosComparacion({
  prestamoExistenteId,
  pagoExistenteId,
  pagoExistenteEstado,
  pagoExistenteFechaPago,
  prestamoObjetivoId,
  prestamoObjetivoMotivo,
  prestamoReferenciaId,
  fechaPagoReporteIso,
  prestamoDuplicadoEsObjetivo,
  prestamoObjetivoMultiple,
}: DuplicadoPrestamosComparacionProps) {
  const campos: PrestamoDuplicadoCampos = {
    duplicado_en_pagos: true,
    pago_existente_id: pagoExistenteId,
    prestamo_existente_id: prestamoExistenteId,
    prestamo_objetivo_id: prestamoObjetivoId,
    prestamo_duplicado_es_objetivo: prestamoDuplicadoEsObjetivo,
  }
  if (esDuplicadoMismoPrestamo(campos)) {
    return null
  }
  const prestEx =
    typeof prestamoExistenteId === 'number' ? `#${prestamoExistenteId}` : '-'
  const prestObj = etiquetaPrestamoObjetivoReportado({
    prestamoObjetivoId,
    prestamoObjetivoMotivo,
    prestamoReferenciaId,
  })
  const pagoTxt =
    typeof pagoExistenteId === 'number'
      ? `#${pagoExistenteId}${
          pagoExistenteEstado ? ` (${pagoExistenteEstado})` : ''
        }`
      : '-'

  const fechaReporteFmt = formatoFechaDdMmYyyy(fechaPagoReporteIso || undefined)
  const hoyReporte = esMismaFechaQueHoyLocal(fechaPagoReporteIso)

  return (
    <div className="mt-2 space-y-2">
      <div className="overflow-x-auto rounded-md border border-rose-300/70 bg-white">
        <table className="w-full min-w-[300px] border-collapse text-left text-xs sm:text-sm">
          <caption className="caption-top border-b border-rose-200/80 bg-rose-100/60 px-2 py-1.5 text-left text-xs font-medium text-rose-950">
            Compare préstamo y fecha antes de sufijo o «Visto»
          </caption>
          <thead>
            <tr className="border-b border-rose-200/80 bg-rose-50/90">
              <th className="p-2 font-semibold">Situación</th>
              <th className="p-2 font-semibold">Préstamo</th>
              <th className="p-2 font-semibold">Pago en cartera</th>
              <th className="p-2 font-semibold">Fecha</th>
            </tr>
          </thead>
          <tbody>
            <tr className="border-b border-rose-100">
              <td className="max-w-[9rem] p-2 align-top font-medium text-rose-950 sm:max-w-none">
                Ya aplicado en cartera
                <span className="mt-0.5 block text-[11px] font-normal text-muted-foreground">
                  Ej.: préstamo <span className="font-mono">#647</span>, fecha{' '}
                  <span className="whitespace-nowrap">12-10-2025</span>
                </span>
              </td>
              <td className="p-2 align-top font-mono">{prestEx}</td>
              <td className="p-2 align-top font-mono text-[11px] sm:text-sm">
                {pagoTxt}
              </td>
              <td className="whitespace-nowrap p-2 align-top">
                {formatoFechaDdMmYyyy(pagoExistenteFechaPago)}
                <span className="mt-0.5 block text-[11px] font-normal text-muted-foreground">
                  del pago que ya existe
                </span>
              </td>
            </tr>
            <tr>
              <td className="max-w-[9rem] p-2 align-top font-medium text-rose-950 sm:max-w-none">
                Ahora: iría a aplicar (este reporte)
                <span className="mt-0.5 block text-[11px] font-normal text-muted-foreground">
                  Ej.: préstamo <span className="font-mono">#5432</span>, fecha
                  de hoy en el comprobante
                </span>
              </td>
              <td className="p-2 align-top font-mono">{prestObj}</td>
              <td className="p-2 align-top text-muted-foreground">-</td>
              <td className="whitespace-nowrap p-2 align-top">
                {fechaReporteFmt}
                {hoyReporte ? (
                  <span className="ml-1 text-[11px] font-semibold text-emerald-700">
                    (hoy)
                  </span>
                ) : null}
                <span className="mt-0.5 block text-[11px] font-normal text-muted-foreground">
                  fecha de pago de este reporte
                </span>
              </td>
            </tr>
          </tbody>
        </table>
      </div>
      {prestamoObjetivoMultiple ? (
        <p className="text-xs text-amber-800">
          Hay más de un préstamo APROBADO para esta cédula: la columna «Ahora»
          usa el préstamo más reciente; confirme en la ficha de préstamos si no
          es el esperado.
        </p>
      ) : null}
      {typeof prestamoExistenteId === 'number' &&
      typeof prestamoObjetivoId === 'number' ? (
        <p className="text-xs">
          <span className="font-medium">Diagnóstico:</span>{' '}
          {prestamoDuplicadoEsObjetivo ? (
            <strong className="text-emerald-700">
              el pago duplicado está en el mismo préstamo que el actual.
            </strong>
          ) : (
            <strong className="text-amber-800">
              el pago duplicado está en otro préstamo (distinto al actual).
            </strong>
          )}
        </p>
      ) : null}
    </div>
  )
}

export type DuplicadoCarteraAvisoProps = DuplicadoPrestamosComparacionProps & {
  esMercantil: boolean
  numeroDocumentoExistente?: string | null
  /** Botones (abrir préstamo, eliminar, etc.) debajo del aviso. */
  footer?: React.ReactNode
}

/**
 * Aviso unificado en Editar/Detalle: informativo si mismo préstamo;
 * alerta + tabla solo si el serial está en otro préstamo que el destino del reporte.
 */
export function DuplicadoCarteraAviso({
  prestamoExistenteId,
  pagoExistenteId,
  pagoExistenteEstado,
  pagoExistenteFechaPago,
  prestamoObjetivoId,
  prestamoObjetivoMotivo,
  prestamoReferenciaId,
  fechaPagoReporteIso,
  prestamoDuplicadoEsObjetivo,
  prestamoObjetivoMultiple,
  esMercantil,
  numeroDocumentoExistente,
  footer,
}: DuplicadoCarteraAvisoProps) {
  const campos: PrestamoDuplicadoCampos = {
    duplicado_en_pagos: true,
    pago_existente_id: pagoExistenteId,
    numero_documento_pago_existente: numeroDocumentoExistente,
    prestamo_existente_id: prestamoExistenteId,
    prestamo_objetivo_id: prestamoObjetivoId,
    prestamo_duplicado_es_objetivo: prestamoDuplicadoEsObjetivo,
  }

  if (!esDuplicadoEnCartera(campos)) return null

  if (esDuplicadoMismoPrestamo(campos)) {
    const prestId = prestamoExistenteId ?? prestamoObjetivoId
    const doc = String(numeroDocumentoExistente ?? '').trim()
    return (
      <div className="rounded-md border border-slate-300 bg-slate-50 px-3 py-2 text-sm text-slate-800">
        <p className="font-medium text-slate-900">
          {mensajeDuplicadoMismoPrestamoCorto(prestId, pagoExistenteId)}
        </p>
        {doc ? (
          <p className="mt-1 text-xs text-slate-600">
            Nº en cartera: <span className="font-mono">{doc}</span>
          </p>
        ) : null}
        {footer ? (
          <div className="mt-2 flex flex-wrap gap-2">{footer}</div>
        ) : null}
      </div>
    )
  }

  return (
    <div className="rounded-md border border-rose-200 bg-rose-50 px-3 py-2 text-sm text-rose-900">
      <p className="font-medium text-rose-950">
        Hay un pago en cartera que coincide con esta referencia u operación, en
        un <strong>préstamo distinto</strong> al que iría este reporte.
        {esMercantil
          ? ' Revise la tabla antes de usar sufijos o «Visto».'
          : ' Este banco no tiene excepción Visto; no reaplicar.'}
      </p>
      {!esMercantil ? (
        <p className="mt-2 text-xs font-semibold text-rose-800">
          En bancos distintos a Mercantil no se puede reaplicar este comprobante
          (Visto y aprobación bloqueados).
        </p>
      ) : (
        <p className="mt-2 text-xs text-amber-900">
          Excepción Mercantil: compare préstamos y use Visto solo si corresponde
          aplicar a otro préstamo o desambiguar el serial.
        </p>
      )}
      <DuplicadoPrestamosComparacion
        prestamoExistenteId={prestamoExistenteId}
        pagoExistenteId={pagoExistenteId}
        pagoExistenteEstado={pagoExistenteEstado}
        pagoExistenteFechaPago={pagoExistenteFechaPago}
        prestamoObjetivoId={prestamoObjetivoId}
        prestamoObjetivoMotivo={prestamoObjetivoMotivo}
        prestamoReferenciaId={prestamoReferenciaId}
        fechaPagoReporteIso={fechaPagoReporteIso}
        prestamoDuplicadoEsObjetivo={prestamoDuplicadoEsObjetivo}
        prestamoObjetivoMultiple={prestamoObjetivoMultiple}
      />
      {footer ? (
        <div className="mt-2 flex flex-wrap gap-2">{footer}</div>
      ) : null}
    </div>
  )
}

/** Texto para tooltip cuando la fila no es seleccionable en aprobación masiva. */
export function tituloDuplicadoNoSeleccionableLote(
  row: PrestamoDuplicadoCampos & { institucion_financiera?: string | null },
  esMercantil: (institucion?: string | null) => boolean
): string | undefined {
  if (!esDuplicadoEnCartera(row)) return undefined
  if (esDuplicadoMismoPrestamo(row)) {
    return 'No seleccionable: duplicado en el mismo préstamo; no se admite reaplicar (ningún banco).'
  }
  if (esDuplicadoEntrePrestamosDistintos(row)) {
    return esMercantil(row.institucion_financiera)
      ? 'No seleccionable en lote: serial en otro préstamo (Mercantil: Aprobar por fila; §CD automático).'
      : 'No seleccionable en lote: serial en otro préstamo; en este banco no se puede reaplicar.'
  }
  return 'No seleccionable en lote: duplicado en cartera.'
}
