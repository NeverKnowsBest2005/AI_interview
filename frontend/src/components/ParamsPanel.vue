<script setup>
import { computed, onMounted, ref } from "vue";

import {
  createParam,
  deleteParam,
  fetchParams,
  resetParams,
  saveWeights,
  updateParam,
} from "../api.js";

defineEmits(["close"]);

const loading = ref(true);
const saving = ref(false);
const error = ref("");
const params = ref([]);
const weightTotal = ref(0);
const signals = ref([]);
const showForm = ref(false);

const draft = ref({
  kind: "dimension",
  label: "",
  description: "",
  weight: 10,
  metric: "patience",
  below: 40,
  delta_minutes: 5,
  note: "",
});

const dimensions = computed(() => params.value.filter((item) => item.kind === "dimension"));
const behaviors = computed(() => params.value.filter((item) => item.kind === "behavior"));
const normalizedTotal = computed(() =>
  dimensions.value.reduce((sum, item) => sum + (item.normalized || 0), 0),
);

function apply(payload) {
  params.value = payload.params || [];
  weightTotal.value = payload.weight_total || 0;
  signals.value = payload.signals || [];
}

async function load() {
  loading.value = true;
  error.value = "";
  try {
    apply(await fetchParams());
  } catch (exc) {
    error.value = exc.message;
  } finally {
    loading.value = false;
  }
}

async function commitWeight(item) {
  saving.value = true;
  try {
    const weights = Object.fromEntries(dimensions.value.map((row) => [row.id, row.weight]));
    apply(await saveWeights(weights));
  } catch (exc) {
    error.value = exc.message;
  } finally {
    saving.value = false;
  }
}

async function toggle(item) {
  saving.value = true;
  try {
    await updateParam(item.id, { enabled: !item.enabled });
    await load();
  } catch (exc) {
    error.value = exc.message;
  } finally {
    saving.value = false;
  }
}

async function remove(item) {
  if (!window.confirm(`删除参数「${item.label}」？`)) return;
  saving.value = true;
  try {
    await deleteParam(item.id);
    await load();
  } catch (exc) {
    error.value = exc.message;
  } finally {
    saving.value = false;
  }
}

async function restore() {
  if (!window.confirm("恢复内置默认参数？自定义参数会被清空。")) return;
  saving.value = true;
  try {
    apply(await resetParams());
    signals.value = [];
  } catch (exc) {
    error.value = exc.message;
  } finally {
    saving.value = false;
  }
}

async function submit() {
  error.value = "";
  const payload = {
    kind: draft.value.kind,
    label: draft.value.label.trim(),
    description: draft.value.description.trim(),
  };
  if (!payload.label) {
    error.value = "请填写参数名称";
    return;
  }

  if (draft.value.kind === "dimension") {
    payload.weight = Number(draft.value.weight) || 0;
  } else {
    payload.config = {
      metric: draft.value.metric.trim().toLowerCase(),
      rules: [
        {
          below: Number(draft.value.below) || 0,
          delta_minutes: Number(draft.value.delta_minutes) || 0,
          note: draft.value.note.trim(),
        },
      ],
    };
  }

  saving.value = true;
  try {
    await createParam(payload);
    draft.value.label = "";
    draft.value.description = "";
    draft.value.note = "";
    showForm.value = false;
    await load();
  } catch (exc) {
    error.value = exc.message;
  } finally {
    saving.value = false;
  }
}

function ruleText(item) {
  const rules = item.config?.rules || [];
  return rules
    .map((rule) => {
      const when = rule.below !== undefined ? `低于 ${rule.below}` : `高于 ${rule.above}`;
      const effects = [];
      if (rule.delta_minutes) effects.push(`时长 ${rule.delta_minutes > 0 ? "+" : ""}${rule.delta_minutes} 分钟`);
      if (rule.follow_up_delta) effects.push(`追问 ${rule.follow_up_delta > 0 ? "+" : ""}${rule.follow_up_delta} 层`);
      const note = rule.note ? `（${rule.note}）` : "";
      return `${when} → ${effects.join("、")}${note}`;
    })
    .join("；");
}

onMounted(load);
</script>

