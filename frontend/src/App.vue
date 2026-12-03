<script setup>
import { onMounted } from "vue";
import ChatWindow from "./components/ChatWindow.vue";
import ChatInput from "./components/ChatInput.vue";
import CameraPanel from "./components/CameraPanel.vue";
import { useChat } from "./composables/useChat";

const {
  messages,
  attachments,
  streaming,
  uploading,
  status,
  load,
  send,
  stop,
  reset,
  upload,
  removeAttachment,
} = useChat();

onMounted(load);
</script>

<template>
  <div class="app">
    <header class="header">
      <div>
        <h1>AI 面试官</h1>
        <p class="subtitle">上传简历 · 模拟面试 · 多轮追问</p>
      </div>
      <button class="ghost" @click="reset">新对话</button>
    </header>

    <CameraPanel />

    <ChatWindow :messages="messages" />

    <ChatInput
      :streaming="streaming"
      :uploading="uploading"
      :status="status"
      :attachments="attachments"
      @send="send"
      @stop="stop"
      @upload="upload"
      @remove-attachment="removeAttachment"
    />
  </div>
</template>
