<template>
  <div class="project-settings">
    <el-tabs v-model="activeSettingsTab" tab-position="left" class="settings-tabs">
      <!-- Basic Info Tab -->
      <el-tab-pane :label="t('projectSettings.tab.basic')" name="info">
        <el-card shadow="never" class="info-card">
          <el-form :model="projectForm" label-position="top" style="max-width: 560px">
            <el-form-item :label="t('projectSettings.form.name')" required>
              <el-input v-model="projectForm.name" :placeholder="t('projectSettings.form.namePlaceholder')" />
            </el-form-item>
            <el-form-item :label="t('projectSettings.form.description')">
              <el-input v-model="projectForm.description" type="textarea" :rows="3" :placeholder="t('projectSettings.form.descriptionPlaceholder')" />
            </el-form-item>
            <el-form-item>
              <el-button type="primary" @click="saveProjectInfo" :loading="savingInfo">
                {{ t('projectSettings.form.save') }}
              </el-button>
            </el-form-item>
          </el-form>
        </el-card>
        <el-card shadow="never" class="info-card danger-zone">
          <div class="danger-row">
            <div>
              <div class="danger-title">{{ localText('删除项目', 'Delete project') }}</div>
              <div class="danger-hint">{{ localText('同时删除项目下的测试计划、执行记录和报告、需求、基线、监控配置，以及它积累的经验和假设，无法恢复。', 'Also deletes its test plans, runs and reports, requirements, baselines, monitoring settings, and the lessons and hypotheses it gathered. This cannot be undone.') }}</div>
            </div>
            <el-button type="danger" plain @click="deleteProject">{{ localText('删除项目', 'Delete project') }}</el-button>
          </div>
        </el-card>
      </el-tab-pane>

      <!-- Environments Tab -->
      <el-tab-pane :label="t('projectSettings.tab.environments')" name="environments">
        <div class="env-header">
          <div class="env-header-left">
            <span class="env-count">{{ t('projectSettings.env.count', { count: environments.length }) }}</span>
          </div>
          <el-button type="primary" size="small" @click="showAddEnvDialog">
            <el-icon><Plus /></el-icon> {{ t('projectSettings.env.add') }}
          </el-button>
        </div>

        <div v-if="environments.length === 0" class="env-empty">
          <el-empty :description="t('projectSettings.env.empty')" :image-size="60">
            <el-button type="primary" @click="showAddEnvDialog">{{ t('projectSettings.env.createFirst') }}</el-button>
          </el-empty>
        </div>

        <div v-else class="env-cards">
          <el-card
            v-for="env in environments"
            :key="env.id"
            :class="['env-card', { active: activeEnvId === env.id }]"
            shadow="never"
          >
            <template #header>
              <div class="env-card-header">
                <div class="env-card-title">
                  <el-icon v-if="activeEnvId === env.id" color="var(--app-primary)" size="16">
                    <CircleCheckFilled />
                  </el-icon>
                  <span>{{ env.name }}</span>
                  <el-tag v-if="activeEnvId === env.id" size="small" type="success">{{ t('projectSettings.env.active') }}</el-tag>
                  <el-tag v-if="env.kind === 'production'" size="small" type="danger">{{ kindLabel('production') }}</el-tag>
                </div>
                <div class="env-card-actions">
                  <el-button
                    v-if="activeEnvId !== env.id"
                    size="small"
                    text
                    type="primary"
                   
                    @click="setActive(env.id)"
                  >
                    {{ t('projectSettings.env.setActive') }}
                  </el-button>
                  <el-button size="small" text @click="editEnv(env)">
                    <el-icon><Edit /></el-icon>
                  </el-button>
                  <el-button size="small" text @click="duplicateEnv(env)">
                    <el-icon><CopyDocument /></el-icon>
                  </el-button>
                  <el-button size="small" text type="danger" @click="deleteEnv(env)" :disabled="environments.length <= 1">
                    <el-icon><Delete /></el-icon>
                  </el-button>
                </div>
              </div>
            </template>

            <el-form label-position="top" size="small" class="env-form">
              <el-form-item label="Base URL" class="wide">
                <el-input v-model="env.base_url" placeholder="https://api.example.com" @change="updateEnv(env)" />
              </el-form-item>
              <el-form-item :label="localText('环境类型', 'Kind')">
                <el-select v-model="env.kind" @change="updateEnv(env)">
                  <el-option v-for="kind in envKinds" :key="kind.value" :label="kind.label" :value="kind.value" />
                </el-select>
              </el-form-item>
              <el-form-item :label="localText('最大线程数', 'Thread cap')">
                <el-input-number v-model="env.max_threads" :min="1" :max="100000" :step="10" controls-position="right"
                  :placeholder="localText('不限制', 'No cap')" @change="updateEnv(env)" />
              </el-form-item>
              <el-form-item :label="localText('Prometheus 地址（可选）', 'Prometheus URL (optional)')" class="wide">
                <el-input v-model="env.prometheus_url" clearable placeholder="http://prometheus:9090"
                  @change="updateEnv(env)" />
              </el-form-item>
            </el-form>
            <p class="env-hint">
              {{ env.kind === 'production'
                ? localText('生产环境：每次运行前都会请你确认。', 'Production: every run asks you first.')
                : '' }}
              {{ localText('运行时请求发往这里的地址；下面的请求头和变量会覆盖计划里同名的。不填 Prometheus 地址时用项目的监控配置。',
                           'Runs send requests to this address; the headers and variables below replace ones of the same name in the plan. Without a Prometheus URL the project monitoring is used.') }}
            </p>

            <el-divider>{{ t('projectSettings.env.variables') }}</el-divider>
            <div class="env-table-wrapper">
              <el-table :data="env.varRows || []" border size="small">
                <el-table-column :label="t('projectSettings.env.varName')" min-width="150">
                  <template #default="{ row }">
                    <el-input v-model="row.key" size="small" :placeholder="t('projectSettings.env.varNamePlaceholder')" @change="applyEnvVars(env)" />
                  </template>
                </el-table-column>
                <el-table-column :label="t('projectSettings.env.varValue')" min-width="200">
                  <template #default="{ row }">
                    <el-input v-model="row.value" size="small" :type="row.secret ? 'password' : 'text'"
                      :placeholder="t('projectSettings.env.varValuePlaceholder')" @change="applyEnvVars(env)" />
                  </template>
                </el-table-column>
                <el-table-column :label="localText('敏感', 'Secret')" width="64" align="center">
                  <template #default="{ row }">
                    <el-checkbox v-model="row.secret" :aria-label="localText('敏感值', 'Secret value')" @change="applyEnvVars(env)" />
                  </template>
                </el-table-column>
                <el-table-column width="60">
                  <template #default="{ $index }">
                    <el-button text size="small" type="danger" @click="removeEnvVar(env, $index)">
                      <el-icon><Delete /></el-icon>
                    </el-button>
                  </template>
                </el-table-column>
              </el-table>
            </div>
            <el-button text size="small" type="primary" @click="addEnvVar(env)" style="margin-top: 6px">
              <el-icon><Plus /></el-icon> {{ t('projectSettings.env.addVar') }}
            </el-button>

            <el-divider>{{ t('projectSettings.env.headers') }}</el-divider>
            <div class="env-table-wrapper">
              <el-table :data="env.headerRows || []" border size="small">
                <el-table-column :label="t('projectSettings.env.headerName')" min-width="150">
                  <template #default="{ row }">
                    <el-input v-model="row.key" size="small" :placeholder="t('projectSettings.env.headerNamePlaceholder')" @change="applyEnvHeaders(env)" />
                  </template>
                </el-table-column>
                <el-table-column :label="t('projectSettings.env.headerValue')" min-width="200">
                  <template #default="{ row }">
                    <el-input v-model="row.value" size="small" :type="row.secret ? 'password' : 'text'"
                      :placeholder="t('projectSettings.env.headerValuePlaceholder')" @change="applyEnvHeaders(env)" />
                  </template>
                </el-table-column>
                <el-table-column :label="localText('敏感', 'Secret')" width="64" align="center">
                  <template #default="{ row }">
                    <el-checkbox v-model="row.secret" :aria-label="localText('敏感值', 'Secret value')" @change="applyEnvHeaders(env)" />
                  </template>
                </el-table-column>
                <el-table-column width="60">
                  <template #default="{ $index }">
                    <el-button text size="small" type="danger" @click="removeEnvHeader(env, $index)">
                      <el-icon><Delete /></el-icon>
                    </el-button>
                  </template>
                </el-table-column>
              </el-table>
            </div>
            <el-button text size="small" type="primary" @click="addEnvHeader(env)" style="margin-top: 6px">
              <el-icon><Plus /></el-icon> {{ t('projectSettings.env.addHeader') }}
            </el-button>
          </el-card>
        </div>
      </el-tab-pane>

      <el-tab-pane :label="localText('服务端监控', 'Server monitoring')" name="monitoring" lazy>
        <MonitoringPanel :project-id="projectId" />
      </el-tab-pane>
    </el-tabs>

    <!-- Add/Edit Environment Dialog -->
    <el-dialog
      v-model="envDialogVisible"
      :title="editingEnvId ? t('projectSettings.env.edit') : t('projectSettings.env.add')"
      width="480px"
      style="max-width: calc(100vw - 32px);"
      destroy-on-close
    >
      <el-form :model="envDialogForm" label-position="top">
        <el-form-item :label="t('projectSettings.env.name')" required>
          <el-input v-model="envDialogForm.name" :placeholder="t('projectSettings.env.namePlaceholder')" />
        </el-form-item>
        <el-form-item label="Base URL">
          <el-input v-model="envDialogForm.base_url" placeholder="https://api.example.com" />
        </el-form-item>
        <el-form-item :label="localText('环境类型', 'Kind')">
          <el-select v-model="envDialogForm.kind" style="width: 100%">
            <el-option v-for="kind in envKinds" :key="kind.value" :label="kind.label" :value="kind.value" />
          </el-select>
        </el-form-item>
      </el-form>
      <template #footer>
        <el-button @click="envDialogVisible = false">{{ t('projectSettings.cancel') }}</el-button>
        <el-button type="primary" @click="submitEnvDialog" :loading="savingEnv">
          {{ editingEnvId ? t('projectSettings.save') : t('projectSettings.create') }}
        </el-button>
      </template>
    </el-dialog>
  </div>