<template>
  <div class="params-overlay" @click.self="$emit('close')">
    <section class="params-panel" role="dialog" aria-label="面试参数">
      <header class="params-head">
        <div>
          <h2>面试参数</h2>
          <p class="params-sub">
            维度决定提问怎么分配、报告按什么权重算总分；行为参数只在面试过程中调节时长和追问深度。
          </p>
        </div>
        <div class="params-head-actions">
          <span class="params-total">
          归一化 {{ normalizedTotal }}%<em v-if="weightTotal !== 100">（原始 {{ weightTotal }}）</em>
        </span>
          <button class="ghost" type="button" @click="$emit('close')">关闭</button>
        </div>
      </header>

      <p v-if="error" class="params-error">{{ error }}</p>
      <p v-if="loading" class="params-empty">加载中…</p>

      <template v-else>
        <h3 class="params-section">评分维度</h3>
        <p class="params-hint">滑杆调的是相对权重，右侧百分比是按合计归一化后的实际占比。</p>
        <ul class="params-list">
          <li v-for="item in dimensions" :key="item.id" class="param-row" :class="{ off: !item.enabled }">
            <div class="param-main">
              <div class="param-title">
                {{ item.label }}
                <span v-if="item.builtin" class="param-tag">内置</span>
                <span v-else class="param-tag custom">自定义</span>
                <span class="param-share">{{ item.normalized }}%</span>
              </div>
              <p class="param-desc">{{ item.description || "（无说明）" }}</p>
            </div>
            <div class="param-controls">
              <input
                v-model.number="item.weight"
                class="param-range"
                type="range"
                min="0"
                max="50"
                step="1"
                :disabled="!item.enabled"
                @change="commitWeight(item)"
              />
              <input
                v-model.number="item.weight"
                class="param-number"
                type="number"
                min="0"
                max="100"
                :disabled="!item.enabled"
                @change="commitWeight(item)"
              />
              <button class="ghost small" type="button" @click="toggle(item)">
                {{ item.enabled ? "停用" : "启用" }}
              </button>
              <button v-if="!item.builtin" class="ghost small danger" type="button" @click="remove(item)">
                删除
              </button>
            </div>
          </li>
        </ul>

        <h3 class="params-section">行为调节</h3>
        <p class="params-hint">
          每轮结束后模型会给这些指标打 0-100，服务端按规则微调；调不调得动看规则阈值。
        </p>
        <ul class="params-list">
          <li v-for="item in behaviors" :key="item.id" class="param-row" :class="{ off: !item.enabled }">
            <div class="param-main">
              <div class="param-title">
                {{ item.label }}
                <span class="param-tag">信号 {{ item.config?.metric }}</span>
                <span v-if="item.builtin" class="param-tag">内置</span>
              </div>
              <p class="param-desc">{{ item.description || "（无说明）" }}</p>
              <p class="param-rules">{{ ruleText(item) }}</p>
            </div>
            <div class="param-controls">
              <button class="ghost small" type="button" @click="toggle(item)">
                {{ item.enabled ? "停用" : "启用" }}
              </button>
              <button v-if="!item.builtin" class="ghost small danger" type="button" @click="remove(item)">
                删除
              </button>
            </div>
          </li>
        </ul>

        <p v-if="signals.length" class="params-hint">
          当前会让模型每轮观察：{{ signals.join("、") }}
        </p>

        <div class="params-actions">
          <button class="ghost" type="button" @click="showForm = !showForm">
            {{ showForm ? "收起" : "＋ 新增参数" }}
          </button>
          <button class="ghost danger" type="button" :disabled="saving" @click="restore">恢复默认</button>
        </div>

        <form v-if="showForm" class="param-form" @submit.prevent="submit">
          <div class="param-form-row">
            <label>
              类型
              <select v-model="draft.kind">
                <option value="dimension">评分维度</option>
                <option value="behavior">行为调节</option>
              </select>
            </label>
            <label>
              名称
              <input v-model="draft.label" maxlength="30" placeholder="例如：算法思维" />
            </label>
            <label v-if="draft.kind === 'dimension'">
              权重
              <input v-model.number="draft.weight" type="number" min="0" max="100" />
            </label>
          </div>

          <label class="param-form-wide">
            说明 / 考察点
            <textarea v-model="draft.description" rows="2" maxlength="300" placeholder="给面试官看的说明，也会进提示词" />
          </label>

          <div v-if="draft.kind === 'behavior'" class="param-form-row">
            <label>
              信号名
              <input v-model="draft.metric" placeholder="patience" />
            </label>
            <label>
              低于
              <input v-model.number="draft.below" type="number" min="0" max="100" />
            </label>
            <label>
              时长调整（分钟）
              <input v-model.number="draft.delta_minutes" type="number" min="-30" max="30" />
            </label>
          </div>

          <label v-if="draft.kind === 'behavior'" class="param-form-wide">
            触发说明
            <input v-model="draft.note" maxlength="60" placeholder="例如：多次犹豫、需重复确认" />
          </label>

          <button class="primary" type="submit" :disabled="saving">保存参数</button>
        </form>
      </template>
    </section>
  </div>
</template>


