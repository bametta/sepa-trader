/**
 * Trade post-mortem: where the trading strategy makes and loses money, and whether it has earned real money.
 * Read-only. Rebuilt from the trade log; a few dozen trades is a small sample.
 */
import { useState } from 'react'
import { useQuery } from 'react-query'
import { fetchTradeReview } from '../api/client'

const usd = v => (v == null ? '—' : `${v < 0 ? '-' : ''}$${Math.abs(Math.round(v)).toLocaleString('en-US')}`)
const pct = (v, d = 0) => (v == null ? '—' : `${(v * 100).toFixed(d)}%`)
const pp = v => (v == null ? '—' : `${v >= 0 ? '+' : ''}${v.toFixed(1)}%`)
const tone = v => (v > 0 ? 'text-emerald-400' : v < 0 ? 'text-red-400' : 'text-slate-200')
const label = s => String(s || 'unknown').replace(/_/g, ' ').toLowerCase()

function Stat({ title, value, sub, cls = 'text-slate-100' }) {
  return (
    <div>
      <div className="text-[10px] uppercase tracking-wider text-slate-500">{title}</div>
      <div className={`num text-lg font-semibold ${cls}`}>{value}</div>
      {sub && <div className="text-[11px] text-slate-500">{sub}</div>}
    </div>
  )
}

