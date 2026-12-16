import { surfaceNames as SF } from '../surfaces'
import { useCallback, useEffect, useState } from 'react'
import { api, post } from '../api'

type Breadth = { n_channels: number; channels: { channel: string; name: string; category: string; evidence: string[]; pages: string[] }[]; note: string }
type Comp = { name: string; names?: Record<string, number>; answers: number; recommended: number; surfaces: Record<string, number>; share: Record<string, number>; verified: boolean; kind?: string; kind_label?: string; kind_source?: string; evidence?: string[]; exists?: 'found' | 'not_found' | null; exists_evidence?: string | null }
type Factor = { factor: string; name: string; competitor: number; own: number; our_facts: number; advice: string }
type Comps = { surfaces: Record<string, { answers: number; extracted: number; own_mention: number; own_share: number | null }>; competitors: Comp[]; excluded?: Comp[]; raw_competitor_count?: number; competitor_count?: number; excluded_count?: number; taxonomy_version?: string; factors?: Factor[]; pending: number; verify_job?: { status: string; error: string | null } | null; note: string; job: { status: string; error: string | null } | null }

const EV: Record<string, string> = { listing: '条目已在', published: '已发布并回读', ai_cited_page: 'AI 引用了本对象页面' }
const pct = (v: number | null | undefined) => (v == null ? '—' : `${Math.round(v * 100)}%`)

