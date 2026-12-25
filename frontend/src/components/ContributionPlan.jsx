/**
 * Payday-by-payday contribution schedule: 401(k) percentage against the IRS limit, the catch-up of last year's Roth
 * IRA room before April 15, then this year's Roth IRA deposits. Arithmetic only: it moves no money. IRA amounts
 * shrink as deposits are recorded in the contributions ledger below.
 */
import { useState } from 'react'
import { useQuery, useMutation, useQueryClient } from 'react-query'
import { fetchIRAContributionPlan, saveIRAContributionPlan } from '../api/client'

const usd = v => new Intl.NumberFormat('en-US', { style: 'currency', currency: 'USD' }).format(v || 0)
const usd0 = v => new Intl.NumberFormat('en-US', { style: 'currency', currency: 'USD', maximumFractionDigits: 0 }).format(v || 0)
const dash = v => (v ? usd(v) : '—')
const day = iso => new Date(`${iso}T12:00:00`).toLocaleDateString([], { month: 'short', day: 'numeric', year: 'numeric' })
const errMsg = e => e?.response?.data?.detail || e?.message || 'Request failed'

function Tile({ label, value, sub }) {
  return (
    <div className="card-sm">
      <div className="text-[10px] uppercase tracking-wider text-slate-500">{label}</div>
      <div className="text-lg font-bold text-slate-100 num mt-1">{value}</div>
      {sub && <div className="text-[11px] text-slate-500 mt-0.5">{sub}</div>}
    </div>
  )
}

function ConfigForm({ initial, onSave, saving, error, onCancel }) {
  const [f, setF] = useState({
    anchor_payday: initial?.anchor_payday || '',
    period_days: initial?.period_days || 14,
    gross_annual_pay: initial?.gross_annual_pay || '',
    k401_pct: initial?.k401_pct ?? '',
    catchup_last_payday: initial?.catchup_last_payday || '',
    spouse_catchup: initial?.spouse_catchup ?? true,
  })
  const set = k => e => setF({ ...f, [k]: e.target.value })
  const submit = e => {
    e.preventDefault()
    const body = { anchor_payday: f.anchor_payday, period_days: parseInt(f.period_days, 10),
                   gross_annual_pay: parseFloat(f.gross_annual_pay), k401_pct: parseFloat(f.k401_pct || 0),
                   spouse_catchup: f.spouse_catchup }
    if (f.catchup_last_payday) body.catchup_last_payday = f.catchup_last_payday
    onSave(body)
  }
  return (
    <form onSubmit={submit} className="grid grid-cols-2 md:grid-cols-5 gap-2 items-end">
      <label className="text-[10px] uppercase tracking-wider text-slate-500">A payday (any one)
        <input className="input w-full" type="date" required value={f.anchor_payday} onChange={set('anchor_payday')} />
      </label>
      <label className="text-[10px] uppercase tracking-wider text-slate-500">Paid every
        <select className="input w-full" value={f.period_days} onChange={set('period_days')}>
          <option value={14}>2 weeks</option><option value={7}>week</option>
        </select>
      </label>
      <label className="text-[10px] uppercase tracking-wider text-slate-500">Gross pay / year $
        <input className="input w-full" type="number" min="1" step="1" required value={f.gross_annual_pay} onChange={set('gross_annual_pay')} />
      </label>
      <label className="text-[10px] uppercase tracking-wider text-slate-500">401(k) % of pay
        <input className="input w-full" type="number" min="0" max="100" step="0.01" required value={f.k401_pct} onChange={set('k401_pct')} />
      </label>
      <label className="text-[10px] uppercase tracking-wider text-slate-500">Last catch-up payday (optional)
        <input className="input w-full" type="date" value={f.catchup_last_payday} onChange={set('catchup_last_payday')} />
      </label>
      <label className="col-span-2 md:col-span-5 flex items-center gap-2 text-xs text-slate-400">
        <input type="checkbox" checked={f.spouse_catchup} onChange={e => setF({ ...f, spouse_catchup: e.target.checked })} />
        Also catch up her prior-year IRA (uncheck to start hers with the new year)
      </label>
      <div className="col-span-2 md:col-span-5 flex items-center gap-2">
        <button className="btn-primary" disabled={saving}>{saving ? 'Saving…' : 'Save plan'}</button>
        {onCancel && <button type="button" className="btn-ghost" onClick={onCancel}>Cancel</button>}
        {error && <span className="text-sm text-red-400">{errMsg(error)}</span>}
      </div>
    </form>
  )
}