</template>

<script lang="ts">
const projectInfoSaves = new Map<string, Promise<void>>()
const projectInfoSaveGen = new Map<string, number>()
// Auto-saves and edit dialog updates send environment records, so serialize per project+env.
const envSaves = new Map<string, Promise<void>>()
const envSaveGen = new Map<string, number>()
</script>

<script setup lang="ts">
import { ref, reactive, watch, computed, onUnmounted } from 'vue'
import { useRoute } from 'vue-router'
import { ElMessage, ElMessageBox } from 'element-plus'
import {
  Plus, Edit, CopyDocument, Delete, CircleCheckFilled
} from '@element-plus/icons-vue'
import { api } from '@/api'
import { retainedFilePaths } from '@/utils/retainedPaths'
import MonitoringPanel from '@/components/MonitoringPanel.vue'
import { useI18n } from '@/composables/useI18n'

const { t, currentLang } = useI18n()
const localText = (zh: string, en: string) => currentLang.value === 'en' ? en : zh

interface KVRow { key: string; value: string; secret?: boolean }

type EnvKind = 'development' | 'testing' | 'staging' | 'production'

interface EnvData {
  id: string
  name: string
  base_url: string
  variables: Record<string, string>
  headers: Record<string, string>
  kind: EnvKind
  secret_keys: string[]
  max_threads: number | null
  prometheus_url: string | null
  varRows?: KVRow[]
  headerRows?: KVRow[]
}