export default function Benchmark({ subjectId }: { subjectId: string }) {
  const [b, setB] = useState<Breadth | null>(null)
  const [c, setC] = useState<Comps | null>(null)
  const load = useCallback(() => {
    api<Breadth>(`/subjects/${subjectId}/source-breadth`).then(setB)
    api<Comps>(`/subjects/${subjectId}/competitors`).then(setC)
  }, [subjectId])
  useEffect(() => { load() }, [load])
  useEffect(() => {
    if (c?.job?.status !== 'running') return
    const t = setTimeout(load, 4000)
    return () => clearTimeout(t)
  }, [c, load])
  if (!b || !c) return null
  const sks = Object.keys(c.surfaces)
  return (
    <div className="card">
      <h3 style={{ marginTop: 0 }}>对标：信源覆盖度与竞品份额</h3>
      <div className="kv"><span>信源覆盖度 <b style={{ fontSize: 20 }}>{b.n_channels}</b> 个独立第三方渠道</span><span className="small muted">按登记、发布与引用证据去重。覆盖数不能直接推算推荐概率。</span></div>
      <div style={{ display: 'flex', gap: 6, flexWrap: 'wrap', margin: '6px 0 10px' }}>
        {b.channels.length === 0 && <span className="small muted">还没有可核对的存在（条目登记为“已在”、发布回读通过、或 AI 来源里出现本对象页面）。<b>0 的意思是“我们还没登记/没发布/没被 AI 引用到”，不是这些渠道上没有本对象，也不是竞品不在。</b>把已有的真实条目在“渠道 → 条目资料包”登记为“已在”，或按“优化行动”里的来源缺口补齐，这个数字才会变。</span>}
        {b.channels.map((x) => <span key={x.channel} className="tag ok" title={x.pages.join('\n')}>{x.name} · {x.evidence.map((e) => EV[e] ?? e).join('/')}</span>)}
      </div>
      <p className="small muted" style={{ marginTop: 0 }}>{b.note}</p>

      <div className="top" style={{ marginBottom: 4 }}>
        <b>竞品份额（非品牌推荐题，按平台）</b>
        {typeof c.competitor_count === 'number' && c.excluded_count ? <span className="small muted">　同类商家 {c.competitor_count} 组 · 未计入工具/机构等 {c.excluded_count} 个原始名称</span> : null}
        <span className="grow" />
        {c.pending > 0 && <span className="small muted">{c.pending} 条回答还没抽取竞品　</span>}
        <button className="btn" disabled={c.job?.status === 'running' || c.pending === 0} onClick={async () => { await post(`/subjects/${subjectId}/competitors/refresh`); load() }}>{c.job?.status === 'running' ? '抽取中…' : '抽取竞品'}</button>
      </div>
      {c.competitors.some((x) => !x.verified && !x.exists) && (
        <div className="small muted" style={{ marginBottom: 4 }}>
          有未核实的名称：<button className="btn ghost" disabled={c.verify_job?.status === 'running'} onClick={async () => { try { await post(`/subjects/${subjectId}/competitors/verify`); load() } catch (e) { alert(String(e).replace(/^Error: \d+ /, '')) } }}>{c.verify_job?.status === 'running' ? '核实中…' : '用搜索核实是否存在'}</button>（官方搜索 API，每个名称约 0.005 元；周复盘也会自动核实）
        </div>
      )}
      {c.verify_job?.status === 'failed' && <div className="banner small">核实失败：{c.verify_job.error}</div>}
      {(c.job?.status === 'failed' || c.job?.status === 'interrupted') && <div className="banner small">抽取失败：{c.job.error}</div>}
      {sks.length === 0 ? <div className="small muted">还没有可用的非品牌推荐题回答。</div> : (
        <table>
          <thead><tr><th>名称</th>{sks.map((k) => <th key={k}>{SF[k] ?? k}<div className="small muted">{c.surfaces[k].extracted} 条</div></th>)}<th>被推荐</th><th>核实</th></tr></thead>
          <tbody>
            <tr style={{ fontWeight: 600 }}><td>我方</td>{sks.map((k) => <td key={k}>{pct(c.surfaces[k].own_share)}</td>)}<td /><td /></tr>
            {c.competitors.map((x) => (
              <tr key={x.name}><td>{x.name}</td>{sks.map((k) => <td key={k}>{x.share[k] != null ? pct(x.share[k]) : '—'}</td>)}<td>{x.recommended}/{x.answers}</td><td>{x.exists === 'not_found' ? <span className="tag bad" title="用名称+地区在官方搜索里搜不到：可能是 AI 编造的，也可能是没上网的小店；仍计入份额（AI 确实推荐了它）">搜不到（可能是编造的）</span> : x.verified ? <span className="tag ok" title={x.exists === 'found' ? `搜得到：${x.exists_evidence ?? ''}` : '出现在回答来源里或被 ≥2 个平台点名'}>已核实</span> : <span className="tag no" title="只在一个平台、且不在来源标题/链接里；还没搜索核实">未核实</span>}</td></tr>
            ))}
          </tbody>
        </table>
      )}
      {(c.excluded?.length ?? 0) > 0 && (
        <>
          <h4 style={{ marginBottom: 4 }}>工具/软件/App/平台/机构（疑似，待核实，未计入同类商家）</h4>
          <table>
            <thead><tr><th>名称</th><th>类型</th><th>被推荐/回答</th><th>核实</th><th>证据/说明</th></tr></thead>
            <tbody>{c.excluded!.map((x) => (
              <tr key={x.name}><td>{x.name}{x.names && Object.keys(x.names).length > 1 ? <div className="small muted">原始写法：{Object.keys(x.names).join('、')}</div> : null}</td><td className="small">{x.kind_label ?? x.kind}</td><td>{x.recommended}/{x.answers}</td><td>{x.verified ? <span className="tag ok">已核实</span> : <span className="tag no">未核实</span>}</td><td className="small muted">{(x.evidence ?? []).slice(0, 2).join('；') || '—'}</td></tr>
            ))}</tbody>
          </table>
          <div className="small muted">这些名称保留原始证据，不进入同类商家份额、推荐理由、可赢性与场景题；如确认某机构其实可承接同类服务，可在 config/competitor_taxonomy.yaml 的 overrides 中人工改为 service。</div>
        </>
      )}
      {(c.factors?.length ?? 0) > 0 && (
        <>
          <h4 style={{ marginBottom: 4 }}>AI 推荐时给的理由（据实测回答归类）</h4>
          <table>
            <thead><tr><th>理由方面</th><th style={{ width: 90 }}>推荐同类商家</th><th style={{ width: 80 }}>推荐我方</th><th style={{ width: 80 }}>我方资料</th><th>建议</th></tr></thead>
            <tbody>{c.factors!.map((f) => (
              <tr key={f.factor}><td>{f.name}</td><td>{f.competitor}</td><td>{f.own}</td><td>{f.our_facts ? `${f.our_facts} 条` : <span className="tag no">没有</span>}</td><td className="small">{f.advice}</td></tr>
            ))}</tbody>
          </table>
          <div className="small muted">起草内容时，系统会把“推荐同类商家常提到、且我方资料里有事实”的方面写进起草要求（口碑、价格除外）。</div>
        </>
      )}
      <p className="small muted">{c.note}</p>
    </div>
  )
}
