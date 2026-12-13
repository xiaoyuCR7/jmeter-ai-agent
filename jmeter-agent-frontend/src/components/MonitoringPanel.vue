<template>
  <el-card shadow="never" class="monitoring-panel">
    <template #header>
      <div class="block-header">
        <span>{{ L('服务端监控（Prometheus）', 'Server monitoring (Prometheus)') }}
          <el-tag v-if="dirty" type="warning" size="small" class="dirty">{{ L('未保存', 'Unsaved') }}</el-tag>
        </span>
        <span class="hint">{{ L('压测结束后自动按测试时间窗采集，作为 AI 根因分析的证据', 'Collected for each run window after the test, as evidence for AI root-cause analysis') }}</span>
      </div>
    </template>

    <el-form label-position="top">
      <el-form-item :label="L('Prometheus 地址', 'Prometheus URL')">
        <el-input v-model="draft.prometheus_url" placeholder="http://192.168.1.10:9090" />
      </el-form-item>
    </el-form>

    <div class="presets">
      <span class="hint">{{ L('添加常用指标：', 'Add common metrics:') }}</span>
      <el-button v-for="(label, key) in presetLabels" :key="key" size="small" @click="addPreset(key)">{{ label }}</el-button>
    </div>

    <el-table :data="draft.queries" size="small" :empty-text="L('还没有指标，点上方按钮添加常用指标', 'No metrics yet; add a preset above')">
      <el-table-column :label="L('名称', 'Name')" width="150">
        <template #default="{ row }"><el-input v-model="row.name" size="small" /></template>
      </el-table-column>
      <el-table-column label="PromQL" min-width="320">
        <template #default="{ row }"><el-input v-model="row.promql" size="small" class="mono" /></template>
      </el-table-column>
      <el-table-column :label="L('单位', 'Unit')" width="80">
        <template #default="{ row }"><el-input v-model="row.unit" size="small" /></template>
      </el-table-column>
      <el-table-column :label="L('饱和阈值', 'Saturation')" width="110">
        <template #default="{ row }"><el-input-number v-model="row.saturation" size="small" :controls="false" class="num" /></template>
      </el-table-column>
      <el-table-column :label="L('检测', 'Check')" width="110">
        <template #default="{ $index }">
          <template v-if="testResults[$index]">
            <el-tooltip v-if="testResults[$index].error" :content="testResults[$index].error!">
              <el-tag type="danger" size="small">{{ L('失败', 'Error') }}</el-tag>
            </el-tooltip>
            <el-tag v-else :type="testResults[$index].series ? 'success' : 'warning'" size="small">
              {{ testResults[$index].series ? L(`${testResults[$index].series} 条序列`, `${testResults[$index].series} series`) : L('无数据', 'No data') }}
            </el-tag>
          </template>
        </template>
      </el-table-column>
      <el-table-column width="50">
        <template #default="{ $index }">
          <el-button text type="danger" size="small" @click="draft.queries.splice($index, 1); probe = null"><el-icon><Delete /></el-icon></el-button>
        </template>
      </el-table-column>
    </el-table>
    <el-button text type="primary" class="add" @click="draft.queries.push({ name: '', promql: '', unit: '', saturation: null })">
      <el-icon><Plus /></el-icon> {{ L('自定义指标', 'Custom metric') }}
    </el-button>

    <el-alert v-if="probe" class="probe" :closable="false" show-icon
      :type="!probe.reachable ? 'error' : probeIssues ? 'warning' : 'success'"
      :title="!probe.reachable ? L('连不上 Prometheus', 'Cannot reach Prometheus')
        : L(`已连接 Prometheus ${probe.version || ''}`, `Connected to Prometheus ${probe.version || ''}`)"
      :description="!probe.reachable ? `${probe.error}。${L('检查地址和端口，并确认本机能访问它。', 'Check the address and port, and that this machine can reach it.')}`
        : probeIssues ? L(`${probeIssues} 个指标失败或最近 5 分钟没有数据：查询失败看 PromQL 语法；无数据一般是标签不对或没装对应的 exporter。`,
          `${probeIssues} metrics failed or had no data in the last 5 minutes. A failure means bad PromQL; no data usually means wrong labels or a missing exporter.`) : ''" />

    <div class="actions">
      <el-button :loading="testing" :disabled="!canTest" @click="test">{{ L('测试连接', 'Test connection') }}</el-button>
      <el-button type="primary" :loading="saving" :disabled="!dirty || !canSubmit" @click="save">{{ L('保存', 'Save') }}</el-button>
      <el-button v-if="hasSaved" type="danger" text @click="remove">{{ L('停用监控', 'Disable monitoring') }}</el-button>
    </div>
  </el-card>
