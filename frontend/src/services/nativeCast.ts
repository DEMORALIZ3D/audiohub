import { Capacitor, registerPlugin, type PluginListenerHandle } from '@capacitor/core';

export interface NativeCastDevice {
  id: string;
  name: string;
  description: string;
  isSelected: boolean;
  deviceType: 'speaker' | 'tv';
}

interface NativeCastPluginInterface {
  isAvailable(): Promise<{ available: boolean }>;
  startDiscovery(): Promise<{ devices: NativeCastDevice[] }>;
  stopDiscovery(): Promise<void>;
  openNativePicker(): Promise<void>;
  getDevices(): Promise<{ devices: NativeCastDevice[] }>;
  connect(opts: { routeId: string }): Promise<{ connected: boolean; deviceName: string }>;
  disconnect(): Promise<void>;
  loadMedia(opts: {
    url: string;
    contentType: string;
    title: string;
    artist: string;
    album?: string;
    artworkUrl?: string;
    positionSeconds?: number;
    autoplay?: boolean;
  }): Promise<{ ok: boolean }>;
  play(): Promise<void>;
  pause(): Promise<void>;
  seek(opts: { position: number }): Promise<void>;
  setVolume(opts: { level: number }): Promise<void>;
  getStatus(): Promise<{
    connected: boolean;
    deviceName: string;
    currentTime?: number;
    duration?: number;
    isPaused?: boolean;
    playerState?: string;
  }>;
  addListener(
    eventName: 'devicesChanged',
    listenerFunc: (data: { devices: NativeCastDevice[] }) => void,
  ): Promise<PluginListenerHandle>;
  addListener(
    eventName: 'sessionStateChanged',
    listenerFunc: (data: { connected: boolean; deviceName: string }) => void,
  ): Promise<PluginListenerHandle>;
  addListener(
    eventName: 'mediaStatusChanged',
    listenerFunc: (data: {
      playerState: string;
      idleReason: string;
      isPaused: boolean;
      currentTime: number;
      duration: number;
      isLoading: boolean;
      wasPlaying: boolean;
    }) => void,
  ): Promise<PluginListenerHandle>;
}

const NativeCast = Capacitor.isNativePlatform()
  ? registerPlugin<NativeCastPluginInterface>('NativeCast')
  : null;

export const isNativeCastSupported = (): boolean =>
  Capacitor.isNativePlatform() && Capacitor.getPlatform() === 'android' && NativeCast !== null;

export { NativeCast };
