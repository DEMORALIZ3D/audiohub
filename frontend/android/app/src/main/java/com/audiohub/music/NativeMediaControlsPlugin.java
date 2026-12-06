package com.audiohub.music;

import android.content.Intent;
import android.content.pm.PackageInfo;
import android.content.pm.PackageManager;
import android.os.Build;
import com.getcapacitor.JSObject;
import com.getcapacitor.Plugin;
import com.getcapacitor.PluginCall;
import com.getcapacitor.PluginMethod;
import com.getcapacitor.annotation.CapacitorPlugin;

@CapacitorPlugin(name = "NativeMediaControls")
public class NativeMediaControlsPlugin extends Plugin {

    @Override
    public void load() {
        AudioPlaybackService.setActionListener((action, positionSeconds) -> {
            JSObject ev = new JSObject();
            ev.put("action", action);
            if ("seek".equals(action)) {
                ev.put("position", positionSeconds);
            }
            notifyListeners("mediaAction", ev);
        });
    }

    @Override
    protected void handleOnDestroy() {
        AudioPlaybackService.setActionListener(null);
        super.handleOnDestroy();
    }

    @PluginMethod
    public void updateMetadata(PluginCall call) {
        String title = call.getString("title", "AudioHub");
        String artist = call.getString("artist", "");
        String album = call.getString("album", "");
        String artworkUrl = call.getString("artworkUrl", "");
        double durationSec = call.getDouble("durationSeconds", 0.0);
        double positionSec = call.getDouble("positionSeconds", 0.0);
        boolean isPlaying = Boolean.TRUE.equals(call.getBoolean("isPlaying", false));

        Intent intent = new Intent(getContext(), AudioPlaybackService.class);
        intent.setAction(AudioPlaybackService.ACTION_UPDATE_MEDIA);
        intent.putExtra("title", title);
        intent.putExtra("artist", artist);
        intent.putExtra("album", album);
        intent.putExtra("artworkUrl", artworkUrl);
        intent.putExtra("durationMs", (long) (durationSec * 1000.0));
        intent.putExtra("positionMs", (long) (positionSec * 1000.0));
        intent.putExtra("isPlaying", isPlaying);

        try {
            if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.O) {
                getContext().startForegroundService(intent);
            } else {
                getContext().startService(intent);
            }
        } catch (Exception ignored) {
        }
        call.resolve();
    }

    @PluginMethod
    public void getAppVersion(PluginCall call) {
        JSObject ret = new JSObject();
        try {
            PackageManager pm = getContext().getPackageManager();
            String pkg = getContext().getPackageName();
            PackageInfo info = pm.getPackageInfo(pkg, 0);
            long code = Build.VERSION.SDK_INT >= Build.VERSION_CODES.P
                ? info.getLongVersionCode()
                : info.versionCode;
            ret.put("versionCode", code);
            ret.put("versionName", info.versionName != null ? info.versionName : "1.0.0");
            ret.put("packageName", pkg);
        } catch (Exception e) {
            ret.put("versionCode", 0);
            ret.put("versionName", "0.0.0");
            ret.put("packageName", "com.audiohub.music");
        }
        call.resolve(ret);
    }
}