</template>

<script lang="ts">
const saveChains = new Map<string, Promise<void>>()
</script>

<script setup lang="ts">
import { computed, onUnmounted, ref, watch } from 'vue'
import { ElMessage, ElMessageBox } from 'element-plus'
import { Delete, Plus } from '@element-plus/icons-vue'
import { api, type MetricQuery, type MonitoringConfig, type MonitoringTestResult } from '@/api'
import { useI18n } from '@/composables/useI18n'

const props = defineProps<{ projectId: string }>()
const { L } = useI18n()

const presetLabels = computed(() => ({ node: L('主机 (node_exporter)', 'Host (node_exporter)'), jvm: 'JVM / HikariCP', mysql: 'MySQL' }))
const presets = ref<Record<string, MetricQuery[]>>({})
const empty = (): MonitoringConfig => ({ prometheus_url: '', queries: [] })
const draft = ref<MonitoringConfig>(empty())
const savedJson = ref(JSON.stringify(empty()))
const hasSaved = ref(false)
const dirty = computed(() => JSON.stringify(draft.value) !== savedJson.value)
const canSubmit = computed(() => /^https?:\/\/.+/.test(draft.value.prometheus_url.trim())
  && draft.value.queries.length > 0 && draft.value.queries.every(q => q.name.trim() && q.promql.trim()))
const canTest = computed(() => /^https?:\/\/.+/.test(draft.value.prometheus_url.trim()))
const testing = ref(false)
const saving = ref(false)
const probe = ref<MonitoringTestResult | null>(null)
const testResults = computed(() => probe.value?.queries || [])
const probeIssues = computed(() => testResults.value.filter(r => r.error || !r.series).length)

let disposed = false
let loadSeq = 0
let projectGen = 0
let testSeq = 0
let saveToken = 0
let removeToken = 0
let removing = false
let loadedProjectId: string | null = null
onUnmounted(() => { disposed = true; loadSeq++; projectGen++; testSeq++; saveToken++; removeToken++ })

function normalizeConfig(data: Partial<MonitoringConfig> | null | undefined): MonitoringConfig {
  return {
    ...empty(),
    ...(data || {}),
    prometheus_url: typeof data?.prometheus_url === 'string' ? data.prometheus_url : '',
    queries: Array.isArray(data?.queries) ? data.queries : [],
  }
}

async function load(waitForPending = true) {
  const id = props.projectId
  const seq = ++loadSeq
  try {
    if (waitForPending) {
      while (saveChains.has(id)) {
        await saveChains.get(id)
        if (disposed || seq !== loadSeq || id !== props.projectId) return
      }
    }
    const res = await api.getMonitoring(id)
    if (disposed || seq !== loadSeq || id !== props.projectId) return
    draft.value = normalizeConfig(res.data)
    hasSaved.value = !!res.data
    savedJson.value = JSON.stringify(draft.value)
    loadedProjectId = id
    probe.value = null
  } catch {
    if (disposed || seq !== loadSeq || id !== props.projectId) return
    ElMessage.error(L('读取监控配置失败', 'Failed to load monitoring settings'))
  }
}

watch(() => props.projectId, () => {
  projectGen++
  testSeq++
  saveToken++
  removeToken++
  loadedProjectId = null
  draft.value = empty()
  savedJson.value = JSON.stringify(draft.value)
  hasSaved.value = false
  probe.value = null
  testing.value = false
  saving.value = false
  removing = false
  load()
}, { immediate: true })
api.getMonitoringPresets().then(res => { if (!disposed) presets.value = res.data && typeof res.data === 'object' ? res.data : {} }).catch(() => {})

