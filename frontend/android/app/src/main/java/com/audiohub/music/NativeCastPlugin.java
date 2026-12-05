package com.audiohub.music;

import android.content.Context;
import android.net.Uri;
import android.net.wifi.WifiManager;
import android.os.Handler;
import android.os.Looper;
import android.util.Log;
import androidx.annotation.NonNull;
import androidx.mediarouter.app.MediaRouteChooserDialog;
import androidx.mediarouter.media.MediaRouteSelector;
import androidx.mediarouter.media.MediaRouter;
import com.getcapacitor.JSArray;
import com.getcapacitor.JSObject;
import com.getcapacitor.Plugin;
import com.getcapacitor.PluginCall;
import com.getcapacitor.PluginMethod;
import com.getcapacitor.annotation.CapacitorPlugin;
import com.google.android.gms.cast.CastDevice;
import com.google.android.gms.cast.CastMediaControlIntent;
import com.google.android.gms.cast.MediaInfo;
import com.google.android.gms.cast.MediaLoadRequestData;
import com.google.android.gms.cast.MediaMetadata;
import com.google.android.gms.cast.MediaSeekOptions;
import com.google.android.gms.cast.MediaStatus;
import com.google.android.gms.cast.framework.CastContext;
import com.google.android.gms.cast.framework.CastSession;
import com.google.android.gms.cast.framework.SessionManager;
import com.google.android.gms.cast.framework.SessionManagerListener;
import com.google.android.gms.cast.framework.media.RemoteMediaClient;
import com.google.android.gms.common.ConnectionResult;
import com.google.android.gms.common.GoogleApiAvailability;
import com.google.android.gms.common.images.WebImage;
import java.util.List;

@CapacitorPlugin(name = "NativeCast")
public class NativeCastPlugin extends Plugin {
    private static final String TAG = "AudioHubNativeCast";

    private final Handler mainHandler = new Handler(Looper.getMainLooper());
    private MediaRouter mediaRouter;
    private MediaRouteSelector routeSelector;
    private CastContext castContext;
    private SessionManager sessionManager;
    private PluginCall pendingConnectCall;
    private RemoteMediaClient attachedMediaClient;
    private WifiManager.MulticastLock multicastLock;
    private int lastMediaState = MediaStatus.PLAYER_STATE_UNKNOWN;
    private boolean isLoadingMedia = false;

    private final MediaRouter.Callback routeCallback = new MediaRouter.Callback() {
        @Override
        public void onRouteAdded(@NonNull MediaRouter router, @NonNull MediaRouter.RouteInfo route) {
            emitDevicesChanged();
        }

        @Override
        public void onRouteRemoved(@NonNull MediaRouter router, @NonNull MediaRouter.RouteInfo route) {
            emitDevicesChanged();
        }

        @Override
        public void onRouteChanged(@NonNull MediaRouter router, @NonNull MediaRouter.RouteInfo route) {
            emitDevicesChanged();
        }

        @Override
        public void onRouteSelected(@NonNull MediaRouter router, @NonNull MediaRouter.RouteInfo route, int reason) {
            emitDevicesChanged();
        }

        @Override
        public void onRouteUnselected(@NonNull MediaRouter router, @NonNull MediaRouter.RouteInfo route, int reason) {
            emitDevicesChanged();
        }
    };

    private final RemoteMediaClient.Callback mediaClientCallback = new RemoteMediaClient.Callback() {
        @Override
        public void onStatusUpdated() {
            if (attachedMediaClient == null) return;
            MediaStatus status = attachedMediaClient.getMediaStatus();
            if (status == null) return;

            int state = status.getPlayerState();
            int idleReason = status.getIdleReason();
            if (state == MediaStatus.PLAYER_STATE_PLAYING || state == MediaStatus.PLAYER_STATE_BUFFERING) {
                isLoadingMedia = false;
            }

            JSObject ev = new JSObject();
            ev.put("playerState", playerStateName(state));
            ev.put("idleReason", idleReasonName(idleReason));
            ev.put("isPaused", state == MediaStatus.PLAYER_STATE_PAUSED);
            ev.put("currentTime", attachedMediaClient.getApproximateStreamPosition() / 1000.0);
            ev.put("duration", attachedMediaClient.getStreamDuration() / 1000.0);
            ev.put("isLoading", isLoadingMedia);
            ev.put("wasPlaying", lastMediaState == MediaStatus.PLAYER_STATE_PLAYING);

            lastMediaState = state;
            notifyListeners("mediaStatusChanged", ev);
        }
    };

