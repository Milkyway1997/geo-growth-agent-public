import { surfaceNames } from '../surfaces'
import TrendChart from '../TrendChart'
import { useEffect, useState } from 'react'
import { api as apiGet, download, post, type Usage } from '../api'
import { api, pct, METRIC_NAME, type RunMetrics, type RunRow, type Subject } from '../api'

type Todo = { items: { key: string; level: 'blocker' | 'do' | 'info'; who: string; title: string; why: string; page: string }[]; counts: Record<string, number> }

export default function Overview({ subject, go }: { subject: Subject; go: (p: string) => void }) {
  const [m, setM] = useState<RunMetrics | null>(null)
  const [runs, setRuns] = useState<RunRow[]>([])
  const [usage, setUsage] = useState<Usage | null>(null)
  const [todo, setTodo] = useState<Todo | null>(null)
  const [notify, setNotify] = useState<{ configured: boolean; kind: string | null; hour: number; state: { sent_day?: string; last?: { status: string; error?: string | null } } } | null>(null)
  const [nmsg, setNmsg] = useState('')
  const [missing, setMissing] = useState<string[]>([])
  const [loaded, setLoaded] = useState(false)
  const unavailable = (part: string) => setMissing(prev => prev.includes(part) ? prev : [...prev, part])
  useEffect(() => { apiGet<typeof notify>('/notify').then(setNotify).catch(() => unavailable('通知配置')) }, [])
  useEffect(() => { apiGet<Usage>('/usage').then(setUsage).catch(() => unavailable('费用统计')) }, [])
  useEffect(() => { apiGet<Todo>(`/todo?subject_id=${subject.id}`).then(setTodo).catch(() => unavailable('待办')) }, [subject.id])
  useEffect(() => {
    api<RunRow[]>(`/subjects/${subject.id}/runs`).then(async (r) => {
      setRuns(r)
      const done = r.find((x) => !['retest', 'retest_base'].includes(x.purpose) && x.finished > 0)
      setM(done ? await api<RunMetrics>(`/runs/${done.id}/metrics`) : null)
    }).catch(() => unavailable('监测结果')).finally(() => setLoaded(true))
  }, [subject.id])
  const LV: Record<string, [string, string]> = { blocker: ['bad', '卡住闭环'], do: ['', '该做'], info: ['ok', '知道就行'] }
  return (
    <>
      {!!missing.length && <div role="alert" className="banner">{missing.join('、')}暂不可用，请检查连接后刷新。</div>}
      {!loaded && <div className="small muted" role="status">正在读取监测结果…</div>}
      {todo && (
        <div className="card">
          <h3 style={{ marginTop: 0 }}>需要人做的事{todo.items.length ? `（${todo.items.length}）` : ''}</h3>
          {todo.items.length === 0 && <div className="small muted">暂无待办。请在任务页核对已启用的计划和自动化配置。</div>}
          {todo.items.map((t) => (
            <div key={t.key} className="small" style={{ padding: '6px 0', borderTop: '1px solid var(--line)', display: 'flex', gap: 8, alignItems: 'baseline' }}>
              <span className={`tag ${LV[t.level][0]}`}>{LV[t.level][1]}</span>
              <span className="tag">{t.who}</span>
              <div style={{ flex: 1 }}><b>{t.title}</b><div className="muted">{t.why}</div></div>
              <button className="btn ghost" onClick={() => go(t.page)}>去处理</button>
            </div>
          ))}
          {notify && (
            <div className="small" style={{ marginTop: 8 }}>
              每日推送：{notify.configured
                ? <>已配置（{({ wecom: '企业微信', dingtalk: '钉钉', feishu: '飞书' } as Record<string, string>)[notify.kind ?? ''] ?? '地址无法识别'}，每天 {notify.hour} 点后）{notify.state.sent_day ? `，上次发送 ${notify.state.sent_day}` : ''}{notify.state.last?.status === 'failed' ? <span className="tag bad">上次失败：{notify.state.last.error}</span> : null}　<button className="btn ghost" onClick={async () => { setNmsg(''); try { const r = await post<{ n: number }>('/notify/test', {}); setNmsg(`已发送（${r.n} 项）`) } catch (e) { setNmsg(String(e).replace(/^Error: \d+ /, '')) } }}>发一条测试</button> {nmsg}</>
                : <span className="muted">未配置。负责人在根目录 .env 填 GEO_NOTIFY_WEBHOOK（企业微信/钉钉/飞书群机器人地址），启用前请核对待办内容、接收群和通知时间。</span>}
            </div>
          )}
          <p className="small muted" style={{ marginBottom: 0 }}>只列必须由人完成的事（登录与验证、Key 与账号、真实资料与照片、在平台点发布并登记链接、真人提问登记）；自动复测和定时任务需要单独配置。</p>
        </div>
      )}
      <div className="grid">
        <div className="card"><h3>业务资料</h3><div className="stat">{subject.knowledge_count} <small>条有效事实（含员工导入）</small></div><button className="btn ghost" onClick={() => go('knowledge')}>查看资料</button></div>
        <div className="card"><h3>推荐问题</h3><div className="stat">{subject.query_set_version ? `v${subject.query_set_version}` : '未生成'} <small>默认目标 24 固定 + 6 探索</small></div><button className="btn ghost" onClick={() => go('queries')}>查看 30 条问题</button></div>
        <div className="card"><h3>监测运行</h3><div className="stat">{subject.runs} <small>次</small></div><button className="btn ghost" onClick={() => go('runs')}>进入监测</button></div>
      </div>
      <div className="card">
        <h3>最近一次监测{m ? `（${m.purpose}）` : ''}</h3>
        {!m && <p className="muted">还没有已完成的监测样本。可在「监测与证据」页选择已配置的平台，或登记真人回答。</p>}
        {m && (
          <>
            <div className="kv small muted"><span>计划单元 <b>{m.planned_count}</b></span><span>不同问题 <b>{m.n_queries}</b></span><span>问题族 <b>{m.n_families}</b></span><span>平台 <b>{m.n_surfaces}</b></span><span>采样覆盖率 <b>{pct(m.sampling_coverage, 0)}</b></span></div>
            {Object.entries(m.by_surface ?? {}).map(([key, summary]) => (
            <div key={key}>
              <h4>{surfaceNames[key] ?? key}</h4>
              <div className="grid">
              {summary.metrics.map((x) => (
                <div key={x.name} className="card" style={{ margin: 0 }}>
                  <div className="muted small">{METRIC_NAME[x.name] ?? x.name}</div>
                  <div className="stat">{pct(x.rate)} <small>{x.positive_n}/{x.known_n}</small></div>
                  <div className="small muted">可判读 {x.known_n}/{x.eligible_n}，未知 {x.unknown_n}</div>
                </div>
              ))}
              </div>
            </div>
            ))}
            <p className="small muted">口径与分母详见「监测」页；少量样本的比例波动很大，不要据此下强结论。</p>
          </>
        )}
      </div>
      <div className="card"><h3>多轮趋势（固定面板）</h3><TrendChart subjectId={subject.id} /></div>
      <div className="card"><button className="btn" onClick={() => download(`/subjects/${subject.id}/report.md`, `${subject.name}-报告.md`)}>导出报告（Markdown）</button> <button className="btn primary" onClick={() => download(`/subjects/${subject.id}/report/monthly.md?days=30`, `${subject.name}-AI可见度月报-${new Date().toISOString().slice(0, 7)}.md`)}>导出对外月报</button><span className="small muted">　报告：监测指标、官网问题、优先行动与发布状态。月报（给客户）：各平台可见度与上期配对对比、同类商家对标、信源覆盖与缺口、发布与复测、数据质量、下期计划。</span></div>
      {usage && (
        <div className="card">
          <h3>今日模型用量</h3>
          <div className="small">
            {usage.calls} 次调用 · {usage.tokens_used.toLocaleString()} / {usage.daily_tokens?.toLocaleString() ?? '—'} token
            {usage.cost_cny != null && <> · 已估算 {usage.cost_cny.toFixed(4)} 元</>}
            {usage.pending_calls > 0 && <> · {usage.pending_calls} 次请求在途或等待核账</>}
            {usage.unknown_calls > 0 && <> · {usage.unknown_calls} 次用量待核对</>}
            {usage.blocked && <span className="tag bad">{usage.block_reason ?? '新的计费调用已暂停'}</span>}
          </div>
          <div style={{ background: 'var(--line)', borderRadius: 4, height: 8, margin: '8px 0' }}><div style={{ width: `${Math.min(100, (100 * usage.tokens_used) / (usage.daily_tokens || 1))}%`, background: usage.blocked ? '#dc2626' : '#3b5bdb', height: 8, borderRadius: 4 }} /></div>
          <div className="small muted">每日上限 {usage.daily_tokens?.toLocaleString()} token / {usage.daily_cny} 元。{usage.cost_note}。</div>
          {usage.by_purpose.length > 0 && <table style={{ marginTop: 8 }}><thead><tr><th>用途</th><th>模型</th><th>调用</th><th>token</th><th>平均耗时</th><th>回退</th></tr></thead><tbody>{usage.by_purpose.map((u) => <tr key={u.purpose + u.model}><td>{u.purpose}</td><td>{u.model}</td><td>{u.calls}</td><td>{u.tokens.toLocaleString()}</td><td>{(u.avg_latency_ms / 1000).toFixed(1)}s</td><td>{u.fallbacks}</td></tr>)}</tbody></table>}
        </div>
      )}
      {loaded && !missing.includes('监测结果') && runs.length === 0 && <div className="banner info">建议先用一个问题跑通采样和判读。无联网 API 只评估提及和推荐。支持来源的平台如未提取完整，引用记为未知。</div>}
    </>
  )
}
