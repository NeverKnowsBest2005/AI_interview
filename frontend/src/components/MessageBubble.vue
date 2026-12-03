<script setup>
import { computed } from "vue";
import { renderMarkdown } from "../utils/markdown";

const props = defineProps({
  message: { type: Object, required: true },
});

// 模型偶尔会带 ** 或列表标记，这里统一渲染成 HTML，气泡里不再出现原始符号
const html = computed(() => renderMarkdown(props.message.content));
</script>

<template>
  <div class="msg" :class="message.role">
    <div class="bubble" :class="{ streaming: message.streaming }">
      <details v-if="message.reasoning" class="reasoning">
        <summary>思考过程</summary>
        <pre>{{ message.reasoning }}</pre>
      </details>
      <div class="text" v-html="html"></div>
    </div>
  </div>
</template>
