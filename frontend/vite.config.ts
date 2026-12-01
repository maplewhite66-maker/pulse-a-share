import { defineConfig } from 'vite';

export default defineConfig({
  build: {
    rollupOptions: {
      output: {
        manualChunks(id) {
          if (id.includes('/node_modules/react/') || id.includes('/node_modules/react-dom/') || id.includes('/node_modules/scheduler/')) {
            return 'react-vendor';
          }
          if (id.includes('/node_modules/zrender/')) {
            return 'zrender';
          }
          if (
            id.includes('/node_modules/echarts/lib/chart/treemap/') ||
            id.includes('/node_modules/echarts/lib/chart/graph/') ||
            id.includes('/node_modules/echarts/lib/component/legend/')
          ) {
            return 'echarts-flow';
          }
          if (id.includes('/node_modules/echarts/')) {
            return 'echarts';
          }
        },
      },
    },
  },
  server: {
    host: '127.0.0.1',
    fs: {
      deny: ['.env', '.env.*', '*.{crt,pem}', '**/.git/**', '**/.pulse/**', '**/*.db*', '**/*.sqlite*'],
    },
    proxy: { '/api': 'http://127.0.0.1:8765', '/ws': { target:'ws://127.0.0.1:8765', ws:true } },
  },
});
