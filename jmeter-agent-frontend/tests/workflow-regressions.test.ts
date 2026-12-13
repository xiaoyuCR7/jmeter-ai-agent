// @vitest-environment node
import { readFileSync } from 'node:fs'
import { runInNewContext } from 'node:vm'
import ts from 'typescript'
import { describe, expect, it, vi } from 'vitest'

// Execute the actual setup functions without loading the unrelated visual editor.
// This catches their async control-flow bugs, not browser rendering or layout.
function setupFunctions(view: string, names: string[], context: Record<string, any>) {
  const file = readFileSync(new URL(`../src/views/${view}.vue`, import.meta.url), 'utf8')
  const script = file.match(/<script setup lang="ts">([\s\S]*?)<\/script>/)![1]
  const ast = ts.createSourceFile('setup.ts', script, ts.ScriptTarget.Latest, true)
  const source = ast.statements.filter(node =>
    (ts.isFunctionDeclaration(node) && node.name && names.includes(node.name.text)) ||
    (ts.isVariableStatement(node) && node.declarationList.declarations.some(d =>
      ts.isIdentifier(d.name) && names.includes(d.name.text)))
  ).map(node => node.getText(ast)).join('\n')
  const js = ts.transpileModule(source, { compilerOptions: { target: ts.ScriptTarget.ES2022 } }).outputText
  return runInNewContext(`${js}\n({${names.join(',')}})`, context)
}

const ref = (value: any) => ({ value })

describe('save before run', () => {
  it.each([true, false])('only executes after a successful save: %s', async saved => {
    const api = { saveTestPlanTree: vi.fn(), executeTest: vi.fn().mockResolvedValue({}) }
    if (saved) api.saveTestPlanTree.mockResolvedValue({})
    else api.saveTestPlanTree.mockRejectedValue(new Error('save failed'))
    const context = { api, saving: ref(false), running: ref(false), planId: ref('plan'), loadedPlanId: ref('plan'),
      planName: ref('name'), treeData: ref(null), buildTreeFromEndpoints: () => ({ children: [] }),
      ElMessage: { success: vi.fn(), error: vi.fn() }, t: (key: string) => key,
      router: { push: vi.fn() } }
    const { handleRun } = setupFunctions(
      'TestCaseEditor',
      ['disposed', 'planLoadSeq', 'saveSeq', 'runSeq', 'handleSave', 'handleRun'],
      context,
    )
    await handleRun()
    expect(api.executeTest).toHaveBeenCalledTimes(saved ? 1 : 0)
    expect(context.running.value).toBe(false)
  })

  it('ignores stale save completion after switching to another plan', async () => {
    let resolveSave!: () => void
    const api = {
      saveTestPlanTree: vi.fn(() => new Promise<void>(resolve => { resolveSave = resolve })),
      executeTest: vi.fn(),
    }
    const planATree = { id: 'tree-a', children: [] }
    const planBTree = { id: 'tree-b', children: [] }
    const context: Record<string, any> = {
      api,
      saving: ref(false),
      running: ref(false),
      planId: ref('plan-a'),
      loadedPlanId: ref('plan-a'),
      planName: ref('Plan A'),
      treeData: ref(planATree),
      buildTreeFromEndpoints: () => planATree,
      ElMessage: { success: vi.fn(), error: vi.fn() },
      t: (key: string) => key,
      router: { push: vi.fn() },
      disposed: false,
      planLoadSeq: 1,
      saveSeq: 0,
    }
    const { handleSave } = setupFunctions('TestCaseEditor', ['handleSave'], context)
    const pendingSave = handleSave()
    expect(api.saveTestPlanTree).toHaveBeenCalledWith('plan-a', { tree: planATree })

    // Simulate route reload to plan B while plan A save is still in flight
    context.planId.value = 'plan-b'
    context.loadedPlanId.value = null
    context.planLoadSeq += 1
    context.saveSeq += 1
    context.saving.value = false

    // Saving is blocked while plan B is still loading (loadedPlanId !== planId)
    await expect(handleSave()).resolves.toBe(false)
    expect(api.saveTestPlanTree).toHaveBeenCalledTimes(1)

    // Now plan B finishes loading
    context.treeData.value = planBTree
    context.loadedPlanId.value = 'plan-b'

    resolveSave()
    await expect(pendingSave).resolves.toBe(false)
    expect(context.treeData.value).toBe(planBTree)
    expect(context.ElMessage.success).not.toHaveBeenCalled()
    expect(context.saving.value).toBe(false)
  })
})

