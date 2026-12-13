<template>
  <section class="panel">
    <el-result icon="success" :title="title" :sub-title="detail">
      <template v-if="draftCount" #sub-title>
        <p>{{ detail }}</p>
        <p class="draft-note">{{ L(`AI 已起草 ${draftCount} 条性能需求，核对后保存才会生效`, `AI drafted ${draftCount} performance requirements; they apply once you review and save them`) }}</p>
      </template>
      <template #extra>
        <el-button type="primary" @click="emit('review')">{{ L('核对性能需求', 'Review requirements') }}</el-button>
        <el-button v-if="planIds?.length" @click="openTrial">{{ L('试跑计划', 'Trial-run a plan') }}</el-button>
        <el-button @click="router.push(`/projects/${encodeURIComponent(projectId)}/plans`)">{{ L('查看测试计划', 'View test plans') }}</el-button>
      </template>
    </el-result>
    <div v-if="diagnostic" class="diagnostic">
      <h4>{{ L('AI 说明', 'AI notes') }}</h4>
      <div class="markdown" v-html="md.render(diagnostic)"></div>
    </div>
    <div v-if="warnings?.length" class="warnings">
      <h4>{{ L('导入提示', 'Import notes') }}</h4>
      <ul>
        <li v-for="(warning, index) in warnings" :key="index">{{ warning }}</li>
      </ul>
    </div>
    <p v-if="usageText(usage, currentLang)" class="usage">{{ usageText(usage, currentLang) }}</p>
    <div class="actions"><el-button text @click="emit('reset')">{{ L('再导入一份', 'Start another') }}</el-button></div>
    <TrialRunDialog v-model="trialOpen" :plans="plans" />
  </section>
</template>

<script setup lang="ts">
import { onUnmounted, ref, watch } from 'vue'
import { useRouter } from 'vue-router'
import { ElMessage } from 'element-plus'
import { api } from '@/api'
import TrialRunDialog from '@/components/TrialRunDialog.vue'
import MarkdownIt from 'markdown-it'
import { useI18n } from '@/composables/useI18n'
import { usageText, type ModelUsage } from '@/utils/format'

const props = defineProps<{ projectId: string; title: string; detail: string; warnings?: string[]; diagnostic?: string; draftCount?: number;
  usage?: ModelUsage; planIds?: string[] }>()
const emit = defineEmits<{ review: []; reset: [] }>()
const md = new MarkdownIt()
const router = useRouter()
const { L, currentLang } = useI18n()

// The plans this document produced, so the trial picks among them only.
const plans = ref<{ id: string; name: string }[]>([])
const trialOpen = ref(false)
const loadingTrial = ref(false)
let disposed = false
let openSeq = 0

watch(() => props.projectId, () => {
  openSeq++
  loadingTrial.value = false
  trialOpen.value = false
  plans.value = []
})

onUnmounted(() => {
  disposed = true
  openSeq++
})

async function openTrial() {
  const targetProjectId = props.projectId
  if (loadingTrial.value || !targetProjectId) return
  const seq = ++openSeq
  loadingTrial.value = true
  try {
    const rawPlans = (await api.getProjectTestPlans(targetProjectId)).data
    if (disposed || seq !== openSeq || props.projectId !== targetProjectId) return
    const all = Array.isArray(rawPlans) ? rawPlans : []
    const allowedIds = Array.isArray(props.planIds) ? props.planIds : []
    plans.value = all.filter((plan: any) => allowedIds.includes(plan?.id))
    trialOpen.value = plans.value.length > 0
  } catch {
    if (!disposed && seq === openSeq && props.projectId === targetProjectId) {
      ElMessage.error(L('读取测试计划失败', 'Could not load the test plans'))
    }
  } finally {
    if (!disposed && seq === openSeq) loadingTrial.value = false
  }
}
</script>

<style scoped lang="scss">
.usage { margin: 12px 0 0; font-size: 12px; color: var(--app-text-muted); }
.diagnostic {
  border-top: 1px solid var(--app-border);
  padding-top: 12px;
  h4 { margin: 0 0 8px; font-size: 14px; color: var(--app-text); }
  .markdown { color: var(--app-text-secondary); font-size: 13px; }
}
.draft-note { margin: 6px 0 0; color: var(--app-primary); }
.warnings {
  border-top: 1px solid var(--app-border);
  padding-top: 12px;
  h4 { margin: 0 0 8px; font-size: 14px; color: var(--app-text); }
  ul { margin: 0; padding-left: 18px; color: var(--app-text-secondary); font-size: 13px; }
  li + li { margin-top: 4px; }
}
.actions { display: flex; justify-content: flex-end; gap: 8px; margin-top: 8px; }
</style>
