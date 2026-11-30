// Which of my computers this browser is on (A7, PRD 1.43), so Finish now pressed here opens
// the form here. The JAP helper's setup opens JAP once with ?finish-helper=<id>; that id is
// kept in this browser only. A private window keeps nothing, and then the panel asks.
const KEY = 'jap.finishHelper'

export function thisComputer(): string | null {
  try {
    return window.localStorage.getItem(KEY)
  } catch {
    return null
  }
}

export function setThisComputer(id: string | null) {
  try {
    if (id) window.localStorage.setItem(KEY, id)
    else window.localStorage.removeItem(KEY)
  } catch {
    /* private window: nothing kept */
  }
}

// On load: keep the id from the setup's link, drop it from the address, and show Settings,
// where the computer now says This computer.
export function pairFromLink() {
  const url = new URL(window.location.href)
  const id = url.searchParams.get('finish-helper')
  if (!id || !/^[0-9a-f-]{36}$/i.test(id)) return
  setThisComputer(id)
  url.searchParams.delete('finish-helper')
  url.hash = '#settings'
  window.history.replaceState(null, '', url.toString())
}
