import { describe, expect, it } from 'vitest'
import { render, screen } from '@testing-library/react'

import { EnvioNotificacionesProgressBar } from '@/components/notificaciones/EnvioNotificacionesProgressBar'

describe('progreso de envío Recibos', () => {
  it('muestra la cédula en curso mientras el lote sigue enviando', () => {
    render(
      <EnvioNotificacionesProgressBar
        progress={{
          procesados: 0,
          total: 2,
          enviados: 0,
          fallidos: 0,
          sin_email: 0,
          hasta: 2,
          estado: 'enviando',
          variante: 'recibos',
          en_curso: 1,
        }}
      />
    )
    expect(screen.getByText('Enviando Recibos: 1 de 2 cédulas')).toBeTruthy()
  })

  it('al terminar muestra las cédulas procesadas', () => {
    render(
      <EnvioNotificacionesProgressBar
        progress={{
          procesados: 2,
          total: 2,
          enviados: 2,
          fallidos: 0,
          sin_email: 0,
          hasta: 2,
          estado: 'finalizado',
          variante: 'recibos',
          en_curso: 0,
        }}
      />
    )
    expect(screen.getByText('Recibos: 2 de 2 cédulas')).toBeTruthy()
  })

  it('en notificaciones muestra el correo en curso aunque procesados siga en 0', () => {
    render(
      <EnvioNotificacionesProgressBar
        progress={{
          procesados: 0,
          total: 4,
          enviados: 0,
          fallidos: 0,
          sin_email: 0,
          hasta: 4,
          estado: 'en_proceso',
          en_curso: 1,
        }}
      />
    )
    expect(screen.getByText('Enviando 1 de 4')).toBeTruthy()
  })
})
