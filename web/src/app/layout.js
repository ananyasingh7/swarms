// ABOUTME: Root layout: dark only, Herdr's graphite chrome colour, the single stylesheet.
import './herdr.css'

export const metadata = {
  title: 'Swarm',
  description: 'A 24/7 swarm of coding agents across harnesses',
  icons: { icon: '/icon.svg' },
}

export const viewport = {
  themeColor: '#101114',
}

export default function RootLayout({ children }) {
  return (
    <html lang="en">
      <body>{children}</body>
    </html>
  )
}
