import { useCallback, useEffect, useState, type FormEvent } from 'react'

import { api, type FinishHelper, type FinishHelperAdded } from '../api/client'
import { useApp } from '../appContext'
import { errorText, when } from '../format'
import { setThisComputer, thisComputer } from '../thisComputer'

// Settings > Computers that finish puzzle jobs (A7, PRD 1.43). Finish now opens a puzzle
// job's filled form on one of these. Each runs the JAP helper (infra/scripts/finish.py) on
// macOS, Windows or Linux with its own key, which is shown once, when the computer is added.

const OS: Record<string, string> = { macos: 'macOS', windows: 'Windows', linux: 'Linux' }

const REPO = 'https://github.com/jainadijain/jap.git'

function setupCommand(a: FinishHelperAdded): string {
  return `uv run --with playwright==1.64.1 --with certifi python infra/scripts/finish.py --setup ${a.api_url} ${a.key}`
}

function Added({ added, onDone }: { added: FinishHelperAdded; onDone: () => void }) {
  const cmd = setupCommand(added)
  const [copied, setCopied] = useState(false)
  return (
    <div className="account-form wide">
      <p className="warn-text small">
        This command holds {added.name}'s key, and it won't be shown again. Run it on {added.name}, not here unless this is {added.name}.
      </p>
      <ol className="help">
        <li>
          Install <a href="https://docs.astral.sh/uv/getting-started/installation/">uv</a> and git if the computer has none (Windows: <code>winget install astral-sh.uv Git.Git</code>; Mac: <code>brew install uv</code>).
        </li>
        <li>
          Open Terminal (on Windows, PowerShell) in the JAP folder. If the computer has none: <code>git clone {REPO}</code> then <code>cd jap</code>.
        </li>
        <li>Run this. It saves the key, gets the browser that opens the forms, starts the helper now and at every sign-in, and opens JAP once there, so Finish now pressed on that computer opens the form on it.</li>
      </ol>
      <pre className="cmd mono">{cmd}</pre>
      <div className="inline">
        <button type="button" onClick={() => void navigator.clipboard?.writeText(cmd).then(() => setCopied(true))}>
          {copied ? 'Copied' : 'Copy the command'}
        </button>
        <button type="button" className="btn-primary" onClick={onDone}>
          Done
        </button>
      </div>
    </div>
  )
}

export default function ComputersSection() {
  const { toast } = useApp()
  const [list, setList] = useState<FinishHelper[] | null>(null)
  const [adding, setAdding] = useState(false)
  const [name, setName] = useState('')
  const [added, setAdded] = useState<FinishHelperAdded | null>(null)
  const [removing, setRemoving] = useState<string | null>(null)
  const [mine, setMine] = useState(thisComputer)
  const [busy, setBusy] = useState(false)

  const load = useCallback(() => api.finishHelpers().then(setList, () => setList((l) => l ?? [])), [])
  useEffect(() => {
    void load()
    const t = setInterval(() => void load(), 10000)
    return () => clearInterval(t)
  }, [load])

  const add = async (e: FormEvent) => {
    e.preventDefault()
    if (!name.trim()) return
    setBusy(true)
    try {
      setAdded(await api.addFinishHelper(name.trim()))
      setAdding(false)
      setName('')
      void load()
    } catch (err) {
      toast({ text: errorText(err), bad: true })
    } finally {
      setBusy(false)
    }
  }
  const remove = async (h: FinishHelper) => {
    setBusy(true)
    try {
      await api.removeFinishHelper(h.id)
      if (mine === h.id) {
        setThisComputer(null)
        setMine(null)
      }
      setRemoving(null)
      toast(`${h.name} is removed. Its key no longer works.`)
      void load()
    } catch (err) {
      toast({ text: errorText(err), bad: true })
    } finally {
      setBusy(false)
    }
  }
  const pick = (h: FinishHelper) => {
    setThisComputer(h.id)
    setMine(h.id)
    toast(`This browser is on ${h.name}: Finish now pressed here opens the form on it.`)
  }

  const status = (h: FinishHelper) =>
    h.connected ? 'Connected' : h.last_seen_at ? `Not connected · last seen ${when(h.last_seen_at)}` : 'Not set up yet: run the command from when you added it'

  return (
    <div className="sec">
      <div className="sec-l">
        <h2>Computers that finish puzzle jobs</h2>
        <p>Optional. Finish now shows a puzzle job's filled form right in its panel, with nothing to set up. For a puzzle that won't work there, Open on my computer opens the form on one of these instead. Mac, Windows or Linux.</p>
      </div>
      <div className="sec-r">
        {list && list.length > 0 && (
          <div className="health">
            {list.map((h) => (
              <div key={h.id} className="hrow computer">
                <i className={h.connected ? 'ok' : ''} />
                <b>
                  {h.name}
                  {mine === h.id && <span className="muted small"> · this computer</span>}
                </b>
                <span className="hd muted">
                  {h.platform ? `${OS[h.platform] ?? h.platform} · ` : ''}
                  {status(h)}
                </span>
                <span className="inline">
                  {mine !== h.id && (
                    <button type="button" className="btn-sm btn-quiet" disabled={busy} onClick={() => pick(h)}>
                      I am on this one
                    </button>
                  )}
                  {removing === h.id ? (
                    <button type="button" className="btn-sm btn-danger" disabled={busy} onClick={() => void remove(h)}>
                      Remove {h.name}?
                    </button>
                  ) : (
                    <button type="button" className="btn-sm btn-quiet" disabled={busy} onClick={() => setRemoving(h.id)}>
                      Remove
                    </button>
                  )}
                </span>
              </div>
            ))}
          </div>
        )}
        {list && list.length === 0 && !added && <p className="muted">No computers added. You only need one if a puzzle won't work inside JAP.</p>}
        {added ? (
          <Added added={added} onDone={() => setAdded(null)} />
        ) : adding ? (
          <form className="account-form" onSubmit={(e) => void add(e)}>
            <label htmlFor="computer-name">Name it as you will know it</label>
            <input id="computer-name" autoFocus maxLength={60} placeholder="Mac, Lenovo, Office PC…" value={name} onChange={(e) => setName(e.target.value)} />
            <div className="inline">
              <button type="submit" className="btn-primary" disabled={busy || !name.trim()}>
                Add
              </button>
              <button type="button" onClick={() => setAdding(false)}>
                Cancel
              </button>
            </div>
          </form>
        ) : (
          <div className="inline">
            <button type="button" onClick={() => setAdding(true)}>
              Add a computer
            </button>
          </div>
        )}
      </div>
    </div>
  )
}
