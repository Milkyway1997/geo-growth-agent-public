import { useCallback, useEffect, useState } from 'react'
import { api, post, waitJob, fmtDateTime, type AuditResp, type Subject } from '../api'

const SEV: Record<string, string> = { high: 'bad', medium: '', low: 'no' }
const SEVN: Record<string, string> = { high: '高', medium: '中', low: '低' }

export default function Site({ subject }: { subject: Subject }) {
  const [a, setA] = useState<AuditResp | null>(null)
  const [jobErr, setJobErr] = useState('')
  const load = useCallback(() => api<AuditResp>(`/subjects/${subject.id}/audit`).then(setA), [subject.id])
  useEffect(() => { load(); const t = setInterval(load, 4000); return () => clearInterval(t) }, [load])
  const running = a?.job?.status === 'running'
  const au = a?.audit
  return (
    <>
      <div className="card">
        <div className="top" style={{ marginBottom: 0 }}>
          <div><b>{au ? au.root : (subject.website || '（未填写官网地址）')}</b>{au && <span className="muted small">　最近检查 {fmtDateTime(au.created_at)} · 读取 {au.pages.length} 个页面 · sitemap {au.sitemap_urls} 个 URL</span>}</div>
          <span className="grow" />
          <button className="btn" disabled={running || !subject.website} title={!subject.website ? '当前对象未登记官网，无法检查站点' : ''} onClick={async () => { setJobErr(''); try { const r = await post<{ job?: string }>(`/subjects/${subject.id}/audit`); if (r?.job) { const j = await waitJob(r.job); if (j.status === 'failed') setJobErr(`检查失败：${j.error ?? '未知原因'}`) } } catch (e: any) { setJobErr(`检查失败：${e?.message ?? e}`) } load() }}>{running ? '检查中…' : au ? '重新检查' : '开始检查官网'}</button>
        </div>
        <p className="small muted" style={{ marginBottom: 0 }}>只读检查（HTTP + HTML 解析），不修改网站。是否“正常”按页面设计意图判断：重定向、noindex 若是有意设置不会被当成错误。检查通过不代表已被搜索引擎收录或被 AI 引用。</p>
        {(a?.job?.error || jobErr) && <div className="banner">{jobErr || `检查失败：${a?.job?.error}`}</div>}
      </div>
      {au && (<>
        <div className="card">
          <h3>发现的问题（{au.findings.length}）</h3>
          {au.findings.length === 0 && <span className="muted">未发现需要处理的问题。</span>}
          {au.findings.map((f, i) => (
            <div key={i} style={{ padding: '10px 0', borderTop: i ? '1px solid var(--line)' : 'none' }}>
              <span className={`tag ${SEV[f.severity]}`}>{SEVN[f.severity]}</span><b>{f.observed}</b>
              <div className="small muted">{f.url}</div>
              <div className="small">{f.why}{f.fix_hint && <> · 建议：{f.fix_hint}</>}</div>
            </div>
          ))}
        </div>
        <div className="card" style={{ padding: 0 }}>
          <table>
            <thead><tr><th>页面</th><th style={{ width: 60 }}>状态</th><th style={{ width: 70 }}>中文字数</th><th style={{ width: 150 }}>结构化数据</th></tr></thead>
            <tbody>{au.pages.filter((p) => p.status === 200).map((p) => (
              <tr key={p.url}><td>{p.title ?? '（无标题）'}<div className="small muted">{p.final_url.replace(/^https?:\/\//, '')}{p.redirects.length > 0 && ' · 经重定向'}</div></td><td>{p.status}</td><td>{p.word_count_zh}</td><td className="small">{p.jsonld_types.join('、') || '—'}</td></tr>
            ))}</tbody>
          </table>
        </div>
      </>)}
    </>
  )
}
