<template>
  <el-dialog :model-value="modelValue" :title="L('试跑', 'Trial run')" width="860px" top="6vh" destroy-on-close
    @update:model-value="emit('update:modelValue', $event)">
    <p class="hint">
      {{ L('用 1 个用户把计划走一遍，每个请求只发一次，在当前环境下检查接口能不能通、鉴权和变量提取对不对。不记入运行历史。',
           'One user goes through the plan once, each request sent a single time, against the active environment, to check that the requests work and that authentication and extracted variables are right. Nothing is added to the run history.') }}
    </p>
    <div class="bar">
      <el-select v-if="plans.length > 1" v-model="planId" size="default" style="width: 320px" :disabled="sessionBusy">
        <el-option v-for="plan in plans" :key="plan.id" :label="plan.name" :value="plan.id" />
      </el-select>
      <el-button type="primary" :loading="running" :disabled="busy || !planId" @click="start">
        {{ result ? L('再试跑一次', 'Run the trial again') : L('开始试跑', 'Start the trial') }}
      </el-button>
      <span v-if="running" class="muted">{{ L('压测机正在运行其它测试时会先排队', 'Waits in line while the load generator runs another test') }}</span>
      <span v-else-if="isDiagnosingCurrent" class="muted">{{ L('AI 诊断正在进行中…', 'AI diagnosis is in progress…') }}</span>
      <span v-else-if="isPlanOpPending" class="muted">{{ L('当前计划仍有操作进行中…', 'An operation is still running for this plan…') }}</span>
    </div>

    <template v-if="result">
      <el-alert v-if="result.error" type="error" :closable="false" :title="L('试跑没有完成', 'The trial did not finish')"
        :description="result.error" show-icon />
      <p v-else class="verdict" :class="result.failed ? 'bad' : 'good'">
        {{ result.failed
          ? L(`${result.failed} 个请求失败，${result.passed} 个成功`, `${result.failed} requests failed, ${result.passed} succeeded`)
          : L(`全部 ${result.passed} 个请求都成功了，可以正式运行`, `All ${result.passed} requests succeeded; the plan is ready to run`) }}
        <span class="muted">· {{ result.duration_seconds }}s{{ result.environment ? ` · ${L('环境', 'environment')} ${result.environment}` : '' }}</span>
      </p>

      <el-table v-if="result.samples?.length" :data="result.samples" size="small" max-height="320">
        <el-table-column type="expand">
          <template #default="{ row }">
            <div class="detail">
              <div class="url">{{ row.method }} {{ row.url }}</div>
              <div v-for="failure in row.failures" :key="failure" class="failure">{{ failure }}</div>
              <!-- What was sent: an unresolved ${token} or NOT_FOUND in a header is the usual cause of a 401. -->
              <template v-if="row.request_headers || row.request">
                <div class="part">{{ L('发送的请求', 'Request sent') }}</div>
                <pre>{{ [row.request_headers, row.request].filter(Boolean).join('\n\n') }}</pre>
                <div class="part">{{ L('响应', 'Response') }}{{ row.content_type ? ` · ${row.content_type}` : '' }}</div>
              </template>
              <pre>{{ row.response || L('（没有响应内容）', '(empty response)') }}{{ row.response_truncated ? '\n…' : '' }}</pre>
            </div>
          </template>
        </el-table-column>
        <el-table-column :label="L('请求', 'Request')" prop="label" min-width="240" />
        <el-table-column :label="L('状态码', 'Code')" prop="code" width="80" />
        <el-table-column :label="L('结果', 'Result')" width="90">
          <template #default="{ row }">
            <el-tag size="small" :type="row.success ? 'success' : 'danger'">{{ row.success ? L('成功', 'OK') : L('失败', 'Failed') }}</el-tag>
          </template>
        </el-table-column>
        <el-table-column :label="L('耗时', 'Time')" width="90" align="right">
          <template #default="{ row }"><span class="num">{{ row.elapsed_ms }} ms</span></template>
        </el-table-column>
        <el-table-column :label="L('说明', 'Message')" min-width="160">
          <template #default="{ row }">{{ row.failures?.[0] || row.message }}</template>
        </el-table-column>
      </el-table>

      <div v-if="result.failed" class="diagnosis">
        <el-button :loading="diagnosing || isDiagnosingCurrent" :disabled="busy" @click="diagnose">
          {{ diagnosis ? L('重新诊断', 'Diagnose again') : L('让 AI 诊断失败原因', 'Ask AI why they failed') }}
        </el-button>
        <template v-if="diagnosis">
          <div class="markdown" v-html="md.render(diagnosis.summary || '')"></div>
          <ul v-if="diagnosis.advice?.length" class="advice">
            <li v-for="item in diagnosis.advice" :key="item">{{ item }}</li>
          </ul>
          <div v-for="fix in diagnosis.fixes" :key="fix.id" class="fix">
            <div class="fix-text">
              <strong>{{ fix.sampler }}</strong>
              {{ fix.action === 'add'
                ? L(`新增提取 ${fix.variable} = ${fix.expression}`, `extract ${fix.variable} = ${fix.expression}`)
                : L(`提取 ${fix.variable}：${fix.current ?? '?'} → ${fix.expression}`, `extract ${fix.variable}: ${fix.current ?? '?'} → ${fix.expression}`) }}
              <div class="muted">{{ fix.reason }}</div>
              <div class="muted">
                {{ fix.verified
                  ? L(`试跑响应里这个路径的值：${fix.preview}`, `Value at this path in the trial response: ${fix.preview}`)
                  : L('试跑响应里找不到这个路径，只能手动核对', 'The trial response has no value at this path; check it by hand') }}
              </div>
            </div>
            <el-button v-if="fix.applicable" size="small" type="primary" :loading="applying === fix.id"
              :disabled="busy || applied.includes(fix.id)" @click="apply(fix)">
              {{ applied.includes(fix.id) ? L('已应用', 'Applied') : L('应用', 'Apply') }}
            </el-button>
          </div>
          <p v-if="applied.length" class="muted">{{ L('计划已修改，再试跑一次确认效果。', 'The plan changed; run the trial again to check.') }}</p>
          <p v-if="usageText(diagnosis.usage, currentLang)" class="muted">{{ usageText(diagnosis.usage, currentLang) }}</p>
        </template>
      </div>
    </template>
  </el-dialog>
