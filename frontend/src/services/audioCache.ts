import type { Track } from '../types';

const CACHE_NAME = 'audiohub-audio-v1';
const META_DB_NAME = 'audiohub_audio_cache_meta';
const META_DB_VERSION = 1;
const STORE_NAME = 'entries';
const MAX_CACHE_BYTES = 500 * 1024 * 1024; // 500 MB rolling LRU cache
const CHUNK_SIZE = 256 * 1024; // 256 KB resumable chunks
const RETRY_DELAYS_MS = [500, 1500, 3000];

const recentKbpsSamples: number[] = [];

export function recordBandwidthSample(bytes: number, elapsedMs: number): void {
  if (bytes < 4096 || elapsedMs <= 0) return;
  const kbps = bytes / 1024 / (elapsedMs / 1000);
  if (!Number.isFinite(kbps) || kbps <= 0) return;
  recentKbpsSamples.push(kbps);
  if (recentKbpsSamples.length > 6) {
    recentKbpsSamples.shift();
  }
}

export function getMeasuredBandwidthKbps(): number | null {
  if (recentKbpsSamples.length === 0) return null;
  const sum = recentKbpsSamples.reduce((a, b) => a + b, 0);
  return sum / recentKbpsSamples.length;
}

export function shouldUseLowQualityStream(): boolean {
  if (typeof navigator === 'undefined') return false;
  const nav = navigator as any;
  const conn = nav.connection || nav.mozConnection || nav.webkitConnection;
  if (conn) {
    if (conn.saveData === true) return true;
    const eff = String(conn.effectiveType || '').toLowerCase();
    if (eff === 'slow-2g' || eff === '2g' || eff === '3g') return true;
    if (typeof conn.downlink === 'number' && conn.downlink > 0 && conn.downlink < 1.5) {
      return true;
    }
  }
  const measured = getMeasuredBandwidthKbps();
  if (measured !== null && measured < 250) {
    return true;
  }
  return false;
}

interface CacheMetaEntry {
  id: string;
  size: number;
  cachedAt: number;
  lastAccessedAt: number;
}

const inflightDownloads = new Map<string, Promise<boolean>>();
let activePrefetchController: AbortController | null = null;
let activePrefetchIds: string[] = [];

function cacheKeyUrl(trackId: string): string {
  return `https://audiohub.cache/track/${encodeURIComponent(trackId)}`;
}

function openMetaDb(): Promise<IDBDatabase> {
  return new Promise((resolve, reject) => {
    if (typeof indexedDB === 'undefined') {
      reject(new Error('IndexedDB unavailable'));
      return;
    }
    const req = indexedDB.open(META_DB_NAME, META_DB_VERSION);
    req.onupgradeneeded = () => {
      const db = req.result;
      if (!db.objectStoreNames.contains(STORE_NAME)) {
        db.createObjectStore(STORE_NAME, { keyPath: 'id' });
      }
    };
    req.onsuccess = () => resolve(req.result);
    req.onerror = () => reject(req.error);
  });
}

async function putMetaEntry(entry: CacheMetaEntry): Promise<void> {
  try {
    const db = await openMetaDb();
    await new Promise<void>((resolve) => {
      const tx = db.transaction(STORE_NAME, 'readwrite');
      tx.objectStore(STORE_NAME).put(entry);
      tx.oncomplete = () => resolve();
      tx.onerror = () => resolve();
    });
  } catch {}
}

async function touchMetaEntry(trackId: string): Promise<void> {
  try {
    const db = await openMetaDb();
    const tx = db.transaction(STORE_NAME, 'readwrite');
    const store = tx.objectStore(STORE_NAME);
    const req = store.get(trackId);
    req.onsuccess = () => {
      if (req.result) {
        store.put({ ...req.result, lastAccessedAt: Date.now() });
      }
    };
  } catch {}
}

async function getAllMetaEntries(): Promise<CacheMetaEntry[]> {
  try {
    const db = await openMetaDb();
    return await new Promise<CacheMetaEntry[]>((resolve) => {
      const tx = db.transaction(STORE_NAME, 'readonly');
      const req = tx.objectStore(STORE_NAME).getAll();
      req.onsuccess = () => resolve((req.result as CacheMetaEntry[]) || []);
      req.onerror = () => resolve([]);
    });
  } catch {
    return [];
  }
}