    private final SessionManagerListener<CastSession> sessionListener = new SessionManagerListener<CastSession>() {
        @Override
        public void onSessionStarting(@NonNull CastSession session) {
            emitSessionState(false, "");
        }

        @Override
        public void onSessionStarted(@NonNull CastSession session, @NonNull String sessionId) {
            attachMediaClient(session);
            String name = getSessionDeviceName(session);
            emitSessionState(true, name);
            if (pendingConnectCall != null) {
                JSObject ret = new JSObject();
                ret.put("connected", true);
                ret.put("deviceName", name);
                pendingConnectCall.resolve(ret);
                pendingConnectCall = null;
            }
        }

        @Override
        public void onSessionStartFailed(@NonNull CastSession session, int error) {
            detachMediaClient();
            emitSessionState(false, "");
            if (pendingConnectCall != null) {
                pendingConnectCall.reject("Cast session start failed (code " + error + ")");
                pendingConnectCall = null;
            }
        }

        @Override
        public void onSessionEnding(@NonNull CastSession session) {}

        @Override
        public void onSessionEnded(@NonNull CastSession session, int error) {
            detachMediaClient();
            emitSessionState(false, "");
        }

        @Override
        public void onSessionResuming(@NonNull CastSession session, @NonNull String sessionId) {}

        @Override
        public void onSessionResumed(@NonNull CastSession session, boolean wasSuspended) {
            attachMediaClient(session);
            emitSessionState(true, getSessionDeviceName(session));
        }

        @Override
        public void onSessionResumeFailed(@NonNull CastSession session, int error) {
            detachMediaClient();
            emitSessionState(false, "");
        }

        @Override
        public void onSessionSuspended(@NonNull CastSession session, int reason) {}
    };

    @Override
    public void load() {
        mainHandler.post(() -> {
            try {
                int playStatus = GoogleApiAvailability.getInstance().isGooglePlayServicesAvailable(getContext());
                if (playStatus != ConnectionResult.SUCCESS) {
                    Log.w(TAG, "Google Play Services unavailable for Cast: " + playStatus);
                    return;
                }
                routeSelector = new MediaRouteSelector.Builder()
                    .addControlCategory(
                        CastMediaControlIntent.categoryForCast(
                            CastOptionsProvider.DEFAULT_MEDIA_RECEIVER_APP_ID
                        )
                    )
                    .build();
                mediaRouter = MediaRouter.getInstance(getContext());
                castContext = CastContext.getSharedInstance(getContext());
                sessionManager = castContext.getSessionManager();
                sessionManager.addSessionManagerListener(sessionListener, CastSession.class);
                mediaRouter.addCallback(routeSelector, routeCallback, MediaRouter.CALLBACK_FLAG_REQUEST_DISCOVERY);
            } catch (Exception e) {
                Log.w(TAG, "NativeCast initialization failed: " + e.getMessage());
            }
        });
    }

    @Override
    protected void handleOnDestroy() {
        mainHandler.post(() -> {
            try {
                releaseMulticastLock();
                detachMediaClient();
                if (sessionManager != null) {
                    sessionManager.removeSessionManagerListener(sessionListener, CastSession.class);
                }
                if (mediaRouter != null) {
                    mediaRouter.removeCallback(routeCallback);
                }
            } catch (Exception ignored) {}
        });
        super.handleOnDestroy();
    }

    private void acquireMulticastLock() {
        try {
            if (multicastLock == null) {
                WifiManager wifi = (WifiManager) getContext().getApplicationContext().getSystemService(Context.WIFI_SERVICE);
                if (wifi != null) {
                    multicastLock = wifi.createMulticastLock("AudioHubCastDiscovery");
                    multicastLock.setReferenceCounted(false);
                }
            }
            if (multicastLock != null && !multicastLock.isHeld()) {
                multicastLock.acquire();
            }
        } catch (Exception e) {
            Log.w(TAG, "MulticastLock acquire failed: " + e.getMessage());
        }
    }

