import { computed, onBeforeUnmount, ref } from "vue";

// 用户手动关掉摄像头后记住选择，下次进页面不再自动弹权限框
const AUTOSTART_KEY = "interview_camera_autostart";

export function useCamera() {
  const supported = ref(Boolean(navigator.mediaDevices?.getUserMedia));
  const secure = ref(window.isSecureContext);
  const status = ref("idle"); // idle | checking | requesting | ready | no-device | denied | busy | unsupported | error
  const error = ref("");
  const hasDevice = ref(false);
  const deviceLabel = ref("");
  const stream = ref(null);
  const autostart = ref(localStorage.getItem(AUTOSTART_KEY) !== "0");

  let disposed = false;

  const active = computed(() => Boolean(stream.value));

  const message = computed(() => {
    switch (status.value) {
      case "checking":
        return "正在检测摄像头…";
      case "requesting":
        return "已检测到摄像头，正在请求授权…";
      case "ready":
        return deviceLabel.value ? `摄像头已开启（${deviceLabel.value}）` : "摄像头已开启";
      case "no-device":
        return "没有检测到摄像头，可以只用文字继续面试";
      case "denied":
        return "摄像头权限被拒绝，可在地址栏左侧的权限图标里重新允许，再点「开启摄像头」";
      case "busy":
        return "摄像头被其它程序占用，关掉占用它的软件后再试";
      case "unsupported":
        return secure.value
          ? "当前浏览器不支持摄像头"
          : "摄像头需要 HTTPS 或 localhost 才能使用，当前页面不是安全上下文";
      case "error":
        return "摄像头打开失败";
      default:
        return hasDevice.value
          ? "检测到摄像头，点击开启"
          : "正在检查摄像头…";
    }
  });

  async function listVideoInputs() {
    const all = await navigator.mediaDevices.enumerateDevices();
    const inputs = all.filter((device) => device.kind === "videoinput");
    hasDevice.value = inputs.length > 0;
    return inputs;
  }

  async function open() {
    error.value = "";
    if (!supported.value) {
      status.value = "unsupported";
      return false;
    }
    if (!secure.value) {
      status.value = "unsupported";
      return false;
    }
    if (active.value) {
      status.value = "ready";
      return true;
    }

    status.value = "requesting";
    try {
      const media = await navigator.mediaDevices.getUserMedia({
        video: { width: { ideal: 1280 }, height: { ideal: 720 }, facingMode: "user" },
        audio: false,
      });
      if (disposed) {
        media.getTracks().forEach((track) => track.stop());
        return false;
      }

      stream.value = media;
      hasDevice.value = true;
      deviceLabel.value = media.getVideoTracks()[0]?.label || "";
      status.value = "ready";
      autostart.value = true;
      localStorage.setItem(AUTOSTART_KEY, "1");

      // 拿到权限后再枚举一次，这时设备名才不是空的
      listVideoInputs().catch(() => {});
      return true;
    } catch (err) {
      const name = err?.name || "";
      if (name === "NotAllowedError" || name === "SecurityError") {
        status.value = "denied";
      } else if (name === "NotFoundError" || name === "OverconstrainedError") {
        hasDevice.value = false;
        status.value = "no-device";
      } else if (name === "NotReadableError" || name === "AbortError") {
        status.value = "busy";
      } else {
        status.value = "error";
        error.value = err?.message || String(err);
      }
      return false;
    }
  }

  function close() {
    stream.value?.getTracks().forEach((track) => track.stop());
    stream.value = null;
    deviceLabel.value = "";
    if (status.value === "ready") status.value = "idle";
    autostart.value = false;
    localStorage.setItem(AUTOSTART_KEY, "0");
  }

  async function toggle() {
    if (active.value) {
      close();
      return false;
    }
    return open();
  }

  // 进页面时先看有没有摄像头；有设备且用户没主动关过，就直接请求权限
  async function check() {
    if (!supported.value || !secure.value) {
      status.value = "unsupported";
      return;
    }

    status.value = "checking";
    try {
      await listVideoInputs();
    } catch {
      // 个别浏览器在授权前不允许枚举，忽略，直接尝试打开
    }

    if (!hasDevice.value) {
      // 枚举为空时再试一次 getUserMedia：有些环境枚举被限制，但实际有摄像头
      await open();
      return;
    }
    if (!autostart.value) {
      status.value = "idle";
      return;
    }
    await open();
  }

  function handleDeviceChange() {
    listVideoInputs().catch(() => {});
    if (active.value) {
      const track = stream.value?.getVideoTracks()[0];
      if (track && track.readyState === "ended") {
        stream.value = null;
        status.value = "busy";
      }
    }
  }

  if (supported.value && navigator.mediaDevices?.addEventListener) {
    navigator.mediaDevices.addEventListener("devicechange", handleDeviceChange);
  }

  onBeforeUnmount(() => {
    disposed = true;
    navigator.mediaDevices?.removeEventListener?.("devicechange", handleDeviceChange);
    stream.value?.getTracks().forEach((track) => track.stop());
    stream.value = null;
  });

  return {
    supported,
    status,
    message,
    error,
    hasDevice,
    deviceLabel,
    stream,
    active,
    check,
    open,
    close,
    toggle,
  };
}
