import { useLayoutEffect, useRef, useState, type RefObject } from 'react'
import type { ConversationViewState, Exchange, Session } from '../types/chat'

type AutoScrollArgs = {
  regionRef: RefObject<HTMLDivElement | null>
  session: Session | undefined
  items: Exchange[]
  visible: boolean
  hasNextPage: boolean
  isFetching: boolean
  isError: boolean
  fetchNextPage: () => Promise<unknown>
  liveView: RefObject<ConversationViewState>
  updateView: (change: Partial<ConversationViewState>) => void
}

export function useAutoScroll({
  regionRef,
  session,
  items,
  visible,
  hasNextPage,
  isFetching,
  isError,
  fetchNextPage,
  liveView,
  updateView,
}: AutoScrollArgs) {
  const restored = useRef(false)
  const shouldScroll = useRef(false)
  const pendingAnchor = useRef<{ top: number; height: number } | null>(null)
  const [newReply, setNewReply] = useState(false)

  useLayoutEffect(() => {
    const box = regionRef.current
    if (!box || !session || !visible) return
    if (!restored.current) {
      const anchor = liveView.current.anchor
      if (anchor && items[0] && anchor.seq < items[0].seq && hasNextPage && !isError) {
        if (!isFetching) void fetchNextPage()
        return
      }
      const row = anchor && box.querySelector<HTMLElement>('[data-seq="' + anchor.seq + '"]')
      box.scrollTop =
        row && anchor
          ? box.scrollTop + row.getBoundingClientRect().top - box.getBoundingClientRect().top - anchor.offset
          : liveView.current.scroll ?? box.scrollHeight
      restored.current = true
    } else if (pendingAnchor.current && box.scrollHeight !== pendingAnchor.current.height) {
      const { top, height } = pendingAnchor.current
      box.scrollTop = top + box.scrollHeight - height
      pendingAnchor.current = null
    } else if (shouldScroll.current && !isFetching) {
      box.scrollTop = box.scrollHeight
      shouldScroll.current = false
    }
  }, [session, items.length, isFetching, isError, visible])

  function handleScroll(box: HTMLDivElement) {
    if (!restored.current || !box.clientHeight) return
    const top = box.getBoundingClientRect().top
    const row = Array.from(box.querySelectorAll<HTMLElement>('[data-seq]')).find(
      el => el.getBoundingClientRect().bottom > top,
    )
    updateView({
      scroll: box.scrollTop,
      anchor: row ? { seq: Number(row.dataset.seq), offset: row.getBoundingClientRect().top - top } : undefined,
    })
    if (box.scrollHeight - box.scrollTop - box.clientHeight < 40) {
      setNewReply(false)
    }
  }

  function prepareOlderLoad() {
    const box = regionRef.current
    if (box) pendingAnchor.current = { top: box.scrollTop, height: box.scrollHeight }
  }

  function clearPendingAnchor() {
    pendingAnchor.current = null
  }

  function markReplyArrived() {
    const box = regionRef.current
    const atEnd = !box || (box.clientHeight > 0 && box.scrollHeight - box.scrollTop - box.clientHeight < 80)
    shouldScroll.current = atEnd
    if (!atEnd) setNewReply(true)
  }

  function scrollToBottom() {
    const box = regionRef.current
    if (box) box.scrollTo({ top: box.scrollHeight, behavior: 'smooth' })
    setNewReply(false)
  }

  return {
    newReply,
    handleScroll,
    prepareOlderLoad,
    clearPendingAnchor,
    markReplyArrived,
    scrollToBottom,
  }
}
