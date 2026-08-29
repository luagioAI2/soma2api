import { ref, onBeforeUnmount } from 'vue';
import { useToast } from './useToast';
import { freebuffAuthApi } from '../api/admin';
import { normalizeExternalHttpUrl } from '../utils/externalUrl';

interface FreebuffAuthPollingOptions {
  /** 后端轮询间隔（秒），默认 2 秒 */
  pollIntervalMs?: number;
  /** 最大等待时间（秒），默认 300 秒（5 分钟） */
  maxDurationSeconds?: number;
  /** 认证成功回调 */
  onSuccess?: () => void;
}

interface TauriInternals {
  invoke: (command: string, args?: Record<string, unknown>) => Promise<unknown>;
}

function isTauriEnvironment(): boolean {
  return typeof window !== 'undefined' && '__TAURI_INTERNALS__' in window;
}

async function openInSystemBrowser(url: string): Promise<void> {
  const internals = (window as unknown as { __TAURI_INTERNALS__?: TauriInternals })
    .__TAURI_INTERNALS__;
  if (!internals) {
    throw new Error('桌面环境不可用');
  }
  await internals.invoke('open_external', { url });
}

/**
 * FreeBuff CLI 认证轮询状态机。
 *
 * 流程：点击开始 → 打开登录页 → 轮询后端 → 登录完成自动保存凭证。
 * 每次轮询完成后才安排下一次，保证慢网络下不会出现并发轮询。
 */