describe('workflow SSE', () => {
  const terminal = 'data: {"step":"complete","progress":100,"project_id":"p1"}\r\n\r\n'
  it.each([[terminal], [terminal.slice(0, 17), terminal.slice(17)], [terminal.trimEnd()]])(
    'retains the terminal event across chunk boundaries %#', async (...chunks) => {
      const bytes = (chunks as string[]).map(c => new TextEncoder().encode(c))
      const read = vi.fn().mockImplementation(async () => bytes.length
        ? { done: false, value: bytes.shift() } : { done: true })
      const context = workflowContext({ ok: true, body: { getReader: () => ({ read }) } })
      await setupFunctions('StartFromDocument', ['startWorkflow'], context).startWorkflow()
      expect(context.workflowResult.value?.project_id).toBe('p1')
      expect(context.workflowRunning.value).toBe(false)
      expect(context.ElMessage.error).not.toHaveBeenCalled()
    })

  it('reports incomplete EOF rather than staying running', async () => {
    const context = workflowContext({ ok: true, body: { getReader: () => ({ read: async () => ({ done: true }) }) } })
    await setupFunctions('StartFromDocument', ['startWorkflow'], context).startWorkflow()
    expect(context.workflowRunning.value).toBe(false)
    expect(context.workflowResult.value).toBe(null)
    expect(context.ElMessage.error).toHaveBeenCalledOnce()
  })

  it('rejects an HTTP error before consuming its body', async () => {
    const getReader = vi.fn()
    const context = workflowContext({ ok: false, status: 401, body: { getReader } })
    await setupFunctions('StartFromDocument', ['startWorkflow'], context).startWorkflow()
    expect(getReader).not.toHaveBeenCalled()
    expect(context.ElMessage.error).toHaveBeenCalledOnce()
  })
})

describe('openapi import result', () => {
  function outcome(data: Record<string, unknown>, lang: 'en' | 'zh') {
    const context = {
      workflowResult: ref(null), importResult: ref(data),
      L: (zh: string, en: string) => lang === 'zh' ? zh : en, computed: (getter: () => unknown) => ({ get value() { return getter() } }),
    }
    return setupFunctions('StartFromDocument', ['result'], context).result.value
  }

  it('counts operations written into the plan and keeps skip and placeholder warnings', () => {
    const warnings = [
      'Skipped POST /login: password has no example/default; a credential was not invented',
      'GET /users: parameter id has no example/default; using placeholder \'sample\'',
    ]
    const data = { success: true, project_id: 'p1', project_name: 'Petstore', endpoints_found: 19, endpoints_built: 9, warnings }
    const en = outcome(data, 'en')
    const zh = outcome(data, 'zh')
    expect(en.title).toBe('Partial import')
    expect(zh.title).toBe('部分导入')
    expect(en.detail).toContain('Wrote 9 of 19')
    expect(en.detail).toContain('skipped 10')
    expect(en.detail).not.toBe('Project "Petstore", 19 endpoints')
    expect(zh.detail).toContain('19')
    expect(zh.detail).toContain('9')
    expect(zh.detail).toContain('10')
    expect(en.warnings).toEqual(warnings)
    expect(zh.warnings).toEqual(warnings)
  })

  it('says every parsed operation was written only when none were skipped', () => {
    const en = outcome({ success: true, project_id: 'p1', project_name: 'Clock', endpoints_found: 2, endpoints_built: 2, warnings: [] }, 'en')
    expect(en.title).toBe('Import complete')
    expect(en.detail).toContain('Wrote 2 of 2')
    expect(en.detail).toContain('skipped 0')
  })
})

function workflowContext(response: any) {
  return { api: { runAIWorkflowStream: vi.fn().mockResolvedValue(response) },
    workflowApiDoc: ref('api doc'), workflowRequirements: ref('test'), selectedModel: ref(''),
    workflowRunning: ref(false), workflowLoading: ref(false), workflowSteps: ref([]), workflowResult: ref(null),
    importing: ref(false), importResult: ref(null), importSeq: 0,
    ElMessage: { error: vi.fn(), warning: vi.fn() }, TextDecoder, AbortController, workflowAbort: null, workflowRunId: 0, t: (key: string) => key }
}

it('does not start resource polling after unmount while model lookup is pending', async () => {
  const file = readFileSync(new URL('../src/views/Layout.vue', import.meta.url), 'utf8')
  const script = file.match(/<script setup lang="ts">([\s\S]*?)<\/script>/)![1]
  const ast = ts.createSourceFile('setup.ts', script, ts.ScriptTarget.Latest, true)
  const source = ast.statements.filter(node => !ts.isImportDeclaration(node)).map(node => node.getText(ast)).join('\n')
  const js = ts.transpileModule(source, { compilerOptions: { target: ts.ScriptTarget.ES2022 } }).outputText
  let mounted!: () => Promise<void>, unmounted = () => {}, resolve!: () => void
  const api = { getModels: () => new Promise<void>(r => { resolve = r }), checkResources: vi.fn() }
  const setInterval = vi.fn()
  runInNewContext(js, { ref, computed: (fn: any) => fn, Folder: {}, VideoPlay: {}, Setting: {}, useRoute: () => ({}), useRouter: () => ({}),
    useI18n: () => ({ t: (s: string) => s }), api, setInterval, clearInterval: vi.fn(),
    onMounted: (fn: any) => { mounted = fn }, onUnmounted: (fn: any) => { unmounted = fn } })
  const pending = mounted()
  unmounted()
  resolve()
  await pending
  expect(setInterval).not.toHaveBeenCalled()
  expect(api.checkResources).not.toHaveBeenCalled()
})
