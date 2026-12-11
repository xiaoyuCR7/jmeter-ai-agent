// @vitest-environment node
import { createPinia, setActivePinia } from 'pinia'
import { afterEach, describe, expect, it } from 'vitest'
import { useAppStore } from '@/store'

describe('useAppStore localStorage error resilience', () => {
  const originalLocalStorage = globalThis.localStorage
  const originalDocument = globalThis.document

  afterEach(() => {
    Object.defineProperty(globalThis, 'localStorage', { value: originalLocalStorage, configurable: true })
    Object.defineProperty(globalThis, 'document', { value: originalDocument, configurable: true })
  })

  it('does not throw when localStorage throws SecurityError or QuotaExceededError', () => {
    const classes = new Set<string>()
    Object.defineProperty(globalThis, 'document', {
      value: {
        documentElement: {
          classList: {
            add: (c: string) => classes.add(c),
            remove: (c: string) => classes.delete(c),
          },
        },
      },
      configurable: true,
    })
    Object.defineProperty(globalThis, 'localStorage', {
      value: {
        getItem: () => { throw new Error('SecurityError') },
        setItem: () => { throw new Error('QuotaExceededError') },
      },
      configurable: true,
    })

    setActivePinia(createPinia())
    const store = useAppStore()
    expect(() => store.initTheme()).not.toThrow()
    expect(() => store.setTheme('dark')).not.toThrow()
    expect(store.currentTheme).toBe('dark')
    expect(classes.has('dark')).toBe(true)

    expect(() => store.initLang()).not.toThrow()
    expect(() => store.setLang('en')).not.toThrow()
    expect(store.currentLang).toBe('en')
  })
})
