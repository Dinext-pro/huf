import path from 'node:path';
import { defineConfig } from 'vite';

/** Host-page entrypoints with stable names under /assets/huf/embed/. */
export default defineConfig({
  publicDir: false,
  // Vite library builds otherwise leave React's process.env checks in the browser bundle.
  define: { 'process.env.NODE_ENV': JSON.stringify('production') },
  resolve: {
    alias: { '@': path.resolve(__dirname, './src') },
  },
  build: {
    target: 'es2022',
    outDir: '../huf/public/embed',
    emptyOutDir: true,
    lib: {
      entry: {
        'huf-flow-builder': 'src/embed/huf-flow-builder.ts',
        'huf-realtime-voice': 'src/embed/huf-realtime-voice.ts',
      },
      formats: ['es'],
      fileName: (_format, entryName) => entryName + '.js',
    },
  },
});
