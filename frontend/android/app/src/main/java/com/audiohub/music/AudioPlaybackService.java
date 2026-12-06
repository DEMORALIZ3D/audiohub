package com.audiohub.music;

import android.app.Notification;
import android.app.NotificationChannel;
import android.app.NotificationManager;
import android.app.PendingIntent;
import android.app.Service;
import android.content.Context;
import android.content.Intent;
import android.content.pm.ServiceInfo;
import android.graphics.Bitmap;
import android.graphics.BitmapFactory;
import android.media.AudioAttributes;
import android.media.AudioFocusRequest;
import android.media.AudioManager;
import android.net.wifi.WifiManager;
import android.os.Build;
import android.os.Handler;
import android.os.IBinder;
import android.os.Looper;
import android.os.PowerManager;
import android.support.v4.media.MediaMetadataCompat;
import android.support.v4.media.session.MediaSessionCompat;
import android.support.v4.media.session.PlaybackStateCompat;
import androidx.core.app.NotificationCompat;
import androidx.media.app.NotificationCompat.MediaStyle;
import java.io.InputStream;
import java.net.HttpURLConnection;
import java.net.URL;
import java.util.concurrent.ExecutorService;
import java.util.concurrent.Executors;

public class AudioPlaybackService extends Service {
    public static final String ACTION_UPDATE_MEDIA = "com.audiohub.music.ACTION_UPDATE_MEDIA";
    public static final String ACTION_PLAY = "com.audiohub.music.ACTION_PLAY";
    public static final String ACTION_PAUSE = "com.audiohub.music.ACTION_PAUSE";
    public static final String ACTION_TOGGLE = "com.audiohub.music.ACTION_TOGGLE";
    public static final String ACTION_NEXT = "com.audiohub.music.ACTION_NEXT";
    public static final String ACTION_PREV = "com.audiohub.music.ACTION_PREV";

    private static final String CHANNEL_ID = "audiohub_playback_channel";
    private static final int NOTIFICATION_ID = 4533;

    public interface MediaActionListener {
        void onMediaAction(String action, double positionSeconds);
    }

    private static volatile MediaActionListener actionListener;

    public static void setActionListener(MediaActionListener listener) {
        actionListener = listener;
    }

    private PowerManager.WakeLock wakeLock;
    private WifiManager.WifiLock wifiLock;
    private AudioManager audioManager;
    private AudioFocusRequest audioFocusRequest;
    private MediaSessionCompat mediaSession;
    private final Handler mainHandler = new Handler(Looper.getMainLooper());
    private final ExecutorService artExecutor = Executors.newSingleThreadExecutor();

    private String currentTitle = "AudioHub";
    private String currentArtist = "Tap to open player";
    private String currentAlbum = "";
    private String currentArtworkUrl = "";
    private Bitmap currentArtworkBitmap = null;
    private long currentDurationMs = 0;
    private long currentPositionMs = 0;
    private boolean currentIsPlaying = false;

    private final AudioManager.OnAudioFocusChangeListener focusChangeListener = focusChange -> {
        if (focusChange == AudioManager.AUDIOFOCUS_LOSS || focusChange == AudioManager.AUDIOFOCUS_LOSS_TRANSIENT) {
            dispatchAction("pause", 0);
        } else if (focusChange == AudioManager.AUDIOFOCUS_GAIN) {
            if (currentIsPlaying) {
                dispatchAction("play", 0);
            }
        }
    };

    private void dispatchAction(String action, double posSeconds) {
        MediaActionListener listener = actionListener;
        if (listener != null) {
            listener.onMediaAction(action, posSeconds);
        }
    }

    @Override
    public void onCreate() {
        super.onCreate();
        createNotificationChannel();
        acquireLocks();
        audioManager = (AudioManager) getSystemService(Context.AUDIO_SERVICE);
        initMediaSession();
    }

