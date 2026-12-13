// @vitest-environment node
import { reactive, ref } from 'vue'
import { describe, expect, it, vi } from 'vitest'
import { usePlanTree } from '@/composables/usePlanTree'
import { useEndpointList, newEndpoint } from '@/composables/useEndpointList'

describe('usePlanTree boundary hardening', () => {
  const makeTreeHelper = (tree: any) => {
    const planId = ref('plan-1')
    const treeData = ref(tree)
    const threadGroupNode = ref(tree?.children?.[0] || null)
    const endpoints = ref(new Map<string, any>())
    const threadGroupConfig = reactive({
      numThreads: 1,
      rampTime: 1,
      loops: 1,
      duration: 0,
      delay: 0,
      scheduler: false,
      onSampleError: 'continue',
    })
    const csvDatasetConfig = reactive({
      filePath: '',
      variableNames: '',
      delimiter: ',',
      encoding: 'UTF-8',
      ignoreFirstLine: false,
      recycle: true,
    })
    const helper = usePlanTree({
      planId,
      treeData,
      threadGroupNode,
      endpoints,
      threadGroupConfig,
      csvDatasetConfig,
      t: (key: string) => key,
    })
    return { helper, endpoints, csvDatasetConfig }
  }

  it('falls back to timeout 0 when connect_timeout is a JMeter variable', () => {
    const { helper } = makeTreeHelper(null)
    const ep = helper.parseEndpoint({
      id: 'ep-1',
      testname: 'Req',
      properties: { 'HTTPSampler.connect_timeout': '${connect_timeout}' },
      children: [],
    })
    expect(ep.settings.timeout).toBe(0)
    expect(Number.isNaN(ep.settings.timeout)).toBe(false)
  })

  it('handles missing holder.children when clearing csvDatasetConfig.filePath', () => {
    const tree = {
      id: 'root',
      testclass: 'TestPlan',
      properties: {},
      children: [{ id: 'tg-1', testclass: 'ThreadGroup', properties: {} }],
    }
    const { helper, csvDatasetConfig } = makeTreeHelper(tree)
    csvDatasetConfig.variableNames = 'a,b'
    csvDatasetConfig.filePath = ''
    const built = helper.buildTreeFromEndpoints()
    expect(built.children[0].children).toEqual([])
  })

  it('initializes node.properties when patching bodyType on a sampler with undefined properties', () => {
    const sampler: any = { id: 's-1', testclass: 'HTTPSamplerProxy', testname: 'Create' }
    const tree = {
      id: 'root',
      testclass: 'TestPlan',
      properties: {},
      children: [{ id: 'tg-1', testclass: 'ThreadGroup', properties: {}, children: [sampler] }],
    }
    const { helper, endpoints } = makeTreeHelper(tree)
    const ep = helper.parseEndpoint(sampler)
    ep.bodyType = 'json'
    ep.bodyContent = '{"ok":true}'
    endpoints.value.set(ep.id, ep)
    const built = helper.buildTreeFromEndpoints()
    const patched = built.children[0].children[0]
    expect(patched.properties['HTTPSampler.postBodyRaw']).toBe(true)
    expect(patched.properties.__body_data).toBe('{"ok":true}')
  })

  it('does not throw when ResponseAssertion test_field is a non-string object with non-callable toString', () => {
    const { helper } = makeTreeHelper(null)
    const ep = helper.parseEndpoint({
      id: 'ep-assert',
      testname: 'AssertReq',
      properties: {},
      children: [{
        id: 'ra-1',
        testclass: 'ResponseAssertion',
        properties: { 'Assertion.test_field': { toString: 'x' }, 'Assertion.test_type': 2 },
      }],
    })
    expect(ep.assertions).toHaveLength(1)
    expect(ep.assertions[0].type).toBe('body_contains')
  })

  it('rejects body edits when __http_params is present and not an array', () => {
    const sampler: any = {
      id: 's-params',
      testclass: 'HTTPSamplerProxy',
      testname: 'ParamsReq',
      properties: { __http_params: { key: 'val' } },
      children: [],
    }
    const tree = {
      id: 'root',
      testclass: 'TestPlan',
      properties: {},
      children: [{ id: 'tg-1', testclass: 'ThreadGroup', properties: {}, children: [sampler] }],
    }
    const { helper, endpoints } = makeTreeHelper(tree)
    const ep = helper.parseEndpoint(sampler)
    ep.bodyType = 'json'
    ep.bodyContent = '{"a":1}'
    endpoints.value.set(ep.id, ep)
    expect(() => helper.buildTreeFromEndpoints()).toThrow('参数/表单请求体转换')
  })

  it('rejects header edits when HeaderManager.headers is present and not an array', () => {
    const sampler: any = {
      id: 's-hdr',
      testclass: 'HTTPSamplerProxy',
      testname: 'HdrReq',
      properties: {},
      children: [{
        id: 'hm-1',
        testclass: 'HeaderManager',
        properties: { 'HeaderManager.headers': { 'Header.name': 'X-Test' } },
      }],
    }
    const tree = {
      id: 'root',
      testclass: 'TestPlan',
      properties: {},
      children: [{ id: 'tg-1', testclass: 'ThreadGroup', properties: {}, children: [sampler] }],
    }
    const { helper, endpoints } = makeTreeHelper(tree)
    const ep = helper.parseEndpoint(sampler)
    ep.headers = [{ name: 'Authorization', value: 'Bearer token' }]
    endpoints.value.set(ep.id, ep)
    expect(() => helper.buildTreeFromEndpoints()).toThrow('请求头集合格式不支持')
  })
})

describe('useEndpointList reorderEndpoint bounds check', () => {
  it('ignores out-of-bounds and non-integer indices without corrupting the map', () => {
    const endpoints = ref(new Map<string, any>([
      ['a', newEndpoint('a', 'A', 'tg-1')],
      ['b', newEndpoint('b', 'B', 'tg-1')],
    ]))
    const selectedId = ref<string | null>('a')
    const notify = { success: vi.fn(), warning: vi.fn() }
    const { reorderEndpoint } = useEndpointList({
      endpoints,
      selectedId,
      t: (k: string) => k,
      L: (zh: string) => zh,
      notify,
    })

    reorderEndpoint(-1, 0)
    reorderEndpoint(0, 5)
    reorderEndpoint(1.5, 0)
    reorderEndpoint(0, 0)

    expect(Array.from(endpoints.value.keys())).toEqual(['a', 'b'])
    expect(notify.warning).not.toHaveBeenCalled()
  })
})
