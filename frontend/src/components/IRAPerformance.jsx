/**
 * Performance card for the managed Alpaca IRA: deposit-adjusted (time-weighted) return since funding, against all
 * stocks (VTI) and a 50/50 stock/bond mix. Read-only. Refreshes every minute while the US market is open.
 */
import { useQuery } from 'react-query'
import useMarketRefresh from '../hooks/useMarketRefresh'
import { fetchIRAPerformance } from '../api/client'

const sign = v => (v > 0 ? '+' : v < 0 ? '−' : '')
const pctText = v => (v == null ? '—' : `${sign(v)}${Math.abs(v).toFixed(2)}%`)
const ptsText = v => (v == null ? '—' : `${sign(v)}${Math.abs(v).toFixed(2)} pts`)
const tone = v => (v == null || v === 0 ? 'text-slate-400' : v > 0 ? 'text-emerald-400' : 'text-red-400')
const usd = v => (v != null ? new Intl.NumberFormat('en-US', { style: 'currency', currency: 'USD' }).format(v) : '—')
const shortDate = iso => new Date(`${iso}T12:00:00`).toLocaleDateString([], { month: 'short', day: 'numeric' })

const LINES = [
  { key: 'ira', label: 'IRA', color: '#818cf8', width: 2.5, dash: '' },
  { key: 'mix', label: '50/50 stocks & bonds', color: '#94a3b8', width: 1.75, dash: '2 3' },
  { key: 'stocks', label: 'All stocks (VTI)', color: '#fbbf24', width: 1.75, dash: '6 4' },
]

function Tile({ label, value, sub, valueClass = 'text-slate-100' }) {
  return (
    <div className="card-sm">
      <div className="text-[10px] uppercase tracking-wider text-slate-500">{label}</div>
      <div className={`text-lg font-bold num mt-1 ${valueClass}`}>{value}</div>
      {sub && <div className="text-[10px] text-slate-500 mt-0.5">{sub}</div>}
    </div>
  )
}

function Chart({ series }) {
  if (!series || series.length < 2) {
    return <div className="text-xs text-slate-500">The chart appears after the second trading day.</div>
  }
  const w = 640, h = 190, padL = 38, padR = 8, padT = 10, padB = 22
  const vals = series.flatMap(p => LINES.map(l => p[l.key])).filter(v => v != null)
  let lo = Math.min(...vals, 100), hi = Math.max(...vals, 100)
  const pad = Math.max((hi - lo) * 0.15, 0.25)
  lo -= pad; hi += pad
  const x = i => padL + (i / (series.length - 1)) * (w - padL - padR)
  const y = v => padT + (1 - (v - lo) / (hi - lo)) * (h - padT - padB)
  const path = key => {
    let d = '', pen = false
    series.forEach((p, i) => {
      if (p[key] == null) { pen = false; return }
      d += `${pen ? 'L' : 'M'}${x(i).toFixed(1)},${y(p[key]).toFixed(1)} `
      pen = true
    })
    return d
  }
  const ticks = [lo + pad, 100, hi - pad].filter((v, i, a) => a.indexOf(v) === i)
  const last = series[series.length - 1]
  const desc = `Growth of 100 since ${series[0].date}: IRA ${last.ira.toFixed(2)}`
    + (last.mix != null ? `, 50/50 mix ${last.mix.toFixed(2)}` : '') + (last.stocks != null ? `, VTI ${last.stocks.toFixed(2)}` : '')
  return (
    <svg viewBox={`0 0 ${w} ${h}`} className="w-full h-48" role="img" aria-label={desc}>
      {ticks.map(v => (
        <g key={v}>
          <line x1={padL} x2={w - padR} y1={y(v)} y2={y(v)} stroke="currentColor" className="text-white/10"
                strokeDasharray={v === 100 ? '' : '2 4'} />
          <text x={padL - 6} y={y(v) + 3} textAnchor="end" className="fill-slate-500" fontSize="10">{v.toFixed(1)}</text>
        </g>
      ))}
      {LINES.map(l => (
        <path key={l.key} d={path(l.key)} fill="none" stroke={l.color} strokeWidth={l.width}
              strokeDasharray={l.dash} strokeLinejoin="round" strokeLinecap="round" vectorEffect="non-scaling-stroke" />
      ))}
      <text x={padL} y={h - 6} className="fill-slate-500" fontSize="10">{shortDate(series[0].date)}</text>
      <text x={w - padR} y={h - 6} textAnchor="end" className="fill-slate-500" fontSize="10">{shortDate(last.date)}</text>
    </svg>
  )
}

