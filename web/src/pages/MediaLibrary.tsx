import { MediaImage } from '../MediaImage'
import { useCallback, useEffect, useState } from 'react'
import { api, post, type Media, type Subject } from '../api'

const USE: Record<string, string> = { cover: '封面', space: '空间/门店', equipment: '设备', process: '流程/施工', people: '人员', product: '产品', logo: '标识', other: '其他' }
const SRC: Record<string, string> = { official_site: '官网', owner_upload: '上传', import: '导入' }

/** 素材库：图文内容只用这里的真实图片（官网自有图片、负责人上传）。系统不生成“实拍”。 */
export default function MediaLibrary({ subject }: { subject: Subject }) {
  const [items, setItems] = useState<Media[]>([])
  const [open, setOpen] = useState(false)
  const [msg, setMsg] = useState('')
  const [showHidden, setShowHidden] = useState(false)
  const load = useCallback(() => api<Media[]>(`/subjects/${subject.id}/media`).then(setItems).catch(() => {}), [subject.id])
  useEffect(() => { load() }, [load])
  const active = items.filter((m) => m.status === 'active' && m.use !== 'logo')
  const hidden = items.filter((m) => m.status !== 'active')
  // 不用的素材默认不显示（回归场景 M：含电话的微信二维码仍出现在网格里）；展开时只显示缩略说明、不显示图片本身
  const shown = showHidden ? items : items.filter((m) => m.status === 'active')
  const CONTACT = /1[3-9]\d{9}|0\d{2,3}[- ]?\d{7,8}|微信|二维码|电话|wx|vx/i
  const patch = async (id: string, body: Partial<Media>) => { await api(`/media/${id}`, { method: 'PATCH', body: JSON.stringify(body) }); load() }
  const upload = async (files: FileList | null) => {
    if (!files) return
    for (const f of Array.from(files)) {
      if (f.size > 12_000_000) { setMsg('图片超过 12 MB，请压缩后再上传。'); continue }
      try {
        const b64 = await new Promise<string>((res, reject) => {
          const reader = new FileReader()
          reader.onload = () => res(String(reader.result))
          reader.onerror = reader.onabort = () => reject(new Error('本地图片读取失败'))
          reader.readAsDataURL(f)
        })
        const caption = window.prompt('「' + f.name + '」图里是什么？（一句话，起草时据此选图）', f.name.replace(/\.[^.]+$/, ''))
        if (caption === null) { setMsg('已取消上传。'); continue }
        await post('/subjects/' + subject.id + '/media', { filename: f.name, data_b64: b64, caption })
        setMsg('已上传 ' + f.name)
      } catch (e) { setMsg(String(e).replace(/^Error: \d+ /, '')) }
    }
    load()
  }
  return (
    <div className="card">
      <div className="top" style={{ marginBottom: open ? 8 : 0 }}>
        <b>素材库</b>
        <span className="small muted grow">可用真实图片 {active.length} 张（图文渠道至少需要 1–2 张，无图不发）。只收真实素材：官网自有图片、负责人上传。</span>
        {subject.website && <button className="btn ghost" onClick={async () => { setMsg('正在从官网收图（只读）…'); try { const r = await post(`/subjects/${subject.id}/media/collect-site`); setMsg(`官网收图：${JSON.stringify(r)}`) } catch (e) { setMsg(String(e)) } load() }}>从官网收图</button>}
        <label className="btn ghost">上传图片<input type="file" accept="image/*" multiple style={{ display: 'none' }} onChange={async e => { const input = e.currentTarget; await upload(input.files); input.value = '' }} /></label>
        <button className="btn ghost" onClick={() => setOpen(!open)}>{open ? '收起' : '查看'}</button>
        {open && hidden.length > 0 && <label className="small muted"><input type="checkbox" checked={showHidden} onChange={(e) => setShowHidden(e.target.checked)} /> 显示不用的 {hidden.length} 张</label>}
      </div>
      {msg && <div className="banner info small">{msg}</div>}
      {open && (
        <div style={{ display: 'grid', gridTemplateColumns: 'repeat(auto-fill, minmax(180px, 1fr))', gap: 10 }}>
          {shown.map((m) => {
            const masked = m.status !== 'active' && CONTACT.test(m.caption || '')
            return (
            <div key={m.id} style={{ border: '1px solid var(--line)', borderRadius: 8, padding: 6, opacity: m.status === 'active' ? 1 : 0.45 }}>
              {masked ? <div className="small muted" style={{ height: 110, display: 'flex', alignItems: 'center', justifyContent: 'center', background: 'var(--line)', borderRadius: 6 }}>含联系方式，已隐藏预览</div>
                : <MediaImage id={m.id} alt={m.caption} style={{ width: '100%', height: 110, objectFit: 'cover', borderRadius: 6 }} />}
              <div className="small" title={masked ? '' : m.caption} style={{ height: 34, overflow: 'hidden' }}>{masked ? '（说明含联系方式，不显示）' : m.caption || '（无说明）'}</div>
              <div className="small muted">
                <select value={m.use} onChange={(e) => patch(m.id, { use: e.target.value })}>{Object.entries(USE).map(([k, v]) => <option key={k} value={k}>{v}</option>)}</select>
                {' '}{SRC[m.source] ?? m.source}{' '}
                <button className="btn ghost" onClick={() => { const c = window.prompt('图里是什么？', m.caption); if (c != null) patch(m.id, { caption: c }) }}>改说明</button>
                <button className="btn ghost" disabled={masked} title={masked ? '含联系方式的图片不能用于发布内容' : ''} onClick={() => patch(m.id, { status: m.status === 'active' ? 'hidden' : 'active' })}>{m.status === 'active' ? '不用' : '启用'}</button>
              </div>
            </div>
            )
          })}
        </div>
      )}
    </div>
  )
}