export default function ContributionPlan() {
  const qc = useQueryClient()
  const [editing, setEditing] = useState(false)
  const [showAll, setShowAll] = useState(false)
  const q = useQuery('ira-contrib-plan', fetchIRAContributionPlan, { retry: false, staleTime: 60000 })
  const save = useMutation(saveIRAContributionPlan, {
    onSuccess: d => { qc.setQueryData('ira-contrib-plan', d); setEditing(false) },
  })
  const d = q.data

  if (q.isLoading) return <div className="card"><div className="h-24 rounded bg-white/[0.04] animate-pulse" /></div>
  if (q.isError) return <div className="card text-sm text-red-400">{errMsg(q.error)}</div>

  if (!d?.configured) {
    return (
      <div className="card space-y-3">
        <div className="text-slate-100 font-semibold">{d.year} contribution plan</div>
        <div className="text-sm text-slate-400">
          Enter your pay schedule to spread the 401(k), last year's IRA catch-up and this year's Roth IRA deposits over your paychecks.
        </div>
        <ConfigForm onSave={save.mutate} saving={save.isLoading} error={save.error} />
      </div>
    )
  }

  const k = d.k401
  const hasHer = d.rows.some(r => r.catchup.spouse || r.ira.spouse)
  const rows = showAll ? d.rows : d.rows.slice(0, 8)
  const catchTotal = d.catchup.totals.me + d.catchup.totals.spouse
  const iraTotal = d.ira.totals.me + d.ira.totals.spouse

  return (
    <div className="card space-y-4">
      <div className="flex flex-wrap items-baseline justify-between gap-2">
        <div className="text-slate-100 font-semibold">
          {d.year} contribution plan <span className="text-[11px] text-slate-500 font-normal">paycheck by paycheck · arithmetic only, moves no money</span>
        </div>
        <button className="text-xs text-slate-400 underline hover:text-slate-200" onClick={() => setEditing(e => !e)}>
          {editing ? 'close' : 'edit schedule'}
        </button>
      </div>

      {editing && <ConfigForm initial={d.config} onSave={save.mutate} saving={save.isLoading} error={save.error} onCancel={() => setEditing(false)} />}

      <div className="grid grid-cols-1 md:grid-cols-3 gap-3">
        <Tile label={`401(k) · ${k.pct}% of pay`} value={`${usd(k.per_payday)} / payday`}
              sub={`${usd0(k.year_total)} of ${usd0(k.limit)} limit over ${k.paydays_in_year} paychecks${k.limit_estimated ? ' (limit estimated)' : ''}`} />
        <Tile label={`${d.prior_year} IRA catch-up (by ${day(d.deadline)})`}
              value={catchTotal > 0 ? `${usd(d.catchup.per_payday.me + d.catchup.per_payday.spouse)} / payday` : 'Nothing open'}
              sub={[catchTotal > 0 ? `${usd0(catchTotal)} over ${d.catchup.paydays} paydays, last ${day(d.catchup.last_payday)}` : 'nothing open to catch up',
                    d.catchup.skipped?.spouse ? `her ${usd0(d.catchup.skipped.spouse)} skipped by choice` : null].filter(Boolean).join(' · ')} />
        <Tile label={`${d.year} Roth IRA${hasHer ? 's' : ''}`}
              value={iraTotal > 0 ? `${usd0(iraTotal)} over the year` : 'Nothing scheduled'}
              sub={iraTotal > 0 ? ['me', 'spouse'].map(o => d.ira.by_owner?.[o]).map((b, i) => (b && b.ira_total > 0)
                ? `${i === 0 ? 'you' : 'her'} ${usd(b.ira_per_payday)} × ${b.ira_paydays} from ${day(b.ira_first_payday)}` : null)
                .filter(Boolean).join(' · ') : null} />
      </div>

      {k.warning && <div className="text-sm text-amber-400">{k.warning}</div>}
      {k.note && <div className="text-xs text-slate-500">{k.note}</div>}
      {(d.warnings || []).map((w, i) => <div key={i} className="text-sm text-amber-400">{w}</div>)}

      <div className="overflow-x-auto">
        <table className="w-full text-xs min-w-[34rem]">
          <thead>
            <tr className="text-[10px] uppercase tracking-wider text-slate-500 text-right">
              <th className="text-left font-normal pb-1">Payday</th>
              <th className="font-normal pb-1">401(k)</th>
              <th className="font-normal pb-1">{d.prior_year} IRA · you</th>
              {hasHer && <th className="font-normal pb-1">{d.prior_year} IRA · her</th>}
              <th className="font-normal pb-1">{d.year} IRA · you</th>
              {hasHer && <th className="font-normal pb-1">{d.year} IRA · her</th>}
              <th className="font-normal pb-1">Total</th>
            </tr>
          </thead>
          <tbody>
            {rows.map(r => (
              <tr key={r.date} className="border-t border-white/5 text-right num text-slate-300">
                <td className="text-left py-1.5 font-sans">{day(r.date)}</td>
                <td>{dash(r.k401)}</td>
                <td>{dash(r.catchup.me)}</td>
                {hasHer && <td>{dash(r.catchup.spouse)}</td>}
                <td>{dash(r.ira.me)}</td>
                {hasHer && <td>{dash(r.ira.spouse)}</td>}
                <td className="text-slate-100">{usd(r.total)}</td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>
      {d.rows.length > 8 && (
        <button className="text-xs text-slate-400 underline hover:text-slate-200" onClick={() => setShowAll(s => !s)}>
          {showAll ? 'show fewer' : `show all ${d.rows.length} paydays`}
        </button>
      )}
      <div className="text-[11px] text-slate-600 space-y-0.5">
        <div>
          Deposits made between Jan 1 and Apr 15 count for {d.year} by default, so mark catch-up deposits as {d.prior_year} at the broker
          (the choice can't be changed afterward) and record them in the ledger below with tax year {d.prior_year}.
        </div>
        <div>IRA amounts are what is still unfilled in the ledger, split evenly over the paydays left. Her Roth IRA relies on filing jointly.</div>
        <div>IRS limits are from the Nov 2026 announcement; confirm at irs.gov.</div>
      </div>
    </div>
  )
}
