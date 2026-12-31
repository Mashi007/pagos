import { describe, expect, it } from 'vitest'

import { urlApiPublicaMismoOrigen } from '../../src/utils/urlApiPublicaMismoOrigen'

const ORIGIN = 'https://rapicredit.onrender.com'

describe('urlApiPublicaMismoOrigen', () => {
  it('pasa el comprobante del host del API al origen de la página', () => {
    const url =
      'https://pagos-f2qf.onrender.com/api/v1/estado-cuenta/public/comprobante-imagen?pago_id=1&comprobante_id=abc'
    expect(urlApiPublicaMismoOrigen(url, ORIGIN)).toBe(
      `${ORIGIN}/api/v1/estado-cuenta/public/comprobante-imagen?pago_id=1&comprobante_id=abc`
    )
  })

  it('conserva el fragmento del recibo', () => {
    const url =
      'https://pagos-f2qf.onrender.com/api/v1/estado-cuenta/public/recibo-cuota-abrir?prestamo_id=2&cuota_id=3#t=tok'
    expect(urlApiPublicaMismoOrigen(url, ORIGIN)).toBe(
      `${ORIGIN}/api/v1/estado-cuenta/public/recibo-cuota-abrir?prestamo_id=2&cuota_id=3#t=tok`
    )
  })

  it('deja intactos los enlaces externos', () => {
    const drive = 'https://drive.google.com/file/d/abc/view'
    expect(urlApiPublicaMismoOrigen(drive, ORIGIN)).toBe(drive)
  })

  it('completa una ruta relativa del API', () => {
    expect(
      urlApiPublicaMismoOrigen(
        '/api/v1/estado-cuenta/public/comprobante-imagen?pago_id=9',
        ORIGIN
      )
    ).toBe(
      `${ORIGIN}/api/v1/estado-cuenta/public/comprobante-imagen?pago_id=9`
    )
  })
})
