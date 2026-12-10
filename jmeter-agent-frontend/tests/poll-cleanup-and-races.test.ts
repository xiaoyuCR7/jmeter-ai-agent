// @vitest-environment jsdom
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { flushPromises, mount } from '@vue/test-utils'
import ElementPlus from 'element-plus'

const listCapacitySearches = vi.fn()
const getCapacitySearch = vi.fn()
const startCapacitySearch = vi.fn()
const cancelCapacitySearch = vi.fn()
const getExecutionLive = vi.fn()
const streamExecutionLive = vi.fn()

vi.mock('@/api', () => ({
  api: {
    listCapacitySearches: (...args: unknown[]) => listCapacitySearches(...args),
    getCapacitySearch: (...args: unknown[]) => getCapacitySearch(...args),
    startCapacitySearch: (...args: unknown[]) => startCapacitySearch(...args),
    cancelCapacitySearch: (...args: unknown[]) => cancelCapacitySearch(...args),
    getExecutionLive: (...args: unknown[]) => getExecutionLive(...args),
    streamExecutionLive: (...args: unknown[]) => streamExecutionLive(...args),
    cancelExecution: vi.fn(),
  },
}))
vi.mock('@/composables/useI18n', () => ({
  useI18n: () => ({ t: (key: string) => key, L: (zh: string) => zh }),
}))
vi.mock('vue-echarts', () => ({
  default: { name: 'VChart', props: ['option'], template: '<div class="chart" />' },
}))

import CapacitySearchDialog from '../src/components/CapacitySearchDialog.vue'
import LiveRunPanel from '../src/components/LiveRunPanel.vue'
import RunningRuns from '../src/components/RunningRuns.vue'
import { readEvents } from '../src/api/sse'

function deferred<T>() {
  let resolve!: (value: T) => void
  let reject!: (reason?: unknown) => void
  const promise = new Promise<T>((res, rej) => {
    resolve = res
    reject = rej
  })
  return { promise, resolve, reject }
}

const makeSearch = (overrides: Record<string, unknown> = {}) => ({
  id: 'search-1',
  plan_id: 'plan-1',
  project_id: 'p',
  status: 'running',
  max_error_rate: 1,
  created_at: '2026-12-10T00:00:00',
  stop_reason: '',
  capacity_threads: null,
  capacity_throughput: null,
  steps: [],
  ...overrides,
})

const makeLive = (executionId: string, overrides: Record<string, unknown> = {}) => ({
  execution_id: executionId,
  status: 'running',
  progress: 40,
  plan_name: `Plan ${executionId}`,
  project_id: 'p',
  start_time: null,
  guard: { enabled: false, error_rate: 90 },
  available: true,
  elapsed_seconds: 30,
  planned_seconds: 120,
  remaining_seconds: 90,
  planned_threads: 5,
  totals: { requests: 100, errors: 0, error_rate: 0, avg: 80, throughput: 10, threads: 5 },
  window: { seconds: 30, requests: 50, throughput: 10, error_rate: 0, avg: 80, p95: 200 },
  series: [],
  labels: [],
  ...overrides,
})

