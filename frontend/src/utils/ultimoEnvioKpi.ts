export type UltimoEnvioKpi = {
  fecha: string
  hora: string
  cantidad: number
  enviados?: number
  planificados?: number | null
  fecha_envio?: string
}

function cifra(v: unknown): string {
  const n = Number(v)
  return Number.isFinite(n) ? String(n) : '—'
}

/** Fecha DD/MM/YYYY y hora HH:MM en Caracas, tal como las entrega el API. */
export function textoUltimoEnvioKpi(
  ultimo: UltimoEnvioKpi | null | undefined
): {
  cantidad: string
  planificados: string
  enviados: string
  cuando: string
} {
  if (!ultimo || !ultimo.fecha || !ultimo.hora) {
    return {
      cantidad: '—',
      planificados: '—',
      enviados: '—',
      cuando: 'Sin envíos registrados',
    }
  }
  const [y, m, d] = ultimo.fecha.split('-')
  const fecha = y && m && d ? `${d}/${m}/${y}` : ultimo.fecha
  const enviados = cifra(
    ultimo.enviados != null ? ultimo.enviados : ultimo.cantidad
  )
  return {
    cantidad: enviados,
    planificados:
      ultimo.planificados == null ? '—' : cifra(ultimo.planificados),
    enviados,
    cuando: `${fecha} · ${ultimo.hora} (Caracas)`,
  }
}
