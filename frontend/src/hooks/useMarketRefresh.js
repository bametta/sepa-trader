import { useEffect, useState } from 'react'

// Is the US stock market open right now (Mon-Fri 9:30-16:00 Eastern)? Holidays are not modelled: on a holiday the
// refresh just finds nothing new. Returns false if the browser can't do time zones.
export function marketOpenET(now = new Date()) {
  try {
    const parts = new Intl.DateTimeFormat('en-US', {
      timeZone: 'America/New_York', weekday: 'short', hour: 'numeric', minute: 'numeric', hour12: false,
    }).formatToParts(now)
    const get = t => parts.find(p => p.type === t)?.value
    const wd = get('weekday')
    if (wd === 'Sat' || wd === 'Sun') return false
    const mins = (parseInt(get('hour'), 10) % 24) * 60 + parseInt(get('minute'), 10)
    return mins >= 9 * 60 + 30 && mins < 16 * 60
  } catch (e) {
    return false
  }
}

// A react-query `refetchInterval` value: every `ms` while the market is open, otherwise false (no timer).
// Re-checked every 30 s so the refresh starts at the open and stops at the close without a page reload.
export default function useMarketRefresh(ms = 60000) {
  const [open, setOpen] = useState(marketOpenET())
  useEffect(() => {
    const id = setInterval(() => setOpen(marketOpenET()), 30000)
    return () => clearInterval(id)
  }, [])
  return open ? ms : false
}
