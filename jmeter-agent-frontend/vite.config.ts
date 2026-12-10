import { defineConfig, loadEnv } from 'vite'
import vue from '@vitejs/plugin-vue'
import { dirname, resolve } from 'path'
import { fileURLToPath } from 'url'
import AutoImport from 'unplugin-auto-import/vite'
import Components from 'unplugin-vue-components/vite'
import { ElementPlusResolver } from 'unplugin-vue-components/resolvers'

const configDir = dirname(fileURLToPath(import.meta.url))

// The backend defaults to 127.0.0.1, but can also bind ::1 or a custom port via
// environment variables or jmeter-agent-backend/.env. Node looks up "localhost" as ::1
// first and does not retry IPv4, so resolve the effective loopback target explicitly.
export function resolveBackendTarget(
  env: Record<string, string | undefined>,
  backendEnv: Record<string, string | undefined> = {},
): string {
  const rawHost = (env.HOST?.trim() || backendEnv.HOST?.trim() || '127.0.0.1').replace(/^\[|\]$/g, '')
  const targetHost = rawHost === '0.0.0.0' ? '127.0.0.1' : rawHost === '::' ? '::1' : rawHost
  const formattedHost = targetHost.includes(':') ? `[${targetHost}]` : targetHost
  const port = env.PORT?.trim() || backendEnv.PORT?.trim() || '8000'
  return `http://${formattedHost}:${port}`
}

export default defineConfig(({ mode }) => {
  const backendEnv = loadEnv(mode, resolve(configDir, '../jmeter-agent-backend'), '')
  const backend = resolveBackendTarget(process.env, backendEnv)

  return {
    plugins: [
      vue(),
      AutoImport({
        // main.ts loads Element Plus's full stylesheet before ours. Per-component imports would load
        // after the theme and put its variables back to their defaults.
        resolvers: [ElementPlusResolver({ importStyle: false })],
        imports: ['vue', 'vue-router', 'pinia'],
        dts: false,
      }),
      Components({
        resolvers: [ElementPlusResolver({ importStyle: false })],
        dts: false,
      }),
    ],
    css: {
      preprocessorOptions: {
        scss: {
          api: 'modern-compiler',
        },
      },
    },
    resolve: {
      alias: {
        '@': resolve(configDir, 'src'),
      },
    },
    server: {
      port: 3000,
      proxy: {
        // Keep changeOrigin: false so the browser's Host header is preserved for
        // TrustedHostMiddleware (e.g. when ALLOWED_HOSTS is customized to ["localhost"]).
        '/api': {
          target: backend,
          changeOrigin: false,
        },
        '/reports': {
          target: backend,
          changeOrigin: false,
        },
      },
      hmr: {
        overlay: true,
      },
    },
    build: {
      outDir: 'dist',
      assetsDir: 'assets',
      sourcemap: false,
      minify: 'terser',
      rollupOptions: {
        output: {
          // Only libraries every page uses get a chunk of their own. Naming whole packages here
          // (element-plus, echarts) put all of each in the first download, tree shaking undone.
          manualChunks: {
            'vue-core': ['vue', 'vue-router', 'pinia'],
            'markdown': ['markdown-it', 'highlight.js'],
          },
        },
      },
      chunkSizeWarningLimit: 1000,
    },
  }
})
