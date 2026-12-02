import { Copy, RefreshCw, Trash2 } from 'lucide-react';
import type React from 'react';
import { useCallback, useEffect, useState } from 'react';
import { getAudioCacheStats } from '../services/audioCache';

interface TelemetrySummary {
  window_hours: number;
  system: {
    uptime_seconds: number;
    memory_mb: number;
    memory_limit_mb: number;
    cpu_percent: number;
    total_requests: number;
    error_4xx: number;
    error_5xx: number;
    error_rate_pct: number;
  };
  latencies: Array<{
    category: string;
    count: number;
    p50_ms: number;
    p95_ms: number;
    max_ms: number;
  }>;
  playback: {
    total: number;
    cache_hit: number;
    stall: number;
    retry: number;
    error: number;
    uploaded_issues: number;
  };
  per_user: Array<{
    user_id: string;
    username: string;
    cache_hits: number;
    stalls: number;
    retries: number;
    errors: number;
    uploaded_issues: number;
  }>;
}

interface TelemetryEvent {
  ts: number;
  source: string;
  category: string;
  level: string;
  user_id?: string | null;
  duration_ms: number;
  message: string;
}

function formatUptime(sec: number): string {
  const d = Math.floor(sec / 86400);
  const h = Math.floor((sec % 86400) / 3600);
  const m = Math.floor((sec % 3600) / 60);
  if (d > 0) return `${d}d ${h}h ${m}m`;
  if (h > 0) return `${h}h ${m}m`;
  return `${m}m ${sec % 60}s`;
}

