import type React from 'react';
import { createContext, useCallback, useContext, useEffect, useRef, useState } from 'react';
import {
  isNativeCastSupported,
  NativeCast,
  type NativeCastDevice,
} from '../services/nativeCast';
import type { Track } from '../types';
import { getServerBaseUrl } from '../utils/apiConfig';
import { resolveTrackCoverUrl } from '../utils/formatters';

declare global {
  interface Window {
    __onGCastApiAvailable?: (isAvailable: boolean) => void;
    cast?: any;
    chrome?: any;
  }
}

function guessAudioMimeType(track: Track): string {
  const hint = `${track.id || ''} ${track.title || ''} ${(track as any).local_path || ''}`.toLowerCase();
  if (hint.includes('.flac')) return 'audio/flac';
  if (hint.includes('.wav')) return 'audio/wav';
  if (hint.includes('.ogg') || hint.includes('.opus')) return 'audio/ogg';
  if (hint.includes('.mp3') || track.source_type === 'local') return 'audio/mpeg';
  return 'audio/mp4';
}

interface CastContextType {
  isCastAvailable: boolean;
  isNativeCast: boolean;
  nativeDevices: NativeCastDevice[];
  scanNativeCastDevices: () => Promise<void>;
  connectNativeCastDevice: (routeId: string) => Promise<{ ok: boolean; error?: string }>;
  isConnected: boolean;
  castState: string;
  deviceName: string;
  castTime: number;
  castDuration: number;
  isCastPaused: boolean;
  requestSession: () => Promise<void>;
  endCurrentSession: () => void;
  castTrack: (track: Track, startTime?: number) => Promise<boolean>;
  castPlayOrPause: () => void;
  castSeek: (seconds: number) => void;
  castSetVolume: (volume: number) => void;
  registerCastTrackEndedHandler: (fn: (() => void) | null) => void;
}

const CastContext = createContext<CastContextType | null>(null);

