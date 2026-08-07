import { StrictMode } from 'react'
import { createRoot } from 'react-dom/client'

// Self-hosted, so the page makes no request to a font CDN. Ultra has one
// weight by design; Archivo is variable, so the billing lines can run at 800
// without a second file.
import '@fontsource/ultra/400.css'
import '@fontsource-variable/archivo'
import '@fontsource/courier-prime/400.css'
import '@fontsource/courier-prime/700.css'

import './index.css'
import App from './App'

const container = document.getElementById('root')
if (!container) throw new Error('#root is missing from index.html')

createRoot(container).render(
  <StrictMode>
    <App />
  </StrictMode>,
)