function addPreset(key: string) {
  const existing = new Set(draft.value.queries.map(q => q.promql))
  const list = Array.isArray(presets.value?.[key]) ? presets.value[key] : []
  const added = list.filter(q => !existing.has(q.promql))
  draft.value.queries.push(...added.map(q => ({ ...q })))
  probe.value = null
}

async function test() {
  const id = props.projectId
  if (testing.value || loadedProjectId !== id) return
  const seq = ++testSeq
  testing.value = true
  try {
    const res = await api.testMonitoring(id, draft.value)
    if (disposed || seq !== testSeq || id !== props.projectId) return
    probe.value = res.data
  } catch (e: any) {
    if (disposed || seq !== testSeq || id !== props.projectId) return
    ElMessage.error(e.response?.data?.detail?.[0]?.msg || e.response?.data?.detail || L('测试失败', 'Test failed'))
  } finally {
    if (!disposed && seq === testSeq) testing.value = false
  }
}

async function save() {
  const id = props.projectId
  if (saving.value || loadedProjectId !== id) return
  const gen = projectGen
  const token = ++saveToken
  const isCurrent = () => !disposed && gen === projectGen && id === props.projectId && token === saveToken
  const payload: MonitoringConfig = {
    ...draft.value,
    prometheus_url: draft.value.prometheus_url,
    queries: draft.value.queries.map(q => ({ ...q })),
  }
  saving.value = true
  const prev = saveChains.get(id) || Promise.resolve()
  const run = prev.then(async () => {
    try {
      const res = await api.saveMonitoring(id, payload)
      if (isCurrent()) {
        draft.value = normalizeConfig(res.data)
        savedJson.value = JSON.stringify(draft.value)
        hasSaved.value = true
        ElMessage.success(L('已保存，之后的报告会附带服务端指标', 'Saved. Reports will now include server metrics.'))
      } else if (!disposed && id === props.projectId && !dirty.value) {
        load()
      }
    } catch (e: any) {
      if (!isCurrent()) return
      ElMessage.error(e.response?.data?.detail?.[0]?.msg || e.response?.data?.detail || L('保存失败', 'Save failed'))
    } finally {
      if (isCurrent()) saving.value = false
    }
  })
  const settled = run.catch(() => {})
  saveChains.set(id, settled)
  settled.finally(() => {
    if (saveChains.get(id) === settled) saveChains.delete(id)
  })
  await run
}

async function remove() {
  const id = props.projectId
  if (removing || loadedProjectId !== id) return
  const gen = projectGen
  const token = ++removeToken
  const isCurrent = () => !disposed && gen === projectGen && id === props.projectId && token === removeToken
  removing = true
  try {
    try {
      await ElMessageBox.confirm(L('停用后报告将不再采集服务端指标，确定吗？', 'Reports will stop collecting server metrics. Continue?'),
        L('停用监控', 'Disable monitoring'), { type: 'warning' })
    } catch { return }
    if (!isCurrent()) return
    const prev = saveChains.get(id) || Promise.resolve()
    const run = prev.then(async () => {
      await api.deleteMonitoring(id)
      if (isCurrent() || (!disposed && id === props.projectId && !dirty.value)) {
        await load(false)
      }
    })
    const settled = run.then(() => {}, () => {})
    saveChains.set(id, settled)
    settled.finally(() => {
      if (saveChains.get(id) === settled) saveChains.delete(id)
    })
    try {
      await run
    } catch (e: any) {
      if (!isCurrent()) return
      ElMessage.error(e.response?.data?.detail?.[0]?.msg || e.response?.data?.detail || L('停用失败', 'Failed to disable monitoring'))
    }
  } finally {
    if (isCurrent()) removing = false
  }
}
</script>

<style scoped lang="scss">
.block-header { display: flex; justify-content: space-between; align-items: center; gap: 12px; flex-wrap: wrap; }
.hint { color: var(--app-text-muted); font-size: 12px; }
.dirty { margin-left: 8px; }
.presets { display: flex; align-items: center; gap: 8px; flex-wrap: wrap; margin-bottom: 12px; }
.mono :deep(input) { font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace; font-size: 12px; }
.num { width: 100%; }
.add { margin-top: 8px; }
.probe { margin-top: 16px; }
.actions { margin-top: 16px; display: flex; gap: 8px; flex-wrap: wrap; }
</style>
