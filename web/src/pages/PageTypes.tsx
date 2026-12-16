import { useEffect, useState } from 'react'
import { surfaceNames } from '../surfaces'
import { api } from '../api'

type Row = { type: string; name: string; answers: number; share: number; advice?: string; examples?: string[] }
type Fam = { family_id: string; label: string; answers: number; top: Row[]; advice: string[] }
type PT = { surface?: string; answers: number; excluded?: Record<string, number>; overall: Row[]; surfaces: Record<string, { name: string; answers: number; types: Row[] }>; families: Fam[]; note: string }

export default function PageTypes({ subjectId }: { subjectId: string }) {
  const [d, setD] = useState<PT | null>(null)
  useEffect(() => { api<PT>(`/subjects/${subjectId}/page-types`).then(setD).catch(() => setD(null)) }, [subjectId])
  if (!d) return null
  return (
    <div className="card">
      <h3 style={{ marginTop: 0 }}>AI 引用的页面类型{d.surface && ' · ' + (surfaceNames[d.surface] ?? d.surface)}</h3>
      {d.answers === 0 ? <div className="small muted">还没有可分类的回答{d.excluded?.records ? `：近期共 ${d.excluded.records} 条样本，其中引用没抓全 ${d.excluded.citations_incomplete ?? 0} 条、平台拒答 ${d.excluded.refused ?? 0} 条、失败或不可比（未完成/读不到账号等） ${d.excluded.not_comparable ?? 0} 条、回答没有来源 ${d.excluded.no_citations ?? 0} 条。这是样本不足，不是 AI 没有引用；需要更多“引用完整”的回答（如 API 联网轨道）。` : '（还没有采样）。'}</div> : (
        <>
          <table>
            <thead><tr><th>页面类型</th><th style={{ width: 120 }}>出现在多少回答</th><th>该做什么</th></tr></thead>
            <tbody>{d.overall.map((x) => (
              <tr key={x.type} title={(x.examples ?? []).join('\n')}><td>{x.name}</td><td>{x.answers}（{Math.round(x.share * 100)}%）</td><td className="small">{x.advice}</td></tr>
            ))}</tbody>
          </table>
          {d.families.some((f) => f.top.length) && (
            <>
              <h4 style={{ marginBottom: 4 }}>按问题族</h4>
              <table>
                <tbody>{d.families.filter((f) => f.top.length).slice(0, 8).map((f) => (
                  <tr key={f.family_id}><td style={{ width: '35%' }}>{f.label}<span className="small muted">（{f.answers} 条）</span></td><td className="small">{f.top.map((t) => `${t.name} ${Math.round(t.share * 100)}%`).join('、')}</td></tr>
                ))}</tbody>
              </table>
            </>
          )}
          <p className="small muted" style={{ marginBottom: 0 }}>{d.note} 鼠标停在类型上可看例子标题。</p>
        </>
      )}
    </div>
  )
}
