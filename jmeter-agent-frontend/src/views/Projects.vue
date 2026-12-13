<template>
  <div class="projects-page">
    <aside v-if="!listCollapsed || (!loading && !project)" class="project-list">
      <div class="list-toolbar">
        <el-input v-model="keyword" :placeholder="L('搜索项目', 'Search projects')" clearable :prefix-icon="Search" />
        <el-button :title="L('新建空项目', 'New empty project')" @click="openCreate"><el-icon><Plus /></el-icon></el-button>
      </div>
      <div class="list-body" v-loading="loading">
        <button v-for="p in filtered" :key="p.id" :class="['project-item', { active: p.id === projectId }]" @click="select(p.id)">
          <span class="project-name">{{ p.name }}</span>
          <span class="project-count num" :title="L('测试计划数', 'Test plans')">{{ p.test_plan_count || 0 }}</span>
        </button>
        <p v-if="!loading && projects.length && !filtered.length" class="list-empty">{{ L('没有匹配的项目', 'No matching projects') }}</p>
      </div>
    </aside>

    <section class="workspace">
      <div v-if="!loading && !projects.length" class="welcome">
        <h2>{{ L('从一份测试文档开始', 'Start from a test document') }}</h2>
        <p>{{ L('上传需求说明、接口文档或填写 OpenAPI 地址，AI 会生成项目、性能需求草稿和测试计划。', 'Upload a requirements or API document, or give an OpenAPI URL. AI drafts the project, performance requirements and test plans.') }}</p>
        <div class="welcome-actions">
          <el-button type="primary" size="large" @click="router.push('/start')">{{ L('从文档开始', 'Start from a document') }}</el-button>
          <el-button size="large" @click="openCreate">{{ L('新建空项目', 'New empty project') }}</el-button>
        </div>
      </div>

      <template v-else-if="project">
        <header class="workspace-head">
          <div class="title-block">
            <div class="title-row">
              <el-button text class="list-toggle" :aria-expanded="!listCollapsed"
                :title="listCollapsed ? L('展开项目列表', 'Show project list') : L('收起项目列表', 'Hide project list')" @click="toggleList">
                <el-icon><component :is="listCollapsed ? Expand : Fold" /></el-icon>
              </el-button>
              <el-dropdown v-if="listCollapsed" trigger="click" :max-height="360" @command="pickProject">
                <h2><button class="project-switch" :title="L('切换项目', 'Switch project')">
                  <span>{{ project.name }}</span><el-icon><ArrowDown /></el-icon>
                </button></h2>
                <template #dropdown>
                  <el-dropdown-menu>
                    <el-dropdown-item v-for="p in projects" :key="p.id" :command="p.id" :class="{ 'is-current': p.id === projectId }">
                      <span class="switch-name">{{ p.name }}</span>
                      <span class="switch-count num">{{ p.test_plan_count || 0 }}</span>
                    </el-dropdown-item>
                    <el-dropdown-item divided :command="NEW_PROJECT" :icon="Plus">{{ L('新建空项目', 'New empty project') }}</el-dropdown-item>
                  </el-dropdown-menu>
                </template>
              </el-dropdown>
              <h2 v-else>{{ project.name }}</h2>
            </div>
            <div class="meta">
              <span v-if="project.environment?.base_url" class="mono">{{ project.environment.base_url }}</span>
              <span v-if="project.description" class="desc" :title="project.description">{{ project.description }}</span>
            </div>
          </div>
          <el-button type="primary" @click="router.push(`/projects/${encodeURIComponent(project.id)}/test-plans/create`)">
            <el-icon><Plus /></el-icon> {{ L('新建测试计划', 'New test plan') }}
          </el-button>
        </header>

        <el-tabs :model-value="tab" class="workspace-tabs" @tab-change="(name: any) => router.push(`/projects/${encodeURIComponent(project!.id)}/${name}`)">
          <el-tab-pane v-for="item in tabs" :key="item.name" :name="item.name" :label="item.label" />
        </el-tabs>

        <ProjectOverview v-if="tab === 'overview'" :project-id="project.id" />
        <RequirementsPanel v-else-if="tab === 'requirements'" :project-id="project.id" :initial-doc="activeInitialDoc" :initial-draft="activeInitialDraft" />
        <PlanList v-else-if="tab === 'plans'" :project-id="project.id" @changed="loadProjects" />
        <BaselineList v-else-if="tab === 'baselines'" :project-id="project.id" />
        <ProjectSettingsPanel v-else :project-id="project.id" @updated="loadProjects" @deleted="onDeleted" />
      </template>
    </section>

    <el-dialog v-model="createVisible" :title="L('新建空项目', 'New empty project')" width="480px" style="max-width: calc(100vw - 32px)" destroy-on-close>
      <el-form label-position="top" @submit.prevent="create">
        <el-form-item :label="L('项目名称', 'Name')" required>
          <el-input v-model="form.name" />
        </el-form-item>
        <el-form-item :label="L('被测系统地址', 'Base URL')">
          <el-input v-model="form.base_url" placeholder="https://api.example.com" />
        </el-form-item>
        <el-form-item :label="L('描述', 'Description')">
          <el-input v-model="form.description" type="textarea" :rows="2" />
        </el-form-item>
      </el-form>
      <template #footer>
        <el-button @click="createVisible = false">{{ L('取消', 'Cancel') }}</el-button>
        <el-button type="primary" :loading="creating" @click="create">{{ L('创建', 'Create') }}</el-button>
      </template>
    </el-dialog>
  </div>