const KIND_LABELS: Record<EnvKind, [string, string]> = {
  development: ['开发', 'Development'], testing: ['测试', 'Testing'],
  staging: ['预发', 'Staging'], production: ['生产', 'Production'],
}
const kindLabel = (kind: EnvKind) => localText(...KIND_LABELS[kind])
const envKinds = computed(() => (Object.keys(KIND_LABELS) as EnvKind[]).map(value => ({ value, label: kindLabel(value) })))

// Secret values arrive as ****** and go back unchanged unless edited, which the server reads as "keep it".
const toRows = (values: Record<string, string>, secret: string[]): KVRow[] =>
  Object.entries(values || {}).map(([key, value]) => ({ key, value: String(value), secret: secret.includes(key) }))
const secretKeys = (env: EnvData) => [...(env.varRows || []), ...(env.headerRows || [])]
  .filter(row => row.secret && row.key.trim()).map(row => row.key.trim())

const props = defineProps<{ projectId: string }>()
const emit = defineEmits<{ updated: []; deleted: [] }>()
const route = useRoute()
const projectId = computed(() => props.projectId)

const SECTIONS = ['info', 'environments', 'monitoring']
const activeSettingsTab = ref(SECTIONS.includes(route.query.section as string) ? route.query.section as string : 'info')
watch(() => route.query.section, section => {
  if (SECTIONS.includes(section as string)) activeSettingsTab.value = section as string
})
const savingInfo = ref(false)
const savingEnv = ref(false)
// Project form
const projectForm = reactive({
  name: '',
  description: '',
})

