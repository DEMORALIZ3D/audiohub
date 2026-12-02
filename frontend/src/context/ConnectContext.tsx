import type React from 'react';
import { createContext, useContext, useEffect, useMemo, useRef, useState } from 'react';
import type { ConnectDevice, Track } from '../types';
import { getServerBaseUrl } from '../utils/apiConfig';
import { detectDeviceNameFromUa, detectDeviceTypeFromUa } from '../utils/deviceUtils';
import { resolveDisplayTrack } from '../utils/formatters';
import { timeSync } from '../utils/timeSync';
import { usePlayer } from './PlayerContext';

interface ConnectContextType {
  currentDeviceId: string;
  currentDeviceName: string;
  onlineDevices: ConnectDevice[];
  activeRemoteDevice: ConnectDevice | null;
  isRemoteControlActive: boolean;
  setIsRemoteControlActive: (active: boolean) => void;
  selectRemoteDevice: (deviceId: string) => void;
  remoteTogglePlay: () => void;
  remotePlay: () => void;
  remotePause: () => void;
  remoteNext: () => void;
  remotePrev: () => void;
  remoteSeek: (position: number) => void;
  remoteSetVolume: (volume: number) => void;
  remotePlayTrack: (track: Track, queue?: Track[]) => void;
  takeOverPlaybackLocally: () => void;
  transferPlayback: (targetDeviceId: string) => Promise<{ ok: boolean; error?: string }>;
  controlRemoteDevice: (
    targetDeviceId: string,
    action: string,
    data?: any,
  ) => Promise<{ ok: boolean; error?: string }>;
  refreshDevices: () => Promise<void>;

  // Synchronized Multi-Device Speaker Group (Party Mode)
  isPartyMode: boolean;
  togglePartyMode: () => void;
  bluetoothOffsetMs: number;
  setBluetoothOffsetMs: (offset: number) => void;
  syncDeltaMs: number | null;
  broadcastPartySync: (
    action: string,
    track?: Track | null,
    position?: number,
    is_playing?: boolean,
  ) => void;
}

const ConnectContext = createContext<ConnectContextType | null>(null);

function getOrCreateDeviceId(): string {
  try {
    let id = localStorage.getItem('audiohub_device_id');
    if (!id) {
      id = `dev_${Math.random().toString(36).substring(2, 10)}_${Date.now().toString(36)}`;
      localStorage.setItem('audiohub_device_id', id);
    }
    return id;
  } catch {
    return `dev_${Math.random().toString(36).substring(2, 10)}`;
  }
}