export function useFreebuffAuthPolling(options: FreebuffAuthPollingOptions = {}) {
  const toast = useToast();
  const pollIntervalMs = options.pollIntervalMs ?? 2000;
  const maxDurationSeconds = options.maxDurationSeconds ?? 300;

  const authUrl = ref('');
  const starting = ref(false);
  const polling = ref(false);
  const elapsedSeconds = ref(0);
  const manualOpenRequired = ref(false);

  let pollTimer: ReturnType<typeof setTimeout> | null = null;
  let elapsedTimer: ReturnType<typeof setInterval> | null = null;
  let startedAtMs = 0;
  let deadlineMs = 0;
  let abortController: AbortController | null = null;
  let pollInFlight = false;
  let authWindow: Window | null = null;

  function reset(closeWindow = true): void {
    if (pollTimer !== null) {
      clearTimeout(pollTimer);
      pollTimer = null;
    }
    if (elapsedTimer !== null) {
      clearInterval(elapsedTimer);
      elapsedTimer = null;
    }
    if (abortController) {
      abortController.abort();
      abortController = null;
    }
    if (closeWindow && authWindow && !authWindow.closed) {
      try { authWindow.close(); } catch { /* 跨域窗口或浏览器策略可能拒绝关闭 */ }
    }
    authWindow = null;
    pollInFlight = false;
    polling.value = false;
    starting.value = false;
    authUrl.value = '';
    elapsedSeconds.value = 0;
    manualOpenRequired.value = false;
    startedAtMs = 0;
    deadlineMs = 0;
  }

  function preopenAuthWindow(): void {
    if (isTauriEnvironment()) {
      authWindow = null;
      return;
    }
    try {
      authWindow = window.open('about:blank', '_blank');
    } catch {
      authWindow = null;
    }
    manualOpenRequired.value = authWindow === null;
  }

  async function navigateAuthWindow(url: string): Promise<void> {
    if (isTauriEnvironment()) {
      try {
        await openInSystemBrowser(url);
        manualOpenRequired.value = false;
      } catch {
        manualOpenRequired.value = true;
      }
      return;
    }
    if (!authWindow || authWindow.closed) {
      authWindow = null;
      manualOpenRequired.value = true;
      return;
    }
    try {
      authWindow.opener = null;
      authWindow.location.href = url;
      manualOpenRequired.value = false;
    } catch {
      manualOpenRequired.value = true;
    }
  }

  async function openAuthUrl(): Promise<void> {
    if (!authUrl.value) return;
    if (isTauriEnvironment()) {
      await navigateAuthWindow(authUrl.value);
      return;
    }
    if (authWindow && !authWindow.closed) {
      try { authWindow.close(); } catch { /* ignore */ }
    }
    preopenAuthWindow();
    if (authWindow) await navigateAuthWindow(authUrl.value);
  }

  async function start(): Promise<void> {
    if (starting.value || polling.value) return;
    reset();
    preopenAuthWindow();
    starting.value = true;
    const controller = new AbortController();
    abortController = controller;

    try {
      const result = await freebuffAuthApi.startAuth(controller.signal);
      if (!isCurrentController(controller)) return;

      if (!result.login_url) {
        reset();
        toast.error(result.detail || 'FreeBuff 认证启动失败');
        return;
      }

      const safeUrl = normalizeExternalHttpUrl(result.login_url);
      if (!safeUrl) {
        reset();
        toast.error('FreeBuff 返回的登录链接无效');
        return;
      }

      const expiresAt = result.expires_at ?? (Math.floor(Date.now() / 1000) + maxDurationSeconds);

      authUrl.value = safeUrl;
      polling.value = true;
      starting.value = false;
      startedAtMs = Date.now();
      deadlineMs = expiresAt * 1000;
      elapsedSeconds.value = 0;

      await navigateAuthWindow(authUrl.value);

      elapsedTimer = setInterval(() => {
        elapsedSeconds.value = Math.floor((Date.now() - startedAtMs) / 1000);
        if (Date.now() >= deadlineMs) {
          reset();
          toast.warning('FreeBuff 认证等待超时，请重试');
          return;
        }
        if (authWindow?.closed) {
          authWindow = null;
          manualOpenRequired.value = true;
        }
      }, 1000);

      await poll();
    } catch (error) {
      if ((error as Error)?.name === 'AbortError' || !isCurrentController(controller)) return;
      reset();
      toast.error(error instanceof Error ? error.message : 'FreeBuff 认证启动失败');
    } finally {
      if (abortController === controller) starting.value = false;
    }
  }

  async function poll(): Promise<void> {
    if (!polling.value || pollInFlight) return;
    const controller = abortController!;
    if (deadlineMs > 0 && Date.now() >= deadlineMs) {
      reset();
      toast.warning('FreeBuff 认证等待超时，请重试');
      return;
    }

    pollInFlight = true;
    try {
      const result = await freebuffAuthApi.pollAuth(controller.signal);
      if (!isCurrentController(controller) || !polling.value) return;

      if (result.completed) {
        reset(false);
        toast.success('FreeBuff 认证成功');
        options.onSuccess?.();
        return;
      }

      // 未完成，继续轮询
    } catch (error) {
      if ((error as Error)?.name === 'AbortError' || !isCurrentController(controller)) return;
      // 轮询出错时重置状态并提示
      reset();
      toast.error(error instanceof Error ? error.message : 'FreeBuff 认证轮询失败');
      return;
    } finally {
      if (abortController === controller) {
        pollInFlight = false;
        scheduleNextPoll();
      }
    }
  }

  function scheduleNextPoll(): void {
    const remainingMs = deadlineMs - Date.now();
    if (remainingMs <= 0) {
      reset();
      toast.warning('FreeBuff 认证等待超时，请重试');
      return;
    }
    pollTimer = setTimeout(() => {
      pollTimer = null;
      void poll();
    }, Math.min(pollIntervalMs, remainingMs));
  }

  function isCurrentController(controller: AbortController): boolean {
    return abortController === controller && !controller.signal.aborted;
  }

  async function cancel(): Promise<void> {
    reset();
    try {
      await freebuffAuthApi.cancelAuth();
    } catch {
      // 后端仍会按 TTL 清理。
    }
  }

  onBeforeUnmount(() => {
    reset();
    void freebuffAuthApi.cancelAuth().catch(() => {});
  });

  return {
    authUrl,
    starting,
    polling,
    elapsedSeconds,
    manualOpenRequired,
    start,
    cancel,
    openAuthUrl,
  };
}
