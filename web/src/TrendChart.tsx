import { surfaceNames as SURFACE_NAME } from './surfaces'
import { useEffect, useState } from 'react'
import { api, fmtDateTime, METRIC_NAME, type Metric } from './api'

type Point = { run_id: string; date: string | null; purpose: string; n_queries: number; n_families: number; metrics: (Metric & { too_few: boolean })[]; channels: { channel: string; name: string; answer_share: number | null }[]; channel_answers_checked: number }
type Trends = { points: Point[]; note: string; surface?: string | null; surfaces?: { key: string; samples: number }[] }

// 分类色：固定顺序（dataviz 参考调色板 1–3 槽，已用校验脚本通过 all-pairs；对比度 WARN → 直接标注 + 表格视图）
const SERIES: { key: string; color: string }[] = [
  { key: 'non_brand_mention_rate', color: '#257de0' },
  { key: 'non_brand_recommendation_rate', color: '#f47230' },
  { key: 'answer_citation_coverage', color: '#00b894' },
]
const INK = '#1f2937', INK2 = '#666666', GRID = '#e7e7e7', AXIS = '#c2c2c2', SURFACE = '#ffffff'
const W = 720, H = 260, L = 44, R = 130, T = 16, B = 34
const pct = (v: number | null | undefined) => (v == null ? 'N/A' : `${Math.round(v * 100)}%`)
const shortDate = (iso?: string | null) => { if (!iso) return ''; const d = new Date(iso); return Number.isNaN(d.getTime()) ? iso.slice(5, 10) : `${String(d.getMonth() + 1).padStart(2, '0')}-${String(d.getDate()).padStart(2, '0')}` }