export const CastProvider: React.FC<{ children: React.ReactNode }> = ({ children }) => {
  const isNativeCast = isNativeCastSupported();
  const [isCastAvailable, setIsCastAvailable] = useState(false);
  const [nativeDevices, setNativeDevices] = useState<NativeCastDevice[]>([]);
  const [isConnected, setIsConnected] = useState(false);
  const [castState, setCastState] = useState('NO_DEVICES_AVAILABLE');
  const [deviceName, setDeviceName] = useState('');
  const [castTime, setCastTime] = useState(0);
  const [castDuration, setCastDuration] = useState(0);
  const [isCastPaused, setIsCastPaused] = useState(false);

  const remotePlayerRef = useRef<any>(null);
  const remotePlayerControllerRef = useRef<any>(null);
  const onTrackEndedRef = useRef<(() => void) | null>(null);
  const lastPlayerStateRef = useRef<string | null>(null);
  const isLoadingCastRef = useRef<boolean>(false);
  const lastAdvanceTimeRef = useRef<number>(0);

  const registerCastTrackEndedHandler = useCallback((fn: (() => void) | null) => {
    onTrackEndedRef.current = fn;
  }, []);

  // Initialize Native Android Google Cast (Capacitor plugin) OR Web Cast SDK
  useEffect(() => {
    if (isNativeCast && NativeCast) {
      let mounted = true;
      const listeners: Array<{ remove: () => Promise<void> }> = [];

      const setupNative = async () => {
        try {
          const avail = await NativeCast.isAvailable();
          if (!mounted) return;
          setIsCastAvailable(Boolean(avail?.available));
          if (!avail?.available) return;

          const [{ devices }, status] = await Promise.all([
            NativeCast.getDevices().catch(() => ({ devices: [] })),
            NativeCast.getStatus().catch(() => ({ connected: false, deviceName: '' })),
          ]);
          if (!mounted) return;
          setNativeDevices(devices || []);
          setCastState(devices && devices.length > 0 ? 'NOT_CONNECTED' : 'NO_DEVICES_AVAILABLE');
          if (status.connected) {
            setIsConnected(true);
            setDeviceName(status.deviceName || 'Google Cast Speaker');
            setCastState('CONNECTED');
          }

          listeners.push(
            await NativeCast.addListener('devicesChanged', (data) => {
              const list = data?.devices || [];
              setNativeDevices(list);
              setCastState((prev) =>
                prev === 'CONNECTED'
                  ? 'CONNECTED'
                  : list.length > 0
                    ? 'NOT_CONNECTED'
                    : 'NO_DEVICES_AVAILABLE',
              );
            }),
          );

          listeners.push(
            await NativeCast.addListener('sessionStateChanged', (data) => {
              const connected = Boolean(data?.connected);
              setIsConnected(connected);
              setDeviceName(connected ? data.deviceName || 'Google Cast Speaker' : '');
              setCastState(connected ? 'CONNECTED' : 'NOT_CONNECTED');
            }),
          );

          listeners.push(
            await NativeCast.addListener('mediaStatusChanged', (data) => {
              setIsCastPaused(Boolean(data?.isPaused));
              if (typeof data?.currentTime === 'number') setCastTime(data.currentTime);
              if (typeof data?.duration === 'number' && data.duration > 0) {
                setCastDuration(data.duration);
              }
              if (data.playerState === 'PLAYING' || data.playerState === 'BUFFERING') {
                isLoadingCastRef.current = false;
              } else if (data.playerState === 'IDLE' && !isLoadingCastRef.current) {
                const now = Date.now();
                if (
                  (data.idleReason === 'FINISHED' || data.wasPlaying) &&
                  data.idleReason !== 'INTERRUPTED' &&
                  data.idleReason !== 'CANCELLED' &&
                  now - lastAdvanceTimeRef.current > 3500
                ) {
                  lastAdvanceTimeRef.current = now;
                  onTrackEndedRef.current?.();
                }
              }
            }),
          );
        } catch (err) {
          console.warn('NativeCast setup warning:', err);
        }
      };

      void setupNative();
      return () => {
        mounted = false;
        listeners.forEach((l) => void l.remove());
      };
    }
    const initCast = (isAvailable: boolean) => {
      if (!isAvailable || !window.cast?.framework || !window.chrome?.cast) {
        setIsCastAvailable(false);
        return;
      }

      try {
        const castContext = window.cast.framework.CastContext.getInstance();
        castContext.setOptions({
          receiverApplicationId: window.chrome.cast.media.DEFAULT_MEDIA_RECEIVER_APP_ID,
          autoJoinPolicy: window.chrome.cast.AutoJoinPolicy.ORIGIN_SCOPED,
        });

        const player = new window.cast.framework.RemotePlayer();
        const controller = new window.cast.framework.RemotePlayerController(player);

        remotePlayerRef.current = player;
        remotePlayerControllerRef.current = controller;
        setIsCastAvailable(true);

        // Listen for Cast State changes
        castContext.addEventListener(
          window.cast.framework.CastContextEventType.CAST_STATE_CHANGED,
          (event: any) => {
            setCastState(event.castState);
          },
        );

        // Listen for connection changes
        controller.addEventListener(
          window.cast.framework.RemotePlayerEventType.IS_CONNECTED_CHANGED,
          () => {
            const connected = player.isConnected;
            setIsConnected(connected);
            if (connected) {
              const session = castContext.getCurrentSession();
              setDeviceName(session?.getCastDevice()?.friendlyName || 'Google Cast Speaker');
            } else {
              setDeviceName('');
            }
          },
        );

        // Listen for pause / play changes
        controller.addEventListener(
          window.cast.framework.RemotePlayerEventType.IS_PAUSED_CHANGED,
          () => {
            setIsCastPaused(player.isPaused);
          },
        );

        // Listen for player state changes (detect track completion on Chromecast)
        controller.addEventListener(
          window.cast.framework.RemotePlayerEventType.PLAYER_STATE_CHANGED,
          () => {
            const state = player.playerState;
            const session = castContext.getCurrentSession();
            const mediaSession = session?.getMediaSession();
            const idleReason = mediaSession?.idleReason;

            if (state === 'PLAYING' || state === 'BUFFERING') {
              isLoadingCastRef.current = false;
            } else if (state === 'IDLE' && !isLoadingCastRef.current) {
              const now = Date.now();
              if (
                (idleReason === 'FINISHED' || lastPlayerStateRef.current === 'PLAYING') &&
                idleReason !== 'INTERRUPTED' &&
                idleReason !== 'CANCELLED' &&
                now - lastAdvanceTimeRef.current > 3500
              ) {
                lastAdvanceTimeRef.current = now;
                onTrackEndedRef.current?.();
              }
            }
            lastPlayerStateRef.current = state;
          },
        );

        // Listen for current time
        controller.addEventListener(
          window.cast.framework.RemotePlayerEventType.CURRENT_TIME_CHANGED,
          () => {
            const cur = player.currentTime || 0;
            const dur = player.duration || 0;
            setCastTime(cur);
            if (
              dur > 10 &&
              cur >= dur - 0.8 &&
              !isLoadingCastRef.current &&
              Date.now() - lastAdvanceTimeRef.current > 4000
            ) {
              lastAdvanceTimeRef.current = Date.now();
              onTrackEndedRef.current?.();
            }
          },
        );

        // Listen for duration
        controller.addEventListener(
          window.cast.framework.RemotePlayerEventType.DURATION_CHANGED,
          () => {
            setCastDuration(player.duration);
          },
        );
      } catch (err) {
        console.warn('Cast initialization warning:', err);
      }
    };

    if (window.cast?.framework) {
      initCast(true);
    } else {
      window.__onGCastApiAvailable = (isAvailable: boolean) => {
        initCast(isAvailable);
      };
    }
  }, [isNativeCast]);

  const scanNativeCastDevices = async () => {
    if (!isNativeCast || !NativeCast) return;
    try {
      const res = await NativeCast.startDiscovery();
      if (res?.devices) {
        setNativeDevices(res.devices);
      }
      setTimeout(() => {
        void NativeCast.stopDiscovery().catch(() => {});
      }, 10000);
    } catch (err) {
      console.warn('NativeCast discovery failed:', err);
    }
  };

  const connectNativeCastDevice = async (
    routeId: string,
  ): Promise<{ ok: boolean; error?: string }> => {
    if (!isNativeCast || !NativeCast) {
      return { ok: false, error: 'Native Cast unavailable' };
    }
    try {
      const res = await NativeCast.connect({ routeId });
      setIsConnected(Boolean(res?.connected));
      setDeviceName(res?.deviceName || 'Google Cast Speaker');
      setCastState('CONNECTED');
      return { ok: true };
    } catch (err: any) {
      return { ok: false, error: err?.message || 'Failed to connect to Chromecast' };
    }
  };

  const requestSession = async () => {
    if (isNativeCast) {
      await scanNativeCastDevices();
      window.dispatchEvent(new CustomEvent('audiohub:open-device-picker'));
      return;
    }
    if (!window.cast?.framework) {
      window.dispatchEvent(new CustomEvent('audiohub:open-device-picker'));
      return;
    }
    try {
      const castContext = window.cast.framework.CastContext.getInstance();
      await castContext.requestSession();
    } catch (e: any) {
      if (e !== 'cancel') {
        console.warn('Cast request session error:', e);
        window.dispatchEvent(new CustomEvent('audiohub:open-device-picker'));
      }
    }
  };

  const endCurrentSession = () => {
    if (isNativeCast && NativeCast) {
      void NativeCast.disconnect().catch(() => {});
      setIsConnected(false);
      setDeviceName('');
      setCastState(nativeDevices.length > 0 ? 'NOT_CONNECTED' : 'NO_DEVICES_AVAILABLE');
      return;
    }
    if (!window.cast?.framework) return;
    try {
      const castContext = window.cast.framework.CastContext.getInstance();
      castContext.endCurrentSession(true);
      setIsConnected(false);
      setDeviceName('');
    } catch (e) {
      console.warn('Cast end session error:', e);
    }
  };

  const castTrack = async (track: Track, startTime = 0): Promise<boolean> => {
    if (!isConnected) return false;

    const baseOrigin = getServerBaseUrl() || window.location.origin;
    const userId = localStorage.getItem('audiohub_user_id');
    const params = new URLSearchParams();
    if (userId) params.set('user_id', userId);
    if (track.title) params.set('title', track.title);
    if (track.artist) params.set('artist', track.artist);
    if (track.album) params.set('album', track.album);
    const qs = params.toString();
    const streamUrl = `${baseOrigin}/api/v1/stream/${track.id}${qs ? `?${qs}` : ''}`;
    const resolvedCover = resolveTrackCoverUrl(track);
    const fullCover =
      resolvedCover && resolvedCover.startsWith('/') ? `${baseOrigin}${resolvedCover}` : resolvedCover;
    const mimeType = guessAudioMimeType(track);

    if (isNativeCast && NativeCast) {
      try {
        isLoadingCastRef.current = true;
        setTimeout(() => {
          isLoadingCastRef.current = false;
        }, 5000);
        await NativeCast.loadMedia({
          url: streamUrl,
          contentType: mimeType,
          title: track.title || 'AudioHub Track',
          artist: track.artist || 'AudioHub',
          album: track.album || '',
          artworkUrl: fullCover || '',
          positionSeconds: startTime,
          autoplay: true,
        });
        return true;
      } catch (err) {
        isLoadingCastRef.current = false;
        console.error('NativeCast loadMedia failed:', err);
        return false;
      }
    }

    if (!window.cast?.framework || !window.chrome?.cast) {
      return false;
    }

    try {
      const castContext = window.cast.framework.CastContext.getInstance();
      const session = castContext.getCurrentSession();
      if (!session) return false;

      isLoadingCastRef.current = true;
      setTimeout(() => {
        isLoadingCastRef.current = false;
      }, 5000);

      const mediaInfo = new window.chrome.cast.media.MediaInfo(streamUrl, mimeType);
      mediaInfo.metadata = new window.chrome.cast.media.MusicTrackMediaMetadata();
      mediaInfo.metadata.title = track.title;
      mediaInfo.metadata.artist = track.artist;
      if (track.album) mediaInfo.metadata.albumName = track.album;
      if (fullCover) {
        mediaInfo.metadata.images = [{ url: fullCover }];
      }

      const request = new window.chrome.cast.media.LoadRequest(mediaInfo);
      request.currentTime = startTime;
      request.autoplay = true;

      await session.loadMedia(request);
      return true;
    } catch (err) {
      isLoadingCastRef.current = false;
      console.error('Failed to load media on Google Cast speaker:', err);
      return false;
    }
  };

  const castPlayOrPause = () => {
    if (isNativeCast && NativeCast) {
      if (isCastPaused) {
        void NativeCast.play().catch(() => {});
      } else {
        void NativeCast.pause().catch(() => {});
      }
      return;
    }
    if (remotePlayerControllerRef.current) {
      remotePlayerControllerRef.current.playOrPause();
    }
  };

  const castSeek = (seconds: number) => {
    if (isNativeCast && NativeCast) {
      void NativeCast.seek({ position: seconds }).catch(() => {});
      return;
    }
    if (remotePlayerRef.current && remotePlayerControllerRef.current) {
      remotePlayerRef.current.currentTime = seconds;
      remotePlayerControllerRef.current.seek();
    }
  };

  const castSetVolume = (vol: number) => {
    if (isNativeCast && NativeCast) {
      void NativeCast.setVolume({ level: Math.max(0, Math.min(1, vol)) }).catch(() => {});
      return;
    }
    if (remotePlayerRef.current && remotePlayerControllerRef.current) {
      remotePlayerRef.current.volumeLevel = Math.max(0, Math.min(1, vol));
      remotePlayerControllerRef.current.setVolumeLevel();
    }
  };

  return (
    <CastContext.Provider
      value={{
        isCastAvailable,
        isNativeCast,
        nativeDevices,
        scanNativeCastDevices,
        connectNativeCastDevice,
        isConnected,
        castState,
        deviceName,
        castTime,
        castDuration,
        isCastPaused,
        requestSession,
        endCurrentSession,
        castTrack,
        castPlayOrPause,
        castSeek,
        castSetVolume,
        registerCastTrackEndedHandler,
      }}
    >
      {children}
    </CastContext.Provider>
  );
};

export const useCast = () => {
  const context = useContext(CastContext);
  if (!context) {
    throw new Error('useCast must be used within a CastProvider');
  }
  return context;
};
