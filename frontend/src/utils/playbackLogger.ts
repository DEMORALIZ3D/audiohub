import { getServerBaseUrl, isStandaloneApp, resolveApiUrl } from './apiConfig';
import { getNetworkInfo } from './networkUtils';

export interface PlaybackLogEntry {
  id: string;
  timestamp: string;
  level: 'info' | 'warn' | 'error' | 'success';
  category: 'playback' | 'network' | 'cache' | 'stream';
  message: string;
  details?: any;
}

interface TelemetryWireEvent {
  ts: number;
  user_id?: string;
  device_name?: string;
  network_type: string;
  track_id?: string;
  is_uploaded: boolean;
  event_type: string;
  level: string;
  duration_ms: number;
  details: string;
}

const MAX_LOGS = 100;
const logs: PlaybackLogEntry[] = [];
const listeners: Set<() => void> = new Set();
const pendingWireEvents: TelemetryWireEvent[] = [];
let flushTimer: ReturnType<typeof setTimeout> | null = null;

function inferEventType(
  level: PlaybackLogEntry['level'],
  category: PlaybackLogEntry['category'],
  message: string,
): string {
  const m = message.toLowerCase();
  if (category === 'cache' && (m.includes('instant') || m.includes('hit') || m.includes('cache'))) {
    return 'cache_hit';
  }
  if (m.includes('stall')) return 'stall';
  if (m.includes('retry') || m.includes('re-sync')) return 'retry';
  if (m.includes('unhandled promise')) return 'promise_rejection';
  if (m.includes('uncaught js')) return 'js_error';
  if (m.includes('image load failed')) return 'image_error';
  if (level === 'error') return 'error';
  return category;
}

async function flushTelemetryBatch(): Promise<void> {
  if (flushTimer) {
    clearTimeout(flushTimer);
    flushTimer = null;
  }
  if (pendingWireEvents.length === 0) return;
  if (typeof navigator !== 'undefined' && !navigator.onLine) return;
  if (isStandaloneApp() && !getServerBaseUrl()) return;

  const batch = pendingWireEvents.splice(0, 30);
  try {
    await fetch(resolveApiUrl('/api/v1/telemetry/client-events'), {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ events: batch }),
    });
  } catch {
    // Drop silently on offline/network failure so telemetry never degrades playback
  }
}

function scheduleFlush(immediate: boolean): void {
  if (immediate) {
    void flushTelemetryBatch();
    return;
  }
  if (flushTimer) return;
  flushTimer = setTimeout(() => {
    void flushTelemetryBatch();
  }, 15000);
}

export const playbackLogger = {
  log: (
    level: 'info' | 'warn' | 'error' | 'success',
    category: 'playback' | 'network' | 'cache' | 'stream',
    message: string,
    details?: any,
  ) => {
    const now = new Date();
    const timeStr = now.toLocaleTimeString([], {
      hour12: false,
      hour: '2-digit',
      minute: '2-digit',
      second: '2-digit',
    });
    const entry: PlaybackLogEntry = {
      id: Math.random().toString(36).substring(2, 9),
      timestamp: timeStr,
      level,
      category,
      message,
      details,
    };

    logs.unshift(entry);
    if (logs.length > MAX_LOGS) {
      logs.pop();
    }

    if (level === 'error') {
      console.error(`[AudioHub ${category.toUpperCase()}] ${message}`, details || '');
    } else if (level === 'warn') {
      console.warn(`[AudioHub ${category.toUpperCase()}] ${message}`, details || '');
    } else {
      console.log(`[AudioHub ${category.toUpperCase()}] ${message}`, details || '');
    }

    // Queue notable events (stalls, retries, errors, cache hits) for server observability
    const evType = inferEventType(level, category, message);
    if (level === 'warn' || level === 'error' || evType === 'cache_hit') {
      let userId: string | undefined;
      try {
        userId = localStorage.getItem('audiohub_user_id') || undefined;
      } catch {}
      const net = getNetworkInfo();
      pendingWireEvents.push({
        ts: Date.now() / 1000,
        user_id: userId,
        device_name: typeof navigator !== 'undefined' ? navigator.platform : 'web',
        network_type: net.isCellular ? `cellular:${net.effectiveType}` : net.effectiveType || 'wifi',
        is_uploaded: message.toLowerCase().includes('upl_'),
        event_type: evType,
        level,
        duration_ms: 0,
        details: message,
      });
      if (pendingWireEvents.length > 60) {
        pendingWireEvents.shift();
      }
      scheduleFlush(level === 'error' || pendingWireEvents.length >= 10);
    }

    listeners.forEach((cb) => {
      try {
        cb();
      } catch {}
    });
  },

  getLogs: () => [...logs],

  clear: () => {
    logs.length = 0;
    listeners.forEach((cb) => {
      try {
        cb();
      } catch {}
    });
  },

  subscribe: (callback: () => void) => {
    listeners.add(callback);
    return () => {
      listeners.delete(callback);
    };
  },
};

let globalErrorTrackingInitialized = false;
const failedImageTimestamps = new Map<string, number>();

export function initGlobalErrorTracking(): void {
  if (globalErrorTrackingInitialized || typeof window === 'undefined') return;
  globalErrorTrackingInitialized = true;

  window.addEventListener('error', (ev: ErrorEvent) => {
    const msg = ev.message || 'Unknown JS error';
    const src = ev.filename ? `${ev.filename}:${ev.lineno}:${ev.colno}` : '';
    playbackLogger.log('error', 'playback', `Uncaught JS error: ${msg}${src ? ` (${src})` : ''}`);
  });

  window.addEventListener('unhandledrejection', (ev: PromiseRejectionEvent) => {
    const reason = ev.reason instanceof Error ? ev.reason.message : String(ev.reason || 'Unknown');
    playbackLogger.log('error', 'network', `Unhandled promise rejection: ${reason}`);
  });

  window.addEventListener(
    'error',
    (ev: Event) => {
      const target = ev.target as HTMLElement | null;
      if (target && target.tagName === 'IMG') {
        const src = (target as HTMLImageElement).currentSrc || (target as HTMLImageElement).src || '';
        if (!src || src.startsWith('data:') || src.startsWith('blob:')) return;
        const now = Date.now();
        const last = failedImageTimestamps.get(src) || 0;
        if (now - last < 60000) return;
        if (failedImageTimestamps.size > 100) failedImageTimestamps.clear();
        failedImageTimestamps.set(src, now);
        playbackLogger.log('error', 'network', `Image load failed: ${src.slice(0, 180)}`);
      }
    },
    true,
  );
}