    private void releaseMulticastLock() {
        try {
            if (multicastLock != null && multicastLock.isHeld()) {
                multicastLock.release();
            }
        } catch (Exception ignored) {}
    }

    private void attachMediaClient(CastSession session) {
        detachMediaClient();
        if (session != null) {
            attachedMediaClient = session.getRemoteMediaClient();
            if (attachedMediaClient != null) {
                attachedMediaClient.registerCallback(mediaClientCallback);
            }
        }
    }

    private void detachMediaClient() {
        if (attachedMediaClient != null) {
            try {
                attachedMediaClient.unregisterCallback(mediaClientCallback);
            } catch (Exception ignored) {}
            attachedMediaClient = null;
        }
        lastMediaState = MediaStatus.PLAYER_STATE_UNKNOWN;
        isLoadingMedia = false;
    }

    private String getSessionDeviceName(CastSession session) {
        if (session != null && session.getCastDevice() != null) {
            return session.getCastDevice().getFriendlyName();
        }
        return "Google Cast Speaker";
    }

    private JSArray buildDeviceList() {
        JSArray arr = new JSArray();
        if (mediaRouter == null || routeSelector == null) return arr;
        List<MediaRouter.RouteInfo> routes = mediaRouter.getRoutes();
        MediaRouter.RouteInfo selected = mediaRouter.getSelectedRoute();
        for (MediaRouter.RouteInfo route : routes) {
            if (route.isDefault() || !route.isEnabled() || !route.matchesSelector(routeSelector)) {
                continue;
            }
            JSObject obj = new JSObject();
            obj.put("id", route.getId());
            obj.put("name", route.getName());
            obj.put("description", route.getDescription() != null ? route.getDescription() : "Chromecast");
            obj.put("isSelected", selected != null && selected.getId().equals(route.getId()));
            CastDevice castDev = CastDevice.getFromBundle(route.getExtras());
            String model = castDev != null && castDev.getModelName() != null ? castDev.getModelName().toLowerCase() : "";
            boolean isScreen = model.contains("hub") || model.contains("tv") || model.contains("chromecast") || route.getName().toLowerCase().contains("tv");
            obj.put("deviceType", isScreen ? "tv" : "speaker");
            arr.put(obj);
        }
        return arr;
    }

    private void emitDevicesChanged() {
        JSObject data = new JSObject();
        data.put("devices", buildDeviceList());
        notifyListeners("devicesChanged", data);
    }

    private void emitSessionState(boolean connected, String deviceName) {
        JSObject data = new JSObject();
        data.put("connected", connected);
        data.put("deviceName", deviceName);
        notifyListeners("sessionStateChanged", data);
    }

    @PluginMethod
    public void isAvailable(PluginCall call) {
        mainHandler.post(() -> {
            JSObject ret = new JSObject();
            ret.put("available", castContext != null && mediaRouter != null);
            call.resolve(ret);
        });
    }

    @PluginMethod
    public void startDiscovery(PluginCall call) {
        mainHandler.post(() -> {
            if (mediaRouter == null || routeSelector == null) {
                JSObject ret = new JSObject();
                ret.put("devices", new JSArray());
                call.resolve(ret);
                return;
            }
            acquireMulticastLock();
            mediaRouter.removeCallback(routeCallback);
            mediaRouter.addCallback(routeSelector, routeCallback, MediaRouter.CALLBACK_FLAG_PERFORM_ACTIVE_SCAN);
            JSObject ret = new JSObject();
            ret.put("devices", buildDeviceList());
            call.resolve(ret);
        });
    }

    @PluginMethod
    public void stopDiscovery(PluginCall call) {
        mainHandler.post(() -> {
            releaseMulticastLock();
            if (mediaRouter != null && routeSelector != null) {
                mediaRouter.removeCallback(routeCallback);
                mediaRouter.addCallback(routeSelector, routeCallback, MediaRouter.CALLBACK_FLAG_REQUEST_DISCOVERY);
            }
            call.resolve();
        });
    }

    @PluginMethod
    public void openNativePicker(PluginCall call) {
        mainHandler.post(() -> {
            if (routeSelector == null || getActivity() == null) {
                call.reject("Google Cast is unavailable on this device");
                return;
            }
            try {
                acquireMulticastLock();
                MediaRouteChooserDialog dialog = new MediaRouteChooserDialog(getActivity());
                dialog.setRouteSelector(routeSelector);
                dialog.show();
                call.resolve();
            } catch (Exception e) {
                call.reject("Could not open native Cast picker: " + e.getMessage());
            }
        });
    }

