import { createContext, useContext, useEffect, useState, type ReactNode } from 'react'

export type ViewMode = 'operator' | 'research'

type ViewModeContextValue = {
  viewMode: ViewMode
  setViewMode: (mode: ViewMode) => void
  isResearch: boolean
}

const STORAGE_KEY = 'aegis-view-mode'

function readStoredMode(): ViewMode {
  try {
    return localStorage.getItem(STORAGE_KEY) === 'research' ? 'research' : 'operator'
  } catch {
    return 'operator'
  }
}

const ViewModeContext = createContext<ViewModeContextValue>({
  viewMode: 'operator',
  setViewMode: () => {},
  isResearch: false,
})

export function ViewModeProvider({ children }: { children: ReactNode }) {
  const [viewMode, setViewModeState] = useState<ViewMode>(readStoredMode)

  const setViewMode = (mode: ViewMode) => {
    setViewModeState(mode)
    try {
      localStorage.setItem(STORAGE_KEY, mode)
    } catch {
      /* Local storage can be disabled. */
    }
  }

  useEffect(() => {
    document.documentElement.dataset.viewMode = viewMode
  }, [viewMode])

  return (
    <ViewModeContext.Provider value={{ viewMode, setViewMode, isResearch: viewMode === 'research' }}>
      {children}
    </ViewModeContext.Provider>
  )
}

export function useViewMode(): ViewModeContextValue {
  return useContext(ViewModeContext)
}

export function ViewModeToggle() {
  const { viewMode, setViewMode } = useViewMode()
  return (
    <div className="view-mode-toggle" role="group" aria-label="Display mode">
      <button
        type="button"
        className={viewMode === 'operator' ? 'active' : undefined}
        aria-pressed={viewMode === 'operator'}
        onClick={() => setViewMode('operator')}
      >
        Operator
      </button>
      <button
        type="button"
        className={viewMode === 'research' ? 'active' : undefined}
        aria-pressed={viewMode === 'research'}
        onClick={() => setViewMode('research')}
      >
        Research
      </button>
    </div>
  )
}
