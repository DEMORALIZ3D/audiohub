import { Download, RefreshCw, Sparkles, X } from 'lucide-react';
import type React from 'react';
import { useEffect, useRef, useState } from 'react';
import { getInstalledAppVersion } from '../services/nativeMediaControls';
import { isStandaloneApp, resolveApiUrl } from '../utils/apiConfig';

export const forcePwaUpdate = async () => {
  try {
    if ('caches' in window) {
      const keys = await caches.keys();
      await Promise.all(keys.map((k) => caches.delete(k)));
    }
    if ('serviceWorker' in navigator) {
      const registrations = await navigator.serviceWorker.getRegistrations();
      for (const reg of registrations) {
        await reg.unregister();
      }
    }
  } catch (e) {
    console.warn('Cache purge error:', e);
  }
  // Hard reload with cache busting query param
  window.location.href = window.location.origin + '?updated=' + Date.now();
};

interface ApkUpdateInfo {
  versionName: string;
  versionCode: number | null;
  sha256Short: string;
  downloadUrl: string;
}

export const PwaUpdateBanner: React.FC = () => {
  const standalone = isStandaloneApp();
  const [updateAvailable, setUpdateAvailable] = useState(false);
  const [apkUpdate, setApkUpdate] = useState<ApkUpdateInfo | null>(null);
  const [dismissed, setDismissed] = useState(false);
  const initialBuildTimeRef = useRef<number | null>(null);
  const initialApkShaRef = useRef<string | null>(null);

  const checkVersion = async () => {
    if (standalone) {
      try {
        const [installed, res] = await Promise.all([
          getInstalledAppVersion(),
          fetch(`${resolveApiUrl('/api/v1/download/apk/info')}?t=${Date.now()}`, {
            cache: 'no-store',
          }),
        ]);
        if (!res.ok) return;
        const data = await res.json();
        if (!data?.available) return;

        const serverCode = typeof data.version_code === 'number' ? data.version_code : null;
        const serverSha = typeof data.sha256 === 'string' ? data.sha256 : '';
        const serverShort = data.sha256_short || (serverSha ? serverSha.slice(0, 12) : '');
        const serverName = data.version_name || 'Latest';

        if (installed && installed.versionCode > 0 && serverCode !== null) {
          if (serverCode > installed.versionCode) {
            setApkUpdate({
              versionName: serverName,
              versionCode: serverCode,
              sha256Short: serverShort,
              downloadUrl: resolveApiUrl(data.download_url || '/api/v1/download/apk'),
            });
            setUpdateAvailable(true);
          }
          return;
        }

        // Fallback if sidecar version_code is unavailable: watch APK sha256 changes
        if (serverSha) {
          if (initialApkShaRef.current === null) {
            initialApkShaRef.current = serverSha;
          } else if (serverSha !== initialApkShaRef.current) {
            setApkUpdate({
              versionName: serverName,
              versionCode: serverCode,
              sha256Short: serverShort,
              downloadUrl: resolveApiUrl(data.download_url || '/api/v1/download/apk'),
            });
            setUpdateAvailable(true);
          }
        }
      } catch {
        // Ignore network errors
      }
      return;
    }

    try {
      const res = await fetch(`/api/v1/version?t=${Date.now()}`);
      if (res.ok) {
        const data = await res.json();
        const serverTime = Number(data.build_time);
        if (serverTime > 0) {
          if (initialBuildTimeRef.current === null) {
            initialBuildTimeRef.current = serverTime;
          } else if (serverTime > initialBuildTimeRef.current) {
            setUpdateAvailable(true);
          }
        }
      }
    } catch {
      // Ignore network errors
    }
  };

  useEffect(() => {
    void checkVersion();
    const interval = setInterval(() => {
      void checkVersion();
    }, standalone ? 120000 : 45000);

    const handleVisibility = () => {
      if (document.visibilityState === 'visible') {
        void checkVersion();
        if (!standalone && 'serviceWorker' in navigator) {
          navigator.serviceWorker.getRegistrations().then((regs) => {
            for (const r of regs) r.update();
          });
        }
      }
    };

    document.addEventListener('visibilitychange', handleVisibility);
    window.addEventListener('focus', handleVisibility);

    return () => {
      clearInterval(interval);
      document.removeEventListener('visibilitychange', handleVisibility);
      window.removeEventListener('focus', handleVisibility);
    };
  }, [standalone]);

  if (!updateAvailable || dismissed) return null;

  if (standalone && apkUpdate) {
    return (
      <div className="fixed top-3 left-3 right-3 sm:left-auto sm:right-6 sm:w-96 z-50 animate-slideDown select-none">
        <div className="bg-[#181818] border border-white/15 rounded-xl p-3.5 shadow-2xl flex items-center justify-between gap-3">
          <div className="flex items-center gap-3 min-w-0">
            <div className="w-9 h-9 rounded-lg bg-[#242424] border border-white/10 flex items-center justify-center text-white flex-shrink-0">
              <Download className="w-4 h-4" />
            </div>
            <div className="flex flex-col min-w-0">
              <span className="font-bold text-xs text-white truncate">
                Android Update v{apkUpdate.versionName}
              </span>
              <span className="text-[11px] text-spotify-gray truncate font-mono">
                {apkUpdate.sha256Short ? `Build ${apkUpdate.sha256Short}` : 'New APK build ready'}
              </span>
            </div>
          </div>

          <div className="flex items-center gap-1.5 flex-shrink-0">
            <a
              href={apkUpdate.downloadUrl}
              download="audiohub.apk"
              className="flex items-center gap-1.5 px-3 py-1.5 rounded-md bg-white text-black font-bold text-xs hover:bg-white/90 transition-colors"
            >
              <Download className="w-3.5 h-3.5" />
              <span>Install</span>
            </a>
            <button
              onClick={() => setDismissed(true)}
              className="p-1.5 rounded-md text-spotify-gray hover:text-white"
              title="Dismiss"
            >
              <X className="w-4 h-4" />
            </button>
          </div>
        </div>
      </div>
    );
  }

  return (
    <div className="fixed top-3 left-3 right-3 sm:left-auto sm:right-6 sm:w-96 z-50 animate-slideDown select-none">
      <div className="bg-gradient-to-r from-[#1e1e1e] via-[#282828] to-[#1e1e1e] border border-spotify-green/60 rounded-2xl p-3 shadow-2xl backdrop-blur-xl flex items-center justify-between gap-3">
        <div className="flex items-center gap-2.5 min-w-0">
          <div className="w-10 h-10 rounded-xl bg-spotify-green/20 border border-spotify-green/40 flex items-center justify-center text-spotify-green flex-shrink-0 animate-pulse">
            <RefreshCw className="w-5 h-5 animate-spin" style={{ animationDuration: '4s' }} />
          </div>
          <div className="flex flex-col min-w-0">
            <div className="flex items-center gap-1.5">
              <span className="font-extrabold text-xs text-white">Update Ready</span>
              <span className="px-1.5 py-0.2 bg-spotify-green text-black font-black text-[9px] rounded-full">
                NEW
              </span>
            </div>
            <span className="text-[11px] text-spotify-gray truncate">
              New version deployed. Tap to reload.
            </span>
          </div>
        </div>

        <div className="flex items-center gap-1 flex-shrink-0">
          <button
            onClick={() => forcePwaUpdate()}
            className="flex items-center gap-1 px-3 py-1.5 rounded-full bg-spotify-green text-black font-extrabold text-xs shadow-lg hover:scale-105 active:scale-95 transition-all"
          >
            <Sparkles className="w-3.5 h-3.5" />
            <span>Update</span>
          </button>
          <button
            onClick={() => setDismissed(true)}
            className="p-1.5 rounded-full text-spotify-gray hover:text-white"
            title="Dismiss"
          >
            <X className="w-4 h-4" />
          </button>
        </div>
      </div>
    </div>
  );
};