// Environments
const environments = ref<EnvData[]>([])
const activeEnvId = ref<string | null>(null)

// Env dialog
const envDialogVisible = ref(false)
const editingEnvId = ref<string | null>(null)
const envDialogForm = reactive({
  name: '',
  base_url: '',
  kind: 'testing' as EnvKind,
})

// Rebuild a record from table rows; returns null when duplicate keys exist.
function rowsToRecord(rows: KVRow[]): Record<string, string> | null {
  const out = new Map<string, string>()
  for (const r of rows) {
    const k = r.key.trim()
    if (!k) continue
    if (out.has(k)) return null
    out.set(k, r.value)
  }
  return Object.fromEntries(out)
}

function applyEnvVars(env: EnvData) {
  const rec = rowsToRecord(env.varRows || [])
  if (rec === null) {
    ElMessage.error(localText('变量名不能重复', 'Variable names must be unique'))
    return
  }
  env.variables = rec
  updateEnv(env)
}

function applyEnvHeaders(env: EnvData) {
  const rec = rowsToRecord(env.headerRows || [])
  if (rec === null) {
    ElMessage.error(localText('请求头名称不能重复', 'Header names must be unique'))
    return
  }
  env.headers = rec
  updateEnv(env)
}

function addEnvVar(env: EnvData) {
  if (!env.varRows) env.varRows = []
  env.varRows.push({ key: '', value: '' })
}

function removeEnvVar(env: EnvData, index: number) {
  env.varRows?.splice(index, 1)
  applyEnvVars(env)
}

function addEnvHeader(env: EnvData) {
  if (!env.headerRows) env.headerRows = []
  env.headerRows.push({ key: '', value: '' })
}

function removeEnvHeader(env: EnvData, index: number) {
  env.headerRows?.splice(index, 1)
  applyEnvHeaders(env)
}

let disposed = false
let projectSeq = 0
let envSeq = 0
let activeEnvLoad: Promise<void> | null = null
let activeSeq = 0
let saveInfoSeq = 0
let saveEnvSeq = 0
let envDialogSeq = 0
let deletingProject = false
const duplicatingEnvIds = new Set<string>()
const deletingEnvIds = new Set<string>()
onUnmounted(() => { disposed = true; projectSeq++; envSeq++; activeSeq++; saveInfoSeq++; saveEnvSeq++; envDialogSeq++ })

// Load data
async function loadSettings() {
  activeSeq++
  saveInfoSeq++
  saveEnvSeq++
  envDialogSeq++
  savingInfo.value = false
  savingEnv.value = false
  editingEnvId.value = null
  projectForm.name = ''
  projectForm.description = ''
  environments.value = []
  activeEnvId.value = null
  envDialogVisible.value = false
  await Promise.all([loadProject(), loadEnvironments()])
}
watch(projectId, loadSettings, { immediate: true })

async function waitPendingEnvSaves(id: string) {
  const prefix = `${id}:`
  const seen = new Set<Promise<void>>()
  while (true) {
    const pending: Promise<void>[] = []
    for (const [key, promise] of envSaves.entries()) {
      if (key.startsWith(prefix) && !seen.has(promise)) {
        seen.add(promise)
        pending.push(promise)
      }
    }
    if (pending.length === 0) return
    await Promise.all(pending)
  }
}

async function waitPendingProjectInfoSaves(id: string) {
  while (true) {
    const pendingSave = projectInfoSaves.get(id)
    if (!pendingSave) return
    await pendingSave
  }
}

async function loadProject() {
  const id = projectId.value
  const seq = ++projectSeq
  try {
    await waitPendingProjectInfoSaves(id)
    if (disposed || seq !== projectSeq || id !== projectId.value) return
    const saveGen = projectInfoSaveGen.get(id) || 0
    const res = await api.getProject(id)
    if (
      disposed ||
      seq !== projectSeq ||
      id !== projectId.value ||
      projectInfoSaves.has(id) ||
      (projectInfoSaveGen.get(id) || 0) !== saveGen
    ) return
    projectForm.name = res.data.name || ''
    projectForm.description = res.data.description || ''
  } catch (e: any) {
    if (disposed || seq !== projectSeq || id !== projectId.value) return
    ElMessage.error(t('projectSettings.message.loadFailed'))
  }
}

