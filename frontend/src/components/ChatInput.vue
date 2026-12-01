<script setup>
import { ref } from "vue";

const props = defineProps({
  streaming: { type: Boolean, default: false },
  status: { type: String, default: "" },
});

const emit = defineEmits(["send", "stop"]);
const text = ref("");

function submit() {
  const value = text.value.trim();
  if (!value || props.streaming) return;
  emit("send", value);
  text.value = "";
}

function onKeydown(event) {
  if (event.key === "Enter" && (event.ctrlKey || event.metaKey)) {
    event.preventDefault();
    submit();
  }
}
</script>

<template>
  <div class="composer">
    <textarea
      v-model="text"
      placeholder="输入你的回答，Ctrl+Enter 发送"
      @keydown="onKeydown"
    ></textarea>

    <div class="toolbar">
      <button class="primary" :disabled="streaming || !text.trim()" @click="submit">
        发送
      </button>
      <button :disabled="!streaming" @click="emit('stop')">停止</button>
      <span class="status">{{ status }}</span>
    </div>
  </div>
</template>
