/** Transiciones operativas permitidas sin itmaster (alineado con backend). */
const TRANSICIONES_OPERATIVAS: Record<string, string[]> = {
  APROBADO: ['LIQUIDADO', 'DESISTIMIENTO'],
  DESEMBOLSADO: ['LIQUIDADO', 'DESISTIMIENTO'],
  LIQUIDADO: ['DESISTIMIENTO'],
  DESISTIMIENTO: ['LIQUIDADO'],
}

function normalizar(estado: string | null | undefined): string {
  const s = (estado || '').trim().toUpperCase()
  if (s === 'PROBADO') return 'APROBADO'
  if (s === 'RAFT') return 'DRAFT'
  return s
}

export function transicionEstadoPrestamoPermitida(
  actual: string | null | undefined,
  nuevo: string | null | undefined
): boolean {
  const a = normalizar(actual)
  const n = normalizar(nuevo)
  if (!n || a === n) return true
  return (TRANSICIONES_OPERATIVAS[a] || []).includes(n)
}
