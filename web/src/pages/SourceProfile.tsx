import { useEffect, useState } from 'react'
import { api, post } from '../api'

type Ch = { channel: string; name: string; category: string; action_kind: string; share: number; measured: [number, number]; prior: [number, number]; mentioned_with: number; prior_mentioned_with: number; competitor_with?: number; observed?: [number, number]; ci95?: [number, number] | null; prior_part?: number | null }
type Sf = { surface: string; name: string; answers_measured: number; answers_prior: number; mention_answers: number; competitor_answers?: number; weight?: number; estimated: boolean; no_data: boolean; channels: Ch[] }
type Gap = { channel: string; name: string; action_kind: string; coverage: number; status: string; used_by: string[]; mentioned_with: number; competitor_with?: number; gap: number }
type Prof = { business_type: string; surfaces: Sf[]; gaps: Gap[]; note: string }

const KIND: Record<string, string> = { listing: '认领/核对条目', publish: '副账号发内容', earned: '争取报道/收录', none: '不能直接操作' }
const ST: Record<string, string> = { present: '已在', absent: '没有', unknown: '未登记', account_only: '有账号未发', 'n/a': '—' }

export default function SourceProfile({ subjectId }: { subjectId: string }) {
  const [p, setP] = useState<Prof | null>(null)
  const [msg, setMsg] = useState('')
  useEffect(() => { api<Prof>(`/subjects/${subjectId}/source-profile`).then(setP) }, [subjectId])
  if (!p) return null
  return (
    <div className="card">
      <div className="top" style={{ marginBottom: 6 }}>
        <h3 style={{ margin: 0 }}>各 AI 平台靠哪些来源回答（平台来源画像）</h3>
        <span className="grow" />
        <button className="btn" onClick={async () => { const r = await post<{ created: number; updated: number }>(`/subjects/${subjectId}/source-profile/actions`); setMsg(`补缺行动：新增 ${r.created}、更新 ${r.updated}，见「优化行动」`) }}>按缺口生成行动</button>
      </div>
      {msg && <div className="banner">{msg}</div>}
      <div style={{ display: 'grid', gridTemplateColumns: `repeat(${p.surfaces.length}, 1fr)`, gap: 12 }}>
        {p.surfaces.map((x) => (
          <div key={x.surface} style={{ border: '1px solid #e5e7eb', borderRadius: 8, padding: 10 }}>
            <div><b>{x.name}</b> <span className="small muted">实测 {x.answers_measured} 条 · 同类先验 {x.answers_prior} 条{x.weight != null ? ` · 权重 ${Math.round(x.weight * 100)}%` : ''}</span>{x.estimated && !x.no_data && <span className="tag no" style={{ marginLeft: 6 }}>样本少，看方向</span>}</div>
            {x.no_data ? <div className="small muted" style={{ marginTop: 6 }}>还没有这个平台的回答来源数据，下方只按渠道重要性估计。</div> : null}
            <table style={{ marginTop: 6 }}>
              <tbody>{x.channels.slice(0, 7).map((c) => (
                <tr key={c.channel} title={`实测 ${c.measured[0]}/${c.measured[1]}，同类先验 ${c.prior[0]}/${c.prior[1]}`}>
                  <td className="small" style={{ width: '45%' }}>{c.name}{c.mentioned_with > 0 ? <span className="tag" style={{ marginLeft: 4, fontSize: 11, padding: '0 4px', whiteSpace: 'nowrap' }} title="本对象被提及的回答里出现了该来源">提及</span> : c.prior_mentioned_with > 0 ? <span className="tag no" style={{ marginLeft: 4, fontSize: 11, padding: '0 4px', whiteSpace: 'nowrap' }} title="同类先验：同类对象被提及的回答里出现了该来源（不是本对象）">同类提及</span> : null}{(c.competitor_with ?? 0) > 0 && <span className="tag no" style={{ marginLeft: 4, fontSize: 11, padding: '0 4px', whiteSpace: 'nowrap' }} title={`推荐了同类商家的回答里有 ${c.competitor_with} 条出现了该来源`}>竞品引用 {c.competitor_with}</span>}</td>
                  <td style={{ width: '40%' }}><div style={{ background: '#eef2f7', borderRadius: 4, height: 8 }}><div style={{ width: `${Math.round(c.share * 100)}%`, background: '#3b82f6', height: 8, borderRadius: 4 }} /></div></td>
                  <td className="small" style={{ textAlign: 'right', whiteSpace: 'nowrap' }}>{Math.round(c.share * 100)}%{c.observed && <span className="muted" title={`实际出现在 ${c.observed[0]}/${c.observed[1]} 条带来源的回答里${c.ci95 ? `（95% 区间 ${Math.round(c.ci95[0] * 100)}–${Math.round(c.ci95[1] * 100)}%）` : ''}；估计值里约 ${Math.round((c.prior_part ?? 0) * 100)}% 来自行业先验。按“出现在多少条回答里”计，同一回答引用多次只算一次。`}> · {c.observed[0]}/{c.observed[1]}{(c.prior_part ?? 0) >= 0.5 ? ' 先验为主' : ''}</span>}</td>
                </tr>
              ))}</tbody>
            </table>
          </div>
        ))}
      </div>
      <h4 style={{ marginBottom: 4 }}>平台常用、而我们缺席或未核实的渠道</h4>
      <table>
        <thead><tr><th>渠道</th><th style={{ width: 140 }}>哪些平台常用</th><th style={{ width: 90 }}>我方状态</th><th style={{ width: 80 }} title="推荐了同类商家的回答里引用该来源的条数">竞品引用</th><th style={{ width: 120 }}>能做什么</th><th style={{ width: 70 }}>缺口</th></tr></thead>
        <tbody>{p.gaps.slice(0, 8).map((g) => (
          <tr key={g.channel}>
            <td>{g.name}</td>
            <td className="small">{g.used_by.join('、') || '—'}</td>
            <td><span className={`tag ${g.status === 'present' ? '' : 'no'}`}>{ST[g.status] ?? g.status}</span></td>
            <td className="small">{g.competitor_with || '—'}</td>
            <td className="small">{KIND[g.action_kind]}</td>
            <td className="small">{g.gap.toFixed(2)}</td>
          </tr>
        ))}</tbody>
      </table>
      <p className="small muted" style={{ marginBottom: 0 }}>{p.note} 标“提及”＝本对象被提及的回答里出现了该来源；“同类提及”来自同类对象的可选先验；“竞品引用”＝推荐了同类商家的回答里出现该来源（同类商家靠它被推荐，我们不在就优先补）。同一平台的网页与 API 轨道按样本量分摊权重。在下方渠道表“登记”已有页面后，该渠道不再算缺口。补上后是否被引用，要靠复测验证，不代表因果。</p>
    </div>
  )
}
