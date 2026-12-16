import { MediaImage } from '../MediaImage'
import { useCallback, useEffect, useState } from 'react'
import { api, post } from '../api'

type Phone = { number: string; label: string; wechat_same: boolean; seen: number }
type Nap = { name: string; address: string | null; address_variants: string[]; landmark: string | null; phones: Phone[]; email: string | null; website: string | null; hours: { standard: string | null; notes: string[] }; unknown: string[] }
type Copy = { category_keywords: string[]; services: string[]; short_intro: string; intro: string; search_terms: string[]; generated_at: string; check: { ok: boolean; issues: string[]; revised: boolean; removed_unsupported: string[] } }
type Target = { channel: string; name: string; category: string; status: string; used_by: string[]; gap: number; tips: string }
type Reg = { channel: string; name: string; url: string | null; diff: Record<string, string>; needs_fix: string[] }
type Img = { id: string; caption: string; use: string | null; url: string }
type Kit = { nap: Nap; copy: Copy | null; copy_stale: boolean; images: Img[]; targets: Target[]; registered: Reg[]; note: string; job: { status: string; error: string | null } | null }

const FIELD: Record<string, string> = { name: '名称', address: '地址', phone: '电话', hours: '营业时间' }
const ST: Record<string, string> = { absent: '没有', unknown: '未登记', present: '已在', account_only: '有账号' }

function Row({ k, v }: { k: string; v: string | null | undefined }) {
  return (
    <div style={{ display: 'flex', gap: 8, alignItems: 'baseline', padding: '3px 0' }}>
      <span className="muted small" style={{ width: 80, flex: 'none' }}>{k}</span>
      {v ? <><span style={{ flex: 1 }}>{v}</span><button className="btn ghost" onClick={() => navigator.clipboard?.writeText(v)}>复制</button></> : <span className="muted">未知（资料里没有，不要在平台上自行补写）</span>}
    </div>
  )
}

