import {
  textoMontoPagoRegistrado,
  textoUsdAplicadoPagoBs,
  type PagoMontoRegistrado,
} from '../../utils/montoPagoRegistrado'

export function MontoPagoRegistrado({
  pago,
  className,
}: {
  pago: PagoMontoRegistrado
  className?: string
}) {
  const usd = textoUsdAplicadoPagoBs(pago)
  return (
    <span className={className} title={usd ?? undefined}>
      {textoMontoPagoRegistrado(pago)}
    </span>
  )
}
