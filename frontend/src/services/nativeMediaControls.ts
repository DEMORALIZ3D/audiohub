import { Capacitor, registerPlugin, type PluginListenerHandle } from '@capacitor/core';

export interface NativeMediaMetadataPayload {
  title: string;
  artist: string;
  album?: string;
  artworkUrl?: string;
  durationSeconds?: number;
  positionSeconds?: number;
  isPlaying: boolean;
}

export interface InstalledAppVersion {
  versionCode: number;
  versionName: string;
  packageName: string;
}

interface NativeMediaControlsPluginInterface {
  updateMetadata(opts: NativeMediaMetadataPayload): Promise<void>;
  getAppVersion(): Promise<InstalledAppVersion>;
  addListener(
    eventName: 'mediaAction',
    listenerFunc: (data: { action: 'play' | 'pause' | 'next' | 'previous' | 'seek'; position?: number }) => void,
  ): Promise<PluginListenerHandle>;
}

const isAndroidNative =
  typeof Capacitor !== 'undefined' &&
  typeof Capacitor.isNativePlatform === 'function' &&
  Capacitor.isNativePlatform() &&
  Capacitor.getPlatform() === 'android';

export const NativeMediaControls = isAndroidNative
  ? registerPlugin<NativeMediaControlsPluginInterface>('NativeMediaControls')
  : null;

export function isNativeMediaControlsSupported(): boolean {
  return Boolean(NativeMediaControls);
}

export async function getInstalledAppVersion(): Promise<InstalledAppVersion | null> {
  if (!NativeMediaControls) return null;
  try {
    return await NativeMediaControls.getAppVersion();
  } catch {
    return null;
  }
}
