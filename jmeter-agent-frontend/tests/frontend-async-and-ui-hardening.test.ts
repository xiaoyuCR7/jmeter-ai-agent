// @vitest-environment jsdom
import { reactive } from 'vue'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { flushPromises, mount } from '@vue/test-utils'
import ElementPlus, { ElMessage, ElMessageBox } from 'element-plus'

const routeState = reactive<{ params: Record<string, string> }>({ params: { id: 'exec-1' } })
const routerPush = vi.fn()

const apiMocks = vi.hoisted(() => ({
  runAIWorkflowStream: vi.fn(),
  importOpenAPI: vi.fn(),
  getModels: vi.fn(),
  getReport: vi.fn(),
  getExecution: vi.fn(),
  reanalyzeRun: vi.fn(),
  downloadAnalysisReport: vi.fn(),
  trialRun: vi.fn(),
  diagnoseTrial: vi.fn(),
  applyTrialFix: vi.fn(),
  pendingConfirmations: vi.fn(),
  decideConfirmation: vi.fn(),
  previewCSV: vi.fn(),
  getProjects: vi.fn(),
  getMemoryOverview: vi.fn(),
  getProjectLessons: vi.fn(),
  setLessonStatus: vi.fn(),
  getMonitoring: vi.fn(),
  getMonitoringPresets: vi.fn(),
  testMonitoring: vi.fn(),
  saveMonitoring: vi.fn(),
  deleteMonitoring: vi.fn(),
  getRequirements: vi.fn(),
  saveRequirements: vi.fn(),
  deleteRequirements: vi.fn(),
}))

vi.mock('vue-router', () => ({
  useRoute: () => routeState,
  useRouter: () => ({ push: routerPush }),
}))

vi.mock('@/api', () => ({ api: apiMocks }))

const mockAppStore = reactive({
  currentLang: 'zh-CN' as 'zh-CN' | 'en',
  setLang: vi.fn((lang: 'zh-CN' | 'en') => { mockAppStore.currentLang = lang }),
})

vi.mock('@/store', () => ({
  useAppStore: () => mockAppStore,
}))

import { useI18n } from '@/composables/useI18n'
import StartFromDocument from '../src/views/StartFromDocument.vue'
import Report from '../src/views/Report.vue'
import TrialRunDialog from '../src/components/TrialRunDialog.vue'
import ToolConfirmations from '../src/components/ToolConfirmations.vue'
import CsvDatasetPanel from '../src/components/editor/CsvDatasetPanel.vue'
import MemoryPanel from '../src/components/MemoryPanel.vue'
import MonitoringPanel from '../src/components/MonitoringPanel.vue'
import RequirementsPanel from '../src/components/RequirementsPanel.vue'

function deferred<T>() {
  let resolve!: (value: T) => void
  let reject!: (reason?: any) => void
  const promise = new Promise<T>((res, rej) => {
    resolve = res
    reject = rej
  })
  return { promise, resolve, reject }
}

function makeReport(executionId: string, name: string) {
  return {
    execution_id: executionId,
    project_id: 'proj-1',
    test_plan_name: name,
    start_time: '2026-01-01T00:00:00Z',
    end_time: '2026-01-01T00:01:00Z',
    summary: {
      total_samples: 100,
      error_rate: 0,
      throughput: 50,
      avg_response_time: 20,
      p95_response_time: 50,
      p99_response_time: 80,
      timeline_segments: [],
      transactions: [],
    },
  }
}