export default function ListingKit({ subjectId }: { subjectId: string }) {
  const [k, setK] = useState<Kit | null>(null)
  const [open, setOpen] = useState(false)
  const load = useCallback(() => api<Kit>(`/subjects/${subjectId}/listing-kit`).then(setK), [subjectId])
  useEffect(() => { load() }, [load])
  useEffect(() => {
    if (k?.job?.status !== 'running') return
    const t = setTimeout(load, 3000)
    return () => clearTimeout(t)
  }, [k, load])
  if (!k) return null
  const n = k.nap
  const fix = k.registered.filter((r) => r.needs_fix.length)
  return (
    <div className="card">
      <div className="top" style={{ marginBottom: 6 }}>
        <h3 style={{ margin: 0 }}>条目资料包（地图 / 目录 / 百科 / 企业信息认领时照填）</h3>
        <span className="grow" />
        <button className="btn ghost" onClick={() => setOpen(!open)}>{open ? '收起' : '展开'}</button>
      </div>
      <div className="small muted">
        要认领或新建的条目 {k.targets.length} 个{fix.length > 0 && <>，<b style={{ color: 'var(--bad)' }}>{fix.length} 个已登记条目写法不一致需纠错</b></>}。各平台的名称、地址、电话、营业时间保持同一写法，AI 才能把这些来源对上同一家。
      </div>
      {open && (
        <>
          <h4 style={{ margin: '12px 0 4px' }}>标准写法（只取资料原文）</h4>
          <Row k="名称" v={n.name} />
          <Row k="地址" v={n.address} />
          {n.landmark && <Row k="位置说明" v={n.landmark} />}
          {n.address_variants.length > 0 && <div className="small muted">资料里还有其它写法：{n.address_variants.join('；')}（以上面为准）</div>}
          {n.phones.length === 0 ? <Row k="电话" v={null} /> : n.phones.map((p, i) => <Row key={p.number} k={i === 0 ? '主电话' : p.label} v={`${p.number}${p.wechat_same ? '（微信同号）' : ''}${i === 0 ? `　${p.label}` : ''}`} />)}
          {n.email && <Row k="邮箱" v={n.email} />}
          <Row k="官网" v={n.website} />
          <Row k="营业时间" v={[n.hours.standard, ...n.hours.notes].filter(Boolean).join('；') || null} />

          <h4 style={{ margin: '12px 0 4px' }}>条目文案（模型写、系统核对：无价格/联系方式/绝对化/无据数字）</h4>
          {!k.copy && <div className="small muted">还没有生成。</div>}
          {k.copy && (
            <>
              {k.copy_stale && <div className="banner info small">资料有变化，建议重新生成。</div>}
              {!k.copy.check.ok && <div className="banner small">核对未通过：{k.copy.check.issues.join('；')}（请修改后再用）</div>}
              <Row k="一句话简介" v={k.copy.short_intro} />
              <Row k="条目简介" v={k.copy.intro} />
              <Row k="类目词" v={k.copy.category_keywords.join('、')} />
              <Row k="服务项目" v={k.copy.services.join('、')} />
              <Row k="搜索词" v={k.copy.search_terms.join('、')} />
              {k.copy.check.removed_unsupported.length > 0 && <div className="small muted">已删除资料不支持的句子：{k.copy.check.removed_unsupported.join(' / ')}</div>}
            </>
          )}
          <button className="btn" style={{ marginTop: 6 }} disabled={k.job?.status === 'running'} onClick={async () => { await post(`/subjects/${subjectId}/listing-kit/copy`); load() }}>{k.job?.status === 'running' ? '生成中…' : k.copy ? '重新生成文案' : '生成条目文案'}</button>
          {(k.job?.status === 'failed' || k.job?.status === 'interrupted') && <span className="small" style={{ color: 'var(--bad)' }}>　生成失败：{k.job.error}</span>}

          {k.images.length > 0 && (
            <>
              <h4 style={{ margin: '12px 0 4px' }}>建议上传的实拍图（素材库，已排除二维码/联系方式图）</h4>
              <div style={{ display: 'flex', gap: 8, flexWrap: 'wrap' }}>
                {k.images.map((im) => <MediaImage key={im.id} id={im.id} open alt={im.caption} style={{ height: 72, borderRadius: 4, border: '1px solid #e5e7eb' }} />)}
              </div>
            </>
          )}

          <h4 style={{ margin: '12px 0 4px' }}>要认领 / 新建的条目（按平台来源画像缺口排序）</h4>
          <table>
            <thead><tr><th>平台</th><th>状态</th><th>哪些 AI 常引用</th><th>填写要点</th></tr></thead>
            <tbody>{k.targets.map((t) => <tr key={t.channel}><td>{t.name}</td><td>{ST[t.status] ?? t.status}</td><td>{t.used_by.join('、') || '—'}</td><td className="small">{t.tips}</td></tr>)}</tbody>
          </table>
          {k.registered.length > 0 && (
            <>
              <h4 style={{ margin: '12px 0 4px' }}>已登记条目与标准写法比对</h4>
              <table>
                <thead><tr><th>平台</th>{Object.keys(FIELD).map((f) => <th key={f}>{FIELD[f]}</th>)}</tr></thead>
                <tbody>{k.registered.map((r) => <tr key={r.channel}><td>{r.url ? <a href={r.url} target="_blank" rel="noreferrer">{r.name}</a> : r.name}</td>{Object.keys(FIELD).map((f) => <td key={f} style={{ color: r.diff[f] === 'mismatch' ? 'var(--bad)' : undefined }}>{r.diff[f] === 'consistent' ? '一致' : r.diff[f] === 'mismatch' ? '需纠错' : '未知'}</td>)}</tr>)}</tbody>
              </table>
            </>
          )}
          <p className="small muted">{k.note}</p>
        </>
      )}
    </div>
  )
}
