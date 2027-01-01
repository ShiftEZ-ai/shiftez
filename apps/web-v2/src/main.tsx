import { createRoot } from 'react-dom/client'
import { App } from './App'
import { takeSignInChoice } from './features/auth-home-inbox/departments'

createRoot(document.getElementById('root')!).render(<App signinChoice={takeSignInChoice()} />)