describe('frontend polling cleanup and async race guards', () => {
  beforeEach(() => {
    listCapacitySearches.mockReset()
    getCapacitySearch.mockReset()
    startCapacitySearch.mockReset()
    cancelCapacitySearch.mockReset()
    getExecutionLive.mockReset()
    streamExecutionLive.mockReset()
  })

  afterEach(() => {
    vi.useRealTimers()
    vi.restoreAllMocks()
    document.body.innerHTML = ''
  })

  it('does not start CapacitySearchDialog polling after closing while initial load is in flight', async () => {
    vi.useFakeTimers()
    const pending = deferred<{ data: Record<string, unknown>[] }>()
    listCapacitySearches.mockReturnValueOnce(pending.promise)

    const wrapper = mount(CapacitySearchDialog, {
      props: { modelValue: true, plan: { id: 'plan-1', test_config: { concurrent_users: 20 } } },
      global: { plugins: [ElementPlus], stubs: { RouterLink: { template: '<a><slot /></a>' } } },
      attachTo: document.body,
    })

    await wrapper.setProps({ modelValue: false })
    wrapper.unmount()

    pending.resolve({ data: [makeSearch()] })
    await flushPromises()
    await vi.advanceTimersByTimeAsync(15000)

    expect(getCapacitySearch).not.toHaveBeenCalled()
  })

  it('reconciles a successful CapacitySearchDialog start after closing and reopening the same plan', async () => {
    const runningSearch = makeSearch()
    const pendingStart = deferred<{ data: Record<string, unknown> }>()
    listCapacitySearches
      .mockResolvedValueOnce({ data: [] })
      .mockResolvedValueOnce({ data: [] })
      .mockResolvedValueOnce({ data: [runningSearch] })
    startCapacitySearch.mockReturnValueOnce(pendingStart.promise)

    const wrapper = mount(CapacitySearchDialog, {
      props: { modelValue: true, plan: { id: 'plan-1', test_config: { concurrent_users: 20 } } },
      global: { plugins: [ElementPlus], stubs: { RouterLink: { template: '<a><slot /></a>' } } },
      attachTo: document.body,
    })
    await flushPromises()

    document.body.querySelector<HTMLButtonElement>('.form .el-button--primary')?.click()
    await flushPromises()

    await wrapper.setProps({ modelValue: false })
    await wrapper.setProps({ modelValue: true })
    await flushPromises()

    pendingStart.resolve({ data: runningSearch })
    await flushPromises()

    expect(listCapacitySearches).toHaveBeenCalledTimes(3)
    expect(document.body.textContent).toContain('进行中')
    wrapper.unmount()
  })

  it('invalidates an in-flight CapacitySearchDialog poll when cancellation commits a terminal status', async () => {
    vi.useFakeTimers()
    const runningSearch = makeSearch()
    const pendingPoll = deferred<{ data: Record<string, unknown> }>()
    const cancelRefresh = deferred<{ data: Record<string, unknown> }>()
    listCapacitySearches.mockResolvedValueOnce({ data: [runningSearch] })
    getCapacitySearch
      .mockReturnValueOnce(pendingPoll.promise)
      .mockReturnValueOnce(cancelRefresh.promise)
    cancelCapacitySearch.mockResolvedValueOnce({ data: { success: true } })

    const wrapper = mount(CapacitySearchDialog, {
      props: { modelValue: true, plan: { id: 'plan-1', test_config: { concurrent_users: 20 } } },
      global: { plugins: [ElementPlus], stubs: { RouterLink: { template: '<a><slot /></a>' } } },
      attachTo: document.body,
    })
    await flushPromises()

    await vi.advanceTimersByTimeAsync(5000)
    expect(getCapacitySearch).toHaveBeenCalledTimes(1)

    document.body.querySelector<HTMLButtonElement>('.result .el-button')?.click()
    await flushPromises()

    cancelRefresh.resolve({ data: makeSearch({ status: 'cancelled' }) })
    await flushPromises()
    expect(document.body.textContent).toContain('已取消')

    // Late in-flight poll with stale "running" status must not overwrite the terminal state.
    pendingPoll.resolve({ data: runningSearch })
    await flushPromises()
    expect(document.body.textContent).toContain('已取消')
    expect(document.body.textContent).not.toContain('进行中')
    wrapper.unmount()
  })

  it('does not emit ended from LiveRunPanel when unmounted while poll is in flight', async () => {
    streamExecutionLive.mockRejectedValueOnce(new Error('stream unavailable'))
    const pending = deferred<{ data: Record<string, unknown> }>()
    getExecutionLive.mockReturnValueOnce(pending.promise)

    const wrapper = mount(LiveRunPanel, {
      props: { executionId: 'run-1' },
      global: { plugins: [ElementPlus], stubs: { RouterLink: { template: '<a><slot /></a>' } } },
    })
    await flushPromises()
    expect(getExecutionLive).toHaveBeenCalledWith('run-1')

    wrapper.unmount()
    pending.resolve({ data: makeLive('run-1', { status: 'completed', available: false }) })
    await flushPromises()

    expect(wrapper.emitted('ended')).toBeUndefined()
  })

  it('ignores stale RunningRuns poll responses when running executions change', async () => {
    const first = deferred<{ data: Record<string, unknown> }>()
    const second = deferred<{ data: Record<string, unknown> }>()
    getExecutionLive.mockImplementation((id: string) => (id === 'run-1' ? first.promise : second.promise))

    const wrapper = mount(RunningRuns, {
      props: { executions: [{ id: 'run-1', status: 'running', test_plan_name: 'Plan A' }] },
      global: { plugins: [ElementPlus], stubs: { RouterLink: { template: '<a><slot /></a>' } } },
    })

    await wrapper.setProps({
      executions: [{ id: 'run-2', status: 'running', test_plan_name: 'Plan B' }],
    })

    second.resolve({
      data: makeLive('run-2', {
        window: { seconds: 30, requests: 60, throughput: 12, error_rate: 0, avg: 90, p95: 321 },
      }),
    })
    await flushPromises()
    expect(wrapper.text()).toContain('P95 321 ms')

    first.resolve({
      data: makeLive('run-1', {
        window: { seconds: 30, requests: 60, throughput: 12, error_rate: 0, avg: 90, p95: 999 },
      }),
    })
    await flushPromises()

    expect(wrapper.text()).toContain('P95 321 ms')
    expect(wrapper.text()).not.toContain('P95 999 ms')
    wrapper.unmount()
  })

  it('releases the ReadableStream reader lock in readEvents when reading throws', async () => {
    const releaseLock = vi.fn()
    const read = vi.fn().mockRejectedValueOnce(new Error('stream aborted'))
    const fakeResponse = {
      body: {
        getReader: () => ({ read, releaseLock }),
      },
    } as unknown as Response

    await expect(readEvents(fakeResponse, vi.fn())).rejects.toThrow('stream aborted')
    expect(releaseLock).toHaveBeenCalledTimes(1)
  })
})
