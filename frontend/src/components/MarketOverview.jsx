/**
 * Markets card for the Overview tab: major indexes, volatility / rates / commodities / crypto, and the eleven sector
 * ETFs. Read-only. Refreshes every minute while the US market is open and loads once when it is closed.
 * Up and down are shown with an arrow and a sign as well as colour.
 */
import { useQuery } from 'react-query'
import useMarketRefresh from '../hooks/useMarketRefresh'
import { fetchMarketOverview } from '../api/client'

const TONE = { up: 'text-emerald-400', down: 'text-red-400', flat: 'text-slate-400' }

const tone = v => (v == null || v === 0 ? 'flat' : v > 0 ? 'up' : 'down')
const arrow = v => (v == null || v === 0 ? '' : v > 0 ? '▲' : '▼')
const sign = v => (v > 0 ? '+' : v < 0 ? '−' : '')

function level(item) {
  if (item.price == null) return '—'
  if (item.kind === 'yield') return `${item.price.toFixed(2)}%`
  return item.price.toLocaleString('en-US', { minimumFractionDigits: 2, maximumFractionDigits: 2 })
}

// The move in the item's own unit: percent, or basis points for a yield
function move(item, v) {
  if (v == null) return '—'
  return `${sign(v)}${Math.abs(v).toFixed(item.kind === 'yield' ? 0 : 2)}${item.kind === 'yield' ? ' bps' : '%'}`
}

const dayMove = item => (item.kind === 'yield' ? item.change_bps : item.change_pct)

function Tile({ item }) {
  const d = dayMove(item)
  const label = item.price == null
    ? `${item.name}: no data`
    : `${item.name} ${level(item)}, ${d == null || d === 0 ? 'unchanged' : d > 0 ? 'up' : 'down'} ${move(item, d)} today`
  return (
    <div className="rounded-lg bg-white/[0.03] px-3 py-2" aria-label={label} role="group">
      <div className="text-[10px] uppercase tracking-wider text-slate-500 truncate">{item.name}</div>
      <div className="num text-base font-semibold text-slate-100">{level(item)}</div>
      <div className={`num text-[11px] ${TONE[tone(d)]}`}>{arrow(d)} {move(item, d)}</div>
      {item.stale && <div className="text-[10px] text-amber-400">previous session</div>}
      {item.price != null && (
        <div className="num text-[10px] text-slate-500 flex flex-wrap gap-x-2">
          <span>1M {move(item, item.month)}</span><span>YTD {move(item, item.ytd)}</span>
        </div>
      )}
    </div>
  )
}

function SectorRow({ item, maxAbs }) {
  const d = item.change_pct
  const width = d == null || !maxAbs ? 0 : Math.min(50, (Math.abs(d) / maxAbs) * 50)
  return (
    <div className="grid grid-cols-[minmax(0,9rem)_1fr_4.5rem] sm:grid-cols-[minmax(0,11rem)_1fr_4.5rem_4.5rem_4.5rem] items-center gap-2 text-xs"
         title={`${item.symbol} · ${item.name}`}>
      <span className="truncate text-slate-300">{item.name}</span>
      <span className="relative h-1.5 rounded bg-white/[0.06]" aria-hidden="true">
        <span className="absolute inset-y-0 left-1/2 w-px bg-white/20" />
        {d != null && (
          <span className={`absolute inset-y-0 rounded ${d >= 0 ? 'bg-emerald-400/70' : 'bg-red-400/70'}`}
                style={d >= 0 ? { left: '50%', width: `${width}%` } : { right: '50%', width: `${width}%` }} />
        )}
      </span>
      <span className={`num text-right ${TONE[tone(d)]}`}>{arrow(d)} {move(item, d)}</span>
      <span className="num text-right text-slate-500 hidden sm:block">{move(item, item.month)}</span>
      <span className="num text-right text-slate-500 hidden sm:block">{move(item, item.ytd)}</span>
    </div>
  )
}

