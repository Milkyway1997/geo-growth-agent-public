import { useCallback, useEffect, useState } from 'react'
import { api, post, type RunRow, type Subject } from '../api'
import { surfaceNames } from '../surfaces'
import Benchmark from './Benchmark'
import ListingKit from './ListingKit'
import PageTypes from './PageTypes'
import SourceProfile from './SourceProfile'

type Row = { channel: string; name: string; category: string; weight: number; status: string; url: string | null; name_on_channel: string | null; address: string | null; phone: string | null; hours: string | null; rating: string | null; review_count: number | null; check: Record<string, string> | null }
type Ov = { business_type: string; business_type_source: string; channels: Row[]; important_known: number; important_total: number; note: string }
type Ex = { by_surface?: Record<string, Ex>; answers_checked: number; valid_attempts?: number; unknown_n?: number; unknown_reasons?: Record<string, number>; metric_coverage?: number | null; channels: { channel: string; name: string; category: string; answers: number; answer_share: number | null; weight: number }[]; categories: Record<string, { answers: number; answer_share: number | null }>; unclassified_domains: [string, number][]; note: string }
const BT: Record<string, string> = { local_consumer: '本地消费（门店、录音棚、咖啡馆…）', b2b_service: '企业服务（工程、软件、制造…）', online_retail: '线上零售（自有品牌电商）' }
const ST: Record<string, string> = { present: '已有', absent: '没有', unknown: '未知' }
const CK: Record<string, string> = { consistent: '一致', mismatch: '不一致', unknown: '—' }
const pct = (v: number | null) => (v == null ? 'N/A' : `${Math.round(v * 100)}%`)

