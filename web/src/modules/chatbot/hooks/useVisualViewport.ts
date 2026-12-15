import { useLayoutEffect, type RefObject } from 'react'

export function useVisualViewport(
  widgetRef: RefObject<HTMLElement | null>,
  visible: boolean,
  depKey: unknown,
) {
  useLayoutEffect(() => {
    if (!visible) return
    const viewport = window.visualViewport
    if (!viewport) return
    const syncViewport = () => {
      widgetRef.current?.style.setProperty('--chat-height', viewport.height + 'px')
      widgetRef.current?.style.setProperty(
        '--chat-inset',
        Math.max(0, window.innerHeight - viewport.height - viewport.offsetTop) + 'px',
      )
    }
    syncViewport()
    viewport.addEventListener('resize', syncViewport)
    viewport.addEventListener('scroll', syncViewport)
    return () => {
      viewport.removeEventListener('resize', syncViewport)
      viewport.removeEventListener('scroll', syncViewport)
    }
  }, [widgetRef, visible, depKey])
}