async function evictIfNeeded(): Promise<void> {
  try {
    if (typeof caches === 'undefined') return;
    const entries = await getAllMetaEntries();
    let total = entries.reduce((acc, e) => acc + (e.size || 0), 0);
    if (total <= MAX_CACHE_BYTES) return;

    // Sort least-recently-accessed first
    entries.sort((a, b) => a.lastAccessedAt - b.lastAccessedAt);
    const cache = await caches.open(CACHE_NAME);
    const db = await openMetaDb();

    for (const entry of entries) {
      if (total <= MAX_CACHE_BYTES * 0.85) break;
      await cache.delete(cacheKeyUrl(entry.id)).catch(() => {});
      try {
        const tx = db.transaction(STORE_NAME, 'readwrite');
        tx.objectStore(STORE_NAME).delete(entry.id);
      } catch {}
      total -= entry.size || 0;
    }
  } catch {}
}

export async function isTrackAudioCached(trackId: string): Promise<boolean> {
  if (!trackId || typeof caches === 'undefined') return false;
  try {
    const cache = await caches.open(CACHE_NAME);
    const match = await cache.match(cacheKeyUrl(trackId));
    return Boolean(match);
  } catch {
    return false;
  }
}

export async function getCachedAudioBlobUrl(trackId: string): Promise<string | null> {
  if (!trackId || typeof caches === 'undefined') return null;
  try {
    const cache = await caches.open(CACHE_NAME);
    const match = await cache.match(cacheKeyUrl(trackId));
    if (!match) return null;
    const blob = await match.blob();
    if (!blob || blob.size < 1024) return null;
    void touchMetaEntry(trackId);
    return URL.createObjectURL(blob);
  } catch {
    return null;
  }
}

async function fetchWithRetry(
  url: string,
  headers: Record<string, string>,
  signal?: AbortSignal,
): Promise<Response | null> {
  for (let attempt = 0; attempt <= RETRY_DELAYS_MS.length; attempt++) {
    if (signal?.aborted) return null;
    try {
      const res = await fetch(url, {
        mode: 'cors',
        credentials: 'omit',
        headers,
        signal,
      });
      if (res.ok || res.status === 206) {
        return res;
      }
      if (res.status >= 400 && res.status < 500 && res.status !== 408 && res.status !== 429) {
        return null;
      }
    } catch {
      if (signal?.aborted) return null;
    }
    if (attempt < RETRY_DELAYS_MS.length) {
      await new Promise((r) => setTimeout(r, RETRY_DELAYS_MS[attempt]));
    }
  }
  return null;
}

function parseContentRangeTotal(headerVal: string | null): number | null {
  if (!headerVal) return null;
  const slashIdx = headerVal.lastIndexOf('/');
  if (slashIdx === -1) return null;
  const totalStr = headerVal.slice(slashIdx + 1).trim();
  const total = Number(totalStr);
  return Number.isFinite(total) && total > 0 ? total : null;
}

