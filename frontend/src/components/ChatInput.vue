<script setup>
import { ref } from "vue";

const props = defineProps({
  streaming: { type: Boolean, default: false },
  uploading: { type: Boolean, default: false },
  status: { type: String, default: "" },
  attachments: { type: Array, default: () => [] },
});

const emit = defineEmits(["send", "stop", "upload", "remove-attachment"]);

const text = ref("");
const picker = ref(null);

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

function chooseFile() {
  if (props.uploading || props.streaming) return;
  picker.value?.click();
}

function onFileChange(event) {
  const file = event.target.files?.[0];
  event.target.value = ""; // 同一个文件再选一次也要能触发 change
  if (file) emit("upload", file);
}
</script>

<template>
  <div class="composer">
    <div v-if="attachments.length" class="attachments">
      <span v-for="file in attachments" :key="file.id" class="chip">
        📄 {{ file.filename }}
        <button
          class="chip-remove"
          type="button"
          title="移除这份文件"
          @click="emit('remove-attachment', file.id)"
        >
          ×
        </button>
      </span>
    </div>

    <textarea
      v-model="text"
      placeholder="输入你的回答，Ctrl+Enter 发送"
      @keydown="onKeydown"
    ></textarea>

    <div class="toolbar">
      <button :disabled="streaming || uploading" @click="chooseFile">
        {{ uploading ? "解析中…" : "📎 上传简历" }}
      </button>
      <input
        ref="picker"
        class="hidden-file"
        type="file"
        accept=".pdf,.docx,.doc,.txt,.md"
        @change="onFileChange"
      />

      <button class="primary" :disabled="streaming || !text.trim()" @click="submit">
        发送
      </button>
      <button :disabled="!streaming" @click="emit('stop')">停止</button>
      <span class="status">{{ status }}</span>
    </div>
  </div>
</template>
