<template>
  <div class="variables-editor">
    <el-form-item :label="t('editor.variables.title')">
      <div class="variables-toolbar">
        <el-button type="primary" text size="small" @click="addVariable">
          <el-icon><Plus /></el-icon> {{ t('editor.variables.add') }}
        </el-button>
        <el-button text size="small" @click="exportCSV">
          <el-icon><Download /></el-icon> {{ t('editor.variables.export') }}
        </el-button>
        <el-button text size="small" @click="triggerImport">
          <el-icon><Upload /></el-icon> {{ t('editor.variables.import') }}
        </el-button>
        <input ref="fileInput" type="file" accept=".csv" style="display: none" @change="handleImport" />
      </div>
      <div class="table-scroll">
      <el-table :data="variables" border size="small" style="width: 100%">
        <el-table-column :label="t('editor.variables.name')" min-width="180">
          <template #default="{ $index }">
            <el-input :model-value="variables[$index]['Argument.name']" @update:model-value="updateCell($index, 'Argument.name', $event)" size="small" />
          </template>
        </el-table-column>
        <el-table-column :label="t('editor.variables.value')" min-width="240">
          <template #default="{ $index }">
            <FunctionInput :model-value="variables[$index]['Argument.value']" @update:model-value="updateCell($index, 'Argument.value', $event)" size="small" />
          </template>
        </el-table-column>
        <el-table-column :label="t('editor.variables.desc')" min-width="150">
          <template #default="{ $index }">
            <el-input :model-value="variables[$index]['Argument.desc']" @update:model-value="updateCell($index, 'Argument.desc', $event)" size="small" />
          </template>
        </el-table-column>
        <el-table-column width="80">
          <template #default="{ $index }">
            <el-button type="danger" size="small" text @click="removeVariable($index)">
              {{ t('editor.common.delete') }}
            </el-button>
          </template>
        </el-table-column>
      </el-table>
      </div>
    </el-form-item>
  </div>
</template>

<style scoped lang="scss">
.variables-toolbar {
  display: flex;
  flex-wrap: wrap;
  gap: 8px;
  margin-bottom: 8px;
}
</style>

<script setup lang="ts">
import { computed, ref, onUnmounted } from 'vue'
import { ElMessage } from 'element-plus'
import { Plus, Download, Upload } from '@element-plus/icons-vue'
import { useI18n } from '@/composables/useI18n'
import FunctionInput from './FunctionInput.vue'

const { t } = useI18n()

const props = defineProps<{
  modelValue: Record<string, any>
}>()

const emit = defineEmits<{
  'update:modelValue': [value: Record<string, any>]
}>()

const fileInput = ref<HTMLInputElement | null>(null)
let disposed = false
let importSeq = 0
let activeReader: FileReader | null = null
onUnmounted(() => {
  disposed = true
  importSeq += 1
  activeReader?.abort()
  activeReader = null
})

const variables = computed({
  get() {
    const list = props.modelValue['Arguments.arguments']
    if (!Array.isArray(list)) return []
    return list.map((item: any) => ({
      ...item,
      '_elementType': item._elementType || 'Argument',
      '_name': item._name || item['Argument.name'] || '',
      'Argument.name': item['Argument.name'] || '',
      'Argument.value': item['Argument.value'] || '',
      'Argument.desc': item['Argument.desc'] || '',
      'Argument.metadata': item['Argument.metadata'] ?? '=',
    }))
  },
  set(val) {
    emit('update:modelValue', {
      ...props.modelValue,
      'Arguments.arguments': val,
    })
  },
})

function addVariable() {
  const list = [...variables.value]
  list.push({
    _elementType: 'Argument',
    _name: '',
    'Argument.name': '',
    'Argument.value': '',
    'Argument.desc': '',
    'Argument.metadata': '=',
  })
  variables.value = list
}

function removeVariable(index: number) {
  const list = [...variables.value]
  list.splice(index, 1)
  variables.value = list
}