    @PluginMethod
    public void getDevices(PluginCall call) {
        mainHandler.post(() -> {
            JSObject ret = new JSObject();
            ret.put("devices", buildDeviceList());
            call.resolve(ret);
        });
    }

    @PluginMethod
    public void connect(PluginCall call) {
        String routeId = call.getString("routeId");
        if (routeId == null || routeId.isEmpty()) {
            call.reject("Missing routeId");
            return;
        }
        mainHandler.post(() -> {
            if (mediaRouter == null || sessionManager == null) {
                call.reject("Google Cast is unavailable on this device");
                return;
            }
            MediaRouter.RouteInfo target = null;
            for (MediaRouter.RouteInfo r : mediaRouter.getRoutes()) {
                if (r.getId().equals(routeId)) {
                    target = r;
                    break;
                }
            }
            if (target == null) {
                call.reject("Cast device no longer visible on Wi-Fi");
                return;
            }
            CastSession existing = sessionManager.getCurrentCastSession();
            if (existing != null && existing.isConnected() && mediaRouter.getSelectedRoute().getId().equals(routeId)) {
                JSObject ret = new JSObject();
                ret.put("connected", true);
                ret.put("deviceName", getSessionDeviceName(existing));
                call.resolve(ret);
                return;
            }
            if (pendingConnectCall != null) {
                pendingConnectCall.reject("Superseded by another Cast connection attempt");
            }
            pendingConnectCall = call;
            mediaRouter.selectRoute(target);

            mainHandler.postDelayed(() -> {
                if (pendingConnectCall == call) {
                    pendingConnectCall = null;
                    call.reject("Timed out connecting to Chromecast");
                }
            }, 15000);
        });
    }

    @PluginMethod
    public void disconnect(PluginCall call) {
        mainHandler.post(() -> {
            try {
                if (sessionManager != null) {
                    sessionManager.endCurrentSession(true);
                }
                if (mediaRouter != null) {
                    mediaRouter.unselect(MediaRouter.UNSELECT_REASON_DISCONNECTED);
                }
                detachMediaClient();
                emitSessionState(false, "");
                call.resolve();
            } catch (Exception e) {
                call.reject("Disconnect failed: " + e.getMessage());
            }
        });
    }

    @PluginMethod
    public void loadMedia(PluginCall call) {
        String url = call.getString("url");
        if (url == null || url.isEmpty()) {
            call.reject("Missing stream url");
            return;
        }
        String contentType = call.getString("contentType", "audio/mp4");
        String title = call.getString("title", "AudioHub Track");
        String artist = call.getString("artist", "AudioHub");
        String album = call.getString("album", "");
        String artworkUrl = call.getString("artworkUrl", "");
        double positionSeconds = call.getDouble("positionSeconds", 0.0);
        boolean autoplay = call.getBoolean("autoplay", true);

        mainHandler.post(() -> {
            if (sessionManager == null) {
                call.reject("Cast session manager unavailable");
                return;
            }
            CastSession session = sessionManager.getCurrentCastSession();
            if (session == null || !session.isConnected()) {
                call.reject("No active Cast session");
                return;
            }
            RemoteMediaClient client = session.getRemoteMediaClient();
            if (client == null) {
                call.reject("RemoteMediaClient unavailable");
                return;
            }
            attachMediaClient(session);
            isLoadingMedia = true;

            MediaMetadata metadata = new MediaMetadata(MediaMetadata.MEDIA_TYPE_MUSIC_TRACK);
            metadata.putString(MediaMetadata.KEY_TITLE, title);
            metadata.putString(MediaMetadata.KEY_ARTIST, artist);
            if (album != null && !album.isEmpty()) {
                metadata.putString(MediaMetadata.KEY_ALBUM_TITLE, album);
            }
            if (artworkUrl != null && !artworkUrl.isEmpty()) {
                metadata.addImage(new WebImage(Uri.parse(artworkUrl)));
            }

            MediaInfo mediaInfo = new MediaInfo.Builder(url)
                .setStreamType(MediaInfo.STREAM_TYPE_BUFFERED)
                .setContentType(contentType)
                .setMetadata(metadata)
                .build();

            MediaLoadRequestData loadReq = new MediaLoadRequestData.Builder()
                .setMediaInfo(mediaInfo)
                .setAutoplay(autoplay)
                .setCurrentTime((long) (Math.max(0.0, positionSeconds) * 1000.0))
                .build();

            client.load(loadReq).setResultCallback(result -> {
                if (result.getStatus().isSuccess()) {
                    JSObject ret = new JSObject();
                    ret.put("ok", true);
                    call.resolve(ret);
                } else {
                    isLoadingMedia = false;
                    call.reject("Cast loadMedia failed: " + result.getStatus().getStatusMessage());
                }
            });
        });
    }