function hasPendingEnvSave(id: string): boolean {
  const prefix = `${id}:`
  for (const key of envSaves.keys()) {
    if (key.startsWith(prefix)) return true
  }
  return false
}

async function loadEnvironments(): Promise<void> {
  const id = projectId.value
  const seq = ++envSeq
  let run!: Promise<void>
  run = (async () => {
    let saveGen = envSaveGen.get(id) || 0
    try {
      await waitPendingEnvSaves(id)
      if (disposed || id !== projectId.value) return
      if (seq !== envSeq) {
        if (activeEnvLoad && activeEnvLoad !== run) await activeEnvLoad
        return
      }
      saveGen = envSaveGen.get(id) || 0
      const res = await api.getProjectEnvironments(id)
      if (disposed || id !== projectId.value) return
      if (seq !== envSeq) {
        if (activeEnvLoad && activeEnvLoad !== run) await activeEnvLoad
        return
      }
      if (hasPendingEnvSave(id) || (envSaveGen.get(id) || 0) !== saveGen) {
        await loadEnvironments()
        return
      }
      if (Array.isArray(res.data?.environments)) {
        environments.value = res.data.environments.map((e: any) => ({
          ...e,
          variables: e.variables || {},
          headers: e.headers || {},
          kind: e.kind || 'testing',
          secret_keys: e.secret_keys || [],
          max_threads: e.max_threads ?? null,
          prometheus_url: e.prometheus_url ?? null,
          varRows: toRows(e.variables, e.secret_keys || []),
          headerRows: toRows(e.headers, e.secret_keys || []),
        }))
      }
      activeEnvId.value = res.data?.active_id || null
    } catch {
      if (
        !disposed &&
        seq === envSeq &&
        id === projectId.value &&
        !hasPendingEnvSave(id) &&
        (envSaveGen.get(id) || 0) === saveGen
      ) {
        environments.value = []
      }
    } finally {
      if (activeEnvLoad === run) activeEnvLoad = null
    }
  })()
  activeEnvLoad = run
  await run
}

// Actions
async function saveProjectInfo() {
  if (savingInfo.value) return
  const id = projectId.value
  const seq = ++saveInfoSeq
  const payload = {
    name: projectForm.name,
    description: projectForm.description || null,
  }
  savingInfo.value = true
  const prev = projectInfoSaves.get(id) || Promise.resolve()
  const run = prev.then(() => api.updateProject(id, payload))
  const settled = run.then(() => {}, () => {})
  projectInfoSaveGen.set(id, (projectInfoSaveGen.get(id) || 0) + 1)
  projectInfoSaves.set(id, settled)
  settled.finally(() => {
    if (projectInfoSaves.get(id) === settled) projectInfoSaves.delete(id)
  })
  try {
    await run
    if (!disposed) emit('updated')
    if (disposed || seq !== saveInfoSeq || id !== projectId.value) return
    ElMessage.success(t('projectSettings.message.saveSuccess'))
  } catch (e: any) {
    if (disposed || seq !== saveInfoSeq || id !== projectId.value) return
    ElMessage.error(t('projectSettings.message.saveFailed') + ': ' + (e.response?.data?.detail || e.message))
  } finally {
    if (!disposed && seq === saveInfoSeq) savingInfo.value = false
  }
}

async function deleteProject() {
  if (deletingProject) return
  const id = projectId.value
  deletingProject = true
  try {
    try {
      await ElMessageBox.confirm(
        t('testPlans.confirmDeleteProject', { name: projectForm.name }),
        localText('删除项目', 'Delete project'),
        { type: 'warning', confirmButtonText: t('projectSettings.delete'), cancelButtonText: t('projectSettings.cancel') }
      )
    } catch { return }
    if (disposed || id !== projectId.value) return
    try {
      const response = await api.deleteProject(id)
      if (disposed || id !== projectId.value) return
      const kept = retainedFilePaths(response.data)
      if (kept.length) {
        ElMessage.warning(localText(
          `项目记录已删除，这些文件仍留在磁盘上：${kept.join('，')}`,
          `The project record was deleted. These files were kept: ${kept.join(', ')}`,
        ))
      } else {
        ElMessage.success(t('testPlans.message.projectDeleted'))
      }
      emit('deleted')
    } catch (e: any) {
      if (disposed || id !== projectId.value) return
      ElMessage.error(e.response?.data?.detail || t('projectSettings.message.deleteFailed'))
    }
  } finally {
    deletingProject = false
  }
}