function Regime({ regime }) {
  if (!regime || !regime.environment || regime.environment === 'UNKNOWN') return null
  const good = regime.environment === 'BULL', bad = regime.environment === 'BEAR'
  return (
    <span className="text-[11px] text-slate-400">
      Regime <b className={good ? 'text-emerald-400' : bad ? 'text-red-400' : 'text-slate-200'}>{regime.environment}</b>
      {' · '}S&amp;P {regime.spy_above_200 ? 'above' : 'below'} 200-day
      {regime.vix != null ? ` · VIX ${Number(regime.vix).toFixed(1)}` : ''}
    </span>
  )
}

export default function MarketOverview({ regime }) {
  const refreshMs = useMarketRefresh()
  const q = useQuery('market-overview', fetchMarketOverview,
                     { staleTime: 30000, retry: false, refetchOnWindowFocus: false,
                       refetchInterval: refreshMs, refetchIntervalInBackground: false })
  const data = q.data
  const group = key => data?.groups?.find(g => g.key === key)
  const sectors = [...(group('sectors')?.items || [])].sort((a, b) => (b.change_pct ?? -99) - (a.change_pct ?? -99))
  const maxAbs = Math.max(0, ...sectors.map(s => Math.abs(s.change_pct ?? 0)))
  const ss = data?.sectors_summary
  const updated = data?.updated
    ? new Date(data.updated).toLocaleTimeString([], { hour: 'numeric', minute: '2-digit', second: '2-digit' }) : null

  return (
    <div className="card p-4 space-y-4">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <div className="flex items-center gap-3">
          <div className="text-[10px] font-bold uppercase tracking-widest text-slate-500">Markets</div>
          {data && (
            <span className={`text-[11px] ${data.market_open ? 'text-emerald-400' : 'text-slate-500'}`}>
              {data.market_open ? '● Live · updates every minute' : '○ Market closed · last session'}
            </span>
          )}
        </div>
        <Regime regime={regime} />
      </div>

      {q.isLoading ? <div className="h-40 rounded bg-white/[0.04] animate-pulse" />
        : q.isError || !data ? <div className="text-xs text-slate-500">Market data not available right now.</div>
        : (
          <>
            {['indexes', 'macro'].map(k => group(k) && (
              <div key={k} className="space-y-2">
                <div className="text-[10px] uppercase tracking-wider text-slate-500">{group(k).title}</div>
                <div className={`grid grid-cols-2 sm:grid-cols-3 ${k === 'indexes' ? 'lg:grid-cols-4' : 'lg:grid-cols-6'} gap-2`}>
                  {group(k).items.map(i => <Tile key={i.symbol} item={i} />)}
                </div>
              </div>
            ))}

            <div className="space-y-2">
              <div className="flex flex-wrap items-baseline justify-between gap-x-4">
                <div className="text-[10px] uppercase tracking-wider text-slate-500">Sectors, best to worst today</div>
                {ss && (
                  <div className="text-[11px] text-slate-400">
                    {ss.up} of {ss.count} up · leader {ss.leader.name} {sign(ss.leader.change_pct)}{Math.abs(ss.leader.change_pct).toFixed(2)}%
                    {' · '}laggard {ss.laggard.name} {sign(ss.laggard.change_pct)}{Math.abs(ss.laggard.change_pct).toFixed(2)}%
                  </div>
                )}
              </div>
              <div className="hidden sm:grid grid-cols-[minmax(0,11rem)_1fr_4.5rem_4.5rem_4.5rem] gap-2 text-[10px] uppercase tracking-wider text-slate-600">
                <span /><span /><span className="text-right">Today</span><span className="text-right">1M</span><span className="text-right">YTD</span>
              </div>
              <div className="space-y-1.5">
                {sectors.map(s => <SectorRow key={s.symbol} item={s} maxAbs={maxAbs} />)}
              </div>
            </div>

            <div className="text-[11px] text-slate-600">
              {updated ? `Updated ${updated}. ` : ''}{data.note}
              {data.missing?.length ? ` No data right now for ${data.missing.slice(0, 5).join(', ')}.` : ''}
            </div>
          </>
        )}
    </div>
  )
}