export default function Channels({ subject }: { subject: Subject }) {
  const [ov, setOv] = useState<Ov | null>(null)
  const [ex, setEx] = useState<Ex | null>(null)
  const [runId, setRunId] = useState<string | null>(null)
  const [edit, setEdit] = useState<Row | null>(null)
  const [f, setF] = useState<Record<string, string>>({})
  const [msg, setMsg] = useState('')
  const load = useCallback(async () => {
    setOv(await api<Ov>(`/subjects/${subject.id}/channels`))
    const runs = await api<RunRow[]>(`/subjects/${subject.id}/runs`)
    const r = runs.find((x) => !['retest', 'retest_base'].includes(x.purpose) && x.finished > 0)
    setRunId(r?.id ?? null)
    setEx(r ? await api<Ex>(`/runs/${r.id}/channel-exposure`) : null)
  }, [subject.id])
  useEffect(() => { const t = setTimeout(load, 0); return () => clearTimeout(t) }, [load])
  const save = async () => {
    if (!edit) return
    const n = (k: string) => (f[k] ? f[k] : undefined)
    await api(`/subjects/${subject.id}/channels/${edit.channel}`, { method: 'PUT', body: JSON.stringify({ status: f.status || 'present', url: n('url'), name: n('name'), address: n('address'), phone: n('phone'), hours: n('hours'), rating: n('rating'), review_count: f.review_count ? Number(f.review_count) : undefined }) })
    setEdit(null); load()
  }
  if (!ov) return <div className="muted">加载中…</div>
  return (
    <>
      <div className="card">
        <div className="top" style={{ marginBottom: 0 }}>
          <div><b>对象类型：</b>{BT[ov.business_type]}{ov.business_type_source === 'guessed' && <span className="tag no" style={{ marginLeft: 6 }}>按名称猜测</span>}</div>
          <span className="grow" />
          <select value={ov.business_type} onChange={async (e) => { await api(`/subjects/${subject.id}/business-type`, { method: 'PUT', body: JSON.stringify({ business_type: e.target.value }) }); load() }}>
            {Object.entries(BT).map(([k, v]) => <option key={k} value={k}>{v}</option>)}
          </select>
          <button className="btn" style={{ marginLeft: 8 }} onClick={async () => { const r = await post<{ created: number; updated: number }>(`/subjects/${subject.id}/channels/actions${runId ? `?run_id=${runId}` : ''}`); setMsg(`渠道行动：新增 ${r.created}、更新 ${r.updated}，见「优化行动」`) }}>生成渠道行动</button>
        </div>
        <p className="small muted" style={{ marginBottom: 0 }}>类型决定各渠道的重要性先验（estimated，不是测量值）。点评、美团、京东等需要登录或验证的平台不做自动读取，由负责人/员工核对后登记；未登记＝未知，不是“不存在”。已登记 {ov.important_known}/{ov.important_total} 个重要渠道。</p>
        {msg && <div className="banner">{msg}</div>}
      </div>
      <SourceProfile subjectId={subject.id} />
      <PageTypes subjectId={subject.id} />
      <ListingKit subjectId={subject.id} />
      <Benchmark subjectId={subject.id} />
      {Object.entries(ex?.by_surface ?? {}).map(([key, group]) => (
        <div className="card" key={key}>
          <h3>{surfaceNames[key] ?? key} · 回答里的渠道（{group.answers_checked} 条可核对回答）</h3>
          <table>
            <thead><tr><th>渠道</th><th>类别</th><th style={{ width: 120 }}>出现在回答中</th><th style={{ width: 80 }}>重要性先验</th></tr></thead>
            <tbody>{group.channels.map((c) => (
              <tr key={c.channel}><td>{c.name}</td><td className="small">{ov.channels.find((x) => x.channel === c.channel)?.category}</td><td>{c.answers} 条（{pct(c.answer_share)}）</td><td>{c.weight.toFixed(1)}</td></tr>
            ))}</tbody>
          </table>
          {(group.unknown_n ?? 0) > 0 && <div className="banner info small">另有 {group.unknown_n} 条有效回答未计入分母（{Object.entries(group.unknown_reasons ?? {}).map(([k, v]) => `${k}×${v}`).join("、")}）：引用提取不完整或配置偏离按 unknown 处理，不算未命中。</div>}
          <p className="small muted">只统计页面真实展示、引用提取完整且配置匹配的引用。渠道出现表示回答展示了相关链接，无法据此推断我方已被引用。每个渠道在同一回答中最多计一次。</p>
        </div>
      ))}
      <div className="card" style={{ padding: 0 }}>
        <table>
          <thead><tr><th>渠道</th><th style={{ width: 70 }}>重要性</th><th style={{ width: 70 }}>我方页面</th><th>登记的信息</th><th style={{ width: 150 }}>与官网核对</th><th style={{ width: 90 }} /></tr></thead>
          <tbody>{ov.channels.map((r) => (
            <tr key={r.channel}>
              <td>{r.name}<div className="small muted">{r.category}</div></td>
              <td>{r.weight.toFixed(1)}</td>
              <td><span className={`tag ${r.status === 'present' ? '' : 'no'}`}>{ST[r.status]}</span></td>
              <td className="small">{r.status === 'present' ? <>{r.url && <a href={r.url} target="_blank" rel="noreferrer">打开页面</a>}{[r.name_on_channel, r.address, r.phone, r.hours].filter(Boolean).map((x, i) => <div key={i}>{x}</div>)}{r.rating && <div>评分 {r.rating}{r.review_count != null && `（${r.review_count} 条）`}</div>}</> : <span className="muted">—</span>}</td>
              <td className="small">{r.check ? `名称${CK[r.check.name]} · 电话${CK[r.check.phone]} · 地址${CK[r.check.address]}` : '—'}</td>
              <td style={{ whiteSpace: "nowrap" }}><button className="btn" onClick={() => { setEdit(r); setF({ status: r.status === 'unknown' ? 'present' : r.status, url: r.url ?? '', name: r.name_on_channel ?? '', address: r.address ?? '', phone: r.phone ?? '', hours: r.hours ?? '', rating: r.rating ?? '', review_count: r.review_count?.toString() ?? '' }) }}>登记</button></td>
            </tr>
          ))}</tbody>
        </table>
      </div>
      {edit && (
        <div style={{ position: 'fixed', inset: 0, background: 'rgba(15,23,42,.5)', zIndex: 10, display: 'grid', placeItems: 'center' }}>
          <div className="card" style={{ width: 460 }}>
            <h3>登记：{edit.name}</h3>
            <p className="small muted">请到平台上核对后如实填写；没有就选“没有”。系统会拿名称、电话、地址与官网资料对比。</p>
            <select value={f.status} onChange={(e) => setF({ ...f, status: e.target.value })}><option value="present">已有页面</option><option value="absent">没有页面</option><option value="unknown">未知</option></select>
            {f.status === 'present' && ['url:页面链接', 'name:平台上的名称', 'address:地址', 'phone:电话', 'hours:营业时间', 'rating:评分', 'review_count:评价数'].map((p) => { const [k, l] = p.split(':'); return <div key={k} style={{ marginTop: 6 }}><div className="small muted">{l}</div><input style={{ width: '100%' }} value={f[k] ?? ''} onChange={(e) => setF({ ...f, [k]: e.target.value })} /></div> })}
            <div style={{ marginTop: 10 }}><button className="btn" onClick={save}>保存</button> <button className="btn" onClick={() => setEdit(null)}>取消</button></div>
          </div>
        </div>
      )}
    </>
  )
}
