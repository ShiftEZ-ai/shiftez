import { defineConfig } from 'vite'
import react from '@vitejs/plugin-react'
import tailwindcss from '@tailwindcss/vite'
export default defineConfig({
  root: '.',
  plugins: [react(), tailwindcss()],
  build: { outDir: 'dist', emptyOutDir: true, manifest: false, cssCodeSplit: true, rollupOptions: { output: { entryFileNames: 'assets-v2/[name]-[hash].js', chunkFileNames: 'assets-v2/[name]-[hash].js', assetFileNames: 'assets-v2/[name]-[hash][extname]' } } },
  resolve: { alias: { '@': new URL('./src', import.meta.url).pathname } },
  server: { port: 4178, strictPort: true }
})
