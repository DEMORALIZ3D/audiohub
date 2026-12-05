import React from 'react';
import ReactDOM from 'react-dom/client';
import App from './App';
import './index.css';
import { fetchServerBranding } from './config/branding';

import { getServerBaseUrl, isStandaloneApp, resolveApiUrl } from './utils/apiConfig';
import { initGlobalErrorTracking } from './utils/playbackLogger';

initGlobalErrorTracking();

// Fetch and sync custom server branding (App Name, Logo, Tagline)
// Global API & user profile interceptor with in-flight GET coalescing + short read cache
const originalFetch = window.fetch;
const inflightGets = new Map<string, Promise<Response>>();
const shortReadCache = new Map<string, { res: Response; expiresAt: number }>();

const CACHEABLE_READ_PREFIXES = [
  '/api/v1/discovery/',
  '/api/v1/artists/',
  '/api/v1/albums/',
];

window.fetch = (input: RequestInfo | URL, init: RequestInit = {}) => {
  // Resolve relative URLs (/api/v1/...) against configured server base URL
  let resolvedInput = input;
  const rawPathname =
    typeof input === 'string'
      ? input.split('?')[0]
      : input instanceof URL
        ? input.pathname
        : '';

  const isApiRequest =
    (typeof input === 'string' &&
      (input.startsWith('/api/') || input.startsWith('/rest/') || input.startsWith('/stream/'))) ||
    (input instanceof URL &&
      (input.pathname.startsWith('/api/') ||
        input.pathname.startsWith('/rest/') ||
        input.pathname.startsWith('/stream/')));

  if (isApiRequest && isStandaloneApp() && !getServerBaseUrl()) {
    return Promise.reject(
      new Error(
        'AudioHub server not configured. Please tap Connect to configure your server address.',
      ),
    );
  }

  if (typeof input === 'string' && input.startsWith('/')) {
    resolvedInput = resolveApiUrl(input);
  } else if (input instanceof URL && input.pathname.startsWith('/')) {
    resolvedInput = resolveApiUrl(input.pathname + input.search);
  }

  const method = (init.method || 'GET').toUpperCase();
  const userId = localStorage.getItem('audiohub_user_id');
  if (userId) {
    const headers = new Headers(init.headers || {});
    headers.set('X-User-Id', userId);
    headers.set('Authorization', `Bearer ${userId}`);
    init.headers = headers;

    // For GET requests on standalone/cross-origin, append user_id query param
    // to provide zero-preflight CORS compatibility
    if (
      method === 'GET' &&
      typeof resolvedInput === 'string' &&
      !resolvedInput.includes('user_id=')
    ) {
      const sep = resolvedInput.includes('?') ? '&' : '?';
      resolvedInput = `${resolvedInput}${sep}user_id=${encodeURIComponent(userId)}`;
    }
  }

  // Coalesce identical concurrent GETs and serve 20s SWR cache for heavy read routes
  const isCoalesceCandidate =
    method === 'GET' &&
    typeof resolvedInput === 'string' &&
    !init.signal &&
    !rawPathname.startsWith('/api/v1/stream') &&
    !rawPathname.startsWith('/rest/stream') &&
    !rawPathname.startsWith('/api/v1/download');

  if (isCoalesceCandidate && typeof resolvedInput === 'string') {
    const isShortCached = CACHEABLE_READ_PREFIXES.some((p) => rawPathname.startsWith(p));
    if (isShortCached) {
      const hit = shortReadCache.get(resolvedInput);
      if (hit && Date.now() < hit.expiresAt) {
        return Promise.resolve(hit.res.clone());
      }
      if (hit) shortReadCache.delete(resolvedInput);
    }

    const inflight = inflightGets.get(resolvedInput);
    if (inflight) {
      return inflight.then((res) => res.clone());
    }

    const p = originalFetch(resolvedInput, init)
      .then((res) => {
        if (isShortCached && res.ok) {
          if (shortReadCache.size > 40) shortReadCache.clear();
          shortReadCache.set(resolvedInput as string, {
            res: res.clone(),
            expiresAt: Date.now() + 20000,
          });
        }
        return res;
      })
      .finally(() => {
        inflightGets.delete(resolvedInput as string);
      });
    inflightGets.set(resolvedInput, p);
    return p.then((res) => res.clone());
  }

  return originalFetch(resolvedInput, init);
};

// Fetch and sync custom server branding (App Name, Logo, Tagline)
fetchServerBranding();

ReactDOM.createRoot(document.getElementById('root')!).render(
  <React.StrictMode>
    <App />
  </React.StrictMode>,
);
