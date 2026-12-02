import type { Track } from '../types';

const CACHE_NAME = 'audiohub-audio-v1';
const META_DB_NAME = 'audiohub_audio_cache_meta';
const META_DB_VERSION = 1;
const STORE_NAME = 'entries';
const MAX_CACHE_BYTES = 250 * 1024 * 1024; // 250 MB rolling cap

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
      const res = await fetch(streamUrl, {
        mode: 'cors',
        credentials: 'omit',
        signal,
      });
      if (!res.ok || res.status !== 200) return false;
      const ctype = (res.headers.get('content-type') || '').toLowerCase();
      if (ctype && !ctype.startsWith('audio/') && !ctype.includes('octet-stream') && !ctype.startsWith('video/')) {
        return false;
      }

      const clone = res.clone();
      const blob = await res.blob();
      if (!blob || blob.size < 1024) return false;

      const cache = await caches.open(CACHE_NAME);
      await cache.put(cacheKeyUrl(trackId), clone);

      const now = Date.now();
      await putMetaEntry({
        id: trackId,
        size: blob.size,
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
  const targets = upcomingTracks.filter((t) => t && t.id).slice(0, 2);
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