</template>

<script setup lang="ts">
import { computed, onUnmounted, ref, watch } from 'vue'
import MarkdownIt from 'markdown-it'
import { ElMessage } from 'element-plus'
import { api, type TrialDiagnosis, type TrialFix, type TrialResult } from '@/api'
import { useI18n } from '@/composables/useI18n'
import { usageText } from '@/utils/format'

const props = defineProps<{ modelValue: boolean; plans: { id: string; name: string }[]; initialPlanId?: string }>()
const emit = defineEmits<{ 'update:modelValue': [value: boolean]; changed: [] }>()
const { L, currentLang } = useI18n()
const md = new MarkdownIt()

const planId = ref('')
const result = ref<TrialResult | null>(null)
const diagnosis = ref<TrialDiagnosis | null>(null)
const applied = ref<number[]>([])
const running = ref(false)
const diagnosing = ref(false)
const applying = ref<number | null>(null)
interface PlanSessionState {
  result: TrialResult | null
  diagnosis: TrialDiagnosis | null
  applied: number[]
}

const pendingPlanOps = ref<Record<string, number>>({})
const pendingDiagnosePlans = ref<Record<string, boolean>>({})
const planStates = new Map<string, PlanSessionState>()
const isPlanOpPending = computed(() => Boolean(planId.value && (pendingPlanOps.value[planId.value] || 0) > 0))
const isDiagnosingCurrent = computed(() => Boolean(planId.value && pendingDiagnosePlans.value[planId.value]))
const sessionBusy = computed(() => running.value || diagnosing.value || isDiagnosingCurrent.value || applying.value !== null)
const busy = computed(() => sessionBusy.value || isPlanOpPending.value)

function trackPlanOp(id: string, delta: 1 | -1) {
  const next = (pendingPlanOps.value[id] || 0) + delta
  if (next <= 0) {
    const { [id]: _removed, ...rest } = pendingPlanOps.value
    pendingPlanOps.value = rest
  } else {
    pendingPlanOps.value = { ...pendingPlanOps.value, [id]: next }
  }
}

function setPlanDiagnosing(id: string, active: boolean) {
  if (active) {
    pendingDiagnosePlans.value = { ...pendingDiagnosePlans.value, [id]: true }
  } else {
    const { [id]: _removed, ...rest } = pendingDiagnosePlans.value
    pendingDiagnosePlans.value = rest
  }
}

let sessionId = 0
let disposed = false

function resetSession(restorePlanId?: string) {
  sessionId++
  const cached = restorePlanId ? planStates.get(restorePlanId) : undefined
  result.value = cached?.result ?? null
  diagnosis.value = cached?.diagnosis ?? null
  applied.value = cached ? [...cached.applied] : []
  running.value = false
  diagnosing.value = Boolean(restorePlanId && pendingDiagnosePlans.value[restorePlanId])
  applying.value = null
}

watch(() => [props.modelValue, props.initialPlanId], () => {
  if (!props.modelValue) {
    resetSession()
    return
  }
  planId.value = props.initialPlanId || props.plans[0]?.id || ''
  resetSession(planId.value)
}, { immediate: true })
watch(planId, (nextId) => {
  if (props.modelValue) resetSession(nextId)
})
onUnmounted(() => { disposed = true; sessionId++ })

