<script setup>
import { onMounted, ref, watch } from "vue";
import { useCamera } from "../composables/useCamera";

const video = ref(null);
const { status, message, error, hasDevice, stream, active, check, open, close } = useCamera();

onMounted(check);

watch(
  stream,
  async (media) => {
    const element = video.value;
    if (!element) return;
    if (!media) {
      element.srcObject = null;
      return;
    }
    element.srcObject = media;
    try {
      await element.play();
    } catch {
      // muted + playsinline 一般不会被拦截；真被拦截就停在首帧，不影响授权状态
    }
  },
  { flush: "post" },
);
</script>

<template>
  <section class="camera" :class="`is-${status}`">
    <video
      ref="video"
      class="camera-video"
      :class="{ hidden: !active }"
      autoplay
      muted
      playsinline
    ></video>

    <div class="camera-body">
      <p class="camera-title">
        摄像头
        <span v-if="hasDevice" class="camera-dot" :class="{ on: active }"></span>
      </p>
      <p class="camera-msg">{{ message }}</p>
      <p v-if="error" class="camera-error">{{ error }}</p>
    </div>

    <div class="camera-actions">
      <button
        v-if="!active"
        :disabled="status === 'requesting' || status === 'checking'"
        @click="open"
      >
        {{
          status === "requesting"
            ? "等待授权…"
            : status === "checking"
              ? "检测中…"
              : "开启摄像头"
        }}
      </button>
      <button v-else @click="close">关闭摄像头</button>
    </div>
  </section>
</template>

