import { useState } from 'react'
import { Navigate, Route, Routes } from 'react-router-dom'
import { Layout } from './components/Layout'
import { DisclaimerModal } from './components/DisclaimerModal'
import { EditorPage } from './pages/EditorPage'
import { HomePage } from './pages/HomePage'
import { NewWorkflowPage } from './pages/NewWorkflowPage'
import { SettingsPage } from './pages/SettingsPage'
import { WorkflowPage } from './pages/WorkflowPage'

export function App() {
  const [disclaimerAccepted, setDisclaimerAccepted] = useState(false)
  if (!disclaimerAccepted) return <DisclaimerModal onAccepted={async () => { if (window.amodeling) await window.amodeling.startup.acceptDisclaimer(); setDisclaimerAccepted(true) }} />
  return (
    <Routes>
      <Route element={<Layout />}>
        <Route index element={<HomePage />} />
        <Route path="new" element={<NewWorkflowPage />} />
        <Route path="settings" element={<SettingsPage />} />
        <Route path="workflow/:id" element={<WorkflowPage />} />
      </Route>
      <Route path="editor/:id" element={<EditorPage />} />
      <Route path="*" element={<Navigate to="/" replace />} />
    </Routes>
  )
}
