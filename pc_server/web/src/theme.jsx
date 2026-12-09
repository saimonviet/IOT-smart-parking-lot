import { useSyncExternalStore } from 'react'
import { Moon, Sun } from 'lucide-react'

/** Chế độ nền sáng/tối: lưu trong localStorage, gắn vào <html data-theme>. Mặc định là nền tối. */
const KEY = 'parking_theme'
const listeners = new Set()

export const getTheme = () => (localStorage.getItem(KEY) === 'light' ? 'light' : 'dark')

export function setTheme(t) {
  localStorage.setItem(KEY, t)
  document.documentElement.dataset.theme = t
  listeners.forEach((f) => f())
}

const subscribe = (f) => { listeners.add(f); return () => listeners.delete(f) }
export const useTheme = () => useSyncExternalStore(subscribe, getTheme)

/** Màu cho biểu đồ (recharts nhận màu qua thuộc tính SVG nên không dùng được biến CSS). */
export const CHART = {
  dark: { grid: '#1e293b', axis: '#64748b', tipBg: '#0f172a', tipBorder: '#1e293b', tipText: '#e2e8f0', area: '#14b8a6', bar: '#6366f1', bar2: '#f59e0b' },
  light: { grid: '#e2e8f0', axis: '#64748b', tipBg: '#ffffff', tipBorder: '#dde3ec', tipText: '#0f172a', area: '#0d9488', bar: '#4f46e5', bar2: '#d97706' },
}

export function ThemeButton({ className = '' }) {
  const t = useTheme()
  const light = t === 'light'
  return (
    <button className={`icon-btn theme-btn ${className}`} title={light ? 'Chuyển sang nền tối' : 'Chuyển sang nền sáng'}
      onClick={() => setTheme(light ? 'dark' : 'light')}>
      {light ? <Moon size={18} /> : <Sun size={18} />}
    </button>
  )
}