export default function IRAPerformance() {
  const refreshMs = useMarketRefresh()
  const q = useQuery('ira-performance', fetchIRAPerformance,
                     { staleTime: 30000, retry: false, refetchOnWindowFocus: false,
                       refetchInterval: refreshMs, refetchIntervalInBackground: false })
  const d = q.data

  if (q.isLoading) return <div className="card"><div className="h-40 rounded bg-white/[0.04] animate-pulse" /></div>
  if (q.isError) {
    return <div className="card text-sm text-slate-500">Performance isn't available right now (the broker or price data didn't answer).</div>
  }
  if (!d?.ready) {
    return (
      <div className="card space-y-1">
        <div className="text-slate-100 font-semibold">Performance</div>
        <div className="text-sm text-slate-400">History starts once the account has been funded for a full trading day.</div>
      </div>
    )
  }

  const since = d.periods.find(p => p.key === 'since')
  const today = d.periods.find(p => p.key === 'today')
  const edgeMix = since && since.mix != null ? since.ira - since.mix : null
  const rows = d.periods

  return (
    <div className="card space-y-4">
      <div className="flex flex-wrap items-baseline justify-between gap-2">
        <div className="text-slate-100 font-semibold">
          Performance <span className="text-[11px] text-slate-500 font-normal">since funding on {shortDate(d.start)} · deposits and withdrawals removed</span>
        </div>
        <span className={`text-[11px] ${d.market_open ? 'text-emerald-400' : 'text-slate-500'}`}>
          {d.market_open ? '● Live · updates every minute' : '○ Market closed · last close'}
        </span>
      </div>

      <div className="grid grid-cols-2 md:grid-cols-4 gap-3">
        <Tile label={since.label} value={pctText(since.ira)} valueClass={tone(since.ira)}
              sub={edgeMix != null ? `${ptsText(edgeMix)} vs 50/50 mix` : null} />
        <Tile label="Today" value={pctText(today?.ira)} valueClass={tone(today?.ira)}
              sub={today?.mix != null ? `50/50 mix ${pctText(today.mix)}` : null} />
        <Tile label="Worst drop so far" value={pctText(d.stats?.max_drawdown)} valueClass={tone(d.stats?.max_drawdown)}
              sub="peak to low since funding" />
        <Tile label="Value now" value={usd(d.equity)}
              sub={d.net_flows ? `incl. ${usd(d.net_flows)} net deposits` : 'no deposits since funding'} />
      </div>

      <div>
        <Chart series={d.series} />
        <div className="flex flex-wrap gap-x-4 gap-y-1 mt-1 text-[11px] text-slate-400" aria-hidden="true">
          {LINES.map(l => (
            <span key={l.key} className="flex items-center gap-1.5">
              <svg width="22" height="6"><line x1="0" x2="22" y1="3" y2="3" stroke={l.color} strokeWidth={l.width} strokeDasharray={l.dash} /></svg>
              {l.label}
            </span>
          ))}
          <span className="text-slate-600">growth of 100</span>
        </div>
      </div>

      <table className="w-full text-xs">
        <thead>
          <tr className="text-[10px] uppercase tracking-wider text-slate-500 text-right">
            <th className="text-left font-normal pb-1">Period</th>
            <th className="font-normal pb-1">IRA</th>
            <th className="font-normal pb-1">50/50 mix</th>
            <th className="font-normal pb-1">VTI</th>
            <th className="font-normal pb-1">vs 50/50</th>
          </tr>
        </thead>
        <tbody>
          {rows.map(p => (
            <tr key={p.key} className="border-t border-white/5 text-right num">
              <td className="text-left text-slate-300 py-1.5 font-sans">{p.label}</td>
              <td className={tone(p.ira)}>{pctText(p.ira)}</td>
              <td className={tone(p.mix)}>{pctText(p.mix)}</td>
              <td className={tone(p.stocks)}>{pctText(p.stocks)}</td>
              <td className={p.mix != null ? tone(p.ira - p.mix) : 'text-slate-500'}>{p.mix != null ? ptsText(p.ira - p.mix) : '—'}</td>
            </tr>
          ))}
        </tbody>
      </table>

      <div className="space-y-1">
        {d.stats?.best_day && d.stats?.worst_day && (
          <div className="text-[11px] text-slate-500">
            Best day {pctText(d.stats.best_day.pct)} ({shortDate(d.stats.best_day.date)}) · worst day {pctText(d.stats.worst_day.pct)} ({shortDate(d.stats.worst_day.date)}) · {d.sessions} trading day{d.sessions === 1 ? '' : 's'} tracked
          </div>
        )}
        {(d.notes || []).map((n, i) => <div key={i} className={`text-[11px] ${i === 0 && n.startsWith('Only') ? 'text-amber-400/90' : 'text-slate-600'}`}>{n}</div>)}
      </div>
    </div>
  )
}
