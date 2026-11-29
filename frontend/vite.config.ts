import { defineConfig } from 'vitest/config';
import react from '@vitejs/plugin-react';

// The backend serves the built SPA in production; in development Vite proxies
// /api to the FastAPI app so the page needs no CORS configuration.
export default defineConfig({
  plugins: [react()],
  server: {
    proxy: {
      '/api': 'http://localhost:8080',
    },
  },
  test: {
    environment: 'node',
    include: ['src/__tests__/**/*.test.{ts,tsx}'],
  },
});