</template>

<script setup lang="ts">
import { computed, onMounted, onUnmounted, ref, watch } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import { ElMessage } from 'element-plus'
import { ArrowDown, Expand, Fold, Plus, Search } from '@element-plus/icons-vue'
import { api } from '@/api'
import { useI18n } from '@/composables/useI18n'
import { PROJECT_TABS } from '@/router'
import ProjectOverview from '@/components/project/ProjectOverview.vue'
import PlanList from '@/components/project/PlanList.vue'
import BaselineList from '@/components/project/BaselineList.vue'
import ProjectSettingsPanel from '@/components/project/ProjectSettingsPanel.vue'
import RequirementsPanel from '@/components/RequirementsPanel.vue'

const LAST_PROJECT_KEY = 'jmeter-agent-last-project'
const LIST_OPEN_KEY = 'jmeter-agent-project-list-open'
const NEW_PROJECT = '__new_project__'

const route = useRoute()
const router = useRouter()
const { L } = useI18n()

const projects = ref<any[]>([])
const loading = ref(true)
const keyword = ref('')
// Most work stays in one project, so the list starts closed; the title switches projects meanwhile.
const listCollapsed = ref(readListOpen() !== '1')
const createVisible = ref(false)
const creating = ref(false)
const form = ref({ name: '', base_url: '', description: '' })

// Handed over by the start-from-document wizard: the user's text, prefilled for extraction,
// and the requirements drafted from it, shown for review until saved.
const initialDoc: string = (window.history.state as any)?.requirementsDoc || ''
const initialDraft = (window.history.state as any)?.requirementsDraft || null
const initialStateProjectId = route.params.projectId as string | undefined
const projectId = computed(() => route.params.projectId as string | undefined)
const project = computed(() => projects.value.find(p => p.id === projectId.value))
const activeInitialDoc = computed(() => (project.value?.id && project.value.id === initialStateProjectId) ? initialDoc : '')
const activeInitialDraft = computed(() => (project.value?.id && project.value.id === initialStateProjectId) ? initialDraft : null)
let disposed = false
let loadSeq = 0
const tab = computed(() => (PROJECT_TABS as readonly string[]).includes(route.params.tab as string) ? route.params.tab as string : 'overview')
const tabs = computed(() => [
  { name: 'overview', label: L('概览', 'Overview') },
  { name: 'requirements', label: L('性能需求', 'Requirements') },
  { name: 'plans', label: L('测试计划', 'Test plans') },
  { name: 'baselines', label: L('基线', 'Baselines') },
  { name: 'settings', label: L('设置', 'Settings') },
])
const filtered = computed(() => {
  const kw = keyword.value.trim().toLowerCase()
  return kw ? projects.value.filter(p => (p.name || '').toLowerCase().includes(kw)) : projects.value
})

function readListOpen() {
  try { return localStorage.getItem(LIST_OPEN_KEY) } catch { return null }
}

function toggleList() {
  listCollapsed.value = !listCollapsed.value
  try { localStorage.setItem(LIST_OPEN_KEY, listCollapsed.value ? '0' : '1') } catch { /* storage unavailable */ }
}

function readLastProject() {
  try { return localStorage.getItem(LAST_PROJECT_KEY) } catch { return null }
}

async function loadProjects() {
  const seq = ++loadSeq
  try {
    const res = await api.getProjects()
    if (disposed || seq !== loadSeq) return
    const list = res.data?.projects ?? res.data
    projects.value = Array.isArray(list) ? list : []
  } catch {
    if (!disposed && seq === loadSeq) {
      projects.value = []
    }
  } finally {
    if (!disposed && seq === loadSeq) {
      loading.value = false
    }
  }
}

// Land on a real project: the one in the URL, else the last one opened, else the first.
function ensureSelection() {
  if (loading.value || !projects.value.length || project.value) return
  const last = readLastProject()
  const target = projects.value.find(p => p.id === last) || projects.value[0]
  router.replace(`/projects/${encodeURIComponent(target.id)}`)
}

watch([projectId, projects], ensureSelection)
watch(projectId, id => {
  if (!id) return
  try { localStorage.setItem(LAST_PROJECT_KEY, id) } catch { /* storage unavailable */ }
}, { immediate: true })

const select = (id: string) => router.push(`/projects/${encodeURIComponent(id)}/${tab.value}`)