export const HealthPerformancePanel: React.FC<{ userId?: string }> = ({ userId }) => {
  const [windowMode, setWindowMode] = useState<'24h' | '7d'>('24h');
  const [summary, setSummary] = useState<TelemetrySummary | null>(null);
  const [events, setEvents] = useState<TelemetryEvent[]>([]);
  const [filterCat, setFilterCat] = useState<string>('');
  const [filterLevel, setFilterLevel] = useState<string>('');
  const [loading, setLoading] = useState(false);
  const [localCache, setLocalCache] = useState<{ count: number; bytes: number }>({
    count: 0,
    bytes: 0,
  });
  const [copied, setCopied] = useState(false);

  const loadData = useCallback(async () => {
    setLoading(true);
    try {
      const headers: Record<string, string> = userId ? { 'X-User-Id': userId } : {};
      const qs = new URLSearchParams();
      if (filterCat) qs.set('category', filterCat);
      if (filterLevel) qs.set('level', filterLevel);
      qs.set('limit', '100');

      const [sumRes, evRes, cacheStats] = await Promise.all([
        fetch(`/api/v1/admin/telemetry/summary?window=${windowMode}`, { headers }),
        fetch(`/api/v1/admin/telemetry/events?${qs.toString()}`, { headers }),
        getAudioCacheStats().catch(() => ({ count: 0, bytes: 0 })),
      ]);

      if (sumRes.ok) {
        setSummary(await sumRes.json());
      }
      if (evRes.ok) {
        const d = await evRes.json();
        setEvents(d.events || []);
      }
      setLocalCache(cacheStats);
    } catch (e) {
      console.error('Failed to load telemetry:', e);
    } finally {
      setLoading(false);
    }
  }, [userId, windowMode, filterCat, filterLevel]);

  useEffect(() => {
    void loadData();
  }, [loadData]);

  const handleClear = async () => {
    try {
      const headers: Record<string, string> = userId ? { 'X-User-Id': userId } : {};
      await fetch('/api/v1/admin/telemetry/clear', { method: 'DELETE', headers });
      await loadData();
    } catch {}
  };

  const handleCopyReport = async () => {
    try {
      const text = JSON.stringify({ summary, events: events.slice(0, 40) }, null, 2);
      await navigator.clipboard.writeText(text);
      setCopied(true);
      setTimeout(() => setCopied(false), 2000);
    } catch {}
  };

  return (
    <div className="flex flex-col gap-6">
      {/* Header & Controls */}
      <div className="bg-[#181818] rounded-xl p-5 md:p-6 border border-white/10">
        <div className="flex flex-col sm:flex-row sm:items-center justify-between gap-4 pb-4 border-b border-white/10">
          <div>
            <h2 className="text-lg md:text-xl font-bold text-white">
              Server Health, Latency &amp; Playback Reliability
            </h2>
            <p className="text-xs text-spotify-gray mt-0.5">
              Self-hosted request timings, container memory, and family playback dropout telemetry.
            </p>
          </div>
          <div className="flex flex-wrap items-center gap-2">
            <div className="flex border border-white/10 rounded-lg overflow-hidden bg-[#121212]">
              {(['24h', '7d'] as const).map((w) => (
                <button
                  key={w}
                  type="button"
                  onClick={() => setWindowMode(w)}
                  className={`px-3 py-1.5 text-xs font-semibold transition-colors ${
                    windowMode === w ? 'bg-white text-black' : 'text-spotify-gray hover:text-white'
                  }`}
                >
                  {w}
                </button>
              ))}
            </div>
            <button
              type="button"
              onClick={() => void loadData()}
              disabled={loading}
              className="px-3 py-1.5 rounded-lg bg-[#242424] hover:bg-[#333333] border border-white/10 text-xs font-semibold text-white flex items-center gap-1.5"
            >
              <RefreshCw className={`w-3.5 h-3.5 ${loading ? 'animate-spin' : ''}`} />
              <span>Refresh</span>
            </button>
            <button
              type="button"
              onClick={() => void handleCopyReport()}
              className="px-3 py-1.5 rounded-lg bg-[#242424] hover:bg-[#333333] border border-white/10 text-xs font-semibold text-white flex items-center gap-1.5"
            >
              <Copy className="w-3.5 h-3.5" />
              <span>{copied ? 'Copied' : 'Copy JSON'}</span>
            </button>
            <button
              type="button"
              onClick={() => void handleClear()}
              className="px-3 py-1.5 rounded-lg bg-[#242424] hover:bg-red-900/40 border border-white/10 text-xs font-semibold text-red-400 flex items-center gap-1.5"
            >
              <Trash2 className="w-3.5 h-3.5" />
              <span>Clear</span>
            </button>
          </div>
        </div>

        {/* Tabular System Metrics Grid */}
        {summary && (
          <div className="grid grid-cols-2 sm:grid-cols-4 gap-4 pt-4">
            <div className="bg-[#121212] border border-white/10 rounded-lg p-3.5">
              <div className="text-[11px] uppercase tracking-wider text-spotify-gray">Uptime</div>
              <div className="text-lg font-bold text-white font-mono mt-1">
                {formatUptime(summary.system.uptime_seconds)}
              </div>
            </div>
            <div className="bg-[#121212] border border-white/10 rounded-lg p-3.5">
              <div className="text-[11px] uppercase tracking-wider text-spotify-gray">
                Server Memory
              </div>
              <div className="text-lg font-bold text-white font-mono mt-1">
                {summary.system.memory_mb} / {summary.system.memory_limit_mb} MB
              </div>
            </div>
            <div className="bg-[#121212] border border-white/10 rounded-lg p-3.5">
              <div className="text-[11px] uppercase tracking-wider text-spotify-gray">
                5xx Error Rate
              </div>
              <div
                className={`text-lg font-bold font-mono mt-1 ${
                  summary.system.error_5xx > 0 ? 'text-red-400' : 'text-white'
                }`}
              >
                {summary.system.error_rate_pct}% ({summary.system.error_5xx})
              </div>
            </div>
            <div className="bg-[#121212] border border-white/10 rounded-lg p-3.5">
              <div className="text-[11px] uppercase tracking-wider text-spotify-gray">
                Device Audio Cache
              </div>
              <div className="text-lg font-bold text-white font-mono mt-1">
                {localCache.count} tracks ({(localCache.bytes / (1024 * 1024)).toFixed(1)} MB)
              </div>
            </div>
          </div>
        )}
      </div>

      {/* Latency Table */}
      <div className="bg-[#181818] rounded-xl p-5 md:p-6 border border-white/10">
        <h3 className="text-base font-bold text-white mb-3">
          Endpoint Latency Breakdown ({windowMode})
        </h3>
        <div className="overflow-x-auto">
          <table className="w-full text-left border-collapse text-xs">
            <thead>
              <tr className="border-b border-white/10 text-spotify-gray uppercase text-[11px]">
                <th className="py-2 pr-4 font-semibold">Category</th>
                <th className="py-2 px-4 font-semibold text-right">Requests</th>
                <th className="py-2 px-4 font-semibold text-right">p50</th>
                <th className="py-2 px-4 font-semibold text-right">p95</th>
                <th className="py-2 pl-4 font-semibold text-right">Max</th>
              </tr>
            </thead>
            <tbody className="divide-y divide-white/5 font-mono">
              {(summary?.latencies || []).map((row) => (
                <tr key={row.category} className="hover:bg-white/5">
                  <td className="py-2.5 pr-4 font-sans font-semibold text-white capitalize">
                    {row.category}
                  </td>
                  <td className="py-2.5 px-4 text-right text-spotify-gray">{row.count}</td>
                  <td className="py-2.5 px-4 text-right text-white">{row.p50_ms} ms</td>
                  <td
                    className={`py-2.5 px-4 text-right ${
                      row.p95_ms >= 1500 ? 'text-amber-400' : 'text-white'
                    }`}
                  >
                    {row.p95_ms} ms
                  </td>
                  <td
                    className={`py-2.5 pl-4 text-right ${
                      row.max_ms >= 3000 ? 'text-red-400' : 'text-spotify-gray'
                    }`}
                  >
                    {row.max_ms} ms
                  </td>
                </tr>
              ))}
              {(!summary || summary.latencies.length === 0) && (
                <tr>
                  <td colSpan={5} className="py-6 text-center text-spotify-gray font-sans">
                    No request latency metrics recorded in this window yet.
                  </td>
                </tr>
              )}
            </tbody>
          </table>
        </div>
      </div>

      {/* Per-User Playback Reliability */}
      <div className="bg-[#181818] rounded-xl p-5 md:p-6 border border-white/10">
        <div className="flex flex-col sm:flex-row sm:items-center justify-between gap-2 mb-3">
          <h3 className="text-base font-bold text-white">
            Family Playback Reliability &amp; Dropouts ({windowMode})
          </h3>
          {summary && (
            <span className="text-xs font-mono text-spotify-gray">
              Cache Hits: {summary.playback.cache_hit} | Stalls: {summary.playback.stall} | Retries:{' '}
              {summary.playback.retry} | Errors: {summary.playback.error}
            </span>
          )}
        </div>
        <div className="overflow-x-auto">
          <table className="w-full text-left border-collapse text-xs">
            <thead>
              <tr className="border-b border-white/10 text-spotify-gray uppercase text-[11px]">
                <th className="py-2 pr-4 font-semibold">User</th>
                <th className="py-2 px-4 font-semibold text-right">Cache Hits</th>
                <th className="py-2 px-4 font-semibold text-right">Stalls</th>
                <th className="py-2 px-4 font-semibold text-right">Retries</th>
                <th className="py-2 px-4 font-semibold text-right">Errors</th>
                <th className="py-2 pl-4 font-semibold text-right">Upload Issues</th>
              </tr>
            </thead>
            <tbody className="divide-y divide-white/5 font-mono">
              {(summary?.per_user || []).map((u) => (
                <tr key={u.user_id} className="hover:bg-white/5">
                  <td className="py-2.5 pr-4 font-sans font-semibold text-white">{u.username}</td>
                  <td className="py-2.5 px-4 text-right text-white">{u.cache_hits}</td>
                  <td
                    className={`py-2.5 px-4 text-right ${
                      u.stalls > 0 ? 'text-amber-400' : 'text-spotify-gray'
                    }`}
                  >
                    {u.stalls}
                  </td>
                  <td className="py-2.5 px-4 text-right text-spotify-gray">{u.retries}</td>
                  <td
                    className={`py-2.5 px-4 text-right ${
                      u.errors > 0 ? 'text-red-400' : 'text-spotify-gray'
                    }`}
                  >
                    {u.errors}
                  </td>
                  <td
                    className={`py-2.5 pl-4 text-right ${
                      u.uploaded_issues > 0 ? 'text-red-400' : 'text-spotify-gray'
                    }`}
                  >
                    {u.uploaded_issues}
                  </td>
                </tr>
              ))}
              {(!summary || summary.per_user.length === 0) && (
                <tr>
                  <td colSpan={6} className="py-6 text-center text-spotify-gray font-sans">
                    No client playback telemetry events recorded yet.
                  </td>
                </tr>
              )}
            </tbody>
          </table>
        </div>
      </div>

      {/* Recent Errors & Slow Requests */}
      <div className="bg-[#181818] rounded-xl p-5 md:p-6 border border-white/10">
        <div className="flex flex-col sm:flex-row sm:items-center justify-between gap-3 mb-3">
          <h3 className="text-base font-bold text-white">Recent Errors, Stalls &amp; Slow Requests</h3>
          <div className="flex items-center gap-2">
            <select
              value={filterCat}
              onChange={(e) => setFilterCat(e.target.value)}
              className="bg-[#242424] border border-white/10 rounded-lg px-2.5 py-1.5 text-xs text-white"
            >
              <option value="">All Sources</option>
              <option value="server">Server Errors / Slow (&gt;1s)</option>
              <option value="playback">Playback Stalls / Retries</option>
              <option value="stream">Stream Events</option>
              <option value="network">Network Changes</option>
              <option value="cache">Cache Hits</option>
            </select>
            <select
              value={filterLevel}
              onChange={(e) => setFilterLevel(e.target.value)}
              className="bg-[#242424] border border-white/10 rounded-lg px-2.5 py-1.5 text-xs text-white"
            >
              <option value="">All Levels</option>
              <option value="error">Errors Only</option>
              <option value="warn">Warnings Only</option>
            </select>
          </div>
        </div>

        <div className="overflow-x-auto max-h-96 overflow-y-auto border border-white/10 rounded-lg bg-[#121212]">
          <table className="w-full text-left border-collapse text-[11px] font-mono">
            <thead className="sticky top-0 bg-[#181818] border-b border-white/10 text-spotify-gray uppercase">
              <tr>
                <th className="py-2 px-3">Time</th>
                <th className="py-2 px-3">Source</th>
                <th className="py-2 px-3">Level</th>
                <th className="py-2 px-3">Details</th>
              </tr>
            </thead>
            <tbody className="divide-y divide-white/5">
              {events.map((ev, idx) => (
                <tr key={`${ev.ts}-${idx}`} className="hover:bg-white/5">
                  <td className="py-2 px-3 text-white/50 whitespace-nowrap">
                    {new Date(ev.ts * 1000).toLocaleTimeString()}
                  </td>
                  <td className="py-2 px-3 text-white/70 whitespace-nowrap">
                    {ev.source}/{ev.category}
                  </td>
                  <td
                    className={`py-2 px-3 font-bold uppercase whitespace-nowrap ${
                      ev.level === 'error'
                        ? 'text-red-400'
                        : ev.level === 'warn'
                          ? 'text-amber-400'
                          : 'text-white/70'
                    }`}
                  >
                    {ev.level}
                  </td>
                  <td className="py-2 px-3 text-white break-all">{ev.message}</td>
                </tr>
              ))}
              {events.length === 0 && (
                <tr>
                  <td colSpan={4} className="py-8 text-center text-spotify-gray font-sans text-xs">
                    No matching errors, stalls, or slow requests recorded.
                  </td>
                </tr>
              )}
            </tbody>
          </table>
        </div>
      </div>
    </div>
  );
};
