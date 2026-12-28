import { defineConfig } from 'vite';
import { cloudflare } from '@cloudflare/vite-plugin';
export default defineConfig({ plugins: [cloudflare()], define: { __STATIC_LAB__: 'false' } });