function exportCSV() {
  const header = ['name', 'value', 'description']
  const rows = variables.value.map(v => [
    v['Argument.name'] || '',
    v['Argument.value'] || '',
    v['Argument.desc'] || '',
  ])
  const csv = [header.join(','), ...rows.map(r => r.map(c => `"${String(c).replace(/"/g, '""')}"`).join(','))].join('\n')

  const blob = new Blob([csv], { type: 'text/csv;charset=utf-8;' })
  const url = URL.createObjectURL(blob)
  const link = document.createElement('a')
  link.href = url
  link.download = 'variables.csv'
  document.body.appendChild(link)
  try {
    link.click()
  } finally {
    link.remove()
    setTimeout(() => URL.revokeObjectURL(url), 1000)
  }
  ElMessage.success(t('editor.variables.exportSuccess'))
}

function triggerImport() {
  fileInput.value?.click()
}

function handleImport(event: Event) {
  const target = event.target as HTMLInputElement
  const file = target.files?.[0]
  if (!file) return

  const targetModel = props.modelValue
  const seq = ++importSeq
  activeReader?.abort()
  const reader = new FileReader()
  activeReader = reader
  reader.onerror = () => {
    if (activeReader === reader) activeReader = null
    if (!disposed && seq === importSeq && props.modelValue === targetModel) {
      ElMessage.error(t('editor.variables.importError'))
    }
  }
  reader.onload = (e) => {
    if (activeReader === reader) activeReader = null
    if (disposed || seq !== importSeq || props.modelValue !== targetModel) return
    const rawContent = typeof e.target?.result === 'string' ? e.target.result : ''
    const content = rawContent.replace(/^\uFEFF/, '')
    try {
      const parsedRows: string[][] = []
      let currentRow: string[] = []
      let currentCell = ''
      let inQuotes = false
      for (let idx = 0; idx < content.length; idx++) {
        const ch = content[idx]
        if (inQuotes) {
          if (ch === '"') {
            if (content[idx + 1] === '"') {
              currentCell += '"'
              idx++
            } else {
              inQuotes = false
            }
          } else {
            currentCell += ch
          }
        } else if (ch === '"' && currentCell === '') {
          inQuotes = true
        } else if (ch === ',') {
          currentRow.push(currentCell)
          currentCell = ''
        } else if (ch === '\r' || ch === '\n') {
          if (ch === '\r' && content[idx + 1] === '\n') idx++
          currentRow.push(currentCell)
          if (currentRow.some(cell => cell.trim() !== '')) {
            parsedRows.push(currentRow)
          }
          currentRow = []
          currentCell = ''
        } else {
          currentCell += ch
        }
      }
      if (currentCell !== '' || currentRow.length > 0) {
        currentRow.push(currentCell)
        if (currentRow.some(cell => cell.trim() !== '')) {
          parsedRows.push(currentRow)
        }
      }

      const importList: any[] = []
      for (let i = 1; i < parsedRows.length; i++) {
        const row = parsedRows[i]
        if (row.length >= 2) {
          const name = row[0] ?? ''
          const value = row[1] ?? ''
          const desc = row[2] ?? ''
          importList.push({
            _elementType: 'Argument',
            _name: name,
            'Argument.name': name,
            'Argument.value': value,
            'Argument.desc': desc,
            'Argument.metadata': '=',
          })
        }
      }

      if (importList.length > 0) {
        variables.value = [...variables.value, ...importList]
        ElMessage.success(t('editor.variables.importSuccess', { count: importList.length }))
      } else {
        ElMessage.warning(t('editor.variables.importEmpty'))
      }
    } catch {
      ElMessage.error(t('editor.variables.importError'))
    }
  }
  reader.readAsText(file)
  target.value = ''
}

// A cell edit replaces the list, so the change reaches the plan (editing the getter's copy did not).
function updateCell(index: number, field: string, value: any) {
  variables.value = variables.value.map((item: any, i: number) =>
    i === index
      ? { ...item, [field]: value, ...(field === 'Argument.name' ? { _name: value } : {}) }
      : item
  )
}
</script>