export default function TrendChart({ subjectId }: { subjectId: string }) {
  const [d, setD] = useState<Trends | null>(null)
  const [hover, setHover] = useState<{ i: number; k: string } | null>(null)
  const [surface, setSurface] = useState<string | null>(null)
  useEffect(() => { api<Trends>(`/subjects/${subjectId}/trends${surface ? `?surface=${surface}` : ''}`).then(setD).catch(() => setD({ points: [], note: '' })) }, [subjectId, surface])
  if (!d) return <div className="muted small">加载趋势…</div>
  if (d.points.length === 0) return <div className="muted small">还没有已完成的真实采样，没有趋势。</div>
  const n = d.points.length
  const x = (i: number) => (n === 1 ? L + (W - L - R) / 2 : L + (i * (W - L - R)) / (n - 1))
  const y = (v: number) => T + (1 - v) * (H - T - B)
  const m = (p: Point, k: string) => p.metrics.find((q) => q.name === k)
  const days = d.points.map((p) => shortDate(p.date))
  const dup = new Set(days.filter((v, i) => days.indexOf(v) !== i))
  const label = (p: Point) => dup.has(shortDate(p.date)) ? fmtDateTime(p.date) : shortDate(p.date)
  // 直接标注避让：从下往上排，间距 <14px 的依次上移（不压到横轴标签）
  const ends = SERIES.map((s) => { const q = [...d.points].reverse().map((p) => m(p, s.key)).find((mm) => mm && mm.rate != null); return { k: s.key, v: q?.rate ?? null } })
    .filter((e) => e.v != null).sort((a, b) => a.v! - b.v!)
  const labelY: Record<string, number> = {}
  let prev = Infinity
  for (const e of ends) { const yy = Math.min(y(e.v!) + 4, prev - 14); labelY[e.k] = yy; prev = yy }
  const hp = hover ? d.points[hover.i] : null
  const hm = hp && hover ? m(hp, hover.k) : null
  return (
    <div>
      {(d.surfaces?.length ?? 0) > 1 && <div className="small" style={{ marginBottom: 6 }}>平台：{d.surfaces!.map((sf) => <button key={sf.key} className={`btn${sf.key === d.surface ? '' : ' ghost'}`} style={{ marginRight: 6 }} onClick={() => setSurface(sf.key)}>{SURFACE_NAME[sf.key] ?? sf.key}（{sf.samples}）</button>)}<span className="muted">不同平台分开看，不合并</span></div>}
      <div className="small" style={{ display: 'flex', gap: 14, color: INK2, marginBottom: 4 }}>
        {SERIES.map((s) => <span key={s.key}><svg width="18" height="10" aria-hidden><line x1="0" y1="5" x2="18" y2="5" stroke={s.color} strokeWidth="2" /><circle cx="9" cy="5" r="4" fill={s.color} stroke={SURFACE} strokeWidth="2" /></svg> {METRIC_NAME[s.key]}</span>)}
        <span><svg width="12" height="10" aria-hidden><circle cx="6" cy="5" r="4" fill={SURFACE} stroke={INK2} strokeWidth="2" /></svg> 可判读样本 &lt;5（不下结论）</span>
      </div>
      <div style={{ position: 'relative' }}>
        <svg viewBox={`0 0 ${W} ${H}`} width="100%" role="img" aria-label="各轮固定面板指标趋势" onMouseLeave={() => setHover(null)}>
          {[0, 0.25, 0.5, 0.75, 1].map((v) => <g key={v}><line x1={L} x2={W - R} y1={y(v)} y2={y(v)} stroke={v === 0 ? AXIS : GRID} strokeWidth="1" /><text x={L - 6} y={y(v) + 4} textAnchor="end" fontSize="11" fill={INK2}>{v * 100}%</text></g>)}
          {d.points.map((p, i) => (n <= 12 || i % Math.ceil(n / 12) === 0) && <text key={p.run_id} x={x(i)} y={H - B + 16} textAnchor={n > 1 && i === 0 ? 'start' : n > 1 && i === n - 1 ? 'end' : 'middle'} fontSize="11" fill={INK2}>{label(p)}</text>)}
          {SERIES.map((s) => {
            const pts = d.points.map((p, i) => ({ i, mm: m(p, s.key) })).filter((q) => q.mm && q.mm.rate != null)
            const last = pts[pts.length - 1]
            return (
              <g key={s.key}>
                <polyline fill="none" stroke={s.color} strokeWidth="2" strokeLinejoin="round" points={pts.map((q) => `${x(q.i)},${y(q.mm!.rate!)}`).join(' ')} />
                {pts.map((q) => q.mm!.interval && <line key={`w${q.i}`} x1={x(q.i)} x2={x(q.i)} y1={y(q.mm!.interval[0])} y2={y(q.mm!.interval[1])} stroke={s.color} strokeWidth="1" opacity={q.mm!.too_few ? 0.35 : 0.6} />)}
                {pts.map((q) => <circle key={q.i} cx={x(q.i)} cy={y(q.mm!.rate!)} r="4.5" fill={q.mm!.too_few ? SURFACE : s.color} stroke={q.mm!.too_few ? s.color : SURFACE} strokeWidth="2" />)}
                {pts.map((q) => <circle key={`h${q.i}`} cx={x(q.i)} cy={y(q.mm!.rate!)} r="12" fill="transparent" onMouseEnter={() => setHover({ i: q.i, k: s.key })} />)}
                {last && <text x={x(last.i) + 10} y={labelY[s.key] ?? y(last.mm!.rate!) + 4} fontSize="11" fill={INK}>{METRIC_NAME[s.key].replace('非品牌', '')} {pct(last.mm!.rate)}</text>}
              </g>
            )
          })}
        </svg>
        {hp && hm && hover && (
          <div className="small" style={{ position: 'absolute', left: `${(x(hover.i) / W) * 100}%`, top: 0, transform: 'translateX(-50%)', background: SURFACE, border: `1px solid ${GRID}`, borderRadius: 6, padding: '6px 8px', pointerEvents: 'none', color: INK, boxShadow: '0 2px 6px rgba(0,0,0,.08)', whiteSpace: 'nowrap' }}>
            <b>{METRIC_NAME[hover.k]}</b> · {fmtDateTime(hp.date)}<br />
            {pct(hm.rate)}（{hm.positive_n}/{hm.known_n} 可判读，未知 {hm.unknown_n}）<br />
            区间 {hm.interval ? `${pct(hm.interval[0])}–${pct(hm.interval[1])}` : '—'} · {hp.n_queries} 题 / {hp.n_families} 族{hm.too_few ? ' · 样本太少' : ''}
          </div>
        )}
      </div>
      <details className="small"><summary>表格视图</summary>
        <table><thead><tr><th>日期</th><th>问题/问题族</th>{SERIES.map((s) => <th key={s.key}>{METRIC_NAME[s.key]}（阳性/可判读）</th>)}<th>回答里出现最多的渠道</th></tr></thead>
          <tbody>{d.points.map((p) => <tr key={p.run_id}><td>{fmtDateTime(p.date)}</td><td>{p.n_queries}/{p.n_families}</td>{SERIES.map((s) => { const mm = m(p, s.key); return <td key={s.key}>{mm ? `${pct(mm.rate)}（${mm.positive_n}/${mm.known_n}）${mm.too_few ? ' 样本少' : ''}` : '—'}</td> })}<td>{p.channels.slice(0, 3).map((c) => `${c.name} ${pct(c.answer_share)}`).join('、') || '—'}</td></tr>)}</tbody></table>
      </details>
      <p className="small muted">{d.note}</p>
    </div>
  )
}
