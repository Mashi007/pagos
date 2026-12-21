import { describe, expect, it } from 'vitest'

import { textoUltimoEnvioKpi } from '@/utils/ultimoEnvioKpi'

describe('KPI de ultimo envio', () => {
  it('muestra fecha, hora Caracas y cuantos correos salieron', () => {
    expect(
      textoUltimoEnvioKpi({
        fecha: '2026-12-21',
        hora: '10:45',
        cantidad: 120,
      })
    ).toEqual({
      cantidad: '120',
      cuando: '21/12/2026 · 10:45 (Caracas)',
    })
  })

  it('sin envios no muestra una fecha inventada', () => {
    expect(textoUltimoEnvioKpi(null)).toEqual({
      cantidad: '—',
      cuando: 'Sin envíos registrados',
    })
  })
})