describe('frontend stream cleanup, route watching, async races, and UI regressions', () => {
  beforeEach(() => {
    vi.clearAllMocks()
    routeState.params = { id: 'exec-1' }
    mockAppStore.currentLang = 'zh-CN'
    apiMocks.getMonitoringPresets.mockResolvedValue({ data: {} })
    apiMocks.getModels.mockResolvedValue({ data: { models: [] } })
  })

  afterEach(() => {
    document.body.innerHTML = ''
    vi.useRealTimers()
  })

  it('aborts active AI workflow stream on unmount without showing an error toast', async () => {
    const errSpy = vi.spyOn(ElMessage, 'error').mockImplementation(() => ({ close: () => {} }) as any)
    let capturedSignal: AbortSignal | undefined
    const pendingFetch = deferred<Response>()
    apiMocks.runAIWorkflowStream.mockImplementation((_data: any, signal?: AbortSignal) => {
      capturedSignal = signal
      signal?.addEventListener('abort', () => {
        const abortErr = new Error('aborted')
        abortErr.name = 'AbortError'
        pendingFetch.reject(abortErr)
      })
      return pendingFetch.promise
    })

    const wrapper = mount(StartFromDocument, {
      global: {
        plugins: [ElementPlus],
        stubs: {
          SourceStep: {
            name: 'SourceStep',
            template: '<button class="run-btn" @click="$emit(\'update:doc\', \'GET /health\'); $emit(\'update:goal\', \'100 VUs\'); $emit(\'generate\')">Run</button>',
            props: ['doc', 'goal', 'openApiUrl', 'model', 'generating', 'importing'],
            emits: ['update:doc', 'update:goal', 'update:openApiUrl', 'update:model', 'generate', 'import'],
          },
          ProgressStep: true,
          ResultStep: true,
        },
      },
    })

    await wrapper.find('.run-btn').trigger('click')
    await flushPromises()

    expect(capturedSignal).toBeDefined()
    expect(capturedSignal?.aborted).toBe(false)

    wrapper.unmount()
    await flushPromises()

    expect(capturedSignal?.aborted).toBe(true)
    expect(errSpy).not.toHaveBeenCalled()
    errSpy.mockRestore()
  })

  it('reloads Report on route.params.id change and ignores stale in-flight responses', async () => {
    const first = deferred<{ data: any }>()
    const second = deferred<{ data: any }>()
    apiMocks.getReport
      .mockReturnValueOnce(first.promise)
      .mockReturnValueOnce(second.promise)

    const wrapper = mount(Report, {
      global: {
        plugins: [ElementPlus],
        stubs: {
          'router-link': true,
          VChart: true,
          EvidencePanel: true,
          LiveRunPanel: true,
          RunQuestions: true,
          RunMemory: true,
          SaveLessonDialog: true,
        },
      },
    })

    expect(apiMocks.getReport).toHaveBeenCalledWith('exec-1')

    routeState.params.id = 'exec-2'
    await flushPromises()
    expect(apiMocks.getReport).toHaveBeenCalledWith('exec-2')

    second.resolve({ data: makeReport('exec-2', 'Plan Two') })
    await flushPromises()
    expect(wrapper.text()).toContain('Plan Two')

    // Late response from exec-1 must not overwrite exec-2
    first.resolve({ data: makeReport('exec-1', 'Plan One') })
    await flushPromises()
    expect(wrapper.text()).toContain('Plan Two')
    expect(wrapper.text()).not.toContain('Plan One')

    wrapper.unmount()
  })

  it('discards stale TrialRunDialog results when closing or switching plan mid-flight', async () => {
    const firstTrial = deferred<{ data: any }>()
    apiMocks.trialRun.mockReturnValueOnce(firstTrial.promise)

    const wrapper = mount(TrialRunDialog, {
      props: {
        modelValue: true,
        plans: [{ id: 'plan-1', name: 'Plan 1' }, { id: 'plan-2', name: 'Plan 2' }],
        initialPlanId: 'plan-1',
      },
      global: { plugins: [ElementPlus] },
      attachTo: document.body,
    })
    await flushPromises()

    const startBtn = [...document.body.querySelectorAll('.el-dialog button')]
      .find(b => b.textContent?.includes('开始试跑')) as HTMLElement
    startBtn.click()
    await flushPromises()

    // Close dialog before trialRun resolves
    await wrapper.setProps({ modelValue: false })
    await wrapper.setProps({ modelValue: true, initialPlanId: 'plan-2' })

    firstTrial.resolve({
      data: {
        status: 'passed', error: null, duration_seconds: 1.0, environment: null,
        passed: 1, failed: 0,
        samples: [{ label: 'STALE_SAMPLE', method: 'GET', url: 'http://x', code: '200', success: true, elapsed_ms: 5, failures: [] }],
      },
    })
    await flushPromises()

    expect(document.body.textContent).not.toContain('STALE_SAMPLE')
    wrapper.unmount()
  })

  it('prevents stale ToolConfirmations poll from resurrecting a decided item and tolerates missing arguments', async () => {
    vi.useFakeTimers()
    const stalePoll = deferred<{ data: any[] }>()
    apiMocks.pendingConfirmations
      .mockResolvedValueOnce({
        data: [{ id: 'c-1', tool: 'run_jmeter', details: { runs_scripts_on_this_machine: [{ kind: 'jsr223', name: 's1' }] } }],
      })
      .mockReturnValueOnce(stalePoll.promise)
    apiMocks.decideConfirmation.mockResolvedValue({ data: { ok: true } })

    const wrapper = mount(ToolConfirmations, {
      global: { plugins: [ElementPlus] },
      attachTo: document.body,
    })
    await flushPromises()
    expect(document.body.textContent).toContain('仍然运行一次')

    // Trigger next poll while user decides c-1
    vi.advanceTimersByTime(5000)
    await flushPromises()

    const allowBtn = [...document.body.querySelectorAll('.el-dialog button')]
      .find(b => b.textContent?.includes('仍然运行一次')) as HTMLElement
    allowBtn.click()
    await flushPromises()

    expect(apiMocks.decideConfirmation).toHaveBeenCalledWith('c-1', true)

    // Stale poll initiated before decide() resolves with c-1 — must be ignored
    stalePoll.resolve({
      data: [{ id: 'c-1', tool: 'run_jmeter', details: { runs_scripts_on_this_machine: [{ kind: 'jsr223', name: 's1' }] } }],
    })
    await flushPromises()

    const dialog = wrapper.findComponent({ name: 'ElDialog' })
    expect(dialog.props('modelValue')).toBe(false)
    wrapper.unmount()
  })

  it('renders CSV preview cell values by binding prop on el-table-column', async () => {
    apiMocks.previewCSV.mockResolvedValue({
      data: {
        columns: ['value', 'value'],
        rows: [['alice', 'admin']],
      },
    })

    const wrapper = mount(CsvDatasetPanel, {
      props: {
        config: {
          name: 'Users CSV',
          filePath: 'users.csv',
          variableNames: 'username,role',
          delimiter: ',',
          recycle: true,
          stopThread: false,
          shareMode: 'shareMode.all',
        } as any,
      },
      global: { plugins: [ElementPlus] },
    })

    const previewBtn = wrapper.find('button')
    await previewBtn.trigger('click')
    await flushPromises()

    expect(wrapper.text()).toContain('value')
    expect(wrapper.text()).toContain('alice')
    expect(wrapper.text()).toContain('admin')
    wrapper.unmount()
  })

  it('discards stale MemoryPanel responses when project changes mid-flight', async () => {
    const p1Overview = deferred<{ data: any }>()
    const p1Lessons = deferred<{ data: any[] }>()
    const p2Overview = deferred<{ data: any }>()
    const p2Lessons = deferred<{ data: any[] }>()

    apiMocks.getProjects.mockResolvedValue({
      data: { projects: [{ id: 'p1', name: 'Project 1' }, { id: 'p2', name: 'Project 2' }] },
    })
    apiMocks.getMemoryOverview
      .mockReturnValueOnce(p1Overview.promise)
      .mockReturnValueOnce(p2Overview.promise)
    apiMocks.getProjectLessons
      .mockReturnValueOnce(p1Lessons.promise)
      .mockReturnValueOnce(p2Lessons.promise)

    const wrapper = mount(MemoryPanel, {
      global: { plugins: [ElementPlus] },
    })
    await flushPromises()

    // Switch to p2 via ElSelect before p1 resolves
    const select = wrapper.findComponent({ name: 'ElSelect' })
    select.vm.$emit('update:modelValue', 'p2')
    select.vm.$emit('change', 'p2')
    await flushPromises()

    p2Overview.resolve({ data: { runs: 2, checkable_open: 1, needs_review: 0, recently_refuted: [], hypotheses: { untested: 1, confirmed: 0, refuted: 0 } } })
    p2Lessons.resolve({ data: [{ id: 'l2', kind: 'known_issue', title: 'P2 Lesson', content: 'Fresh', status: 'active', cited_count: 1, labels: [] }] })
    await flushPromises()
    expect(wrapper.text()).toContain('P2 Lesson')

    // Late p1 response must not overwrite p2
    p1Overview.resolve({ data: { runs: 9, checkable_open: 0, needs_review: 0, recently_refuted: [], hypotheses: { untested: 9, confirmed: 0, refuted: 0 } } })
    p1Lessons.resolve({ data: [{ id: 'l1', kind: 'known_issue', title: 'P1 Stale Lesson', content: 'Old', status: 'active', cited_count: 1, labels: [] }] })
    await flushPromises()

    expect(wrapper.text()).toContain('P2 Lesson')
    expect(wrapper.text()).not.toContain('P1 Stale Lesson')
    wrapper.unmount()
  })

  it('aborts MonitoringPanel and RequirementsPanel remove() if projectId changes during confirm', async () => {
    const confirmDeferred = deferred<string>()
    const confirmSpy = vi.spyOn(ElMessageBox, 'confirm').mockReturnValue(confirmDeferred.promise as any)
    apiMocks.getMonitoring.mockResolvedValue({ data: { prometheus_url: 'http://prom:9090', queries: [] } })
    apiMocks.getRequirements.mockResolvedValue({ data: { items: [], assumptions: [], load_profile: {} } })

    const mon = mount(MonitoringPanel, {
      props: { projectId: 'proj-a' },
      global: { plugins: [ElementPlus] },
    })
    await flushPromises()

    const monDisableBtn = mon.findAll('button').find(b => b.text().includes('停用监控'))!
    await monDisableBtn.trigger('click')
    await mon.setProps({ projectId: 'proj-b' })
    confirmDeferred.resolve('confirm')
    await flushPromises()
    expect(apiMocks.deleteMonitoring).not.toHaveBeenCalled()
    mon.unmount()

    const confirmDeferred2 = deferred<string>()
    confirmSpy.mockReturnValue(confirmDeferred2.promise as any)
    const req = mount(RequirementsPanel, {
      props: { projectId: 'proj-a' },
      global: { plugins: [ElementPlus] },
    })
    await flushPromises()

    const reqClearBtn = req.findAll('button').find(b => b.text().includes('清空需求'))!
    await reqClearBtn.trigger('click')
    await req.setProps({ projectId: 'proj-b' })
    confirmDeferred2.resolve('confirm')
    await flushPromises()
    expect(apiMocks.deleteRequirements).not.toHaveBeenCalled()
    req.unmount()

    confirmSpy.mockRestore()
  })

  it('interpolates env.selector.copySuccess in both locales and falls back cleanly on missing template keys', () => {
    const { t } = useI18n()
    expect(t('env.selector.copySuccess', { name: 'staging' })).toBe('环境"staging"已复制')
    mockAppStore.currentLang = 'en'
    expect(t('env.selector.copySuccess', { name: 'staging' })).toBe('Environment "staging" copied')
    expect(t('createPlan.template.unknown_custom.name', '') || null).toBeNull()
  })
})