    @PluginMethod
    public void play(PluginCall call) {
        mainHandler.post(() -> {
            CastSession s = sessionManager != null ? sessionManager.getCurrentCastSession() : null;
            RemoteMediaClient c = s != null ? s.getRemoteMediaClient() : null;
            if (c != null) c.play();
            call.resolve();
        });
    }

    @PluginMethod
    public void pause(PluginCall call) {
        mainHandler.post(() -> {
            CastSession s = sessionManager != null ? sessionManager.getCurrentCastSession() : null;
            RemoteMediaClient c = s != null ? s.getRemoteMediaClient() : null;
            if (c != null) c.pause();
            call.resolve();
        });
    }

    @PluginMethod
    public void seek(PluginCall call) {
        double position = call.getDouble("position", 0.0);
        mainHandler.post(() -> {
            CastSession s = sessionManager != null ? sessionManager.getCurrentCastSession() : null;
            RemoteMediaClient c = s != null ? s.getRemoteMediaClient() : null;
            if (c != null) {
                c.seek(new MediaSeekOptions.Builder().setPosition((long) (Math.max(0.0, position) * 1000.0)).build());
            }
            call.resolve();
        });
    }

    @PluginMethod
    public void setVolume(PluginCall call) {
        double level = call.getDouble("level", 0.8);
        mainHandler.post(() -> {
            CastSession s = sessionManager != null ? sessionManager.getCurrentCastSession() : null;
            if (s != null) {
                try {
                    s.setVolume(Math.max(0.0, Math.min(1.0, level)));
                } catch (Exception ignored) {}
            }
            call.resolve();
        });
    }

    @PluginMethod
    public void getStatus(PluginCall call) {
        mainHandler.post(() -> {
            CastSession s = sessionManager != null ? sessionManager.getCurrentCastSession() : null;
            JSObject ret = new JSObject();
            boolean connected = s != null && s.isConnected();
            ret.put("connected", connected);
            ret.put("deviceName", connected ? getSessionDeviceName(s) : "");
            if (connected && s.getRemoteMediaClient() != null) {
                RemoteMediaClient c = s.getRemoteMediaClient();
                ret.put("currentTime", c.getApproximateStreamPosition() / 1000.0);
                ret.put("duration", c.getStreamDuration() / 1000.0);
                MediaStatus st = c.getMediaStatus();
                ret.put("isPaused", st != null && st.getPlayerState() == MediaStatus.PLAYER_STATE_PAUSED);
                ret.put("playerState", st != null ? playerStateName(st.getPlayerState()) : "IDLE");
            }
            call.resolve(ret);
        });
    }

    private String playerStateName(int state) {
        switch (state) {
            case MediaStatus.PLAYER_STATE_PLAYING: return "PLAYING";
            case MediaStatus.PLAYER_STATE_PAUSED: return "PAUSED";
            case MediaStatus.PLAYER_STATE_BUFFERING: return "BUFFERING";
            case MediaStatus.PLAYER_STATE_LOADING: return "LOADING";
            case MediaStatus.PLAYER_STATE_IDLE: return "IDLE";
            default: return "UNKNOWN";
        }
    }

    private String idleReasonName(int reason) {
        switch (reason) {
            case MediaStatus.IDLE_REASON_FINISHED: return "FINISHED";
            case MediaStatus.IDLE_REASON_CANCELED: return "CANCELLED";
            case MediaStatus.IDLE_REASON_INTERRUPTED: return "INTERRUPTED";
            case MediaStatus.IDLE_REASON_ERROR: return "ERROR";
            default: return "NONE";
        }
    }
}
