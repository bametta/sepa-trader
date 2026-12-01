/**
 * "Where does the next dollar go": a priority list of places to put new savings with the room left in each, for you
 * and a spouse. Planning aid, not advice; limits are from memory and should be verified.
 */
import { useState } from 'react'
import { useQuery, useMutation, useQueryClient } from 'react-query'
import { fetchWaterfall, putWaterfallInputs, addIRAContribution } from '../api/client'

const usd = v => (v == null ? '—' : `$${Math.round(v).toLocaleString('en-US')}`)
const errMsg = e => e?.response?.data?.detail || e?.message || 'Request failed'
const STATUS = {
  open: ['Room left', 'text-emerald-400'], full: ['Full', 'text-slate-400'], over: ['Over the limit', 'text-red-400'],
  blocked: ['Not allowed', 'text-red-400'], unknown: ['Needs info', 'text-amber-400'], not_set: ['Not set up', 'text-amber-400'],
  not_eligible: ['Not eligible', 'text-slate-500'], info: ['Ask your plan', 'text-slate-400'],
}

function Row({ b, isNext }) {
  const [label, cls] = STATUS[b.status] || ['', 'text-slate-400']
  const pctFull = b.limit ? Math.min(100, ((b.contributed || 0) / b.limit) * 100) : 0
  return (
    <div className={`rounded-lg border p-3 space-y-1.5 ${isNext ? 'border-emerald-400/40 bg-emerald-500/[0.05]' : 'border-white/[0.08]'}`}>
      <div className="flex items-center justify-between gap-2">
        <div className="text-sm text-slate-100 font-semibold">
          <span className="text-slate-500 num mr-2">{b.priority}</span>{b.name}
          {isNext && <span className="ml-2 text-[10px] uppercase tracking-wider text-emerald-300">next dollar</span>}
        </div>
        <div className="text-right">
          <div className={`text-xs font-semibold ${cls}`}>{label}</div>
          {b.room != null && b.status === 'open' && <div className="num text-sm text-slate-200">{usd(b.room)} left</div>}
        </div>
      </div>
      {b.limit != null && b.limit > 0 && (
        <>
          <div className="h-1.5 rounded bg-white/[0.06] overflow-hidden">
            <div className="h-full bg-indigo-400/70" style={{ width: `${pctFull}%` }} />
          </div>
          <div className="text-[11px] text-slate-500 num">{usd(b.contributed)} of {usd(b.limit)}</div>
        </>
      )}
      {b.note && <div className="text-[11px] text-slate-500">{b.note}</div>}
    </div>
  )
}

function Inputs({ w, onSaved }) {
  const i = w.inputs
  const [f, setF] = useState({ has_spouse: i.has_spouse, spouse_birth_year: i.spouse_birth_year || '',
                               hsa_coverage: i.hsa_coverage || '', hsa_ytd: i.hsa_ytd || '' })
  const save = useMutation(putWaterfallInputs, { onSuccess: onSaved })
  const submit = e => {
    e.preventDefault()
    save.mutate({
      has_spouse: f.has_spouse,
      spouse_birth_year: f.spouse_birth_year ? parseInt(f.spouse_birth_year, 10) : null,
      hsa_coverage: f.hsa_coverage,
      hsa_ytd: f.hsa_ytd === '' ? null : parseFloat(f.hsa_ytd),
    })
  }
  return (
    <form onSubmit={submit} className="grid grid-cols-2 md:grid-cols-4 gap-2 items-end">
      <label className="text-[10px] uppercase tracking-wider text-slate-500 flex items-center gap-2 pb-2">
        <input type="checkbox" checked={f.has_spouse} onChange={e => setF({ ...f, has_spouse: e.target.checked })} />
        I file jointly with a spouse
      </label>
      <label className="text-[10px] uppercase tracking-wider text-slate-500">Spouse birth year
        <input className="input w-full" type="number" min="1920" placeholder="optional (for catch-up)" value={f.spouse_birth_year}
               onChange={e => setF({ ...f, spouse_birth_year: e.target.value })} />
      </label>
      <label className="text-[10px] uppercase tracking-wider text-slate-500">HSA coverage
        <select className="input w-full" value={f.hsa_coverage} onChange={e => setF({ ...f, hsa_coverage: e.target.value })}>
          <option value="">Not sure</option>
          <option value="self">High-deductible plan, just me</option>
          <option value="family">High-deductible plan, family</option>
          <option value="none">No high-deductible plan</option>
        </select>
      </label>
      <label className="text-[10px] uppercase tracking-wider text-slate-500">HSA put in this year $
        <input className="input w-full" type="number" min="0" value={f.hsa_ytd} onChange={e => setF({ ...f, hsa_ytd: e.target.value })} />
      </label>
      <div className="col-span-2 md:col-span-4 flex items-center gap-3">
        <button className="btn-primary text-xs px-3 py-1" disabled={save.isLoading}>Save</button>
        {save.isError && <span className="text-xs text-red-400">{errMsg(save.error)}</span>}
        {save.isSuccess && <span className="text-xs text-emerald-400">Saved</span>}
      </div>
    </form>
  )
}

