/**
 * Centralized formatting utilities for AudioHub
 */
import { resolveApiUrl } from './apiConfig';

/**
 * Formats seconds into mm:ss or h:mm:ss string.
 * Examples:
 *   formatTime(45) -> "0:45"
 *   formatTime(228) -> "3:48"
 *   formatTime(3665) -> "1:01:05"
 */
export function formatTime(seconds: number | null | undefined): string {
  if (seconds == null || isNaN(seconds) || seconds <= 0) {
    return '0:00';
  }

  const totalSecs = Math.floor(seconds);
  const hrs = Math.floor(totalSecs / 3600);
  const mins = Math.floor((totalSecs % 3600) / 60);
  const secs = totalSecs % 60;

  const paddedSecs = secs.toString().padStart(2, '0');

  if (hrs > 0) {
    const paddedMins = mins.toString().padStart(2, '0');
    return `${hrs}:${paddedMins}:${paddedSecs}`;
  }

  return `${mins}:${paddedSecs}`;
}

/**
 * Alias for formatTime for track duration display
 */
export const formatDuration = formatTime;

/**
 * Formats total playlist/album duration into a human readable description.
 * Examples:
 *   formatPlaylistDuration(180) -> "3 min"
 *   formatPlaylistDuration(4500) -> "1 hr 15 min"
 */
export function formatPlaylistDuration(totalSeconds: number | null | undefined): string {
  if (!totalSeconds || isNaN(totalSeconds) || totalSeconds <= 0) {
    return '0 min';
  }

  const hrs = Math.floor(totalSeconds / 3600);
  const mins = Math.floor((totalSeconds % 3600) / 60);

  if (hrs > 0) {
    return mins > 0 ? `${hrs} hr ${mins} min` : `${hrs} hr`;
  }

  return `${mins} min`;
}

/**
 * Formats bytes into a human-readable string (KB, MB, GB).
 */
export function formatBytes(bytes: number | null | undefined, decimals = 1): string {
  if (!bytes || isNaN(bytes) || bytes <= 0) return '0 B';

  const k = 1024;
  const dm = decimals < 0 ? 0 : decimals;
  const sizes = ['B', 'KB', 'MB', 'GB', 'TB'];

  const i = Math.floor(Math.log(bytes) / Math.log(k));
  const safeI = Math.min(i, sizes.length - 1);

  return `${parseFloat((bytes / k ** safeI).toFixed(dm))} ${sizes[safeI]}`;
}

/**
 * Formats large numbers compactly (e.g. 1.2M, 45K).
 */
export function formatCompactNumber(num: number | null | undefined): string {
  if (!num || isNaN(num) || num <= 0) return '0';
  if (num >= 1_000_000) {
    return `${(num / 1_000_000).toFixed(1).replace(/\.0$/, '')}M`;
  }
  if (num >= 1_000) {
    return `${(num / 1_000).toFixed(1).replace(/\.0$/, '')}K`;
  }
  return num.toString();
}

/**
 * Normalizes and resolves a guaranteed album art URL for a track.
 * - Strips expiring '?sqp=...' query params from YouTube i.ytimg.com thumbnails
 * - Upgrades low-res w60/w120 googleusercontent thumbnails to w544-h544
 * - Synthesizes direct YouTube thumbnail if track ID starts with 'yt_'
 * - Falls back to the backend '/api/v1/tracks/{id}/cover' on-demand resolver
 */
export function resolveTrackCoverUrl(
  track?: {
    id?: string;
    cover_url?: string | null;
    title?: string;
    artist?: string;
    source_id?: string;
  } | null,
  fallbackTrack?: {
    id?: string;
    cover_url?: string | null;
    source_id?: string;
  } | null,
): string {
  if (!track && !fallbackTrack) return '';

  const sameTrack = !track?.id || !fallbackTrack?.id || track.id === fallbackTrack.id;
  let rawUrl =
    (track?.cover_url && track.cover_url.trim()) ||
    (sameTrack && fallbackTrack?.cover_url ? fallbackTrack.cover_url.trim() : '') ||
    '';

  if (rawUrl) {
    if (rawUrl.includes('i.ytimg.com/vi/') && rawUrl.includes('?')) {
      rawUrl = rawUrl.split('?')[0];
    } else if (rawUrl.includes('googleusercontent.com/')) {
      rawUrl = rawUrl.replace(/=w\d+-h\d+([^&\s]*)/, '=w544-h544$1');
    } else if (rawUrl.startsWith('/')) {
      return resolveApiUrl(rawUrl);
    }
    return rawUrl;
  }

  const tid = track?.id || (sameTrack ? fallbackTrack?.id : '') || '';
  const sid = track?.source_id || (sameTrack ? fallbackTrack?.source_id : '') || '';

  if (tid.startsWith('yt_') && tid.length > 3) {
    return `https://i.ytimg.com/vi/${tid.slice(3)}/hqdefault.jpg`;
  }
  if (
    sid &&
    sid.length === 11 &&
    !/^\d+$/.test(sid) &&
    sid !== 'QQp0uV11d1g' &&
    sid !== 'PzsCRfat_QQ'
  ) {
    return `https://i.ytimg.com/vi/${sid}/hqdefault.jpg`;
  }
  if (tid) {
    const params = new URLSearchParams();
    if (track?.title) params.set('title', track.title);
    if (track?.artist) params.set('artist', track.artist);
    const qs = params.toString();
    return resolveApiUrl(`/api/v1/tracks/${encodeURIComponent(tid)}/cover${qs ? `?${qs}` : ''}`);
  }

  return '';
}

/**
 * Merges a remote device track with the local PlayerContext track so that
 * title, artist, album, duration, and cover_url are always complete when casting.
 */
export function resolveDisplayTrack<
  T extends {
    id?: string;
    title?: string;
    artist?: string;
    album?: string;
    cover_url?: string | null;
    duration_seconds?: number;
    source_id?: string;
  },
>(remoteTrack?: T | null, localTrack?: T | null): T | null {
  const base = remoteTrack || localTrack;
  if (!base) return null;

  const isSame = !remoteTrack || !localTrack || !remoteTrack.id || remoteTrack.id === localTrack.id;

  const title =
    (remoteTrack?.title && remoteTrack.title !== 'Unknown Track' && remoteTrack.title !== 'Music'
      ? remoteTrack.title
      : isSame && localTrack?.title
        ? localTrack.title
        : remoteTrack?.title || localTrack?.title) || 'Unknown Track';

  const artist =
    (remoteTrack?.artist &&
    remoteTrack.artist !== 'Unknown Artist' &&
    remoteTrack.artist !== 'AudioHub'
      ? remoteTrack.artist
      : isSame && localTrack?.artist
        ? localTrack.artist
        : remoteTrack?.artist || localTrack?.artist) || 'Unknown Artist';

  const album = remoteTrack?.album || (isSame ? localTrack?.album : undefined) || '';

  const duration_seconds =
    remoteTrack?.duration_seconds || (isSame ? localTrack?.duration_seconds : 0) || 0;

  const merged: T = {
    ...(isSame && localTrack ? localTrack : ({} as T)),
    ...base,
    title,
    artist,
    album,
    duration_seconds,
  };

  merged.cover_url = resolveTrackCoverUrl(merged, isSame ? localTrack : null);
  return merged;
}
