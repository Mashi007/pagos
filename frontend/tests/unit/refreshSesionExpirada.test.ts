import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

function memoryStorage() {
  const data = new Map<string, string>()

  return {
    getItem: (key: string) => (data.has(key) ? data.get(key)! : null),
    setItem: (key: string, value: string) => {
      data.set(key, String(value))
    },
    removeItem: (key: string) => {
      data.delete(key)
    },
    clear: () => {
      data.clear()
    },
  }
}

function jwtWithExp(expSeconds: number): string {
  const header = btoa(JSON.stringify({ alg: 'none', typ: 'JWT' }))
  const payload = btoa(JSON.stringify({ exp: expSeconds, sub: 'staff@example.com' }))
  return `${header}.${payload}.sig`
}

describe('renovación de sesión con access token vencido', () => {
  const replace = vi.fn()

  beforeEach(() => {
    vi.resetModules()
    replace.mockReset()

    Object.defineProperty(window, 'localStorage', {
      configurable: true,
      value: memoryStorage(),
    })
    Object.defineProperty(window, 'sessionStorage', {
      configurable: true,
      value: memoryStorage(),
    })
    Object.defineProperty(window, 'location', {
      configurable: true,
      value: {
        pathname: '/pagos/dashboard',
        origin: 'http://localhost',
        replace,
      },
    })
  })

  afterEach(() => {
    vi.restoreAllMocks()
  })

  it('renueva el access token vencido y reintenta la petición original', async () => {
    const expired = jwtWithExp(Math.floor(Date.now() / 1000) - 60)
    const renovado = jwtWithExp(Math.floor(Date.now() / 1000) + 3600)

    window.sessionStorage.setItem('access_token', expired)

    const axios = (await import('axios')).default
    const { apiClient } = await import('../../src/services/api')

    const adapter = vi.fn(async (config: { url?: string; headers?: Record<string, string> }) => {
      const url = String(config.url || '')
      if (url.includes('/auth/refresh')) {
        return {
          data: { access_token: renovado },
          status: 200,
          statusText: 'OK',
          headers: {},
          config,
        }
      }

      const auth = String(
        config.headers?.Authorization || config.headers?.authorization || ''
      )
      if (auth !== `Bearer ${renovado}`) {
        return {
          data: { detail: 'token vencido' },
          status: 401,
          statusText: 'Unauthorized',
          headers: {},
          config,
        }
      }

      return {
        data: { ok: true },
        status: 200,
        statusText: 'OK',
        headers: {},
        config,
      }
    })

    axios.defaults.adapter = adapter as typeof axios.defaults.adapter
    ;(apiClient as unknown as { client: { defaults: { adapter: unknown } } }).client.defaults.adapter =
      adapter

    const result = await apiClient.get<{ ok: boolean }>('/api/v1/auth/me')

    expect(result).toEqual({ ok: true })
    expect(replace).not.toHaveBeenCalled()
    expect(window.sessionStorage.getItem('access_token')).toBe(renovado)
    expect(adapter.mock.calls.some(call => String(call[0]?.url || '').includes('/auth/refresh'))).toBe(
      true
    )
  })

  it('cierra la sesión si el refresh también falla', async () => {
    const expired = jwtWithExp(Math.floor(Date.now() / 1000) - 60)
    window.sessionStorage.setItem('access_token', expired)

    const axios = (await import('axios')).default
    const { apiClient } = await import('../../src/services/api')

    const adapter = vi.fn(async (config: { url?: string }) => {
      const url = String(config.url || '')
      if (url.includes('/auth/refresh')) {
        const error = new Error('unauthorized') as Error & {
          response?: { status: number }
        }
        error.response = { status: 401 }
        throw error
      }

      return {
        data: { detail: 'no' },
        status: 401,
        statusText: 'Unauthorized',
        headers: {},
        config,
      }
    })

    axios.defaults.adapter = adapter as typeof axios.defaults.adapter
    ;(apiClient as unknown as { client: { defaults: { adapter: unknown } } }).client.defaults.adapter =
      adapter

    await expect(apiClient.get('/api/v1/auth/me')).rejects.toBeTruthy()
    expect(replace).toHaveBeenCalled()
    expect(window.sessionStorage.getItem('access_token')).toBeNull()
  })
})