    private void initMediaSession() {
        mediaSession = new MediaSessionCompat(this, "AudioHubMediaSession");
        mediaSession.setFlags(
            MediaSessionCompat.FLAG_HANDLES_MEDIA_BUTTONS |
            MediaSessionCompat.FLAG_HANDLES_TRANSPORT_CONTROLS
        );
        mediaSession.setCallback(new MediaSessionCompat.Callback() {
            @Override
            public void onPlay() {
                currentIsPlaying = true;
                requestMediaAudioFocus();
                updateSessionStateAndNotification();
                dispatchAction("play", 0);
            }

            @Override
            public void onPause() {
                currentIsPlaying = false;
                updateSessionStateAndNotification();
                dispatchAction("pause", 0);
            }

            @Override
            public void onSkipToNext() {
                dispatchAction("next", 0);
            }

            @Override
            public void onSkipToPrevious() {
                dispatchAction("previous", 0);
            }

            @Override
            public void onSeekTo(long pos) {
                currentPositionMs = Math.max(0, pos);
                updateSessionStateAndNotification();
                dispatchAction("seek", pos / 1000.0);
            }
        });
        mediaSession.setActive(true);
        updateSessionMetadata();
        updateSessionState();
    }

    private void requestMediaAudioFocus() {
        if (audioManager == null) return;
        try {
            if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.O) {
                if (audioFocusRequest == null) {
                    AudioAttributes attrs = new AudioAttributes.Builder()
                        .setUsage(AudioAttributes.USAGE_MEDIA)
                        .setContentType(AudioAttributes.CONTENT_TYPE_MUSIC)
                        .build();
                    audioFocusRequest = new AudioFocusRequest.Builder(AudioManager.AUDIOFOCUS_GAIN)
                        .setAudioAttributes(attrs)
                        .setOnAudioFocusChangeListener(focusChangeListener)
                        .build();
                }
                audioManager.requestAudioFocus(audioFocusRequest);
            } else {
                audioManager.requestAudioFocus(
                    focusChangeListener,
                    AudioManager.STREAM_MUSIC,
                    AudioManager.AUDIOFOCUS_GAIN
                );
            }
        } catch (Exception ignored) {
        }
    }

    @Override
    public int onStartCommand(Intent intent, int flags, int startId) {
        acquireLocks();
        if (intent != null) {
            String action = intent.getAction();
            if (ACTION_UPDATE_MEDIA.equals(action)) {
                String t = intent.getStringExtra("title");
                String a = intent.getStringExtra("artist");
                String alb = intent.getStringExtra("album");
                String art = intent.getStringExtra("artworkUrl");
                long dur = intent.getLongExtra("durationMs", 0);
                long pos = intent.getLongExtra("positionMs", 0);
                boolean playing = intent.getBooleanExtra("isPlaying", false);

                if (t != null && !t.isEmpty()) currentTitle = t;
                if (a != null && !a.isEmpty()) currentArtist = a;
                currentAlbum = alb != null ? alb : "";
                currentDurationMs = Math.max(0, dur);
                currentPositionMs = Math.max(0, pos);
                currentIsPlaying = playing;

                if (currentIsPlaying) {
                    requestMediaAudioFocus();
                }
                if (art != null && !art.equals(currentArtworkUrl)) {
                    currentArtworkUrl = art;
                    if (art.startsWith("http://") || art.startsWith("https://")) {
                        fetchArtworkAsync(art);
                    } else {
                        currentArtworkBitmap = null;
                    }
                }
            } else if (ACTION_TOGGLE.equals(action)) {
                currentIsPlaying = !currentIsPlaying;
                dispatchAction(currentIsPlaying ? "play" : "pause", 0);
            } else if (ACTION_PLAY.equals(action)) {
                currentIsPlaying = true;
                dispatchAction("play", 0);
            } else if (ACTION_PAUSE.equals(action)) {
                currentIsPlaying = false;
                dispatchAction("pause", 0);
            } else if (ACTION_NEXT.equals(action)) {
                dispatchAction("next", 0);
            } else if (ACTION_PREV.equals(action)) {
                dispatchAction("previous", 0);
            }
        }

        updateSessionMetadata();
        updateSessionState();
        startForegroundSafe(buildNotification());
        return START_STICKY;
    }

    private void fetchArtworkAsync(String artUrl) {
        artExecutor.execute(() -> {
            HttpURLConnection conn = null;
            try {
                URL url = new URL(artUrl);
                conn = (HttpURLConnection) url.openConnection();
                conn.setConnectTimeout(4000);
                conn.setReadTimeout(5000);
                conn.setInstanceFollowRedirects(true);
                conn.connect();
                if (conn.getResponseCode() == 200) {
                    try (InputStream is = conn.getInputStream()) {
                        Bitmap bmp = BitmapFactory.decodeStream(is);
                        if (bmp != null && artUrl.equals(currentArtworkUrl)) {
                            Bitmap scaled = bmp.getWidth() > 512
                                ? Bitmap.createScaledBitmap(bmp, 512, 512, true)
                                : bmp;
                            mainHandler.post(() -> {
                                if (artUrl.equals(currentArtworkUrl)) {
                                    currentArtworkBitmap = scaled;
                                    updateSessionStateAndNotification();
                                }
                            });
                        }
                    }
                }
            } catch (Exception ignored) {
            } finally {
                if (conn != null) conn.disconnect();
            }
        });
    }

    private void updateSessionStateAndNotification() {
        updateSessionMetadata();
        updateSessionState();
        NotificationManager nm = getSystemService(NotificationManager.class);
        if (nm != null) {
            nm.notify(NOTIFICATION_ID, buildNotification());
        }
    }

    private void updateSessionMetadata() {
        if (mediaSession == null) return;
        MediaMetadataCompat.Builder mb = new MediaMetadataCompat.Builder()
            .putString(MediaMetadataCompat.METADATA_KEY_TITLE, currentTitle)
            .putString(MediaMetadataCompat.METADATA_KEY_ARTIST, currentArtist)
            .putString(MediaMetadataCompat.METADATA_KEY_ALBUM, currentAlbum)
            .putLong(MediaMetadataCompat.METADATA_KEY_DURATION, currentDurationMs);
        if (currentArtworkBitmap != null) {
            mb.putBitmap(MediaMetadataCompat.METADATA_KEY_ALBUM_ART, currentArtworkBitmap);
        }
        mediaSession.setMetadata(mb.build());
    }

    private void updateSessionState() {
        if (mediaSession == null) return;
        long actions = PlaybackStateCompat.ACTION_PLAY
            | PlaybackStateCompat.ACTION_PAUSE
            | PlaybackStateCompat.ACTION_PLAY_PAUSE
            | PlaybackStateCompat.ACTION_SKIP_TO_NEXT
            | PlaybackStateCompat.ACTION_SKIP_TO_PREVIOUS
            | PlaybackStateCompat.ACTION_SEEK_TO;
        int state = currentIsPlaying ? PlaybackStateCompat.STATE_PLAYING : PlaybackStateCompat.STATE_PAUSED;
        mediaSession.setPlaybackState(
            new PlaybackStateCompat.Builder()
                .setActions(actions)
                .setState(state, currentPositionMs, currentIsPlaying ? 1.0f : 0.0f)
                .build()
        );
    }

    private void startForegroundSafe(Notification notification) {
        try {
            if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.Q) {
                startForeground(
                    NOTIFICATION_ID,
                    notification,
                    ServiceInfo.FOREGROUND_SERVICE_TYPE_MEDIA_PLAYBACK
                );
            } else {
                startForeground(NOTIFICATION_ID, notification);
            }
        } catch (Exception ignored) {
        }
    }

    private void acquireLocks() {
        try {
            if (wakeLock == null) {
                PowerManager pm = (PowerManager) getSystemService(Context.POWER_SERVICE);
                if (pm != null) {
                    wakeLock = pm.newWakeLock(
                        PowerManager.PARTIAL_WAKE_LOCK,
                        "AudioHub::MediaPlaybackWakeLock"
                    );
                    wakeLock.setReferenceCounted(false);
                }
            }
            if (wakeLock != null && !wakeLock.isHeld()) {
                wakeLock.acquire();
            }
        } catch (Exception ignored) {
        }

        try {
            if (wifiLock == null) {
                WifiManager wm = (WifiManager) getApplicationContext().getSystemService(Context.WIFI_SERVICE);
                if (wm != null) {
                    wifiLock = wm.createWifiLock(WifiManager.WIFI_MODE_FULL_HIGH_PERF, "AudioHub::MediaPlaybackWifiLock");
                    wifiLock.setReferenceCounted(false);
                }
            }
            if (wifiLock != null && !wifiLock.isHeld()) {
                wifiLock.acquire();
            }
        } catch (Exception ignored) {
        }
    }

    private void releaseLocks() {
        try {
            if (wakeLock != null && wakeLock.isHeld()) {
                wakeLock.release();
            }
        } catch (Exception ignored) {
        }
        try {
            if (wifiLock != null && wifiLock.isHeld()) {
                wifiLock.release();
            }
        } catch (Exception ignored) {
        }
    }

    private void createNotificationChannel() {
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.O) {
            NotificationChannel channel = new NotificationChannel(
                CHANNEL_ID,
                "AudioHub Playback",
                NotificationManager.IMPORTANCE_LOW
            );
            channel.setDescription("Media controls and background audio playback");
            channel.setShowBadge(false);
            NotificationManager manager = getSystemService(NotificationManager.class);
            if (manager != null) {
                manager.createNotificationChannel(channel);
            }
        }
    }

    private PendingIntent serviceActionPendingIntent(String action, int reqCode) {
        Intent i = new Intent(this, AudioPlaybackService.class);
        i.setAction(action);
        int flags = PendingIntent.FLAG_UPDATE_CURRENT;
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.M) {
            flags |= PendingIntent.FLAG_IMMUTABLE;
        }
        return PendingIntent.getService(this, reqCode, i, flags);
    }

    private Notification buildNotification() {
        Intent notificationIntent = new Intent(this, MainActivity.class);
        notificationIntent.setFlags(Intent.FLAG_ACTIVITY_CLEAR_TOP | Intent.FLAG_ACTIVITY_SINGLE_TOP);
        int pendingFlags = PendingIntent.FLAG_UPDATE_CURRENT;
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.M) {
            pendingFlags |= PendingIntent.FLAG_IMMUTABLE;
        }
        PendingIntent contentIntent = PendingIntent.getActivity(this, 0, notificationIntent, pendingFlags);

        int toggleIcon = currentIsPlaying ? android.R.drawable.ic_media_pause : android.R.drawable.ic_media_play;
        String toggleLabel = currentIsPlaying ? "Pause" : "Play";

        NotificationCompat.Builder builder = new NotificationCompat.Builder(this, CHANNEL_ID)
            .setContentTitle(currentTitle)
            .setContentText(currentArtist)
            .setSubText(currentAlbum)
            .setSmallIcon(android.R.drawable.ic_media_play)
            .setContentIntent(contentIntent)
            .setVisibility(NotificationCompat.VISIBILITY_PUBLIC)
            .setCategory(NotificationCompat.CATEGORY_TRANSPORT)
            .setOngoing(currentIsPlaying)
            .setSilent(true)
            .addAction(android.R.drawable.ic_media_previous, "Previous", serviceActionPendingIntent(ACTION_PREV, 1))
            .addAction(toggleIcon, toggleLabel, serviceActionPendingIntent(ACTION_TOGGLE, 2))
            .addAction(android.R.drawable.ic_media_next, "Next", serviceActionPendingIntent(ACTION_NEXT, 3));

        if (currentArtworkBitmap != null) {
            builder.setLargeIcon(currentArtworkBitmap);
        }
        if (mediaSession != null) {
            builder.setStyle(
                new MediaStyle()
                    .setMediaSession(mediaSession.getSessionToken())
                    .setShowActionsInCompactView(0, 1, 2)
            );
        }
        return builder.build();
    }

    @Override
    public void onDestroy() {
        releaseLocks();
        if (mediaSession != null) {
            mediaSession.setActive(false);
            mediaSession.release();
        }
        artExecutor.shutdownNow();
        super.onDestroy();
    }

    @Override
    public IBinder onBind(Intent intent) {
        return null;
    }
}
