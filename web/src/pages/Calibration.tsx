import { surfaceNames as NAME } from '../surfaces'
import { useEffect, useState } from 'react'
import { api } from '../api'

type Row = { api: string; other: string; n_prompts: number; mention_agree: number; mention_agree_rate: number; both_mention: number; api_only: number; other_only: number; domain_pairs: number; domain_jaccard: number | null; small_sample: boolean }
type Cal = { days: number; pairs: Row[]; surfaces: Record<string, number>; note: string }
const pct = (v: number | null) => (v == null ? '—' : `${Math.round(v * 100)}%`)

export default function Calibration({ subjectId }: { subjectId: string }) {
  const [c, setC] = useState<Cal | null>(null)
  useEffect(() => { api<Cal>(`/subjects/${subjectId}/calibration?days=14`).then(setC).catch(() => setC(null)) }, [subjectId])
  if (!c) return null
  return (
    <div className="card small">
      <b>双轨校准（近 {c.days} 天，同题对比）</b>
      {c.pairs.length === 0 ? (
        <span className="muted">　还没有同一问题同时在 API 轨道和网页/真人上有结果。建议：API 轨道每天轮转，真人每周问同一批题中的几道。</span>
      ) : (
        <table style={{ marginTop: 6 }}>
          <thead><tr><th>API 轨道</th><th>对照</th><th>共同问题</th><th>提及一致</th><th>都提及 / 仅 API / 仅对照</th><th>来源域名重合</th></tr></thead>
          <tbody>{c.pairs.map((r) => (
            <tr key={`${r.api}-${r.other}`}><td>{NAME[r.api] ?? r.api}</td><td>{NAME[r.other] ?? r.other}</td><td>{r.n_prompts}{r.small_sample && <span className="tag no" style={{ marginLeft: 4 }}>样本少</span>}</td><td>{pct(r.mention_agree_rate)}（{r.mention_agree}/{r.n_prompts}）</td><td>{r.both_mention} / {r.api_only} / {r.other_only}</td><td>{pct(r.domain_jaccard)}{r.domain_pairs ? `（${r.domain_pairs} 题）` : ''}</td></tr>
          ))}</tbody>
        </table>
      )}
      <div className="muted" style={{ marginTop: 4 }}>{c.note}</div>
    </div>
  )
}
