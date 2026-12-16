import { apiNames } from '../surfaces'
import { useCallback, useEffect, useState } from 'react'
import { api, post, fmtDateTime, type Subject } from '../api'

type Sch = { id: string; kind: string; interval_minutes: number; enabled: boolean; next_at: string; params: any; last: { at: string; status: string; result: any } | null; unavailable?: { surface: string; reason: string }[] }
const PRESET: Record<string, { label: string; body: Record<string, unknown> }> = {
  audit: { label: '站点审计', body: { kind: 'audit' } },
  ...Object.fromEntries(Object.entries(apiNames).map(([key, name]) => [key, {
    label: `${name} 监测（每日轮转 8 题）`,
    body: { kind: 'monitor', surfaces: [key], rotate: true, n_queries: 8, replicates: 1 },
  }])),
  qwen: { label: '千问网页监测（小样本，受账号保护额度约束，至少每天一次）', body: { kind: 'monitor', surfaces: ['qwen_web'], n_queries: 4, replicates: 1 } },
  review: { label: '周复盘（补抽竞品与推荐理由 → 缺口行动 → 本周发布计划 → 自动起草与图文包；不提问、不发布）', body: { kind: 'review' } },
}
function kindName(r: Sch) {
  if (r.kind === 'audit') return '站点审计'
  if (r.kind === 'review') return '周复盘'
  const names = (r.params?.surfaces ?? ['qwen_web']).map((key: string) => apiNames[key] ?? key)
  return `${names.join(' / ')} 监测${r.params?.rotate ? '（轮转）' : ''} · ${r.params?.n_queries} 题×${r.params?.replicates}`
}

export default function Schedules({ subject }: { subject: Subject }) {
  const [rows, setRows] = useState<Sch[]>([])
  const [f, setF] = useState({ preset: 'openai_api', interval_minutes: 1440 })
  const [err, setErr] = useState('')
  const [std, setStd] = useState('')
  const load = useCallback(() => api<Sch[]>(`/subjects/${subject.id}/schedules`).then(setRows), [subject.id])
  useEffect(() => { load(); const t = setInterval(load, 8000); return () => clearInterval(t) }, [load])
  return (
    <div className="card">
      <div className="top" style={{ marginBottom: 6 }}>
        <h3 style={{ margin: 0 }}>周期计划</h3>
        <span className="grow" />
        <button className="btn primary" title="按配置的 API 每天轮转 8 题 + 周复盘每 7 天 + 站点审计每 30 天；已有的同类计划跳过；不含网页端自动提问" onClick={async () => { try { const r = await post<{ created: { name: string }[]; skipped: { name: string; reason: string }[] }>(`/subjects/${subject.id}/schedules/standard`); setStd([r.created.length ? `已启用：${r.created.map((x) => x.name).join('、')}` : '没有新建', ...r.skipped.map((x) => `${x.name}：${x.reason}`)].join('；')); load() } catch (e: any) { setStd(String(e.message ?? e)) } }}>一键启用标准节奏</button>
      </div>
      {std && <div className="banner info small">{std}</div>}
      <div className="top" style={{ marginBottom: 8 }}>
        <select value={f.preset} onChange={(e) => setF({ ...f, preset: e.target.value })}>{Object.entries(PRESET).map(([k, v]) => <option key={k} value={k}>{v.label}</option>)}</select>
        <span className="small">每</span><input type="number" style={{ width: 90 }} value={f.interval_minutes} onChange={(e) => setF({ ...f, interval_minutes: +e.target.value })} /><span className="small">分钟</span>
        <button className="btn" onClick={async () => { try { await post(`/subjects/${subject.id}/schedules`, { ...PRESET[f.preset].body, interval_minutes: f.interval_minutes }); setErr(''); load() } catch (e: any) { setErr(String(e.message ?? e)) } }}>添加计划</button>
      </div>
      {err && <div className="banner">{err}</div>}
      {rows.length === 0 && <div className="small muted">还没有计划。同一触发点只会投递一次；服务停机后恢复时只补最近一次，不连环补发。监测计划消耗模型与平台额度，受每日上限约束。</div>}
      {rows.map((r) => (
        <div key={r.id} style={{ padding: '8px 0', borderTop: '1px solid var(--line)' }} className="small">
          <b>{kindName(r)}</b> · 每 {r.interval_minutes} 分钟 · 下次 {fmtDateTime(r.next_at)}
          <span className={`tag ${r.enabled ? 'ok' : 'no'}`}>{r.enabled ? '启用' : '已停用'}</span>
          {r.enabled && (r.unavailable?.length ?? 0) > 0 && <span className="tag bad" title={r.unavailable!.map((u) => u.reason).join('；')}>平台不可用：{r.unavailable!.map((u) => /key|密钥/i.test(u.reason) ? 'Key 未配置' : '未就绪').join('、')}（到点会跳过）</span>}
          {r.last && <span className="muted">　上次 {fmtDateTime(r.last.at)} · {r.last.result?.skipped ? '跳过（平台不可用）' : r.last.status}{r.last.result?.error ? `：${r.last.result.error}` : ''}</span>}
          <button className="btn ghost" style={{ float: 'right' }} onClick={async () => { await api(`/schedules/${r.id}?enabled=${!r.enabled}`, { method: 'PATCH' }); load() }}>{r.enabled ? '停用' : '启用'}</button>
        </div>
      ))}
    </div>
  )
}
