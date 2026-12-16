import { useCallback, useEffect, useState } from 'react'
import { api, post, type Action, type Subject } from '../api'

export default function Actions({ subject, onGo }: { subject: Subject; onGo: (p: any) => void }) {
  const [rows, setRows] = useState<Action[]>([])
  const [open, setOpen] = useState('')
  const [hide, setHide] = useState(true)
  const [mem, setMem] = useState<{ total_records: number; min_n: number; note: string; groups: { action_kind: string; cluster: string; channel: string | null; surface: string | null; records: number; room_to_improve: number; improved: number; worsened: number; enough: boolean }[] } | null>(null)
  useEffect(() => { api(`/subjects/${subject.id}/memory`).then(setMem as any) }, [subject.id])
  const load = useCallback(() => api<Action[]>(`/subjects/${subject.id}/actions`).then(setRows), [subject.id])
  useEffect(() => { load() }, [load])
  const set = async (id: string, status: string) => { await api(`/actions/${id}`, { method: 'PATCH', body: JSON.stringify({ status }) }); load() }
  const shown = rows.filter((r) => !hide || (r.status !== 'done' && r.status !== 'dismissed' && r.status !== 'superseded'))
  return (
    <>
      <div className="card">
        <div className="top" style={{ marginBottom: 0 }}>
          <b>优化行动（按得分排序）</b><span className="muted small">{shown.length} 项</span><span className="grow" />
          <label className="small"><input type="checkbox" checked={hide} onChange={(e) => setHide(e.target.checked)} /> 隐藏已完成/已忽略/旧计划</label>
        </div>
        <p className="small muted" style={{ marginBottom: 0 }}>得分 = 100 × (0.30 业务价值 + 0.25 缺口 + 0.20 证据支持 + 0.15 紧迫性 + 0.10 历史效果) ÷ (1 + 工作量)。工作量 E = 预计活跃分钟 ÷ 30，工时是估计时会标注。同一对象、目标页面、问题类型只保留一条，重复发现只更新证据。</p>
      </div>
      <div className="card">
        <b>效果记忆</b>　<span className="muted small">已记录 {mem?.total_records ?? 0} 次“行动→复测”</span>
        {mem && mem.groups.length > 0 ? (
          <table style={{ marginTop: 8 }}><thead><tr><th>类型</th><th>簇</th><th>渠道</th><th>监测入口</th><th>配对问题(可改善)</th><th>改善</th><th>变差</th><th>本组达样本门槛</th></tr></thead>
            <tbody>{mem.groups.map((g, i) => <tr key={i}><td>{g.action_kind}</td><td className="small">{g.cluster}</td><td>{g.channel ?? '—'}</td><td>{g.surface ?? '旧汇总'}</td><td>{g.room_to_improve}</td><td>{g.improved}</td><td>{g.worsened}</td><td>{g.enough ? '是' : `否（不足 ${mem.min_n}）`}</td></tr>)}</tbody></table>
        ) : <p className="small muted" style={{ marginBottom: 0 }}>还没有复测记录。发布内容并完成复测后，这里会累计“哪类行动在哪类对象上有效”，样本足够后自动调整同类行动的“历史效果”得分；此前一律用先验 0.5 并标“估计”。</p>}
        {mem && <p className="small muted" style={{ marginBottom: 0 }}>{mem.note}</p>}
      </div>
      {shown.length === 0 && <div className="banner info">暂无行动。到「站点诊断」检查官网，或完成一次监测，系统会把发现转成可执行任务。</div>}
      {shown.map((a) => (
        <div className="card" key={a.id}>
          <div className="top" style={{ marginBottom: 6 }}>
            <span className="stat" style={{ fontSize: 22 }}>{a.score.toFixed(0)}</span>
            <div style={{ flex: 1 }}><b>{a.title}</b><div className="small muted">{a.target} · 工作量约 {a.effort.minutes} 分钟{a.effort.estimated && '（估计）'} · 发现 {a.seen_count} 次</div></div>
            <span className={`tag ${a.judgment_status === 'confirmed' ? 'ok' : 'exploration'}`}>{a.judgment_status === 'confirmed' ? '已确认' : '待验证假设'}</span>
            <button className="btn ghost" onClick={() => setOpen(open === a.id ? '' : a.id)}>{open === a.id ? '收起' : '查看步骤'}</button>
          </div>
          <div className="small">观察：{a.observation}</div>
          {open === a.id && (
            <div style={{ marginTop: 10 }}>
              <div className="small"><b>判断：</b>{a.judgment}</div>
              <div className="small" style={{ marginTop: 6 }}><b>执行步骤</b></div>
              <ol className="small">{a.steps.map((s, i) => <li key={i}>{s}</li>)}</ol>
              <div className="small"><b>完成条件：</b>{a.done_criteria}</div>
              <div className="small muted">历史效果项 L={Number(a.factors.L).toFixed(2)}：{a.factors.L_estimated ? '先验（同类历史样本不足，估计值）' : `由效果记忆学习（层级 ${a.factors.L_source}，${a.factors.L_basis?.room_to_improve ?? 0} 个配对问题，改善 ${a.factors.L_basis?.improved ?? 0}）`}</div>
              {a.evidence.length > 0 && <details className="small" style={{ marginTop: 6 }}><summary>证据（{a.evidence.length}）</summary><ul>{a.evidence.slice(0, 10).map((e, i) => <li key={i}>{e.url ?? e.query ?? ''} {e.observed ?? e.note ?? ''}</li>)}</ul></details>}
              <div style={{ marginTop: 10 }}>
                {a.kind !== 'fix_status' && <><button className="btn" onClick={async () => { await post(`/actions/${a.id}/draft`); onGo('content') }}>起草内容</button>{' '}</>}
                <button className="btn ghost" onClick={() => set(a.id, 'in_progress')}>开始处理</button>{' '}
                <button className="btn" onClick={() => set(a.id, 'done')}>标记完成</button>{' '}
                <button className="btn ghost" onClick={() => set(a.id, 'dismissed')}>忽略</button>
                <span className="small muted">　完成需以实际改动和回读核对为准，复测另行安排。</span>
              </div>
            </div>
          )}
        </div>
      ))}
    </>
  )
}
