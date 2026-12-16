import { surfaceNames as SURFACE_NAME } from '../surfaces'
import { Fragment, useCallback, useEffect, useRef, useState } from 'react'
import Calibration from './Calibration'
import ManualCollect from './ManualCollect'
import { api, post, pct, fmtDateTime, METRIC_NAME, type Metric, type RunMetrics, type RunRow, type Sample, type SourceGap, type Subject } from '../api'


function RangeBar({ m }: { m: Metric }) {
  if (m.rate == null) return <div className="muted small">分母为 0：N/A（不是 0%）</div>
  const family = m.interval_method === 'cluster_bootstrap_by_family'
  const point = family ? (m.family_level_rate ?? m.rate) : m.rate
  const [lo, hi] = m.interval ?? [point, point]
  return (
    <div>
      <div className="bar"><div className="rng" style={{ left: `${lo * 100}%`, width: `${Math.max(1, (hi - lo) * 100)}%` }} /><div className="pt" style={{ left: `calc(${point * 100}% - 1px)` }} /></div>
      <div className="small muted">{m.interval ? (family
        ? `问题族等权均值的重采样区间 ${pct(lo)} – ${pct(hi)}（名义 95%，小样本可能偏窄）`
        : `Wilson 95% 区间 ${pct(lo)} – ${pct(hi)}`) : '样本太少或区间退化，暂不展示区间'}</div>
    </div>
  )
}

function MetricCard({ m }: { m: Metric }) {
  return (
    <div className="card" style={{ margin: 0 }}>
      <div className="muted small">{METRIC_NAME[m.name] ?? m.name} · 范围 {m.scope}</div>
      <div className="stat">{pct(m.rate)} <small>{m.positive_n} / {m.known_n}</small></div>
      <RangeBar m={m} />
      {m.unknown_n > 0 && m.missingness_bounds && <div className="small muted" title="把所有未知分别视为未命中或全部命中。该范围只描述本轮计划单元，不含抽样误差。">考虑未知结果后，本轮可能范围 {pct(m.missingness_bounds[0])} – {pct(m.missingness_bounds[1])}</div>}
      <div className="kv small"><span>适用 <b>{m.eligible_n}</b></span><span>可判读 <b>{m.known_n}</b></span><span>未知 <b>{m.unknown_n}</b></span><span>不适用 <b>{m.not_applicable_n}</b></span><span>判读覆盖 <b>{pct(m.metric_coverage, 0)}</b></span></div>
      <div className="small muted">涉及 {m.n_queries} 个问题 / {m.n_families} 个问题族{m.family_level_rate != null && `；问题族等权均值 ${pct(m.family_level_rate)}`}</div>
      {Object.keys(m.unknown_reasons).length > 0 && <div className="small" style={{ color: 'var(--warn)' }}>未知原因：{Object.entries(m.unknown_reasons).map(([k, v]) => `${UNKNOWN_WHY[k] ?? k}×${v}`).join('，')}（失败/超时不算未命中）</div>}
      {m.notes.map((n, i) => <div key={i} className="small" style={{ color: 'var(--warn)' }}>⚠ {n}</div>)}
    </div>
  )
}

type PaceRow = { key: string; name: string; profile: string; config: any; cooldown_until: string | null; cooldown_reason: string | null; rest_until: string | null; session_count: number; blocked: string | null; blocked_why: string | null; next_ok_at: string | null; hold: string | null; today_count: number }
// 未知原因的人话（回归场景 M：豆包样本显示 protocol_unknown，看不出是“读不到登录账号”）
const UNKNOWN_WHY: Record<string, string> = {
  protocol_unknown: '读不到登录账号/对话设置（无法确认是同一观测账号，不计入）',
  protocol_deviated: '账号或对话设置与计划不一致（不计入）',
  turn_unfinished: '回答未结束',
  text_truncated: '回答被截断',
  platform_refused: '平台拒答',
  'failed:login_required': '未登录',
  'failed:captcha_required': '需要人机验证',
  'failed:account_restricted': '账号受限',
}
const PAUSE_WHY: Record<string, string> = {
  off_hours: '不在提问时段（只在白天提问）',
  daily_cap: '今天的提问额度已用完',
  dedupe_wait: '剩余问题近 3 天内已在该账号问过，稍后再问',
  account_hold: '账号保护停用（平台提示受限或反复验证）',
  disabled_by_owner: '负责人已停用该平台的自动提问',
  platform_refusal: '平台拒答（重新生成后仍拒答），账号冷却',
  captcha: '出现验证码，账号冷却',
  cooldown: '账号冷却中',
  session_rest: '本次会话题数已满，休息后再问',
}
const fmtTime = (iso?: string | null) => (iso ? new Date(iso).toLocaleTimeString('zh-CN', { hour: '2-digit', minute: '2-digit' }) : '—')