export const ConnectProvider: React.FC<{ children: React.ReactNode }> = ({ children }) => {
  const [currentDeviceId] = useState<string>(getOrCreateDeviceId);
  const [currentDeviceName] = useState<string>(() =>
    typeof navigator !== 'undefined' ? detectDeviceNameFromUa(navigator.userAgent) : 'Web Player',
  );
  const [onlineDevices, setOnlineDevices] = useState<ConnectDevice[]>([]);
  const [selectedRemoteDeviceId, setSelectedRemoteDeviceId] = useState<string | null>(null);
  const [isRemoteControlActive, setIsRemoteControlActive] = useState<boolean>(false);

  // Synchronized Multi-Device Speaker Group (Party Mode)
  const [isPartyMode, setIsPartyMode] = useState<boolean>(() => {
    try {
      return localStorage.getItem('audiohub_party_mode') === 'true';
    } catch {
      return false;
    }
  });

  const [bluetoothOffsetMs, setBluetoothOffsetMsState] = useState<number>(() => {
    try {
      return Number(localStorage.getItem('audiohub_bt_offset') || 0);
    } catch {
      return 0;
    }
  });

  const [syncDeltaMs, setSyncDeltaMs] = useState<number | null>(null);
  const isPartyModeRef = useRef(isPartyMode);
  isPartyModeRef.current = isPartyMode;
  const isPartyMasterRef = useRef<boolean>(false);

  const partyMasterStateRef = useRef<{
    masterStartPosition: number;
    scheduledStartTime: number;
    track: Track | null;
  } | null>(null);

  const setBluetoothOffsetMs = (offset: number) => {
    setBluetoothOffsetMsState(offset);
    try {
      localStorage.setItem('audiohub_bt_offset', String(offset));
    } catch {}
  };

  const {
    currentTrack,
    isPlaying,
    currentTime,
    duration,
    volume,
    queue,
    playTrack,
    togglePlay,
    seek,
    setVolume,
    nextTrack,
    prevTrack,
    registerPlayInterceptor,
    syncRemoteTrackChange,
    setPlaybackRate,
    activeRoom,
  } = usePlayer();

  const activeRoomRef = useRef(activeRoom);
  activeRoomRef.current = activeRoom;

  const wsRef = useRef<WebSocket | null>(null);
  const reconnectTimeoutRef = useRef<any>(null);
  const isPlayingRef = useRef(isPlaying);
  isPlayingRef.current = isPlaying;

  // Refs for WebSocket message handlers to avoid stale closures
  const isRemoteControlActiveRef = useRef(isRemoteControlActive);
  isRemoteControlActiveRef.current = isRemoteControlActive;
  const selectedRemoteDeviceIdRef = useRef(selectedRemoteDeviceId);
  selectedRemoteDeviceIdRef.current = selectedRemoteDeviceId;
  const nextTrackRef = useRef(nextTrack);
  nextTrackRef.current = nextTrack;
  const prevTrackRef = useRef(prevTrack);
  prevTrackRef.current = prevTrack;
  const playTrackRef = useRef(playTrack);
  playTrackRef.current = playTrack;
  const togglePlayRef = useRef(togglePlay);
  togglePlayRef.current = togglePlay;
  const seekRef = useRef(seek);
  seekRef.current = seek;
  const setVolumeRef = useRef(setVolume);
  setVolumeRef.current = setVolume;
  const syncRemoteTrackChangeRef = useRef(syncRemoteTrackChange);
  syncRemoteTrackChangeRef.current = syncRemoteTrackChange;
  const currentTrackRef = useRef(currentTrack);
  currentTrackRef.current = currentTrack;

  const broadcastPartySync = (
    action: string,
    track?: Track | null,
    position?: number,
    is_playing: boolean = true,
  ) => {
    isPartyMasterRef.current = true;
    const now = timeSync.getNow();
    const scheduledStart = now + 0.6; // 600ms network & audio buffer lead time
    const pos = typeof position === 'number' ? position : currentTime;
    const t = track !== undefined ? track : currentTrack;

    partyMasterStateRef.current = {
      masterStartPosition: pos,
      scheduledStartTime: scheduledStart,
      track: t,
    };

    const roomCode = activeRoomRef.current?.code;
    const payload = {
      type: 'party_broadcast',
      action,
      scheduled_start: scheduledStart,
      track: t,
      position: pos,
      is_playing,
      room_code: roomCode,
    };

    if (wsRef.current && wsRef.current.readyState === WebSocket.OPEN) {
      wsRef.current.send(JSON.stringify(payload));
    }

    fetch('/api/v1/connect/party_broadcast', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        user_id: localStorage.getItem('audiohub_user_id') || undefined,
        room_code: roomCode,
        from_device_id: currentDeviceId,
        action,
        scheduled_start: scheduledStart,
        track: t,
        position: pos,
        is_playing,
      }),
    }).catch(() => {});
  };

  const togglePartyMode = () => {
    setIsPartyMode((prev) => {
      const next = !prev;
      try {
        localStorage.setItem('audiohub_party_mode', String(next));
      } catch {}
      if (next && isPlayingRef.current && currentTrack) {
        broadcastPartySync('play', currentTrack, currentTime, true);
      } else if (!next) {
        setPlaybackRate(1.0);
        setSyncDeltaMs(null);
      }
      return next;
    });
  };

  // Phase-Locked Loop (PLL) micro-adjustments for Speaker Group synchronization
  useEffect(() => {
    if (!isPartyMode || !isPlaying) {
      setSyncDeltaMs(null);
      setPlaybackRate(1.0);
      return;
    }

    const pllInterval = setInterval(() => {
      if (isPartyMasterRef.current) {
        setSyncDeltaMs(0);
        setPlaybackRate(1.0);
        return;
      }

      if (!partyMasterStateRef.current) {
        return;
      }

      const driftSeconds = timeSync.calculateDrift(
        currentTime,
        partyMasterStateRef.current.masterStartPosition,
        partyMasterStateRef.current.scheduledStartTime,
        bluetoothOffsetMs,
      );
      const driftMs = Math.round(driftSeconds * 1000);
      setSyncDeltaMs(driftMs);

      if (Math.abs(driftMs) <= 12) {
        setPlaybackRate(1.0);
      } else if (Math.abs(driftMs) > 160) {
        const targetPos = currentTime - driftSeconds;
        seek(Math.max(0, targetPos));
        setPlaybackRate(1.0);
      } else if (driftMs > 12) {
        setPlaybackRate(0.992);
      } else if (driftMs < -12) {
        setPlaybackRate(1.008);
      }
    }, 1200);

    return () => {
      clearInterval(pllInterval);
      setPlaybackRate(1.0);
    };
  }, [isPartyMode, isPlaying, currentTime, bluetoothOffsetMs]);

  // Find active remote device (either user selected or actively playing)
  const activeRemoteDevice = useMemo(() => {
    if (selectedRemoteDeviceId) {
      const found = onlineDevices.find(
        (d) => d.id === selectedRemoteDeviceId && !d.is_current_device,
      );
      if (found) return found;
    }
    return (
      onlineDevices.find(
        (d) => !d.is_current_device && (d.is_playing || (d.is_active && d.current_track)),
      ) || null
    );
  }, [onlineDevices, selectedRemoteDeviceId]);

  const activeRemoteDeviceRef = useRef(activeRemoteDevice);
  activeRemoteDeviceRef.current = activeRemoteDevice;

  // Holds short-lived optimistic state for Cast/DLNA devices while _do_play connects
  const optimisticLockRef = useRef<
    Record<
      string,
      {
        track?: Track | null;
        is_playing?: boolean;
        position_seconds?: number;
        expiresAt: number;
      }
    >
  >({});

  const mergeIncomingDeviceList = (
    incomingRaw: any[],
    prevDevices: ConnectDevice[],
    preserveMissingNetDevs = false,
  ): ConnectDevice[] => {
    const now = Date.now();
    const mapped: ConnectDevice[] = incomingRaw.map((raw: any) => {
      const d: ConnectDevice = {
        ...raw,
        is_current_device: raw.id === currentDeviceId,
      };
      const prevDev = prevDevices.find((p) => p.id === d.id);
      const lock = optimisticLockRef.current[d.id];

      if (lock && now < lock.expiresAt) {
        if (lock.track && (!d.current_track || d.current_track.id !== lock.track.id)) {
          d.current_track = lock.track;
          d.is_playing = lock.is_playing ?? true;
          d.is_active = true;
          if (typeof lock.position_seconds === 'number') {
            d.position_seconds = lock.position_seconds;
          }
          if (lock.track.duration_seconds && !d.duration_seconds) {
            d.duration_seconds = lock.track.duration_seconds;
          }
        } else if (typeof lock.is_playing === 'boolean' && !lock.track) {
          d.is_playing = lock.is_playing;
        }
      }

      if (d.current_track) {
        const fallback =
          (currentTrackRef.current?.id === d.current_track.id ? currentTrackRef.current : null) ||
          (prevDev?.current_track?.id === d.current_track.id ? prevDev.current_track : null);
        d.current_track = resolveDisplayTrack(d.current_track, fallback) || d.current_track;
      }
      return d;
    });

    if (preserveMissingNetDevs) {
      const incomingIds = new Set(mapped.map((d) => d.id));
      const preserved = prevDevices.filter(
        (d: any) => (d.is_cast || d.is_dlna) && !incomingIds.has(d.id),
      );
      return [...mapped, ...preserved];
    }
    return mapped;
  };

  const selectRemoteDevice = (deviceId: string) => {
    setSelectedRemoteDeviceId(deviceId);
    selectedRemoteDeviceIdRef.current = deviceId;
    setIsRemoteControlActive(true);
    isRemoteControlActiveRef.current = true;
  };

  // If this device is idle and another device is playing, auto-enable remote control
  useEffect(() => {
    if (!isPlayingRef.current && activeRemoteDevice && activeRemoteDevice.is_playing) {
      setIsRemoteControlActive(true);
    }
  }, [activeRemoteDevice?.id, activeRemoteDevice?.is_playing]);

  // If local device starts playing sound locally, disengage remote control
  useEffect(() => {
    if (isPlaying) {
      setIsRemoteControlActive(false);
    }
  }, [isPlaying]);

  // Keep local PlayerContext currentTrack synced if server auto-advanced activeRemoteDevice
  useEffect(() => {
    if (
      isRemoteControlActive &&
      activeRemoteDevice?.current_track &&
      activeRemoteDevice.current_track.id &&
      currentTrack?.id !== activeRemoteDevice.current_track.id
    ) {
      syncRemoteTrackChange?.(
        activeRemoteDevice.current_track,
        (activeRemoteDevice as any).queue_index,
      );
    }
  }, [isRemoteControlActive, activeRemoteDevice?.current_track?.id]);

  // Keep server-side Cast/DLNA queue synced whenever user modifies or shuffles the queue
  useEffect(() => {
    if (
      isRemoteControlActive &&
      activeRemoteDevice &&
      (activeRemoteDevice.id.startsWith('cast_') || activeRemoteDevice.id.startsWith('dlna_')) &&
      queue.length > 0
    ) {
      fetch('/api/v1/connect/command', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          target_id: activeRemoteDevice.id,
          action: 'sync_queue',
          data: { queue },
          user_id: localStorage.getItem('audiohub_user_id') || undefined,
        }),
      }).catch(() => {});
    }
  }, [isRemoteControlActive, activeRemoteDevice?.id, queue]);

  // Intercept local play clicks across the entire app when controlling remotely
  useEffect(() => {
    if (isRemoteControlActive && activeRemoteDevice) {
      registerPlayInterceptor((track: Track, newQueue?: Track[]) => {
        controlRemoteDevice(activeRemoteDevice.id, 'play_track', {
          track,
          queue: newQueue && newQueue.length > 0 ? newQueue : queue,
        });
        return true; // handled remotely
      });
    } else {
      registerPlayInterceptor(null);
    }
    return () => {
      registerPlayInterceptor(null);
    };
  }, [isRemoteControlActive, activeRemoteDevice?.id, queue]);

  // Send state update via WebSocket and REST
  const sendState = () => {
    const payload = {
      device_id: currentDeviceId,
      name: currentDeviceName,
      device_type:
        typeof navigator !== 'undefined' ? detectDeviceTypeFromUa(navigator.userAgent) : 'desktop',
      state: {
        current_track: currentTrack,
        is_playing: isPlaying,
        position_seconds: currentTime,
        duration: duration,
        volume: volume,
      },
      user_id: localStorage.getItem('audiohub_user_id') || undefined,
    };

    if (wsRef.current && wsRef.current.readyState === WebSocket.OPEN) {
      wsRef.current.send(
        JSON.stringify({
          type: 'state',
          state: payload.state,
        }),
      );
      return;
    }

    fetch('/api/v1/connect/state', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(payload),
    }).catch(() => {});
  };

  // Keep state synced on playback changes (skip broadcasting local track changes when controlling a remote device)
  useEffect(() => {
    if (isRemoteControlActiveRef.current && !isPlaying) return;
    sendState();
  }, [isPlaying, currentTrack?.id, Math.floor(currentTime / 5), volume]);

  // Fetch online devices list
  const refreshDevices = async () => {
    try {
      const userId = localStorage.getItem('audiohub_user_id') || '';
      const qs = userId ? `?user_id=${encodeURIComponent(userId)}` : '';
      const res = await fetch(`/api/v1/connect/devices${qs}`);
      if (res.ok) {
        const data = await res.json();
        if (Array.isArray(data.devices)) {
          setOnlineDevices((prev) => mergeIncomingDeviceList(data.devices, prev, false));
        }
      }
    } catch (e) {
      console.warn('Failed to refresh connect devices:', e);
    }
  };

  // WebSocket Connection Lifecycle
  useEffect(() => {
    let isCancelled = false;

    const connectWs = () => {
      if (isCancelled) return;

      const userId = localStorage.getItem('audiohub_user_id') || '';
      const serverBase = getServerBaseUrl();
      let wsUrl = '';
      if (serverBase) {
        const wsBase = serverBase.replace(/^http/, 'ws');
        wsUrl = `${wsBase}/api/v1/connect/ws?user_id=${encodeURIComponent(userId)}`;
      } else if (
        typeof window !== 'undefined' &&
        (window.location.protocol === 'http:' || window.location.protocol === 'https:') &&
        window.location.host !== 'localhost'
      ) {
        const protocol = window.location.protocol === 'https:' ? 'wss:' : 'ws:';
        wsUrl = `${protocol}//${window.location.host}/api/v1/connect/ws?user_id=${encodeURIComponent(userId)}`;
      } else {
        reconnectTimeoutRef.current = setTimeout(connectWs, 3000);
        return;
      }

      try {
        const ws = new WebSocket(wsUrl);
        wsRef.current = ws;

        ws.onopen = () => {
          ws.send(
            JSON.stringify({
              type: 'register',
              device_id: currentDeviceId,
              name: currentDeviceName,
              device_type:
                typeof navigator !== 'undefined'
                  ? detectDeviceTypeFromUa(navigator.userAgent)
                  : 'desktop',
              state: {
                current_track: currentTrackRef.current,
                is_playing: isPlayingRef.current,
                position_seconds: currentTime,
                volume: volume,
              },
            }),
          );
        };

        ws.onmessage = (event) => {
          try {
            const msg = JSON.parse(event.data);
            if (msg.type === 'device_list' && Array.isArray(msg.devices)) {
              setOnlineDevices((prev) => mergeIncomingDeviceList(msg.devices, prev, true));
            } else if (msg.type === 'command') {
              const { action, data } = msg;
              if (action === 'play' && !isPlayingRef.current) togglePlayRef.current();
              else if (action === 'pause' && isPlayingRef.current) togglePlayRef.current();
              else if (action === 'toggle_play') togglePlayRef.current();
              else if (action === 'seek' && typeof data?.position === 'number')
                seekRef.current(data.position);
              else if (action === 'set_volume' && typeof data?.volume === 'number')
                setVolumeRef.current(data.volume);
              else if (action === 'next') nextTrackRef.current();
              else if (action === 'prev') prevTrackRef.current();
              else if (action === 'play_track' && data?.track) {
                playTrackRef.current(data.track, data.queue || undefined);
              }
            } else if (msg.type === 'remote_track_changed') {
              const targetId = msg.target_id;
              const rawNextTrack = msg.track;
              if (rawNextTrack) {
                const nextTrackObj =
                  resolveDisplayTrack(rawNextTrack, currentTrackRef.current) || rawNextTrack;
                optimisticLockRef.current[targetId] = {
                  track: nextTrackObj,
                  is_playing: true,
                  position_seconds: 0,
                  expiresAt: Date.now() + 5000,
                };
                setOnlineDevices((prev) =>
                  prev.map((d) =>
                    d.id === targetId
                      ? {
                          ...d,
                          current_track: nextTrackObj,
                          is_playing: true,
                          is_active: true,
                          position_seconds: 0,
                          duration_seconds:
                            nextTrackObj.duration_seconds || d.duration_seconds || 0,
                        }
                      : d,
                  ),
                );
                if (
                  isRemoteControlActiveRef.current ||
                  selectedRemoteDeviceIdRef.current === targetId ||
                  activeRemoteDeviceRef.current?.id === targetId
                ) {
                  syncRemoteTrackChangeRef.current?.(nextTrackObj, msg.queue_index, msg.queue);
                }
              }
            } else if (msg.type === 'remote_track_ended') {
              const targetId = msg.target_id;
              if (
                isRemoteControlActiveRef.current ||
                selectedRemoteDeviceIdRef.current === targetId ||
                activeRemoteDeviceRef.current?.id === targetId
              ) {
                nextTrackRef.current();
              }
            } else if (msg.type === 'time_pong') {
              if (typeof msg.client_t0 === 'number' && typeof msg.server_time === 'number') {
                timeSync.handleWsPong(msg.client_t0, msg.server_time);
              }
            } else if (msg.type === 'party_sync') {
              if (isPartyModeRef.current) {
                isPartyMasterRef.current = false;
                const {
                  action,
                  track: incomingTrack,
                  position: incomingPos,
                  scheduled_start,
                } = msg;
                if (action === 'pause') {
                  if (isPlayingRef.current) togglePlayRef.current();
                  partyMasterStateRef.current = null;
                  setSyncDeltaMs(0);
                  setPlaybackRate(1.0);
                } else {
                  const targetPos = typeof incomingPos === 'number' ? incomingPos : 0;
                  const scheduledStart =
                    typeof scheduled_start === 'number' ? scheduled_start : timeSync.getNow();

                  partyMasterStateRef.current = {
                    masterStartPosition: targetPos,
                    scheduledStartTime: scheduledStart,
                    track: incomingTrack || null,
                  };

                  if (incomingTrack && currentTrackRef.current?.id !== incomingTrack.id) {
                    playTrackRef.current(incomingTrack);
                  }

                  const now = timeSync.getNow();
                  const delayMs = (scheduledStart - now) * 1000;

                  if (delayMs > 0) {
                    seekRef.current(targetPos);
                    setTimeout(() => {
                      if (isPartyModeRef.current && !isPlayingRef.current) {
                        togglePlayRef.current();
                      }
                    }, delayMs);
                  } else {
                    const catchup = targetPos + Math.abs(delayMs / 1000);
                    seekRef.current(catchup);
                    if (!isPlayingRef.current) {
                      togglePlayRef.current();
                    }
                  }
                }
              }
            }
          } catch (e) {
            console.warn('Error parsing Connect WebSocket message:', e);
          }
        };

        ws.onclose = () => {
          if (!isCancelled) {
            reconnectTimeoutRef.current = setTimeout(connectWs, 3000);
          }
        };

        ws.onerror = () => {
          ws.close();
        };
      } catch (e) {
        console.warn('WebSocket connect error, retrying:', e);
        reconnectTimeoutRef.current = setTimeout(connectWs, 3000);
      }
    };

    connectWs();
    refreshDevices();

    // Fallback poll every 30s ONLY when WebSocket is disconnected and app is visible
    const pollInterval = setInterval(() => {
      const wsOpen = wsRef.current && wsRef.current.readyState === WebSocket.OPEN;
      if (!wsOpen && document.visibilityState === 'visible') {
        refreshDevices();
      }
    }, 30000);

    const handleVis = () => {
      if (document.visibilityState === 'visible') {
        refreshDevices();
      }
    };
    document.addEventListener('visibilitychange', handleVis);

    // Heartbeat ping & NTP time sync every 20s
    const pingInterval = setInterval(() => {
      if (wsRef.current && wsRef.current.readyState === WebSocket.OPEN) {
        wsRef.current.send(JSON.stringify({ type: 'ping' }));
        wsRef.current.send(
          JSON.stringify({
            type: 'time_ping',
            client_t0: performance.now(),
          }),
        );
      }
    }, 20000);

    return () => {
      isCancelled = true;
      document.removeEventListener('visibilitychange', handleVis);
      clearInterval(pingInterval);
      clearInterval(pollInterval);
      if (reconnectTimeoutRef.current) clearTimeout(reconnectTimeoutRef.current);
      if (wsRef.current) {
        wsRef.current.close();
        wsRef.current = null;
      }
    };
  }, [currentDeviceId, currentDeviceName]);

  const controlRemoteDevice = async (
    targetDeviceId: string,
    action: string,
    data?: any,
  ): Promise<{ ok: boolean; error?: string }> => {
    const resolvedTrack =
      action === 'play_track' && data?.track
        ? resolveDisplayTrack(data.track, currentTrackRef.current) || data.track
        : undefined;
    const payloadData = resolvedTrack ? { ...data, track: resolvedTrack } : data;

    if (action === 'play_track' && resolvedTrack) {
      optimisticLockRef.current[targetDeviceId] = {
        track: resolvedTrack,
        is_playing: true,
        position_seconds: typeof data?.position === 'number' ? data.position : 0,
        expiresAt: Date.now() + 8000,
      };
    } else if (action === 'pause') {
      optimisticLockRef.current[targetDeviceId] = {
        ...optimisticLockRef.current[targetDeviceId],
        is_playing: false,
        expiresAt: Date.now() + 4000,
      };
    } else if (action === 'play') {
      optimisticLockRef.current[targetDeviceId] = {
        ...optimisticLockRef.current[targetDeviceId],
        is_playing: true,
        expiresAt: Date.now() + 4000,
      };
    }

    // 1. Send via WebSocket (for browser/app connect peers)
    if (
      wsRef.current &&
      wsRef.current.readyState === WebSocket.OPEN &&
      !targetDeviceId.startsWith('cast_') &&
      !targetDeviceId.startsWith('dlna_')
    ) {
      wsRef.current.send(
        JSON.stringify({
          type: 'command',
          target_id: targetDeviceId,
          action,
          data: payloadData,
        }),
      );
    }

    // Optimistically update remote device state in local memory for zero lag
    setOnlineDevices((prev) =>
      prev.map((d) => {
        if (d.id === targetDeviceId) {
          const next = { ...d };
          if (action === 'play_track' && resolvedTrack) {
            next.current_track = resolvedTrack;
            next.is_playing = true;
            next.is_active = true;
            next.position_seconds = typeof data?.position === 'number' ? data.position : 0;
            next.duration_seconds = resolvedTrack.duration_seconds || next.duration_seconds || 0;
          } else if (action === 'toggle_play') {
            next.is_playing = !next.is_playing;
          } else if (action === 'play') {
            next.is_playing = true;
          } else if (action === 'pause') {
            next.is_playing = false;
          } else if (action === 'seek' && typeof data?.position === 'number') {
            next.position_seconds = data.position;
          } else if (action === 'set_volume' && typeof data?.volume === 'number') {
            next.volume = data.volume;
          }
          return next;
        }
        return d;
      }),
    );

    // 2. Authoritative REST command for Cast, DLNA, and all remote targets — await real ACK
    try {
      const res = await fetch('/api/v1/connect/command', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          target_id: targetDeviceId,
          action,
          data: payloadData,
          user_id: localStorage.getItem('audiohub_user_id') || undefined,
        }),
      });
      if (!res.ok) {
        const errBody = await res.json().catch(() => ({}));
        return { ok: false, error: errBody.detail || errBody.message || `HTTP ${res.status}` };
      }
      const resJson = await res.json().catch(() => ({}));
      if (resJson && resJson.status === 'error') {
        return { ok: false, error: resJson.message || 'Device rejected command' };
      }
      return { ok: true };
    } catch (e: any) {
      return { ok: false, error: e?.message || 'Network error reaching device' };
    }
  };

  // Remote Control action helpers
  const remoteTogglePlay = () => {
    if (!activeRemoteDevice) return;
    controlRemoteDevice(activeRemoteDevice.id, 'toggle_play');
  };

  const remotePlay = () => {
    if (!activeRemoteDevice) return;
    controlRemoteDevice(activeRemoteDevice.id, 'play');
  };

  const remotePause = () => {
    if (!activeRemoteDevice) return;
    controlRemoteDevice(activeRemoteDevice.id, 'pause');
  };

  const remoteNext = () => {
    if (!activeRemoteDevice) return;
    if (activeRemoteDevice.id.startsWith('cast_') || activeRemoteDevice.id.startsWith('dlna_')) {
      // Advance local queue & immediately dispatch play_track to Cast/DLNA speaker
      nextTrack();
    } else {
      controlRemoteDevice(activeRemoteDevice.id, 'next');
    }
  };

  const remotePrev = () => {
    if (!activeRemoteDevice) return;
    if (activeRemoteDevice.id.startsWith('cast_') || activeRemoteDevice.id.startsWith('dlna_')) {
      prevTrack();
    } else {
      controlRemoteDevice(activeRemoteDevice.id, 'prev');
    }
  };

  const remoteSeek = (position: number) => {
    if (!activeRemoteDevice) return;
    controlRemoteDevice(activeRemoteDevice.id, 'seek', { position });
  };

  const remoteSetVolume = (vol: number) => {
    if (!activeRemoteDevice) return;
    controlRemoteDevice(activeRemoteDevice.id, 'set_volume', { volume: vol });
  };

  const remotePlayTrack = (track: Track, newQueue?: Track[]) => {
    if (activeRemoteDevice) {
      controlRemoteDevice(activeRemoteDevice.id, 'play_track', {
        track,
        queue: newQueue && newQueue.length > 0 ? newQueue : queue,
      });
    } else {
      playTrack(track, newQueue);
    }
  };

  const takeOverPlaybackLocally = () => {
    if (!activeRemoteDevice || !activeRemoteDevice.current_track) return;
    const targetTrack = activeRemoteDevice.current_track;
    const targetTime = activeRemoteDevice.position_seconds || 0;

    // Pause remote speaker/device
    controlRemoteDevice(activeRemoteDevice.id, 'pause');

    // Start playing locally on this device
    setIsRemoteControlActive(false);
    isRemoteControlActiveRef.current = false;
    setSelectedRemoteDeviceId(null);
    selectedRemoteDeviceIdRef.current = null;
    registerPlayInterceptor(null);

    playTrack(targetTrack);
    if (targetTime > 0) {
      setTimeout(() => seek(targetTime), 250);
    }
  };

  // Automatically subscribe to WebSocket room events when activeRoom changes
  useEffect(() => {
    if (wsRef.current && wsRef.current.readyState === WebSocket.OPEN && activeRoom?.code) {
      wsRef.current.send(
        JSON.stringify({
          type: 'room_subscribe',
          room_code: activeRoom.code,
          device_id: currentDeviceId,
        }),
      );
    }
  }, [activeRoom?.code, currentDeviceId]);

  const transferPlayback = async (targetDeviceId: string): Promise<{ ok: boolean; error?: string }> => {
    // Pause locally first so local isPlaying becomes false before engaging remote control
    if (isPlaying) {
      togglePlay();
    }

    // Select remote device so phone controls it
    selectRemoteDevice(targetDeviceId);

    if (!currentTrack) {
      return { ok: true };
    }

    const activeQueue = queue && queue.length > 0 ? queue : [currentTrack];

    if (wsRef.current && wsRef.current.readyState === WebSocket.OPEN) {
      wsRef.current.send(
        JSON.stringify({
          type: 'transfer',
          target_id: targetDeviceId,
          playback: {
            track: currentTrack,
            position_seconds: currentTime,
            is_playing: true,
            queue: activeQueue,
          },
        }),
      );
    }

    // Trigger via REST command for Cast, DLNA, and network devices (including full queue!)
    return await controlRemoteDevice(targetDeviceId, 'play_track', {
      track: currentTrack,
      position: currentTime,
      queue: activeQueue,
    });
  };

  return (
    <ConnectContext.Provider
      value={{
        currentDeviceId,
        currentDeviceName,
        onlineDevices,
        activeRemoteDevice,
        isRemoteControlActive,
        setIsRemoteControlActive,
        selectRemoteDevice,
        remoteTogglePlay,
        remotePlay,
        remotePause,
        remoteNext,
        remotePrev,
        remoteSeek,
        remoteSetVolume,
        remotePlayTrack,
        takeOverPlaybackLocally,
        transferPlayback,
        controlRemoteDevice,
        refreshDevices,
        isPartyMode,
        togglePartyMode,
        bluetoothOffsetMs,
        setBluetoothOffsetMs,
        syncDeltaMs,
        broadcastPartySync,
      }}
    >
      {children}
    </ConnectContext.Provider>
  );
};

export const useConnect = () => {
  const context = useContext(ConnectContext);
  if (!context) {
    throw new Error('useConnect must be used within ConnectProvider');
  }
  return context;
};