export async function cacheTrackAudio(
  trackId: string,
  streamUrl: string,
  signal?: AbortSignal,
): Promise<boolean> {
  if (!trackId || !streamUrl || typeof caches === 'undefined') return false;
  if (streamUrl.startsWith('blob:') || streamUrl.startsWith('data:')) return true;

  if (await isTrackAudioCached(trackId)) {
    void touchMetaEntry(trackId);
    return true;
  }

  const existing = inflightDownloads.get(trackId);
  if (existing) return existing;

  const task = (async () => {
    try {
      const t0 = performance.now();
      const firstRes = await fetchWithRetry(
        streamUrl,
        { Range: `bytes=0-${CHUNK_SIZE - 1}` },
        signal,
      );
      if (!firstRes) return false;

      const ctype = (firstRes.headers.get('content-type') || 'audio/mp4').toLowerCase();
      if (ctype && !ctype.startsWith('audio/') && !ctype.includes('octet-stream') && !ctype.startsWith('video/')) {
        return false;
      }

      let finalBlob: Blob | null = null;

      if (firstRes.status === 200) {
        const blob = await firstRes.blob();
        recordBandwidthSample(blob.size, performance.now() - t0);
        if (blob.size >= 1024) finalBlob = blob;
      } else if (firstRes.status === 206) {
        const totalSize = parseContentRangeTotal(firstRes.headers.get('content-range'));
        const firstBuf = await firstRes.arrayBuffer();
        recordBandwidthSample(firstBuf.byteLength, performance.now() - t0);

        if (totalSize && firstBuf.byteLength > 0) {
          const chunks: BlobPart[] = [firstBuf];
          let offset = firstBuf.byteLength;

          while (offset < totalSize) {
            if (signal?.aborted) return false;
            const end = Math.min(offset + CHUNK_SIZE - 1, totalSize - 1);
            const ct0 = performance.now();
            const chunkRes = await fetchWithRetry(
              streamUrl,
              { Range: `bytes=${offset}-${end}` },
              signal,
            );
            if (!chunkRes) break;
            const buf = await chunkRes.arrayBuffer();
            recordBandwidthSample(buf.byteLength, performance.now() - ct0);
            if (buf.byteLength === 0) break;
            chunks.push(buf);
            offset += buf.byteLength;
          }

          if (offset >= totalSize) {
            finalBlob = new Blob(chunks, { type: ctype || 'audio/mp4' });
          }
        }
      }

      // Fallback to single fetch if server didn't provide Content-Range total
      if (!finalBlob && !signal?.aborted) {
        const ft0 = performance.now();
        const fullRes = await fetchWithRetry(streamUrl, {}, signal);
        if (fullRes && fullRes.status === 200) {
          const blob = await fullRes.blob();
          recordBandwidthSample(blob.size, performance.now() - ft0);
          if (blob.size >= 1024) finalBlob = blob;
        }
      }

      if (!finalBlob || finalBlob.size < 1024) return false;

      const cache = await caches.open(CACHE_NAME);
      const cachedResp = new Response(finalBlob, {
        status: 200,
        headers: {
          'Content-Type': finalBlob.type || 'audio/mp4',
          'Content-Length': String(finalBlob.size),
        },
      });
      await cache.put(cacheKeyUrl(trackId), cachedResp);

      const now = Date.now();
      await putMetaEntry({
        id: trackId,
        size: finalBlob.size,
        cachedAt: now,
        lastAccessedAt: now,
      });
      void evictIfNeeded();
      return true;
    } catch {
      return false;
    } finally {
      inflightDownloads.delete(trackId);
    }
  })();

  inflightDownloads.set(trackId, task);
  return task;
}

export function prefetchUpcomingTracks(
  upcomingTracks: Track[],
  getStreamUrl: (track: Track) => string,
): void {
  if (typeof caches === 'undefined') return;
  const targets = upcomingTracks.filter((t) => t && t.id).slice(0, 3);
  if (targets.length === 0) return;

  const targetIds = targets.map((t) => t.id);
  const sameWindow =
    targetIds.length === activePrefetchIds.length &&
    targetIds.every((id, idx) => id === activePrefetchIds[idx]);
  if (sameWindow) return;

  if (activePrefetchController) {
    activePrefetchController.abort();
  }
  const controller = new AbortController();
  activePrefetchController = controller;
  activePrefetchIds = targetIds;

  void (async () => {
    for (const track of targets) {
      if (controller.signal.aborted) break;
      await cacheTrackAudio(track.id, getStreamUrl(track), controller.signal);
    }
  })();
}

export async function getAudioCacheStats(): Promise<{ count: number; bytes: number }> {
  const entries = await getAllMetaEntries();
  return {
    count: entries.length,
    bytes: entries.reduce((sum, e) => sum + (e.size || 0), 0),
  };
}

export async function clearAudioCache(): Promise<void> {
  if (activePrefetchController) {
    activePrefetchController.abort();
    activePrefetchController = null;
    activePrefetchIds = [];
  }
  try {
    if (typeof caches !== 'undefined') {
      await caches.delete(CACHE_NAME);
    }
    const db = await openMetaDb();
    const tx = db.transaction(STORE_NAME, 'readwrite');
    tx.objectStore(STORE_NAME).clear();
  } catch {}
}
