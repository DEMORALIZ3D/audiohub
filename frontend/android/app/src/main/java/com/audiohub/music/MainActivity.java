package com.audiohub.music;

import android.content.Intent;
import android.graphics.Color;
import android.os.Build;
import android.os.Bundle;
import android.view.Window;
import android.webkit.WebSettings;
import android.webkit.WebView;
import androidx.core.view.WindowCompat;
import androidx.core.view.WindowInsetsControllerCompat;
import com.getcapacitor.BridgeActivity;

public class MainActivity extends BridgeActivity {
    @Override
    public void onCreate(Bundle savedInstanceState) {
        registerPlugin(NativeCastPlugin.class);
        super.onCreate(savedInstanceState);

        try {
            Window window = getWindow();
            if (window != null) {
                WindowCompat.setDecorFitsSystemWindows(window, true);
                window.setStatusBarColor(Color.parseColor("#121212"));
                window.setNavigationBarColor(Color.parseColor("#121212"));
                WindowInsetsControllerCompat controller = WindowCompat.getInsetsController(window, window.getDecorView());
                if (controller != null) {
                    controller.setAppearanceLightStatusBars(false);
                    controller.setAppearanceLightNavigationBars(false);
                }
            }
        } catch (Exception ignored) {
        }

        configureWebViewForContinuousAudio();
        startPlaybackForegroundService();
    }

    private void configureWebViewForContinuousAudio() {
        try {
            if (getBridge() != null && getBridge().getWebView() != null) {
                WebView webView = getBridge().getWebView();
                WebSettings settings = webView.getSettings();
                // Allow gapless track transitions in background without requiring a new touch gesture
                settings.setMediaPlaybackRequiresUserGesture(false);
                // Allow mixed HTTP/HTTPS content for LAN servers & local Cast/DLNA streams
                settings.setMixedContentMode(WebSettings.MIXED_CONTENT_ALWAYS_ALLOW);
                settings.setDomStorageEnabled(true);
                settings.setDatabaseEnabled(true);
            }
        } catch (Exception ignored) {
        }
    }

    private void startPlaybackForegroundService() {
        try {
            Intent serviceIntent = new Intent(this, AudioPlaybackService.class);
            if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.O) {
                startForegroundService(serviceIntent);
            } else {
                startService(serviceIntent);
            }
        } catch (Exception ignored) {
        }
    }

    @Override
    public void onPause() {
        super.onPause();
        // Prevent Capacitor's default BridgeActivity.onPause() from suspending WebView JS timers
        // and HTML5 <audio> track transitions when the phone screen is locked or app is backgrounded.
        try {
            if (getBridge() != null && getBridge().getWebView() != null) {
                WebView webView = getBridge().getWebView();
                webView.onResume();
                webView.resumeTimers();
            }
        } catch (Exception ignored) {
        }
    }

    @Override
    public void onDestroy() {
        try {
            Intent serviceIntent = new Intent(this, AudioPlaybackService.class);
            stopService(serviceIntent);
        } catch (Exception ignored) {
        }
        super.onDestroy();
    }
}