const errorText = (e: any, fallback: string) => {
  const detail = e?.response?.data?.detail
  return typeof detail === 'string' ? detail : detail?.message || fallback
}

async function start() {
  const sid = sessionId
  const id = planId.value
  if (!id || (pendingPlanOps.value[id] || 0) > 0) return
  trackPlanOp(id, 1)
  running.value = true
  diagnosis.value = null
  applied.value = []
  planStates.set(id, { result: result.value, diagnosis: null, applied: [] })
  try {
    const res = await api.trialRun(id)
    planStates.set(id, { result: res.data, diagnosis: null, applied: [] })
    if (disposed || !props.modelValue || planId.value !== id) return
    result.value = res.data
  } catch (e: any) {
    if (disposed || sid !== sessionId) return
    ElMessage.error(errorText(e, L('试跑失败', 'The trial failed')))
  } finally {
    if (!disposed) trackPlanOp(id, -1)
    if (!disposed && sid === sessionId) running.value = false
  }
}

async function diagnose() {
  const sid = sessionId
  const id = planId.value
  if (!id || busy.value) return
  trackPlanOp(id, 1)
  setPlanDiagnosing(id, true)
  diagnosing.value = true
  try {
    const res = await api.diagnoseTrial(id)
    const prev = planStates.get(id)
    planStates.set(id, { result: prev?.result ?? result.value, diagnosis: res.data, applied: [] })
    if (disposed || !props.modelValue || planId.value !== id) return
    diagnosis.value = res.data
    applied.value = []
  } catch (e: any) {
    if (disposed || (!props.modelValue && sid !== sessionId) || (props.modelValue && planId.value !== id)) return
    ElMessage.error(errorText(e, L('诊断失败', 'The diagnosis failed')))
  } finally {
    if (!disposed) {
      trackPlanOp(id, -1)
      setPlanDiagnosing(id, false)
    }
    if (!disposed && (sid === sessionId || (props.modelValue && planId.value === id))) {
      diagnosing.value = false
    }
  }
}

async function apply(fix: TrialFix) {
  const sid = sessionId
  const id = planId.value
  if (!id || (pendingPlanOps.value[id] || 0) > 0) return
  trackPlanOp(id, 1)
  applying.value = fix.id
  try {
    await api.applyTrialFix(id, fix.id)
    const prev = planStates.get(id)
    if (prev && !prev.applied.includes(fix.id)) {
      prev.applied = [...prev.applied, fix.id]
    }
    if (!disposed) emit('changed')
    if (disposed || !props.modelValue || planId.value !== id) return
    if (!applied.value.includes(fix.id)) applied.value.push(fix.id)
  } catch (e: any) {
    if (disposed || sid !== sessionId) return
    ElMessage.error(errorText(e, L('应用失败', 'Could not apply it')))
  } finally {
    if (!disposed) trackPlanOp(id, -1)
    if (!disposed && sid === sessionId) applying.value = null
  }
}
</script>

<style scoped lang="scss">
.hint { margin: 0 0 12px; color: var(--app-text-secondary); font-size: 13px; }
.bar { display: flex; align-items: center; gap: 12px; margin-bottom: 12px; flex-wrap: wrap; }
.muted { color: var(--app-text-muted); font-size: 12px; }
.verdict { margin: 4px 0 8px; font-weight: 500; &.good { color: var(--el-color-success); } &.bad { color: var(--el-color-danger); } }
.detail {
  padding: 4px 16px;
  .url { font-family: var(--app-font-mono, monospace); font-size: 12px; word-break: break-all; }
  .failure { color: var(--el-color-danger); font-size: 12px; margin-top: 4px; }
  .part { margin-top: 8px; font-size: 12px; color: var(--app-text-muted); }
  pre { margin: 8px 0 0; max-height: 220px; overflow: auto; white-space: pre-wrap; word-break: break-all;
        font-size: 12px; background: var(--app-surface-muted, var(--el-fill-color-light)); padding: 8px; border-radius: 4px; }
}
.diagnosis {
  margin-top: 16px; border-top: 1px solid var(--app-border); padding-top: 12px;
  .markdown { margin-top: 12px; font-size: 13px; color: var(--app-text-secondary); }
  .advice { margin: 8px 0; padding-left: 20px; font-size: 13px; }
}
.fix {
  display: flex; justify-content: space-between; align-items: flex-start; gap: 12px;
  padding: 8px 0; border-top: 1px dashed var(--app-border); font-size: 13px;
  .fix-text { min-width: 0; word-break: break-all; }
}
.num { font-variant-numeric: tabular-nums; }
</style>
