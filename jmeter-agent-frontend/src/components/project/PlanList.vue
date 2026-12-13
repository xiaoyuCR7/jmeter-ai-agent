<template>
  <section class="panel">
    <div class="panel-head">
      <div>
        <h3>{{ L('测试计划', 'Test plans') }}</h3>
        <p class="hint">{{ L('新建时会按性能需求里的并发和时长预填', 'New plans are prefilled from the requirements load profile') }}</p>
      </div>
    </div>

    <el-table :data="plans" v-loading="loading" :empty-text="L('还没有测试计划', 'No test plans yet')"
      @row-click="(row: any) => openEditor(row.id)" class="clickable">
      <el-table-column :label="L('名称', 'Name')" min-width="220">
        <template #default="{ row }">
          <div class="name">{{ row.name }}</div>
          <div v-if="row.description" class="desc">{{ row.description }}</div>
        </template>
      </el-table-column>
      <el-table-column :label="L('类型', 'Type')" width="120">
        <template #default="{ row }"><el-tag size="small" type="info">{{ typeText(row.test_config?.test_type) }}</el-tag></template>
      </el-table-column>
      <el-table-column :label="L('接口数', 'Endpoints')" width="90" align="right">
        <template #default="{ row }"><span class="num">{{ row.endpoints_count || 0 }}</span></template>
      </el-table-column>
      <el-table-column :label="L('创建时间', 'Created')" width="170">
        <template #default="{ row }"><span class="num">{{ formatTime(row.created_at) }}</span></template>
      </el-table-column>
      <!-- Pinned so Run stays reachable when a narrow window makes the table scroll. -->
      <el-table-column :label="L('操作', 'Actions')" width="270" align="right" fixed="right">
        <template #default="{ row }">
          <div class="actions" @click.stop>
            <el-button size="small" type="primary" :loading="running === row.id" @click="run(row.id)">
              <el-icon><VideoPlay /></el-icon> {{ L('运行', 'Run') }}
            </el-button>
            <el-button size="small" @click="trialPlan = row.id">{{ L('试跑', 'Trial') }}</el-button>
            <el-button size="small" @click="openEditor(row.id)">{{ L('编辑', 'Edit') }}</el-button>
            <el-dropdown trigger="click" @command="(cmd: string) => command(cmd, row)">
              <el-button size="small" text><el-icon><MoreFilled /></el-icon></el-button>
              <template #dropdown>
                <el-dropdown-menu>
                  <el-dropdown-item command="capacity">{{ L('容量探索', 'Capacity search') }}</el-dropdown-item>
                  <el-dropdown-item command="download">{{ L('下载 JMX', 'Download JMX') }}</el-dropdown-item>
                  <el-dropdown-item command="delete" divided>{{ L('删除', 'Delete') }}</el-dropdown-item>
                </el-dropdown-menu>
              </template>
            </el-dropdown>
          </div>
        </template>
      </el-table-column>
    </el-table>
    <TrialRunDialog :model-value="!!trialPlan" :plans="plans" :initial-plan-id="trialPlan || undefined"
      @update:model-value="open => { if (!open) trialPlan = null }" />
    <CapacitySearchDialog :model-value="!!capacityPlan" :plan="capacityPlan"
      @update:model-value="open => { if (!open) capacityPlan = null }" />
  </section>
</template>

<script setup lang="ts">
import { onUnmounted, ref, watch } from 'vue'
import { useRouter } from 'vue-router'
import { ElMessage, ElMessageBox } from 'element-plus'
import { VideoPlay, MoreFilled } from '@element-plus/icons-vue'
import { api } from '@/api'
import TrialRunDialog from '@/components/TrialRunDialog.vue'
import CapacitySearchDialog from '@/components/CapacitySearchDialog.vue'
import { useI18n } from '@/composables/useI18n'
import { formatTime, testTypeText } from '@/utils/format'
import { retainedFilePaths } from '@/utils/retainedPaths'

const props = defineProps<{ projectId: string }>()
const emit = defineEmits<{ changed: [] }>()
const router = useRouter()
const { L, currentLang } = useI18n()
const typeText = (type?: string) => testTypeText(type, currentLang.value)

const plans = ref<any[]>([])
const loading = ref(false)
const running = ref<string | null>(null)
const trialPlan = ref<string | null>(null)
const capacityPlan = ref<any | null>(null)

function command(cmd: string, plan: any) {
  if (cmd === 'capacity') capacityPlan.value = plan
  else if (cmd === 'download') download(plan)
  else remove(plan)
}

