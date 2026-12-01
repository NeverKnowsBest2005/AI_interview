<script setup>
import { nextTick, ref, watch } from "vue";
import MessageBubble from "./MessageBubble.vue";

const props = defineProps({
  messages: { type: Array, required: true },
});

const scroller = ref(null);

// 新消息、思考过程和正文的每一次增长都要滚到底部
watch(
  () => props.messages,
  async () => {
    await nextTick();
    const el = scroller.value;
    if (el) el.scrollTop = el.scrollHeight;
  },
  { deep: true }
);
</script>

<template>
  <div ref="scroller" class="chat">
    <p v-if="!messages.length" class="empty">先做个自我介绍吧</p>
    <MessageBubble v-for="message in messages" :key="message.id" :message="message" />
  </div>
</template>