const RUN_STATUS: Record<string, string> = {
  running: '运行中',
  done: '完成',
  partial: '部分完成',
  needs_user: '等待真人处理',
  paused: '暂停（冷却/休息）',
  awaiting_manual: '待真人登记',
  failed: '失败',
}

export default function Runs({ subject }: { subject: Subject }) {
  const [runs, setRuns] = useState<RunRow[]>([])
  const [sel, setSel] = useState<string>('')
  const [m, setM] = useState<RunMetrics | null>(null)
  const [samples, setSamples] = useState<Sample[]>([])
  const [open, setOpen] = useState<string>('')
  const [src, setSrc] = useState<SourceGap | null>(null)
  const [cfg, setCfg] = useState({ n_queries: 3, replicates: 1 })  // 小批量更稳；验证码/登录失效会停批，处理后补采
  const [notice, setNotice] = useState('')
  const [surfs, setSurfs] = useState<{ key: string; name: string; track: string; ready: boolean; reason: string | null }[]>([])
  const [pick, setPick] = useState<string[]>([])
  const [serr, setSerr] = useState('')
  const [loadingError, setLoadingError] = useState('')
  const [starting, setStarting] = useState(false)
  const [refilling, setRefilling] = useState(false)
  const newest = useRef({ id: 0 })
  const [pace, setPace] = useState<PaceRow[]>([])
  useEffect(() => { api<typeof surfs>('/surfaces').then(setSurfs).catch(() => setSerr('无法加载监测平台，请检查连接后刷新页面。')) }, [])
  const loadPace = useCallback(() => api<PaceRow[]>('/pacing').then(setPace).catch(() => {}), [])
  useEffect(() => { loadPace(); const t = setInterval(loadPace, 15000); return () => clearInterval(t) }, [loadPace])
  const load = useCallback(async () => {
    const request = ++newest.current.id
    try {
      const rows = await api<RunRow[]>(`/subjects/${subject.id}/runs`)
      if (request !== newest.current.id) return
      setRuns(rows)
      const id = rows.find(row => row.id === sel)?.id ?? rows[0]?.id
      if (!id) { setM(null); setSamples([]); setSrc(null); setLoadingError(''); return }
      if (id !== sel) { setSel(id); return }
      const [metrics, details, sources] = await Promise.all([
        api<RunMetrics>(`/runs/${id}/metrics`), api<Sample[]>(`/runs/${id}/samples`), api<SourceGap>(`/runs/${id}/sources`),
      ])
      if (request !== newest.current.id) return
      setM(metrics); setSamples(details); setSrc(sources); setLoadingError('')
    } catch (e) {
      if (request === newest.current.id) setLoadingError(`监测结果加载失败，正在显示上次成功读取的内容。${String(e)}`)
    }
  }, [subject.id, sel])
  useEffect(() => {
    const version = newest.current
    let active = true
    let timer: ReturnType<typeof setTimeout>
    const poll = async () => {
      await load()
      if (active) timer = setTimeout(poll, 5000)
    }
    timer = setTimeout(poll, 0)
    return () => { active = false; version.id++; clearTimeout(timer) }
  }, [load])
  const cur = runs.find((r) => r.id === sel)
  const needHuman: string[] = [
    ...new Set(samples.map((s) => s.error).filter((e) => e && (e.includes('captcha') || e.includes('login')))),
  ].map((e) => (e!.includes('captcha') ? '平台要求安全验证' : '平台登录失效'))
  if (cur?.status === 'needs_user' && needHuman.length === 0) needHuman.push('等待真人完成验证/登录')
  const pending = cur && cur.purpose !== 'manual' && cur.status !== 'running' && !refilling && (cur.planned > cur.finished || cur.failed > 0)
  const refill = async () => {
    if (!sel || !pending) return
    setRefilling(true)
    setNotice('补采已启动，等待后台执行…')
    try {
      const r = await post<{ refilled: number; remaining: number }>(`/runs/${sel}/refill`)
      setNotice(`补采：重新入队 ${r.refilled} 个单元，剩余 ${r.remaining} 个`)
    } catch (e: any) {
      setNotice(`补采失败：${e?.message ?? e}`)
    } finally { setRefilling(false) }
    load()
  }
  return (
    <>
      <div className="banner">
        <b>统计口径</b>　网页、官方 API 和真人提问分别统计。无联网 API 只评估提及和推荐，引用不适用。具备引用能力但证据不全时记为未知。人工登记请保留原文并注明来源是否完整。
      </div>
      <div className="card">
        {serr && <div className="banner">{serr}</div>}
        <div className="top" style={{ marginBottom: 0 }}>
          <b>发起小样本监测</b>
          <label>问题数 <input type="number" min={1} max={30} style={{ width: 64 }} value={cfg.n_queries} onChange={(e) => setCfg({ ...cfg, n_queries: +e.target.value })} /></label>
          <label>每题重复 <input type="number" min={1} max={3} style={{ width: 56 }} value={cfg.replicates} onChange={(e) => setCfg({ ...cfg, replicates: +e.target.value })} /></label>
        </div>
        <div className="surface-picker">
          {surfs.map((x) => <label key={x.key} title={x.reason ?? ''} className={x.ready ? '' : 'muted'}><input type="checkbox" disabled={!x.ready} checked={pick.includes(x.key)} onChange={(e) => setPick(e.target.checked ? [...pick, x.key] : pick.filter((k) => k !== x.key))} /> {x.name}{x.track === 'api_answer' && <span className="tag" title="API 回答单独统计。无联网轨道的引用指标不适用。" style={{ marginLeft: 4 }}>API 轨道</span>}{x.ready ? '' : x.reason?.includes('未配置') ? '（未配置密钥）' : '（未核对）'}</label>)}
        </div>
        <div className="top" style={{ marginBottom: 0 }}>
          <span className="muted small grow">共 {cfg.n_queries * cfg.replicates * pick.length} 个计划单元，每次新建对话；重试不增加分母。</span>
          <button className="btn" disabled={starting || pick.length === 0 || !Number.isInteger(cfg.n_queries) || cfg.n_queries < 1 || cfg.n_queries > 30 || !Number.isInteger(cfg.replicates) || cfg.replicates < 1 || cfg.replicates > 3} onClick={async () => { setSerr(''); setStarting(true); try { const r = await post(`/subjects/${subject.id}/runs`, { ...cfg, surfaces: pick }); newest.current.id++; setSel(r.run_id) } catch (e) { setSerr(String(e).replace(/^Error: \d+ /, '')) } finally { setStarting(false) } }}>{starting ? '正在创建…' : '开始采样'}</button>
        </div>
      </div>
      <ManualCollect subjectId={subject.id} runs={runs} onChange={load} />
      <Calibration subjectId={subject.id} />
      {loadingError && <div className="banner" role="alert">{loadingError}</div>}
      {runs.length > 0 && (
        <div className="card">
          <div className="top" style={{ marginBottom: 6 }}>
            <select value={sel} onChange={(e) => setSel(e.target.value)}>{runs.map((r) => <option key={r.id} value={r.id}>{fmtDateTime(r.created_at)} · {r.purpose} · {r.finished}/{r.planned} · {RUN_STATUS[r.status] ?? r.status}</option>)}</select>
            {cur && <span className="muted small grow">　进度 {cur.finished}/{cur.planned}{cur.failed ? ' · 失败 ' + cur.failed : ''}{cur.job?.error && <span style={{ color: 'var(--bad)' }}> · {cur.job.error}</span>}</span>}
            <button className="btn" disabled={!pending} onClick={refill}>补采剩余单元</button>
          </div>
          {notice && <div className="banner info small">{notice}</div>}
          {cur?.status === 'paused' && cur.pause && <div className="banner info small"><b>已暂停：</b>{PAUSE_WHY[cur.pause.reason] ?? cur.pause.reason}。预计 {fmtTime(cur.pause.resume_after_iso)} 后可继续。启用自动续跑后由调度器处理（分母不变）。</div>}
          {needHuman.length > 0 && m?.run_id === sel && <div className="banner"><b>需要真人处理</b>　{needHuman.join('、')}。请先在对应平台完成核对。补采仍遵守账号冷却和间隔限制。</div>}
        </div>
      )}
      {pace.length > 0 && (
        <div className="card small">
          <b>提问节奏与账号保护</b>
          <span className="muted">　各入口单独限额。自动提问遵守配置的时段、间隔、休息和去重规则。若出现封禁或禁言提示，须由负责人核实。</span>
          {pace.map((p) => (
            <div key={p.key} style={{ marginTop: 4 }}>
              {p.name}：今天已问 {p.today_count}/{p.config.daily_cap}
              {p.blocked === 'disabled_by_owner' ? <span style={{ color: 'var(--bad)' }}>　已停用：{p.blocked_why}</span>
                : p.hold ? <><span style={{ color: 'var(--bad)' }}>　账号保护停用：{p.hold}</span> <button className="btn ghost" onClick={async () => { const note = window.prompt('确认账号已恢复正常（例如申诉已解除、真人正常使用无提示）。请写明依据：'); if (note && note.length >= 4) { await post(`/pacing/${p.profile}/release-hold`, { note }); loadPace() } }}>负责人确认恢复</button></>
                : p.cooldown_until ? <><span style={{ color: 'var(--bad)' }}>　冷却中（{PAUSE_WHY[p.cooldown_reason ?? ''] ?? p.cooldown_reason}）至 {fmtTime(p.cooldown_until)}</span></>
                : p.blocked ? <span className="muted">　{PAUSE_WHY[p.blocked] ?? p.blocked}{p.next_ok_at ? `，约 ${fmtTime(p.next_ok_at)} 后可问` : ''}</span>
                : <span className="muted">　{surfs.some(x => x.key === p.key && x.ready) ? '当前无限速等待' : '平台未就绪'}</span>}
            </div>
          ))}
        </div>
      )}
      {m && m.run_id === sel && (
        <>
          <div className="card">
            <div className="kv small muted"><span>计划单元 <b>{m.planned_count}</b></span><span>不同问题 <b>{m.n_queries}</b></span><span>问题族 <b>{m.n_families}</b></span><span>平台 <b>{m.n_surfaces}</b></span><span>采样覆盖率 <b>{pct(m.sampling_coverage, 0)}</b></span></div>
            {m.refusal && Object.keys(m.refusal).length > 0 && <div className="kv small muted"><span>平台拒答率（问题质量）</span>{Object.entries(m.refusal).map(([k, v]) => <span key={k} title="拒答 / 拿到完整回答的样本；拒答不算未提及">{SURFACE_NAME[k] ?? k} <b style={{ color: (v.rate ?? 0) > 0.1 ? 'var(--warn)' : undefined }}>{v.answered ? `${v.refused}/${v.answered}` : 'N/A'}</b></span>)}</div>}
            <div className="small muted">记录数、问题数、问题族数分开显示：每题重复多次只增加观测记录，不等于多个独立客户需求。</div>
          </div>
          {m.by_surface && Object.keys(m.by_surface).length > 1 ? (
            <>
              {Object.entries(m.by_surface).map(([sk, v]) => (
                <Fragment key={sk}>
                  <h3 style={{ margin: '16px 0 8px' }}>{SURFACE_NAME[sk] ?? sk} <span className="small muted">计划单元 {v.planned_count} · 采样覆盖率 {pct(v.sampling_coverage, 0)}</span></h3>
                  <div className="grid">{v.metrics.map((x) => <MetricCard key={x.name} m={x} />)}</div>
                </Fragment>
              ))}
            </>
          ) : (
            <div className="grid">{m.metrics.map((x) => <MetricCard key={x.name} m={x} />)}</div>
          )}
          {Object.entries(src?.by_surface ?? {}).map(([key, group]) => (
            <Fragment key={key}>
              <h3 style={{ margin: '20px 0 10px' }}>{SURFACE_NAME[key] ?? key} · 引用来源</h3>
              <div className="card">
                <div className="small muted" style={{ marginBottom: 8 }}>{group.answers_checked ? `可核对 ${group.answers_checked} 条回答。` : '暂无可核对的引用记录。'}{group.answers_checked > 0 && group.own_domain_cited_answers !== null && `其中 ${group.own_domain_cited_answers} 条引用了官网。`}{group.note}</div>
                {group.top_domains.slice(0, 8).map((d) => (
                  <div key={d.domain} style={{ display: 'flex', gap: 10, alignItems: 'center', padding: '3px 0' }}>
                    <span style={{ width: 170 }} className="small">{d.domain}{d.own && ' （官网）'}</span>
                    <div style={{ flex: 1, background: 'var(--line)', borderRadius: 4, height: 8 }}><div style={{ width: `${Math.round((100 * d.answers) / Math.max(1, group.answers_checked))}%`, background: d.own ? 'var(--ok, #16a34a)' : 'var(--accent, #3b5bdb)', height: 8, borderRadius: 4 }} /></div>
                    <span className="small muted" style={{ width: 120 }}>{d.answers} 条回答 · {d.citations} 次</span>
                  </div>
                ))}
              </div>
            </Fragment>
          ))}
          <h3 style={{ margin: '20px 0 10px' }}>样本与证据</h3>
          <div className="card" style={{ padding: 0 }}>
            <table>
              <thead><tr><th>问题</th><th style={{ width: 70 }}>状态</th><th style={{ width: 120 }}>判读</th><th style={{ width: 70 }}>引用</th></tr></thead>
              <tbody>
                {samples.map((s) => (
                  <Fragment key={s.planned_id}>
                    <tr onClick={() => setOpen(open === s.planned_id ? '' : s.planned_id)} style={{ cursor: 'pointer' }}>
                      <td>{s.prompt}<div className="small muted"><span className={`tag ${s.panel}`}>{s.panel === 'fixed' ? '固定' : '探索'}</span>{SURFACE_NAME[s.surface] ?? s.surface} · {s.intent} · 第 {s.replicate + 1} 次 · 尝试 {s.attempts} 次</div></td>
                      <td>{s.status === 'done' ? <span className="tag ok">完成</span> : s.status === 'failed' ? <span className="tag bad">失败</span> : <span className="tag no">待采</span>}{s.error === 'captcha_required' && <div className="small" style={{ color: 'var(--bad)' }}>验证码</div>}{s.error === 'login_required' && <div className="small" style={{ color: 'var(--bad)' }}>需登录</div>}</td>
                      <td className="small">{s.judgment?.refused ? <span style={{ color: 'var(--warn)' }}>平台拒答（不计入）</span> : s.error ?? (s.protocol_match && s.protocol_match !== 'matched' ? '协议不可比' : s.judgment?.mention === true ? <>提及 · {s.judgment.label}</> : s.judgment?.mention === false ? '未提及' : '待判读')}</td>
                      <td className="small">{s.status === 'done' ? `${s.citations.length} 条${s.citations_complete === true ? '' : s.citations_complete === false ? `（未抓全：${s.citations.length}/${s.sources_total ?? '?'}）` : '（无法确认是否完整）'}` : '—'}</td>
                    </tr>
                    {open === s.planned_id && (
                      <tr key={s.planned_id + 'd'}><td colSpan={4}>
                        <div className="kv small muted"><span>账号 {s.observed_config?.account ?? '未知'}</span><span>模式 {s.observed_config?.mode ?? '未知'}</span><span>适配 {s.observed_config?.adapter}</span></div>
                        {s.judgment?.evidence && <div className="small">判读证据：<i>“{s.judgment.evidence}”</i></div>}
                        {s.answer && <div className="ans">{s.answer}</div>}
                        {s.citations.length > 0 && <ol className="small">{s.citations.map((c, ci) => <li key={`${c.rank}-${ci}`}>{c.title} <span className="muted">{c.domain}</span></li>)}</ol>}
                      </td></tr>
                    )}
                  </Fragment>
                ))}
              </tbody>
            </table>
          </div>
        </>
      )}
    </>
  )
}
