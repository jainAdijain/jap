import { useEffect, useRef, useState, type KeyboardEvent, type PointerEvent } from 'react'

import { api, type Live, type LiveInput, type LiveState } from '../api/client'
import { errorText } from '../format'

// Finish now inside JAP (A7, PRD 1.44). The employer's form, filled in by JAP, runs in a
// browser on JAP's server; this shows it as a picture that refreshes a few times a second
// and sends my pointer, wheel and keys back to it, so I solve the puzzle and press Submit
// here, from any computer or the phone. JAP never touches the puzzle itself.

const KEYS = new Set(['Enter', 'Tab', 'Backspace', 'Delete', 'Escape', 'ArrowUp', 'ArrowDown', 'ArrowLeft', 'ArrowRight', 'Home', 'End', 'PageUp', 'PageDown'])
const OPEN: LiveState[] = ['loading', 'ready']

export default function LiveForm({ appId, onEnd }: { appId: string; onEnd: (state: LiveState, message: string) => void }) {
  const [live, setLive] = useState<Live | null>(null)
  const [src, setSrc] = useState<string | null>(null)
  const [error, setError] = useState<string | null>(null)
  const [typed, setTyped] = useState('')
  const view = useRef<HTMLDivElement>(null)
  const size = useRef({ width: 820, height: 1000 })
  const pressed = useRef(false)
  const lastMove = useRef(0)
  const ended = useRef(onEnd)
  ended.current = onEnd

  // Start (or rejoin) the browser, then fetch each new picture until it ends.
  useEffect(() => {
    let stop = false
    let url: string | null = null
    const run = async () => {
      let seq = 0
      try {
        const first = await api.liveStart(appId)
        size.current = { width: first.width, height: first.height }
        setLive(first)
      } catch (err) {
        setError(errorText(err))
        return
      }
      while (!stop) {
        try {
          const f = await api.liveFrame(appId, seq)
          if (stop) break
          if (f.image) {
            const next = URL.createObjectURL(f.image)
            if (url) URL.revokeObjectURL(url)
            url = next
            setSrc(next)
            seq = f.seq
          }
          if (!OPEN.includes(f.state)) {
            const last = await api.liveStatus(appId)
            setLive(last)
            ended.current(last.state, last.message)
            break
          }
          setLive((l) => (l && l.state !== f.state ? { ...l, state: f.state } : l))
          if (f.state === 'ready') void api.liveStatus(appId).then((l) => !stop && setLive(l), () => undefined)
        } catch {
          await new Promise((r) => setTimeout(r, 1000))
        }
      }
    }
    void run()
    return () => {
      stop = true
      if (url) URL.revokeObjectURL(url)
    }
  }, [appId])

  const send = (ev: LiveInput) => void api.liveInput(appId, ev).catch(() => undefined)
  const at = (e: { clientX: number; clientY: number }) => {
    const r = view.current!.getBoundingClientRect()
    return { x: ((e.clientX - r.left) / r.width) * size.current.width, y: ((e.clientY - r.top) / r.height) * size.current.height }
  }

  // The wheel scrolls the form, not the panel, so its listener must be able to prevent that.
  useEffect(() => {
    const el = view.current
    if (!el) return
    let dy = 0
    let dx = 0
    let timer: ReturnType<typeof setTimeout> | null = null
    const onWheel = (e: WheelEvent) => {
      e.preventDefault()
      dy += e.deltaY
      dx += e.deltaX
      const p = at(e)
      if (!timer)
        timer = setTimeout(() => {
          send({ kind: 'wheel', ...p, dx, dy })
          dx = dy = 0
          timer = null
        }, 80)
    }
    el.addEventListener('wheel', onWheel, { passive: false })
    return () => el.removeEventListener('wheel', onWheel)
  })

  const down = (e: PointerEvent<HTMLDivElement>) => {
    e.preventDefault()
    view.current?.focus()
    e.currentTarget.setPointerCapture(e.pointerId)
    pressed.current = true
    send({ kind: 'down', ...at(e) })
  }
  const move = (e: PointerEvent<HTMLDivElement>) => {
    if (!pressed.current || Date.now() - lastMove.current < 50) return
    lastMove.current = Date.now()
    send({ kind: 'move', ...at(e) })
  }
  const up = (e: PointerEvent<HTMLDivElement>) => {
    if (!pressed.current) return
    pressed.current = false
    send({ kind: 'up', ...at(e) })
  }
  const key = (e: KeyboardEvent<HTMLDivElement>) => {
    if (e.ctrlKey || e.metaKey || e.altKey) return
    if (e.key.length === 1) send({ kind: 'text', text: e.key })
    else if (KEYS.has(e.key)) send({ kind: 'key', key: e.key })
    else return
    e.preventDefault()
  }

  const state = live?.state ?? 'loading'
  const open = OPEN.includes(state)
  if (error) return <div className="note-box warn">{error}</div>
  return (
    <div className="live">
      <div className="note-box" role="status">
        {live?.message ?? 'Opening the form and filling it in…'}
      </div>
      <div
        ref={view}
        className={open ? 'live-view' : 'live-view done'}
        tabIndex={0}
        aria-label="The employer's form, filled in by JAP. Click and type here as on the page itself."
        style={{ aspectRatio: `${size.current.width} / ${size.current.height}` }}
        onPointerDown={open ? down : undefined}
        onPointerMove={open ? move : undefined}
        onPointerUp={open ? up : undefined}
        onPointerCancel={open ? up : undefined}
        onKeyDown={open ? key : undefined}
        onContextMenu={(e) => e.preventDefault()}
      >
        {src ? <img src={src} alt="" draggable={false} /> : <span className="muted">Opening the form…</span>}
      </div>
      {open && (
        <div className="inline">
          <button type="button" className="btn-sm" onClick={() => send({ kind: 'wheel', x: 10, y: 10, dy: -500 })}>
            Scroll up
          </button>
          <button type="button" className="btn-sm" onClick={() => send({ kind: 'wheel', x: 10, y: 10, dy: 500 })}>
            Scroll down
          </button>
          <form
            className="inline"
            onSubmit={(e) => {
              e.preventDefault()
              if (typed) send({ kind: 'text', text: typed })
              setTyped('')
            }}
          >
            <input aria-label="Type into the form" placeholder="Type into the form" value={typed} onChange={(e) => setTyped(e.target.value)} style={{ width: 180 }} />
            <button type="submit" className="btn-sm">
              Type
            </button>
          </form>
          <button type="button" className="btn-sm btn-quiet" onClick={() => void api.liveStop(appId).then((l) => setLive(l), () => undefined)}>
            Stop
          </button>
        </div>
      )}
    </div>
  )
}
