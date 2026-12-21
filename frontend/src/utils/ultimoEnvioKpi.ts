export type UltimoEnvioKpi = {
  fecha: string
  hora: string
  cantidad: number
  fecha_envio?: string
}

/** Fecha DD/MM/YYYY y hora HH:MM en Caracas, tal como las entrega el API. */
export function textoUltimoEnvioKpi(
  ultimo: UltimoEnvioKpi | null | undefined
): { cantidad: string; cuando: string } {
  if (!ultimo || !ultimo.fecha || !ultimo.hora) {
    return { cantidad: '—', cuando: 'Sin envíos registrados' }
  }
  const [y, m, d] = ultimo.fecha.split('-')
  const fecha = y && m && d ? `${d}/${m}/${y}` : ultimo.fecha
  const n = Number(ultimo.cantidad)
  return {
    cantidad: Number.isFinite(n) ? String(n) : '—',
    cuando: `${fecha} · ${ultimo.hora} (Caracas)`,
  }
}
