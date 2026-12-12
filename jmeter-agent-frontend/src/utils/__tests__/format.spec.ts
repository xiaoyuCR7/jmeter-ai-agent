// @vitest-environment node
import { describe, expect, it } from 'vitest'
import { ref } from 'vue'
import { formatDuration, formatMs, formatPct, formatTime, formatTps, usageText } from '@/utils/format'
import { usePlanTree } from '@/composables/usePlanTree'

describe('format utils edge-case guards', () => {
  it('returns fallback dash for invalid timestamps and durations', () => {
    expect(formatTime(null)).toBe('-')
    expect(formatTime('not-a-date')).toBe('-')
    expect(formatDuration('not-a-date', '2026-01-01T00:01:00Z')).toBe('-')
    expect(formatDuration('2026-01-01T00:00:00Z', 'bad')).toBe('-')
    expect(formatDuration('2026-01-01T00:00:00Z', '2026-01-01T00:01:05Z')).toBe('1m 5s')
  })

  it('returns fallback dash for NaN and Infinity numbers', () => {
    expect(formatMs(Number.NaN)).toBe('-')
    expect(formatMs(Number.POSITIVE_INFINITY)).toBe('-')
    expect(formatMs(123.6)).toBe('124 ms')
    expect(formatPct(Number.NaN)).toBe('-')
    expect(formatPct(Number.NEGATIVE_INFINITY)).toBe('-')
    expect(formatPct(1.234)).toBe('1.23%')
    expect(formatTps(Number.NaN)).toBe('-')
    expect(formatTps(42.56)).toBe('42.6')
  })

  it('guards usageText against non-finite or non-positive usage counts', () => {
    expect(usageText({ calls: 0, input_tokens: 10, output_tokens: 5 }, 'en')).toBe('')
    expect(usageText({ calls: -1, input_tokens: 10, output_tokens: 5 }, 'en')).toBe('')
    expect(usageText({ calls: Number.NaN, input_tokens: 10, output_tokens: 5 }, 'en')).toBe('')
    expect(usageText({ calls: 2, input_tokens: Number.NaN, output_tokens: Number.POSITIVE_INFINITY }, 'en'))
      .toBe('2 model calls, 0 input and 0 output tokens')
  })
})

describe('usePlanTree unloaded tree guard', () => {
  it('throws friendly unsupportedEdit error instead of JSON SyntaxError when treeData is undefined', () => {
    const { buildTreeFromEndpoints } = usePlanTree({
      planId: ref('plan-1'),
      treeData: ref(undefined),
      threadGroupNode: ref(null),
      endpoints: ref(new Map()),
      threadGroupConfig: {
        numThreads: 1,
        rampTime: 1,
        loops: 1,
        duration: 0,
        delay: 0,
        scheduler: false,
        onSampleError: 'continue',
      },
      csvDatasetConfig: {
        filePath: '',
        variableNames: '',
        delimiter: ',',
        encoding: 'UTF-8',
        ignoreFirstLine: false,
        recycle: true,
      },
      t: (k: string) => k,
    })

    expect(() => buildTreeFromEndpoints()).toThrow('无法安全保存 未加载的测试计划')
  })
})
