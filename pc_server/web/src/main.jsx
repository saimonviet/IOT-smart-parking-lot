import React from 'react'
import { createRoot } from 'react-dom/client'
import { BrowserRouter } from 'react-router-dom'
import App from './App.jsx'
import { getTheme } from './theme.jsx'
import './styles.css'

// áp chế độ sáng/tối trước khi vẽ (CSP không cho script nhúng trong index.html)
document.documentElement.dataset.theme = getTheme()

createRoot(document.getElementById('root')).render(
  <React.StrictMode>
    <BrowserRouter>
      <App />
    </BrowserRouter>
  </React.StrictMode>,
)
