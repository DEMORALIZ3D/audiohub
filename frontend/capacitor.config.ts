import type { CapacitorConfig } from '@capacitor/cli';

const config: CapacitorConfig = {
  appId: 'com.audiohub.music',
  appName: 'Audiohub',
  webDir: '../backend/frontend_dist',
  plugins: {
    SystemBars: {
      style: 'DARK',
      insetsHandling: 'disable'
    }
  }
};

export default config;
