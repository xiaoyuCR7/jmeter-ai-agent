export function formatTime(time?: string | null): string {
  if (!time) return '-'
  const date = new Date(time)
  return Number.isNaN(date.getTime()) ? '-' : date.toLocaleString()
}

export function formatDuration(start?: string | null, end?: string | null): string {
  if (!start || !end) return '-'
  const startMs = new Date(start).getTime()
  const endMs = new Date(end).getTime()
  if (!Number.isFinite(startMs) || !Number.isFinite(endMs)) return '-'
  const seconds = Math.max(0, Math.round((endMs - startMs) / 1000))
  const m = Math.floor(seconds / 60)
  const s = seconds % 60
  return m ? `${m}m ${s}s` : `${s}s`
}

export const formatMs = (value?: number | null) =>
  value == null || !Number.isFinite(value) ? '-' : `${Math.round(value)} ms`
export const formatPct = (value?: number | null) =>
  value == null || !Number.isFinite(value) ? '-' : `${value.toFixed(2)}%`
export const formatTps = (value?: number | null) =>
  value == null || !Number.isFinite(value) ? '-' : value.toFixed(1)

const TEST_TYPES: Record<string, [string, string]> = {
  baseline: ['基准', 'Baseline'],
  concurrency: ['高并发', 'Concurrency'],
  ramp_up: ['阶梯加压', 'Ramp-up'],
  stress: ['压力', 'Stress'],
  stability: ['稳定性', 'Stability'],
  spike: ['尖峰', 'Spike'],
}

export function testTypeText(type: string | undefined, lang: string): string {
  const names = type ? TEST_TYPES[type] : undefined
  if (!names) return type || '-'
  return lang === 'en' ? names[1] : names[0]
}

export interface ModelUsage {
  calls: number
  input_tokens: number
  output_tokens: number
}

// What a piece of AI work cost, as the provider counted it; empty when nothing was counted.
export function usageText(usage: ModelUsage | null | undefined, lang: string): string {
  if (!usage || !Number.isFinite(usage.calls) || usage.calls <= 0) return ''
  const n = (value: number) => (Number.isFinite(value) ? value.toLocaleString() : '0')
  return lang === 'en'
    ? `${usage.calls} model ${usage.calls === 1 ? 'call' : 'calls'}, ${n(usage.input_tokens)} input and ${n(usage.output_tokens)} output tokens`
    : `调用模型 ${usage.calls} 次，输入 ${n(usage.input_tokens)} token，输出 ${n(usage.output_tokens)} token`
}