watch(envDialogVisible, (open) => {
  if (!open) {
    envDialogSeq++
  }
})

function showAddEnvDialog() {
  envDialogSeq++
  editingEnvId.value = null
  envDialogForm.name = ''
  envDialogForm.base_url = ''
  envDialogForm.kind = 'testing'
  envDialogVisible.value = true
}

function editEnv(env: EnvData) {
  envDialogSeq++
  editingEnvId.value = env.id
  envDialogForm.name = env.name
  envDialogForm.base_url = env.base_url
  envDialogForm.kind = env.kind
  envDialogVisible.value = true
}

async function submitEnvDialog() {
  if (savingEnv.value) return
  if (!envDialogForm.name.trim()) {
    ElMessage.warning(t('projectSettings.env.nameRequired'))
    return
  }

  const id = projectId.value
  const seq = ++saveEnvSeq
  const dialogSeq = envDialogSeq
  savingEnv.value = true
  try {
    if (editingEnvId.value) {
      const targetEnvId = editingEnvId.value
      const envKey = `${id}:${targetEnvId}`
      const payload = {
        name: envDialogForm.name,
        base_url: envDialogForm.base_url,
        kind: envDialogForm.kind,
      }
      const prev = envSaves.get(envKey) || Promise.resolve()
      const run = prev.then(() => api.updateEnvironment(id, targetEnvId, payload))
      const settled = run.then(() => {}, () => {})
      envSaveGen.set(id, (envSaveGen.get(id) || 0) + 1)
      envSaves.set(envKey, settled)
      settled.finally(() => {
        if (envSaves.get(envKey) === settled) envSaves.delete(envKey)
      })
      await run
      if (disposed || id !== projectId.value) return
      ElMessage.success(t('projectSettings.message.envUpdated'))
      if (dialogSeq === envDialogSeq) {
        envDialogVisible.value = false
      }
    } else {
      await api.createEnvironment(id, {
        name: envDialogForm.name,
        base_url: envDialogForm.base_url,
        kind: envDialogForm.kind,
        variables: {},
        headers: {},
      })
      if (disposed || id !== projectId.value) return
      ElMessage.success(t('projectSettings.message.envCreated'))
      if (dialogSeq === envDialogSeq) {
        envDialogVisible.value = false
      }
    }
    await loadEnvironments()
  } catch (e: any) {
    if (disposed || seq !== saveEnvSeq || id !== projectId.value) return
    ElMessage.error(t('projectSettings.message.operationFailed') + ': ' + (e.response?.data?.detail || e.message))
  } finally {
    if (!disposed && seq === saveEnvSeq) savingEnv.value = false
  }
}


function updateEnv(env: EnvData) {
  const id = projectId.value
  env.secret_keys = secretKeys(env)
  const payload = {
    base_url: env.base_url,
    variables: { ...env.variables },
    headers: { ...env.headers },
    secret_keys: env.secret_keys,
    kind: env.kind,
    max_threads: env.max_threads || null,
    clear_max_threads: !env.max_threads,
    prometheus_url: env.prometheus_url || null,
  }
  const envKey = `${id}:${env.id}`
  envSaveGen.set(id, (envSaveGen.get(id) || 0) + 1)
  const save = (envSaves.get(envKey) || Promise.resolve()).then(async () => {
    try {
      await api.updateEnvironment(id, env.id, payload)
    } catch (e: any) {
      if (!disposed && id === projectId.value) {
        ElMessage.error(t('projectSettings.message.saveFailed') + ': ' + (e.response?.data?.detail || e.message))
      }
    } finally {
      if (envSaves.get(envKey) === save) envSaves.delete(envKey)
    }
  })
  envSaves.set(envKey, save)
  return save
}

async function setActive(envId: string) {
  const id = projectId.value
  const seq = ++activeSeq
  try {
    await api.setActiveEnvironment(id, envId)
    if (disposed || seq !== activeSeq || id !== projectId.value) return
    activeEnvId.value = envId
    ElMessage.success(t('projectSettings.message.envSwitched'))
  } catch (e: any) {
    if (disposed || seq !== activeSeq || id !== projectId.value) return
    ElMessage.error(t('projectSettings.message.switchFailed'))
  }
}

