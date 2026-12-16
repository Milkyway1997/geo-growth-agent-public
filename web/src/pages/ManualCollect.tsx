import { useCallback, useEffect, useState } from 'react'
import { api, post, fmtDateTime, type RunRow } from '../api'

type Item = { planned_id: string; prompt: string; panel: string; status: string; answer_text: string | null; source_urls: string[]; new_conversation: boolean; sources_complete: boolean; citations: number; protocol_match: string | null; error: string | null; judgment: { refused: boolean; mention: boolean | null; label: string | null; rank: number | null } }
type Sheet = { run_id: string; status: string; surface: string | null; items: Item[] }
type Draft = { answer: string; urls: string; fresh: boolean; complete: boolean; err?: string }

function verdict(it: Item) {
  if (it.error === 'judge_failed:BudgetExceeded') return '原文已保存，因用量限制暂未判读。请核对额度后再提交'
  if (it.status !== 'done') return it.error ? `判读失败，可重新提交（${it.error}）` : '待登记'
  if (it.protocol_match === 'deviated') return '已登记（不是新对话，不计入指标）'
  if (it.judgment.refused) return '平台拒答（记未知）'
  if (it.judgment.label === 'recommendation') return `推荐了我方${it.judgment.rank ? `（第 ${it.judgment.rank} 位）` : ''}`
  if (it.judgment.mention) return '提到了我方'
  return it.judgment.mention === false ? '没提到我方' : '未知（未判读）'
}

export default function ManualCollect({ subjectId, runs, onChange }: { subjectId: string; runs: RunRow[]; onChange: () => void }) {
  const [plats, setPlats] = useState<{ key: string; name: string }[]>([])
  const [plat, setPlat] = useState('')
  const [n, setN] = useState(6)
  const [sheet, setSheet] = useState<Sheet | null>(null)
  const [draft, setDraft] = useState<Record<string, Draft>>({})
  const [err, setErr] = useState('')
  const open = runs.filter((r) => r.purpose === 'manual' && r.status === 'awaiting_manual')
  useEffect(() => { api<{ key: string; name: string }[]>('/manual-surfaces').then((x) => { setPlats(x); setPlat(x[0]?.key ?? '') }) }, [])
  const load = useCallback((rid: string) => api<Sheet>(`/runs/${rid}/manual`).then(setSheet), [])
  useEffect(() => { if (!sheet && open[0]) load(open[0].id) }, [open, sheet, load])
  const d = (pid: string): Draft => {
    if (draft[pid]) return draft[pid]
    const item = sheet?.items.find(row => row.planned_id === pid)
    return { answer: item?.answer_text ?? '', urls: item?.source_urls?.join('\n') ?? '', fresh: item?.new_conversation ?? true, complete: item?.sources_complete ?? false }
  }
  const set = (pid: string, v: Partial<Draft>) => setDraft({ ...draft, [pid]: { ...d(pid), ...v } })
  return (
    <div className="card">
      <div className="top" style={{ marginBottom: 6 }}>
        <b>真人提问回收（零自动化）</b>
        <span className="muted small grow">　系统出题，你用自己的手机/账号在 App 里正常提问，把回答原文和回答里展示的来源链接贴回来。请遵守各平台规则，提交前移除账号和个人信息。结果按平台单独统计。</span>
      </div>
      {err && <div className="banner">{err}</div>}
      <div className="top" style={{ marginBottom: 0 }}>
        <select value={plat} onChange={(e) => setPlat(e.target.value)}>{plats.map((p) => <option key={p.key} value={p.key}>{p.name}</option>)}</select>
        <label>题数 <input type="number" min={1} max={12} style={{ width: 56 }} value={n} onChange={(e) => setN(+e.target.value)} /></label>
        <button className="btn" disabled={!plat} onClick={async () => { setErr(''); try { const r = await post<{ run_id: string }>(`/subjects/${subjectId}/manual-runs`, { surface: plat, n }); await load(r.run_id); onChange() } catch (e) { setErr(String(e).replace(/^Error: \d+ /, '')) } }}>生成本周题单</button>
        {open.length > 0 && <select value={sheet?.run_id ?? ''} onChange={(e) => load(e.target.value)}>{open.map((r) => <option key={r.id} value={r.id}>{fmtDateTime(r.created_at)} · 已登记 {r.finished}/{r.planned}</option>)}</select>}
      </div>
      {sheet && (
        <>
          <p className="small muted">{sheet.surface}：每题都<b>新开一个对话</b>再问；问题原样复制（不要改写）；回答全文复制；来源链接一行一个（没有来源就留空，并确认“已核对没有来源”）。</p>
          {sheet.items.map((it, i) => {
            const x = d(it.planned_id)
            return (
              <div key={it.planned_id} style={{ borderTop: '1px solid #e5e7eb', padding: '8px 0' }}>
                <div className="top" style={{ marginBottom: 4 }}>
                  <b>{i + 1}.</b><span className="grow">{it.prompt}</span>
                  <button className="btn ghost" onClick={() => navigator.clipboard?.writeText(it.prompt)}>复制问题</button>
                  <span className={`tag ${it.status === 'done' ? 'ok' : ''}`}>{verdict(it)}</span>
                </div>
                {it.status !== 'done' && sheet.status === 'awaiting_manual' && (
                  <>
                    <textarea rows={4} style={{ width: '100%' }} placeholder="粘贴回答原文" value={x.answer} onChange={(e) => set(it.planned_id, { answer: e.target.value })} />
                    <textarea rows={2} style={{ width: '100%' }} placeholder="回答里展示的来源链接，一行一个（可留空）" value={x.urls} onChange={(e) => set(it.planned_id, { urls: e.target.value })} />
                    <div className="top" style={{ marginBottom: 0 }}>
                      <label className="small"><input type="checkbox" checked={x.fresh} onChange={(e) => set(it.planned_id, { fresh: e.target.checked })} /> 是新开的对话</label>
                      <label className="small"><input type="checkbox" checked={x.complete} onChange={(e) => set(it.planned_id, { complete: e.target.checked })} /> 已复制回答里展示的全部来源（或已核对没有来源）</label>
                      <span className="grow" />
                      {x.err && <span className="small" style={{ color: 'var(--bad)' }}>{x.err}</span>}
                      <button className="btn" disabled={x.answer.trim().length < 5} onClick={async () => { try { await post(`/runs/${sheet.run_id}/manual/${it.planned_id}`, { answer_text: x.answer, source_urls: x.urls, new_conversation: x.fresh, sources_complete: x.complete }); await load(sheet.run_id); onChange() } catch (e) { set(it.planned_id, { err: String(e).replace(/^Error: \d+ /, '') }) } }}>登记</button>
                    </div>
                  </>
                )}
              </div>
            )
          })}
          {sheet.status === 'awaiting_manual' && <button className="btn ghost" onClick={async () => { await post(`/runs/${sheet.run_id}/manual-close`); await load(sheet.run_id); onChange() }}>结束题单（没问的题记“未知”，不算未提到）</button>}
        </>
      )}
    </div>
  )
}
