// @vitest-environment node
import { describe, expect, it } from 'vitest'
import viteConfig, { resolveBackendTarget } from '../vite.config'

describe('resolveBackendTarget', () => {
  it('defaults to IPv4 loopback on port 8000', () => {
    expect(resolveBackendTarget({})).toBe('http://127.0.0.1:8000')
  })

  it('brackets IPv6 literals from HOST and honors PORT', () => {
    expect(resolveBackendTarget({ HOST: '::1', PORT: '8080' })).toBe('http://[::1]:8080')
    expect(resolveBackendTarget({ HOST: '[::1]', PORT: '8080' })).toBe('http://[::1]:8080')
  })

  it('maps wildcard bind addresses to loopback targets', () => {
    expect(resolveBackendTarget({ HOST: '0.0.0.0', PORT: '8001' })).toBe('http://127.0.0.1:8001')
    expect(resolveBackendTarget({ HOST: '::', PORT: '8001' })).toBe('http://[::1]:8001')
  })

  it('falls back to backend .env values and prefers process env', () => {
    expect(resolveBackendTarget({}, { HOST: '::1', PORT: '9000' })).toBe('http://[::1]:9000')
    expect(
      resolveBackendTarget({ HOST: '127.0.0.1' }, { HOST: '::1', PORT: '9000' }),
    ).toBe('http://127.0.0.1:9000')
  })

  it('preserves browser Host header on /api and /reports proxies', () => {
    const resolved = typeof viteConfig === 'function'
      ? viteConfig({ command: 'serve', mode: 'development' })
      : viteConfig
    expect('server' in resolved && resolved.server?.proxy).toBeTruthy()
    const proxy = 'server' in resolved ? resolved.server?.proxy : undefined
    expect(proxy?.['/api']).toMatchObject({ changeOrigin: false })
    expect(proxy?.['/reports']).toMatchObject({ changeOrigin: false })
  })
})