const pickProject = (command: string) => command === NEW_PROJECT ? openCreate() : select(command)

function openCreate() {
  form.value = { name: '', base_url: '', description: '' }
  createVisible.value = true
}

async function create() {
  if (creating.value) return
  if (!form.value.name.trim()) {
    ElMessage.warning(L('请填写项目名称', 'Enter a project name'))
    return
  }
  creating.value = true
  try {
    const res = await api.createProject({
      name: form.value.name.trim(),
      description: form.value.description.trim() || null,
      environment: { base_url: form.value.base_url.trim(), variables: {}, headers: {} },
    })
    if (disposed) return
    createVisible.value = false
    await loadProjects()
    if (disposed) return
    const createdId = typeof res.data === 'string' ? res.data : res.data?.id
    router.push(createdId ? `/projects/${encodeURIComponent(createdId)}/requirements` : '/projects')
  } catch (e: any) {
    if (!disposed) {
      ElMessage.error(e.response?.data?.detail || L('创建失败', 'Create failed'))
    }
  } finally {
    if (!disposed) {
      creating.value = false
    }
  }
}

async function onDeleted() {
  await loadProjects()
  if (disposed) return
  router.replace('/projects')
}

onMounted(async () => {
  await loadProjects()
  if (!disposed) ensureSelection()
})

onUnmounted(() => {
  disposed = true
  loadSeq += 1
})
</script>

<style scoped lang="scss">
.projects-page {
  display: flex;
  gap: 20px;
  align-items: flex-start;
  max-width: 1440px;
  margin: 0 auto;

  @media (max-width: 900px) { flex-direction: column; align-items: stretch; }
}

.project-list {
  width: 240px;
  flex-shrink: 0;
  position: sticky;
  top: 72px;
  display: flex;
  flex-direction: column;
  gap: 8px;

  @media (max-width: 900px) { width: auto; position: static; }

  .list-toolbar { display: flex; gap: 6px; }
  .list-body { display: flex; flex-direction: column; gap: 2px; max-height: calc(100vh - 140px); overflow-y: auto; min-height: 60px;
    @media (max-width: 900px) { flex-direction: row; overflow-x: auto; max-height: none; }
  }
  .list-empty { color: var(--app-text-muted); font-size: 12px; padding: 8px; }
}

.project-item {
  display: flex;
  align-items: center;
  gap: 8px;
  width: 100%;
  height: 34px;
  padding: 0 10px;
  border: none;
  border-radius: var(--app-radius);
  background: transparent;
  color: var(--app-text-secondary);
  font: inherit;
  text-align: left;
  cursor: pointer;
  flex-shrink: 0;

  @media (max-width: 900px) { width: auto; }

  .project-name { flex: 1; min-width: 0; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
  .project-count { font-size: 12px; color: var(--app-text-muted); }

  &:hover { background: var(--app-hover); color: var(--app-text); }
  &.active { background: var(--app-primary-soft); color: var(--app-primary); font-weight: 500; }
}

.workspace { flex: 1; min-width: 0; }

.workspace-head {
  display: flex;
  justify-content: space-between;
  align-items: flex-start;
  gap: 16px;
  flex-wrap: wrap;
  margin-bottom: 4px;

  h2 { margin: 0; font-size: 20px; font-weight: 600; color: var(--app-text); }
  .title-block { flex: 1; min-width: 0; }
  .title-row { display: flex; align-items: center; gap: 6px; min-width: 0; }
  .title-row h2 { overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
  .title-row .el-dropdown { min-width: 0; }
  .list-toggle { flex-shrink: 0; width: 32px; padding: 0; color: var(--app-text-secondary); font-size: 18px; }
  .project-switch {
    display: flex;
    align-items: center;
    gap: 6px;
    max-width: 100%;
    padding: 2px 6px;
    border: none;
    border-radius: var(--app-radius);
    background: transparent;
    color: inherit;
    font: inherit;
    cursor: pointer;

    span { overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
    .el-icon { flex-shrink: 0; font-size: 14px; color: var(--app-text-muted); }
    &:hover { background: var(--app-hover); }
  }
  .meta { display: flex; gap: 12px; font-size: 13px; color: var(--app-text-muted); margin-top: 2px; min-width: 0; padding-left: 38px; }
  .meta > * { flex-shrink: 0; }
  .meta .desc { flex-shrink: 1; min-width: 0; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
  .mono { font-family: var(--app-font-mono); font-size: 12px; }
}

.workspace-tabs { margin-bottom: 4px; }
.workspace-tabs :deep(.el-tabs__content) { display: none; }

.welcome {
  padding: 64px 24px;
  text-align: center;
  h2 { margin: 0 0 8px; font-size: 22px; color: var(--app-text); }
  p { max-width: 520px; margin: 0 auto 24px; color: var(--app-text-secondary); }
  .welcome-actions { display: flex; gap: 12px; justify-content: center; flex-wrap: wrap; }
}
</style>