function Record({ w, onAdded }) {
  const owners = [['me', 'Roth IRA (you)'], ['spouse', 'Roth IRA (spouse)']].filter(([k]) => k === 'me' || w.inputs.has_spouse)
  const [f, setF] = useState({ owner: 'me', amount: '', tax_year: w.year, note: '' })
  const add = useMutation(addIRAContribution, { onSuccess: () => { setF({ ...f, amount: '' }); onAdded() } })
  return (
    <form className="grid grid-cols-2 md:grid-cols-5 gap-2 items-end"
          onSubmit={e => { e.preventDefault(); add.mutate({ owner: f.owner, amount: parseFloat(f.amount), tax_year: parseInt(f.tax_year, 10), note: f.note }) }}>
      <label className="text-[10px] uppercase tracking-wider text-slate-500">Whose IRA
        <select className="input w-full" value={f.owner} onChange={e => setF({ ...f, owner: e.target.value })}>
          {owners.map(([k, l]) => <option key={k} value={k}>{l}</option>)}
        </select>
      </label>
      <label className="text-[10px] uppercase tracking-wider text-slate-500">Amount $
        <input className="input w-full" type="number" min="0.01" step="0.01" required value={f.amount}
               onChange={e => setF({ ...f, amount: e.target.value })} />
      </label>
      <label className="text-[10px] uppercase tracking-wider text-slate-500">Counts for tax year
        <input className="input w-full" type="number" value={f.tax_year} onChange={e => setF({ ...f, tax_year: e.target.value })} />
      </label>
      <label className="text-[10px] uppercase tracking-wider text-slate-500">Note
        <input className="input w-full" maxLength={200} placeholder="optional" value={f.note} onChange={e => setF({ ...f, note: e.target.value })} />
      </label>
      <div className="flex items-center gap-2">
        <button className="btn-primary text-xs px-3 py-1" disabled={add.isLoading}>Record</button>
        {add.isError && <span className="text-xs text-red-400">{errMsg(add.error)}</span>}
      </div>
    </form>
  )
}

export default function NextDollar() {
  const qc = useQueryClient()
  const q = useQuery('waterfall', fetchWaterfall, { retry: false, staleTime: 60000 })
  const [open, setOpen] = useState(false)
  const w = q.data
  const reload = () => { qc.invalidateQueries('waterfall'); qc.invalidateQueries('ira-contrib') }   // the IRA tab reads the same ledgers

  return (
    <div className="card p-4 space-y-3">
      <div className="flex items-center justify-between">
        <div className="text-slate-100 font-semibold">Where does the next dollar go?</div>
        {w && <button className="text-[11px] text-slate-400 underline" onClick={() => setOpen(v => !v)}>
          {open ? 'Hide' : 'Settings and record a contribution'}</button>}
      </div>
      {q.isLoading && <div className="h-16 rounded bg-white/[0.04] animate-pulse" />}
      {q.isError && <div className="text-xs text-slate-500">Not available right now.</div>}
      {w && (
        <>
          <div className="text-sm text-emerald-300">{w.next.message}</div>
          <div className="space-y-2">
            {w.buckets.map(b => <Row key={b.key} b={b} isNext={b.key === w.next.key} />)}
          </div>
          <div className="text-[11px] text-slate-500">{w.preface}</div>
          {w.spouse_accounts.length > 0 && (
            <div className="text-[11px] text-slate-500">
              Spouse accounts tracked: {w.spouse_accounts.map(a => `${a.provider} · ${a.name}`).join(', ')}.
            </div>
          )}
          {open && (
            <div className="space-y-4 pt-2 border-t border-white/[0.06]">
              <Inputs w={w} onSaved={reload} />
              <Record w={w} onAdded={reload} />
            </div>
          )}
        </>
      )}
    </div>
  )
}