let loadSeq = 0
let projectGen = 0
let disposed = false
onUnmounted(() => {
  disposed = true
  loadSeq += 1
  projectGen += 1
})

async function load() {
  const id = props.projectId
  const seq = ++loadSeq
  loading.value = true
  try {
    const res = await api.getProjectTestPlans(id)
    if (disposed || seq !== loadSeq || id !== props.projectId) return
    plans.value = Array.isArray(res.data) ? res.data : []
  } catch {
    if (!disposed && seq === loadSeq && id === props.projectId) plans.value = []
  } finally {
    if (!disposed && seq === loadSeq) loading.value = false
  }
}
let removing = false
let confirming = false
const downloadingIds = new Set<string>()
watch(() => props.projectId, () => {
  projectGen += 1
  plans.value = []
  running.value = null
  removing = false
  downloadingIds.clear()
  trialPlan.value = null
  capacityPlan.value = null
  load()
}, { immediate: true })

const openEditor = (planId: string) => router.push(`/projects/${encodeURIComponent(props.projectId)}/editor/${encodeURIComponent(planId)}`)

async function run(planId: string) {
  if (running.value) return
  const id = props.projectId
  const gen = projectGen
  running.value = planId
  try {
    await api.executeTest(planId)
    if (disposed || gen !== projectGen || id !== props.projectId) return
    ElMessage.success(L('已开始执行', 'Run started'))
    router.push({ path: '/executions', query: { projectId: id } })
  } catch (e: any) {
    if (!disposed && gen === projectGen && id === props.projectId) {
      ElMessage.error(e.response?.data?.detail || L('启动执行失败', 'Failed to start the run'))
    }
  } finally {
    if (!disposed && gen === projectGen && running.value === planId) running.value = null
  }
}

async function download(plan: any) {
  const planId = plan?.id
  if (!planId || downloadingIds.has(planId)) return
  const id = props.projectId
  const gen = projectGen
  downloadingIds.add(planId)
  try {
    const res = await api.downloadTestPlan(planId)
    if (disposed || gen !== projectGen || id !== props.projectId) return
    const url = URL.createObjectURL(new Blob([res.data]))
    try {
      const a = document.createElement('a')
      a.href = url
      a.download = `${plan.name || 'test_plan_' + planId}.jmx`
      a.click()
    } finally {
      setTimeout(() => URL.revokeObjectURL(url), 1000)
    }
  } catch {
    if (!disposed && gen === projectGen && id === props.projectId) {
      ElMessage.error(L('下载失败', 'Download failed'))
    }
  } finally {
    if (gen === projectGen) downloadingIds.delete(planId)
  }
}

async function remove(plan: any) {
  if (removing || confirming) return
  const id = props.projectId
  const gen = projectGen
  confirming = true
  try {
    await ElMessageBox.confirm(L(`确定删除测试计划「${plan.name}」吗？`, `Delete test plan "${plan.name}"?`),
      L('删除测试计划', 'Delete test plan'), { type: 'warning' })
  } catch { return } finally {
    confirming = false
  }
  if (disposed || gen !== projectGen || id !== props.projectId || removing) return
  removing = true
  try {
    const response = await api.deleteTestPlan(plan.id)
    if (disposed) return
    if (gen === projectGen && id === props.projectId) {
      const kept = retainedFilePaths(response.data)
      if (kept.length) {
        ElMessage.warning(L(
          `记录已删除，这些文件仍留在磁盘上：${kept.join('，')}`,
          `The record was deleted. These files were kept: ${kept.join(', ')}`,
        ))
      } else {
        ElMessage.success(L('已删除', 'Deleted'))
      }
    }
    if (id === props.projectId) {
      await load()
      if (!disposed && id === props.projectId) {
        emit('changed')
      }
    }
  } catch (e: any) {
    if (!disposed && gen === projectGen && id === props.projectId) {
      ElMessage.error(e.response?.data?.detail || L('删除失败', 'Delete failed'))
    }
  } finally {
    if (!disposed && gen === projectGen && id === props.projectId) removing = false
  }
}
</script>

<style scoped lang="scss">
.name { font-weight: 500; color: var(--app-text); }
.desc { font-size: 12px; color: var(--app-text-muted); overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.actions { display: flex; justify-content: flex-end; align-items: center; gap: 4px; }
.clickable :deep(.el-table__row) { cursor: pointer; }
</style>
