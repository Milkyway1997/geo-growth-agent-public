import { useCallback, useEffect, useState } from 'react'
import { api, post, waitJob, CAT, type Knowledge, type Subject } from '../api'

export default function KnowledgePage({ subject }: { subject: Subject }) {
  const [items, setItems] = useState<Knowledge[]>([])
  const [cat, setCat] = useState('')
  const [busy, setBusy] = useState(false)
  const [err, setErr] = useState('')
  const [supersedes, setSupersedes] = useState('')
  const [saving, setSaving] = useState(false)
  const [saved, setSaved] = useState('')
  const [form, setForm] = useState({ category: 'other', title: '', content: '' })
  const load = useCallback(() => api<Knowledge[]>(`/subjects/${subject.id}/knowledge`).then(setItems).catch(() => setErr('资料加载失败，请重试。')), [subject.id])
  useEffect(() => { load() }, [load])
  const cats = Array.from(new Set(items.map((i) => i.category)))
  const shown = items.filter((i) => !cat || i.category === cat)
  const noWebsite = !subject.website
  const cancel = () => {
    setForm({ category: 'other', title: '', content: '' })
    setSupersedes('')
  }
  const save = async () => {
    setSaving(true)
    setSaved('')
    setErr('')
    try {
      await post('/subjects/' + subject.id + '/knowledge', { ...form, supersedes: supersedes || undefined })
      setSaved(supersedes ? '修正已保存，原版本保留在历史记录中。' : '已添加业务资料。')
      setCat('')
      cancel()
      await load()
    } catch (e) {
      setErr('资料未保存，请检查后重试。' + String(e))
      await load()
    } finally { setSaving(false) }
  }
  const ingest = async () => {
    setBusy(true); setErr('')
    try {
      const r = await post<{ job?: string }>(`/subjects/${subject.id}/ingest`)
      if (r?.job) {
        const j = await waitJob(r.job)
        if (j.status === 'failed') setErr(`读取官网失败：${j.error ?? '未知原因'}`)
      }
    } catch (e: any) {
      setErr(`读取官网失败：${e?.message ?? e}`)
    } finally {
      await load(); setBusy(false)
    }
  }
  return (
    <>
      <div className="card">
        <div className="top" style={{ marginBottom: 0 }}>
          <select value={cat} onChange={(e) => setCat(e.target.value)}>
            <option value="">全部类别（{items.length}）</option>
            {cats.map((c) => <option key={c} value={c}>{CAT[c] ?? c}（{items.filter((i) => i.category === c).length}）</option>)}
          </select>
          <span className="grow muted small">官网读取的事实带来源网址和原文片段；员工补充/修正的事实标注来源类型；资料里查不到的就是“未知”，不会被补全。</span>
          <button className="btn" disabled={busy || noWebsite} title={noWebsite ? '该对象没有官网地址，可用下方手工录入' : ''} onClick={ingest}>{busy ? '重新读取中…' : '重新读取官网'}</button>
        </div>
      </div>
      {noWebsite && <div className="banner info">该对象没有官网地址：官网读取不可用，可用下方「员工补充 / 修正」手工录入事实（来源记为员工导入）。</div>}
      {err && <div className="banner">{err}</div>}
      <div className="card">
        <h3>{supersedes ? '修正资料' : '员工补充'}</h3>
        {saved && <div role="status" className="small">{saved}</div>}
        <div className="kv">
          <select disabled={saving} value={form.category} onChange={(e) => setForm({ ...form, category: e.target.value })}>{Object.entries(CAT).map(([k, v]) => <option key={k} value={k}>{v}</option>)}</select>
          <input maxLength={200} disabled={saving} placeholder="标题" value={form.title} onChange={(e) => setForm({ ...form, title: e.target.value })} />
          <textarea disabled={saving} rows={2} style={{ flex: 1, minWidth: 230 }} placeholder="内容（员工输入，来源记为员工导入）" value={form.content} onChange={(e) => setForm({ ...form, content: e.target.value })} />
          <button className="btn" disabled={saving || !form.title.trim() || !form.content.trim()} onClick={save}>
            {saving ? '保存中…' : supersedes ? '保存修正' : '添加'}
          </button>
          {supersedes && <button className="btn ghost" disabled={saving} onClick={cancel}>取消修正</button>}
        </div>
      </div>
      <div className="card" style={{ padding: 0 }}>
        <table>
          <thead><tr><th style={{ width: 80 }}>类别</th><th style={{ width: 180 }}>标题</th><th>内容</th><th style={{ width: 240 }}>来源</th><th>操作</th></tr></thead>
          <tbody>
            {shown.map((k) => (
              <tr key={k.id}>
                <td><span className="tag">{CAT[k.category] ?? k.category}</span></td>
                <td>{k.title}</td>
                <td>{k.content}{k.quote && <div className="small muted">原文：“{k.quote}”</div>}</td>
                <td className="small">{k.source_type === 'website' ? <a href={k.source_ref ?? '#'} target="_blank" rel="noreferrer">{(k.source_ref ?? '').replace(/^https?:\/\//, '').slice(0, 40)}</a> : <span className="tag ok">{k.source_type === 'user_correction' ? '员工修正' : '员工导入'}</span>}</td>
                <td><button className="btn ghost" disabled={saving || !!supersedes || !!form.title || !!form.content} onClick={() => {
                  setSupersedes(k.id)
                  setSaved('')
                  setErr('')
                  setForm({ category: k.category, title: k.title, content: k.content })
                  document.querySelector<HTMLInputElement>('input[placeholder="标题"]')?.focus()
                }}>修正</button></td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>
    </>
  )
}