function GroupTable({ title, data, note }) {
  const rows = Object.entries(data || {}).filter(([, v]) => v.n > 0)
  if (!rows.length) return null
  return (
    <div className="card p-4 space-y-2">
      <div className="text-[10px] font-bold uppercase tracking-widest text-slate-500">{title}</div>
      {note && <div className="text-[11px] text-slate-500">{note}</div>}
      <table className="w-full text-xs">
        <thead>
          <tr className="text-left text-[10px] uppercase tracking-wider text-slate-500">
            <th className="py-1">Group</th><th className="text-right">Trades</th><th className="text-right">Win rate</th>
            <th className="text-right">Avg win</th><th className="text-right">Avg loss</th><th className="text-right">Net</th>
          </tr>
        </thead>
        <tbody>
          {rows.map(([k, v]) => (
            <tr key={k} className="border-t border-white/[0.05]">
              <td className="py-1 text-slate-300">{label(k)}</td>
              <td className="num text-right text-slate-400">{v.n}</td>
              <td className="num text-right text-slate-300">{pct(v.win_rate)}</td>
              <td className="num text-right text-emerald-400/80">{usd(v.avg_win)}</td>
              <td className="num text-right text-red-400/80">{usd(v.avg_loss)}</td>
              <td className={`num text-right ${tone(v.total_pnl)}`}>{usd(v.total_pnl)}</td>
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  )
}

export default function TradeReview() {
  const [mode, setMode] = useState('live')            // real money first; paper is the other, clearly labelled view
  const [view, setView] = useState('auto')            // auto = the broker's fills; 'log' = the bot's own log
  const q = useQuery(['trade-review', mode, view], () => fetchTradeReview(mode, view), { retry: false, staleTime: 5 * 60000 })
  const r = q.data

  return (
    <div className="space-y-4">
      <div className="flex items-center gap-2">
        {['live', 'paper'].map(m => (
          <button key={m} onClick={() => setMode(m)}
                  className={`px-3 py-1 rounded-lg text-xs font-bold border ${mode === m
                    ? (m === 'live' ? 'bg-emerald-500/15 border-emerald-400/50 text-emerald-200'
                                    : 'bg-amber-500/15 border-amber-400/50 text-amber-200')
                    : 'border-white/10 text-slate-500'}`}>
            {m === 'live' ? 'REAL MONEY · live account' : 'PAPER · simulated'}
          </button>
        ))}
        <span className="text-[11px] text-slate-500">
          Trade post-mortem, rebuilt from {r?.source === 'trade_log' ? "the bot's trade log" : "the broker's own fills"}. Read-only.
        </span>
      </div>

      <div className={`rounded-lg border px-4 py-2 text-xs font-semibold ${mode === 'live'
        ? 'border-emerald-400/40 bg-emerald-500/[0.07] text-emerald-200'
        : 'border-amber-400/50 bg-amber-500/[0.10] text-amber-200'}`}>
        {mode === 'live'
          ? 'REAL MONEY: results from your live Alpaca account.'
          : 'PAPER TRADING: simulated money. These results are NOT real profits or losses.'}
      </div>

      {r && !r.empty && r.source === 'broker_fills' && r.coverage && (
        <div className="card p-3 text-[11px] text-slate-400 space-y-1 border border-sky-500/20">
          <div className="flex items-center justify-between gap-2 flex-wrap">
            <span className="font-semibold text-sky-200">Source: the broker's own fills ({r.coverage.fills} fills, {r.coverage.symbols} symbols)</span>
            <button className="underline text-slate-400 hover:text-slate-200" onClick={() => setView('log')}>Show the bot's log instead</button>
          </div>
          <div>
            {r.coverage.trades_not_in_log > 0
              ? <>The bot's own log never recorded <span className="text-amber-300 font-semibold">{r.coverage.trades_not_in_log} of {r.coverage.trades}</span> of these trades
                  ({r.coverage.wins_not_in_log} winners, net <span className={r.coverage.pnl_not_in_log >= 0 ? 'text-emerald-300' : 'text-red-300'}>{usd(r.coverage.pnl_not_in_log)}</span>),
                  so a review built from the log alone would have been wrong.</>
              : 'Every trade also appears in the bot\'s own log.'}
            {r.fills_synced_at ? ` Last synced ${new Date(r.fills_synced_at).toLocaleString()}.` : ''}
          </div>
        </div>
      )}
      {r && !r.empty && r.source === 'trade_log' && r.fills_available && (
        <div className="card p-3 text-[11px] text-amber-200 border border-amber-500/30 flex items-center justify-between gap-2 flex-wrap">
          <span>Showing the bot's own log, which can miss trades. The broker's fills are the reliable record.</span>
          <button className="underline text-slate-300 hover:text-white" onClick={() => setView('auto')}>Show the broker's fills</button>
        </div>
      )}

      {q.isLoading && <div className="card h-40 animate-pulse" />}
      {q.isError && <div className="card p-6 text-sm text-slate-500">The review could not be built right now.</div>}
      {r?.empty && <div className="card p-6 text-sm text-slate-500">
        {mode === 'live' ? 'No real-money trades recorded yet.' : 'No paper trades recorded yet.'}</div>}

      {r && !r.empty && (() => {
        const s = r.stats || {}
        const sc = r.scorecard
        const exits = Object.entries(r.exits || {})
        const exitTotal = exits.reduce((a, [, v]) => a + v.count, 0)
        const stopLike = exits.filter(([k]) => ['STOP_HIT', 'TIME_STOP'].includes(k)).reduce((a, [, v]) => a + v.count, 0)
        const acct = r.account || {}
        return (
          <>
            <div className={`card p-4 space-y-3 border ${sc.ready ? 'border-emerald-500/30' : 'border-amber-500/30'}`}>
              <div className="flex items-center justify-between flex-wrap gap-2">
                <div className="text-sm font-semibold text-slate-100">
                  {mode === 'live' ? 'Real-money record: ' : 'Paper (simulated) record: '}
                  {sc.ready ? 'meets the bar for real money' : 'not ready for real money'}
                </div>
                <div className="text-[11px] text-slate-500">
                  {r.first} to {r.last} · {(r.span_days / 30.4).toFixed(1)} months · market now: {r.regime_now}
                </div>
              </div>
              <ul className="space-y-1">
                {sc.criteria.map(c => (
                  <li key={c.name} className="text-xs flex items-start gap-2">
                    <span className={c.ok ? 'text-emerald-400' : 'text-red-400'}>{c.ok ? '✓' : '✗'}</span>
                    <span className="text-slate-300">{c.name}</span>
                    <span className="ml-auto text-slate-500 num">have {c.have} · need {c.need}</span>
                  </li>
                ))}
              </ul>
              <div className="text-[11px] text-slate-500">
                A strict bar on purpose: most traders never meet it. Until it is met, treat this as research, not income.
              </div>
            </div>

            <div className="card p-4 grid grid-cols-2 sm:grid-cols-4 lg:grid-cols-6 gap-4">
              <Stat title="Closed trades" value={s.n} sub={`${s.wins} won · ${s.losses} lost`} />
              <Stat title="Win rate" value={pct(s.win_rate)} />
              <Stat title="Average win" value={usd(s.avg_win)} cls="text-emerald-400" />
              <Stat title="Average loss" value={usd(s.avg_loss)} cls="text-red-400"
                    sub={s.payoff_ratio ? `win is ${s.payoff_ratio}x the loss` : null} />
              <Stat title="Profit factor" value={s.profit_factor ?? '—'} sub="over 1.3 is the target"
                    cls={s.profit_factor >= 1.3 ? 'text-emerald-400' : 'text-red-400'} />
              <Stat title="Realized result" value={usd(s.total_pnl)} cls={tone(s.total_pnl)}
                    sub={`${usd(s.expectancy)} per trade`} />
            </div>

            {acct.equity != null && (() => {
              const ret = r.account_return_pct
              const emptyAcct = r.account_return_basis === 'realized_only'
              const fromBroker = r.account_return_basis === 'broker_cashflows'
              const adj = acct.pnl || {}
              return (
                <div className="card p-4 space-y-2">
                  <div className="grid grid-cols-2 sm:grid-cols-4 gap-4">
                    <Stat title={mode === 'live' ? 'Live account value' : 'Paper account value'} value={usd(acct.equity)}
                          sub={fromBroker ? `put in ${usd(adj.deposits_total)} · taken out ${usd(adj.withdrawals_total)}`
                            : emptyAcct ? 'empty: funds were taken out' : (acct.deposited ? `deposited ${usd(acct.deposited)}` : null)} />
                    <Stat title={fromBroker ? 'Profit on money put in' : emptyAcct ? 'Realized result vs deposits' : 'Account return'}
                          value={pp(ret)} cls={tone(ret)}
                          sub={fromBroker ? `${usd(adj.total_pnl)} after deposits and withdrawals`
                            : emptyAcct ? 'approximate: closed trades only' : 'includes open positions'} />
                    <Stat title="S&P 500, same period" value={pp(r.benchmark_pct)} cls={tone(r.benchmark_pct)} sub="price only" />
                    <Stat title="Versus the index" value={ret != null && r.benchmark_pct != null ? pp(ret - r.benchmark_pct) : '—'}
                          cls={tone((ret ?? 0) - (r.benchmark_pct ?? 0))} sub="percentage points" />
                  </div>
                  {emptyAcct && (
                    <div className="text-[11px] text-slate-500">
                      This account holds no money now, so account value against deposits would wrongly show a total loss.
                      The return shown is the realized trade results divided by what was deposited.
                    </div>
                  )}
                </div>
              )
            })()}

            <div className="card p-4 space-y-1 text-xs text-slate-300">
              <div className="text-[10px] font-bold uppercase tracking-widest text-slate-500">What stands out</div>
              {exitTotal > 0 && <div>{stopLike} of {exitTotal} exits were stop-losses or time-stops: positions that failed or went nowhere.</div>}
              {s.avg_loss < 0 && s.avg_win > 0 && <div>The average loss is {(Math.abs(s.avg_loss) / s.avg_win).toFixed(1)}x the average win.</div>}
              {(r.by_regime?.uptrend?.n || 0) > 0 && r.by_regime?.choppy?.n + (r.by_regime?.downtrend?.n || 0) > 0 && (
                <div>Trades opened in a clear market uptrend: {r.by_regime.uptrend.n}, net {usd(r.by_regime.uptrend.total_pnl)}.
                  Opened in a choppy or falling market: {(r.by_regime.choppy?.n || 0) + (r.by_regime.downtrend?.n || 0)}, net {usd((r.by_regime.choppy?.total_pnl || 0) + (r.by_regime.downtrend?.total_pnl || 0))}.</div>
              )}
            </div>

            <div className="grid grid-cols-1 lg:grid-cols-2 gap-4">
              <GroupTable title="By setup" data={r.by_setup} />
              <GroupTable title="By market trend when the trade was opened" data={r.by_regime}
                          note="Uptrend means the S&P 500 was above its 50-day and 200-day averages. Momentum setups need it." />
              <GroupTable title="By how long it was held" data={r.by_hold} />
              <div className="card p-4 space-y-2">
                <div className="text-[10px] font-bold uppercase tracking-widest text-slate-500">How positions ended</div>
                <table className="w-full text-xs">
                  <tbody>
                    {exits.map(([k, v]) => (
                      <tr key={k} className="border-t border-white/[0.05]">
                        <td className="py-1 text-slate-300">{label(k)}</td>
                        <td className="num text-right text-slate-400">{v.count}</td>
                        <td className={`num text-right ${tone(v.pnl)}`}>{usd(v.pnl)}</td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            </div>

            {acct.open_positions?.length > 0 && (
              <div className="card p-4 space-y-2">
                <div className="text-[10px] font-bold uppercase tracking-widest text-slate-500">Open positions now</div>
                <table className="w-full text-xs">
                  <tbody>
                    {acct.open_positions.map(p => (
                      <tr key={p.symbol} className="border-t border-white/[0.05]">
                        <td className="py-1 text-slate-300">{p.symbol}</td>
                        <td className="num text-right text-slate-500">{p.qty}</td>
                        <td className={`num text-right ${tone(p.unrealized_pl)}`}>{usd(p.unrealized_pl)} ({pp(p.unrealized_pct)})</td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            )}

            <div className="card p-4 text-[11px] text-slate-500 space-y-1">
              <div className="text-[10px] font-bold uppercase tracking-widest">Data quality</div>
              {r.source === 'broker_fills' ? (
                <div>
                  Built from {r.quality.rows} broker fills: prices and quantities are what actually traded.
                  {r.quality.unmatched_sells > 0 ? ` ${r.quality.unmatched_sells} sale(s) had no matching buy (a position that predates the history) and were not counted.` : ''}
                  {r.open_partial?.length ? ` ${r.open_partial.length} position(s) were partly sold and are not counted as closed trades.` : ''}
                  {' '}The "not in the bot's log" setup means the bot's own log has no record of the entry.
                </div>
              ) : (
              <div>
                {r.quality.rows} log rows. {r.quality.backfill_rows} were bookkeeping "reconcile" entries, of which {r.quality.backfill_ignored} were
                duplicates or already-tracked positions and were ignored. {r.quality.unmatched_sells} sale(s) had no matching buy in the log and were not counted.
                {r.open_partial?.length ? ` ${r.open_partial.length} position(s) were partly sold and are not counted as closed trades.` : ''}
                {r.quality.plan_priced > 0
                  ? ` ${r.quality.plan_priced} log row(s) still use the price the bot planned rather than the broker's actual fill, so results built on them can be a little off; they are corrected automatically once matched to a fill.`
                  : r.quality.plan_priced === 0 ? " Every price in the log is the broker's actual fill." : ''}
              </div>
              )}
              <div>Small sample: a few dozen trades cannot prove or disprove an edge. Planning aid, not financial advice.</div>
            </div>
          </>
        )
      })()}
    </div>
  )
}