async function duplicateEnv(env: EnvData) {
  if (duplicatingEnvIds.has(env.id)) return
  const id = projectId.value
  duplicatingEnvIds.add(env.id)
  try {
    const pending = envSaves.get(`${id}:${env.id}`)
    if (pending) await pending
    if (disposed || id !== projectId.value) return
    await api.createEnvironment(id, {
      name: env.name + t('projectSettings.env.copySuffix'),
      base_url: env.base_url,
      variables: env.variables,
      headers: env.headers,
      kind: env.kind,
      secret_keys: env.secret_keys,
      max_threads: env.max_threads,
      prometheus_url: env.prometheus_url,
      copy_from: env.id,
    })
    if (disposed || id !== projectId.value) return
    ElMessage.success(t('projectSettings.message.envCopied'))
    await loadEnvironments()
  } catch (e: any) {
    if (disposed || id !== projectId.value) return
    ElMessage.error(t('projectSettings.message.copyFailed'))
  } finally {
    duplicatingEnvIds.delete(env.id)
  }
}

async function deleteEnv(env: EnvData) {
  const id = projectId.value
  const deleteKey = `${id}:${env.id}`
  if (deletingEnvIds.has(deleteKey)) return
  const deletingInProject = environments.value.filter(item => deletingEnvIds.has(`${id}:${item.id}`)).length
  if (environments.value.length - deletingInProject <= 1) {
    ElMessage.warning(t('projectSettings.env.atLeastOne'))
    return
  }
  deletingEnvIds.add(deleteKey)
  try {
    await ElMessageBox.confirm(
      t('projectSettings.env.confirmDelete', { name: env.name }),
      t('projectSettings.confirmDelete'),
      { type: 'warning', confirmButtonText: t('projectSettings.delete'), cancelButtonText: t('projectSettings.cancel') }
    )
    if (disposed || id !== projectId.value) return
    if (environments.value.length <= 1) {
      ElMessage.warning(t('projectSettings.env.atLeastOne'))
      return
    }
    const pending = envSaves.get(`${id}:${env.id}`)
    if (pending) await pending
    if (disposed || id !== projectId.value) return
    await api.deleteEnvironment(id, env.id)
    if (disposed || id !== projectId.value) return
    environments.value = environments.value.filter(item => item.id !== env.id)
    ElMessage.success(t('projectSettings.message.envDeleted'))
    await loadEnvironments()
  } catch (e: any) {
    if (e !== 'cancel' && e !== 'close' && !disposed && id === projectId.value) {
      ElMessage.error(t('projectSettings.message.deleteFailed'))
    }
  } finally {
    deletingEnvIds.delete(deleteKey)
  }
}
</script>

<style scoped lang="scss">
.project-settings {
  .settings-tabs :deep(.el-tabs__content) { padding-left: 8px; }
  @media (max-width: 768px) {
    .settings-tabs { flex-direction: column; }
  }

  .info-card { margin-bottom: 16px; }
  .danger-zone { border-color: var(--app-danger-soft); }
  .danger-row { display: flex; justify-content: space-between; align-items: center; gap: 16px; flex-wrap: wrap; }
  .danger-title { font-weight: 500; color: var(--app-text); }
  .danger-hint { font-size: 12px; color: var(--app-text-muted); }

  .env-header {
    display: flex;
    justify-content: space-between;
    align-items: center;
    margin-bottom: 12px;
    .env-count { color: var(--app-text-secondary); }
  }

  .env-empty { padding: 40px 0; }
  .env-cards { display: flex; flex-direction: column; gap: 16px; }

  .env-card {
    &.active { border-color: var(--app-primary); }
    .env-card-header {
      display: flex;
      justify-content: space-between;
      align-items: center;
      flex-wrap: wrap;
      gap: 12px;
    }
    .env-card-title {
      display: flex;
      align-items: center;
      gap: 8px;
      font-weight: 500;
      color: var(--app-text);
      min-width: 0;
      span { white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
    }
    .env-card-actions { display: flex; gap: 4px; }
  }

  .env-table-wrapper { overflow-x: auto; }
  .env-form {
    display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); column-gap: 12px;
    .wide { grid-column: 1 / -1; }
    .el-select, .el-input-number { width: 100%; }
    @media (max-width: 560px) { grid-template-columns: 1fr; }
  }
  .env-hint { margin: 0 0 4px; font-size: 12px; line-height: 1.6; color: var(--app-text-muted); }
}
</style>
