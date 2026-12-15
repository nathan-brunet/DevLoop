// DevLoop-owned fixed Vite configuration.  Target projects may not add
// arbitrary plugins to this trusted configuration.
import { defineConfig } from 'vite'
import react from '@vitejs/plugin-react'
import tailwindcss from '@tailwindcss/vite'

// The CLI forces Vite's ``runner`` config loader for this immutable file;
// target PostCSS or Vite configuration is never loaded by DevLoop.
export default defineConfig({ plugins: [react(), tailwindcss()] })
