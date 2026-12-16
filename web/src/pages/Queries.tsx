import { useCallback, useEffect, useState } from 'react'
import { api, post, waitJob, type Queries, type Subject } from '../api'

export default function QueriesPage({ subject }: { subject: Subject }) {
  const [q, setQ] = useState<Queries | null>(null)
  const [busy, setBusy] = useState(false)
  const [err, setErr] = useState('')
  const [panel, setPanel] = useState('')
  const load = useCallback(() => api<Queries>(`/subjects/${subject.id}/queries`).then(setQ).catch(() => setErr('问题列表加载失败，请检查连接后重试。')), [subject.id])
  useEffect(() => { load() }, [load])
  const items = (q?.items ?? []).filter((i) => !panel || i.panel === panel)
  const recommend = async (rebuild = false) => {
    let qs = ''
    if (rebuild) {
      const why = window.prompt('重建固定面板会换掉长期跟踪的问题，前后趋势将断开。请写明理由（例如：业务范围有调整）：')
      if (!why?.trim()) return
      qs = `?rebuild_fixed=true&note=${encodeURIComponent(why.trim())}`
    }
    setBusy(true); setErr('')
    try {
      const r = await post<{ job?: string }>(`/subjects/${subject.id}/recommend${qs}`)
      if (r?.job) {
        const j = await waitJob(r.job)
        if (j.status === 'failed') setErr(`生成推荐失败：${j.error ?? '未知原因'}`)
      }
    } catch (e: any) {
      setErr(`生成推荐失败：${e?.message ?? e}`)
    } finally {
      await load(); setBusy(false)
    }
  }
  return (
    <>
      <div className="card">
        <div className="top" style={{ marginBottom: 0 }}>
          <div>
            <b>{q?.version ? `推荐版本 v${q.version}` : '尚未生成推荐'}</b>
            {q?.version && <span className="muted small">　{q.items.length} 条问题 · {q.families} 个问题族 · 固定 {q.counts.fixed ?? 0} / 探索 {q.counts.exploration ?? 0}</span>}
          </div>
          <span className="grow" />
          <select value={panel} onChange={(e) => setPanel(e.target.value)}><option value="">全部面板</option><option value="fixed">固定面板</option><option value="exploration">探索面板</option></select>
          <button className="btn" disabled={busy} onClick={() => recommend()}>{busy ? '生成中…' : q?.version ? '刷新（补缺位+探索位）' : '生成 30 条推荐'}</button>
          {q?.version && <button className="btn ghost" disabled={busy} onClick={() => recommend(true)} title="业务有明确调整时使用；需写理由">重建固定面板</button>}
        </div>
        {q?.version && (q.counts.fixed ?? 0) < 24 && <div className="banner" style={{ marginTop: 8 }}>固定题只有 {q.counts.fixed ?? 0}/24：缺的题会让覆盖率和前后对比变弱。点“刷新（补缺位+探索位）”补齐（已有固定题不会被替换）；周复盘也会自动尝试补齐。补不齐通常是业务资料太少，先到“业务资料”补充。</div>}
        {q?.note && /缺口|资料少|补齐/.test(q.note) && <div className="banner" style={{ marginTop: 8 }}>本版说明：{q.note}</div>}
        <p className="small muted" style={{ marginBottom: 0 }}>刷新时固定面板沿用上一版（只补缺的位置，不替换已有问题），探索位更新。资料很少时，固定面板只收资料能支撑的问题，探索题标“假设：”。“推荐资格”在提问前由意图决定，不看答案；知识题与品牌核验题不计入推荐率。优先级里“需求强度”暂无真实搜索数据，按中性先验 0.5 估计并标注。</p>
      </div>
      {err && <div className="banner">{err}</div>}
      <div className="card" style={{ padding: 0 }}>
        <table>
          <thead><tr><th style={{ width: 32 }}>#</th><th>问题（实际发给平台的原文）</th><th style={{ width: 150 }}>面板 / 意图</th><th style={{ width: 70 }}>推荐资格</th><th style={{ width: 56 }}>优先级</th></tr></thead>
          <tbody>
            {items.map((i, n) => (
              <tr key={i.prompt_revision_id}>
                <td className="muted">{n + 1}</td>
                <td>{i.prompt}{i.reason?.startsWith('竞品场景') && <span className="tag exploration" style={{ marginLeft: 6 }} title="AI 推荐同类商家时常给这个理由：用它当挑选条件出题，检验我方在同行被推荐的场景里是否被推荐（只在探索位）">竞品场景</span>}<div className="small muted">SEO 短语：{i.keyword} · 问题族：{i.family}　{i.reason && `· ${i.reason}`}</div></td>
                <td><span className={`tag ${i.panel}`}>{i.panel === 'fixed' ? '固定' : '探索'}</span><span className="tag">{i.intent}</span></td>
                <td>{i.eligible ? <span className="tag ok">是</span> : <span className="tag no">否</span>}</td>
                <td>{i.priority?.toFixed(0)}{i.d_estimated && <span className="small muted" title="需求强度为估计值">*</span>}</td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>
    </>
  )
}
