import { useEffect } from 'react'

import toast from 'react-hot-toast'

import { useSimpleAuthStore } from '../store/simpleAuthStore'
import { clearAuthStorage } from '../utils/storage'
import { getSessionCutoffMs } from '../utils/token'

const CHECK_EVERY_MS = 15_000

/** Cierra la sesión en pantalla al llegar la hora de cierre diario. */
export function useSessionCutoff(isAuthenticated: boolean) {
  useEffect(() => {
    if (!isAuthenticated) return
    const cutoff = getSessionCutoffMs()
    if (cutoff == null) return

    const check = () => {
      if (Date.now() < cutoff) return
      clearAuthStorage()
      useSimpleAuthStore.setState({
        user: null,
        isAuthenticated: false,
        isLoading: false,
        error: 'Su sesión se cerró automáticamente. Inicie sesión de nuevo.',
      })
      toast('Sesión cerrada por horario. Inicie sesión de nuevo.')
    }

    check()
    const id = window.setInterval(check, CHECK_EVERY_MS)
    document.addEventListener('visibilitychange', check)
    window.addEventListener('focus', check)
    return () => {
      window.clearInterval(id)
      document.removeEventListener('visibilitychange', check)
      window.removeEventListener('focus', check)
    }
  }, [isAuthenticated])
}
