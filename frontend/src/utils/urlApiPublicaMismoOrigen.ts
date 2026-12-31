/**
 * El API público arma enlaces con el host del backend (pagos-f2qf).
 * En rapicredit esas URLs deben pasar por el proxy /api del mismo origen.
 */
const HOSTS_API_PUBLICA = new Set(['pagos-f2qf.onrender.com'])

export function urlApiPublicaMismoOrigen(
  url: string,
  origin: string = typeof window !== 'undefined' ? window.location.origin : ''
): string {
  const raw = (url || '').trim()
  if (!raw) return raw

  try {
    const base = origin || 'https://rapicredit.onrender.com'
    const parsed = new URL(raw, base)
    if (!parsed.pathname.startsWith('/api/')) return raw

    const origenDestino = origin || parsed.origin
    const hostApiConocido = HOSTS_API_PUBLICA.has(parsed.hostname.toLowerCase())
    const mismoSitio = Boolean(origin) && parsed.origin === origin
    const relativa = raw.startsWith('/')

    if (hostApiConocido || mismoSitio || relativa) {
      return `${origenDestino}${parsed.pathname}${parsed.search}${parsed.hash}`
    }
    return raw
  } catch {
    return raw
  }
}
