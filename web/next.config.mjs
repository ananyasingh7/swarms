// ABOUTME: Static export (web/out) that the control plane serves at /. Static export, no server runtime.
import { dirname } from 'node:path'
import { fileURLToPath } from 'node:url'

const nextConfig = {
  outputFileTracingRoot: dirname(fileURLToPath(import.meta.url)),
  output: 'export',
  reactStrictMode: true,
  devIndicators: false,
  images: { unoptimized: true },
}

export default nextConfig
