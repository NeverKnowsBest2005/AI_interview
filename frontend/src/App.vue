<script setup>
import { onMounted } from "vue";
import ChatWindow from "./components/ChatWindow.vue";
import ChatInput from "./components/ChatInput.vue";
import { useChat } from "./composables/useChat";

const { messages, streaming, status, load, send, stop, reset } = useChat();

onMounted(load);
</script>

<template>
  <div class="app">
    <header class="header">
      <div>
        <h1>AI 面试官</h1>
        <p class="subtitle">模拟面试 · 支持多轮追问</p>
      </div>
      <button class="ghost" @click="reset">新对话</button>
    </header>

    <ChatWindow :messages="messages" />

    <ChatInput :streaming="streaming" :status="status" @send="send" @stop="stop" />
  </div>
</template>
