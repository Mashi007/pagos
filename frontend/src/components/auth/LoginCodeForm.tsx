import { useEffect, useState, type FormEvent } from 'react'

import { Lock } from 'lucide-react'

import { Button } from '../ui/button'
import { Input } from '../ui/input'
import { authService, type LoginChallenge } from '../../services/authService'
import { useSimpleAuth } from '../../store/simpleAuthStore'
import { getErrorMessage } from '../../types/errors'

interface LoginCodeFormProps {
  challenge: LoginChallenge
  remember: boolean
  onVerified: () => void
  onBack: () => void
}

export function LoginCodeForm({
  challenge,
  remember,
  onVerified,
  onBack,
}: LoginCodeFormProps) {
  const { verifyLoginCode, isLoading, clearError } = useSimpleAuth()
  const [current, setCurrent] = useState(challenge)
  const [code, setCode] = useState('')
  const [wait, setWait] = useState(challenge.reenviar_en)
  const [resending, setResending] = useState(false)
  const [notice, setNotice] = useState<string | null>(null)
  const [resendError, setResendError] = useState<string | null>(null)

  useEffect(() => {
    if (wait <= 0) return
    const id = window.setTimeout(() => setWait(w => w - 1), 1000)
    return () => window.clearTimeout(id)
  }, [wait])

  const submit = async (e: FormEvent) => {
    e.preventDefault()
    if (code.length !== 6 || isLoading) return
    setNotice(null)
    setResendError(null)
    try {
      await verifyLoginCode(current.desafio, code, remember)
      onVerified()
    } catch {
      // El store muestra el mensaje del servidor.
      setCode('')
    }
  }

  const resend = async () => {
    clearError()
    setNotice(null)
    setResendError(null)
    setResending(true)
    try {
      const next = await authService.resendLoginCode(current.desafio)
      setCurrent(next)
      setWait(next.reenviar_en)
      setCode('')
      setNotice('Le enviamos un código nuevo.')
    } catch (err) {
      setResendError(getErrorMessage(err))
    } finally {
      setResending(false)
    }
  }

  return (
    <form onSubmit={submit} className="space-y-4">
      <p className="text-center text-sm text-muted-foreground">
        Enviamos un código de 6 dígitos a{' '}
        <strong className="text-foreground">{current.correo}</strong>. Vence en{' '}
        {Math.round(current.codigo_expira_en / 60)} minutos.
      </p>

      <Input
        value={code}
        onChange={e => setCode(e.target.value.replace(/\D/g, '').slice(0, 6))}
        label="Código de acceso"
        placeholder="000000"
        leftIcon={<Lock className="h-4 w-4" />}
        inputMode="numeric"
        autoComplete="one-time-code"
        maxLength={6}
        autoFocus
      />

      {notice && (
        <p className="text-center text-sm text-green-700" role="status">
          {notice}
        </p>
      )}
      {resendError && (
        <p
          className="text-center text-sm font-medium text-red-600"
          role="alert"
        >
          {resendError}
        </p>
      )}

      <Button
        type="submit"
        className="h-12 w-full text-base font-semibold"
        loading={isLoading}
        disabled={isLoading || code.length !== 6}
      >
        {isLoading ? 'Verificando...' : 'Verificar código'}
      </Button>

      <div className="flex items-center justify-between text-sm">
        <button
          type="button"
          className="text-muted-foreground hover:underline"
          onClick={onBack}
        >
          Volver
        </button>
        <button
          type="button"
          className="text-primary hover:underline disabled:cursor-not-allowed disabled:text-muted-foreground disabled:no-underline"
          onClick={resend}
          disabled={wait > 0 || resending}
        >
          {resending
            ? 'Enviando...'
            : wait > 0
              ? `Reenviar código (${wait}s)`
              : 'Reenviar código'}
        </button>
      </div>
    </form>
  )
}
