<script setup>
defineProps({
  message: { type: Object, required: true },
});
</script>

<template>
  <div class="msg" :class="message.role">
    <div class="bubble" :class="{ streaming: message.streaming }">
      <details v-if="message.reasoning" class="reasoning">
        <summary>思考过程</summary>
        <pre>{{ message.reasoning }}</pre>
      </details>
      <span class="text">{{ message.content }}</span>
    </div>
  </div>
</template>
