import { useCallback, useEffect, useRef, useState } from 'react'
import './styles.css'
import { api, post, type Subject } from './api'
import Overview from './pages/Overview'
import KnowledgePage from './pages/Knowledge'
import QueriesPage from './pages/Queries'
import Runs from './pages/Runs'
import Tasks from './pages/Tasks'
import Site from './pages/Site'
import Channels from './pages/Channels'
import PlanPage from './pages/Plan'
import Actions from './pages/Actions'
import Content from './pages/Content'
import Schedules from './pages/Schedules'

const NAV: [string, string][] = [['overview', '总览'], ['knowledge', '业务资料'], ['queries', '推荐问题'], ['runs', '监测与证据'], ['site', '站点诊断'], ['channels', '渠道（地图/点评/电商）'], ['plan', '发布计划（闭环）'], ['actions', '优化行动'], ['content', '内容与发布'], ['tasks', '任务与接管']]
const EMPTY_NEW = { business_type: '', name: '', website: '', region: '' }

const currentPage = () => NAV.find(([key]) => key === location.hash.slice(1))?.[0] ?? 'overview'

export default function App() {
  const [needToken, setNeedToken] = useState(false)
  const [tokenIn, setTokenIn] = useState('')
  const [invalidToken, setInvalidToken] = useState(false)
  useEffect(() => { const f = () => setNeedToken(true); window.addEventListener('geo-auth', f); return () => window.removeEventListener('geo-auth', f) }, [])
  const [subjects, setSubjects] = useState<Subject[]>([])
  const [sid, setSid] = useState('')
  const [page, setPage] = useState(currentPage)
  const [loaded, setLoaded] = useState(false)
  const revision = useRef(0)
  useEffect(() => {
    const back = () => setPage(currentPage())
    window.addEventListener('hashchange', back)
    return () => window.removeEventListener('hashchange', back)
  }, [])
  const [err, setErr] = useState('')
  const [createOpen, setCreateOpen] = useState(false)
  const [newSub, setNewSub] = useState({ ...EMPTY_NEW })
  const [createErr, setCreateErr] = useState('')
  const [creating, setCreating] = useState(false)
  const go = (p: string) => { setPage(p); location.hash = p }
  const loadSubjects = useCallback(async () => {
    const id = ++revision.current
    try {
      const data = await api<Subject[]>('/subjects')
      if (revision.current !== id) return
      setSubjects(data)
      setSid(cur => data.some(x => x.id === cur) ? cur : data[0]?.id ?? '')
      setLoaded(true)
      setErr('')
    } catch (e) {
      if (revision.current === id) setErr(String(e))
    }
  }, [])
  useEffect(() => {
    let timer: number
    let stopped = false
    const poll = async () => {
      await loadSubjects()
      if (!stopped) timer = window.setTimeout(poll, 8000)
    }
    timer = window.setTimeout(poll, 0)
    return () => { stopped = true; clearTimeout(timer) }
  }, [loadSubjects])
  const subject = subjects.find((s) => s.id === sid)
  const create = async () => {
    if (!newSub.name.trim()) { setCreateErr('对象名称不能为空'); return }
    setCreating(true); setCreateErr('')
    try {
      const s = await post<Subject>('/subjects', {
        name: newSub.name.trim(),
        website: newSub.website.trim() || null,
        region: newSub.region.trim() || null,
        business_type: newSub.business_type || null,
      })
      setCreateOpen(false); setNewSub({ ...EMPTY_NEW })
      revision.current++
      setSubjects(list => [...list.filter(x => x.id !== s.id), s])
      setSid(s.id)
      setLoaded(true)
      setErr('')
    } catch (e: any) {
      setCreateErr(String(e?.message ?? e))
    } finally {
      setCreating(false)
    }
  }
  return (
    <div className="app">
      {needToken && (
        <div style={{ position: 'fixed', inset: 0, background: 'rgba(15,23,42,.6)', zIndex: 10, display: 'grid', placeItems: 'center' }}>
          <div className="card dialog" role="dialog" aria-modal="true" aria-label="需要访问令牌" style={{ width: 360 }}>
            <h3>需要访问令牌</h3>
            <p className="small muted">服务启用了访问令牌（GEO_API_TOKEN）。请向管理员获取后输入，仅保存在本浏览器。</p>
            {invalidToken && <p role="alert">请检查令牌格式。</p>}
            {localStorage.getItem('geo_public_token') && <p role="alert">令牌无效或已过期，请重新输入。</p>}
            <input aria-label="访问令牌" type="password" style={{ width: '100%' }} value={tokenIn} onChange={(e) => setTokenIn(e.target.value)} />
            <div style={{ marginTop: 10 }}><button className="btn" onClick={() => { if (!/^[!-~]+$/.test(tokenIn.trim())) return setInvalidToken(true); localStorage.setItem('geo_public_token', tokenIn.trim()); location.reload() }}>确定</button></div>
          </div>
        </div>
      )}
      {createOpen && (
        <div style={{ position: 'fixed', inset: 0, background: 'rgba(15,23,42,.6)', zIndex: 10, display: 'grid', placeItems: 'center' }}>
          <div className="card dialog" role="dialog" aria-modal="true" aria-label="新建推广对象" style={{ width: 420 }}>
            <h3>新建推广对象</h3>
            <p className="small muted" style={{ marginTop: 0 }}>企业、门店、产品、服务等。没有官网的本地门店可以留空官网，之后用「员工补充 / 修正」录入事实。</p>
            <div className="kv" style={{ flexDirection: 'column', alignItems: 'stretch', gap: 8 }}>
              <input maxLength={128} aria-label="对象名称" placeholder="名称（必填）" value={newSub.name} onChange={(e) => setNewSub({ ...newSub, name: e.target.value })} />
              <input maxLength={256} aria-label="官网地址" placeholder="官网地址（可留空）https://..." value={newSub.website} onChange={(e) => setNewSub({ ...newSub, website: e.target.value })} />
              <input maxLength={64} aria-label="地区" placeholder="地区（可留空），例如：北京" value={newSub.region} onChange={(e) => setNewSub({ ...newSub, region: e.target.value })} />
              <select value={newSub.business_type} onChange={(e) => setNewSub({ ...newSub, business_type: e.target.value })}>
                <option value="">对象类型：按名称猜测（可稍后在“渠道”页改）</option><option value="local_consumer">本地消费（门店、咖啡馆、录音棚…）</option><option value="b2b_service">企业服务</option><option value="online_retail">线上零售</option>
              </select>
            </div>
            {createErr && <div className="banner" style={{ marginTop: 10 }}>{createErr}</div>}
            <div style={{ marginTop: 14, display: 'flex', gap: 8 }}>
              <button className="btn" disabled={creating} onClick={create}>{creating ? '创建中…' : '创建'}</button>
              <button className="btn ghost" disabled={creating} onClick={() => { setCreateOpen(false); setCreateErr(''); setNewSub({ ...EMPTY_NEW }) }}>取消</button>
            </div>
          </div>
        </div>
      )}
      <aside className="side">
        <h1>GEO 增长平台</h1>
        <div className="sub">GEO + SEO Agent</div>
        <nav className="nav">{NAV.map(([k, v]) => <button key={k} aria-current={page === k ? 'page' : undefined} className={page === k ? 'on' : ''} onClick={() => go(k)}>{v}</button>)}</nav>
      </aside>
      <main className="main">
        <div className="top">
          <h2>{NAV.find(([k]) => k === page)?.[1]}</h2>
          <span className="grow" />
          {subjects.length > 0 && <><span className="muted small">推广对象</span><select aria-label="当前推广对象" value={sid} onChange={(e) => setSid(e.target.value)}>{subjects.map((s) => <option key={s.id} value={s.id}>{s.name}</option>)}</select></>}
          <button className="btn ghost" onClick={() => setCreateOpen(true)}>+ 新建推广对象</button>
        </div>
        {err && <div className="banner">后端暂不可用：{err}</div>}
        {page === 'tasks' && <Tasks />}
        {!loaded && !err && <div role="status" className="banner info">正在加载推广对象…</div>}
        {loaded && page !== 'tasks' && !subject && !err && <div className="banner info">还没有推广对象。点右上角「+ 新建推广对象」创建，官网和地区选填。</div>}
        {subject && page === 'overview' && <Overview key={subject.id} subject={subject} go={go} />}
        {subject && page === 'knowledge' && <KnowledgePage key={subject.id} subject={subject} />}
        {subject && page === 'queries' && <QueriesPage key={subject.id} subject={subject} />}
        {subject && page === 'runs' && <Runs key={subject.id} subject={subject} />}
        {subject && page === 'site' && <Site key={subject.id} subject={subject} />}
        {subject && page === 'channels' && <Channels key={subject.id} subject={subject} />}
        {subject && page === 'plan' && <PlanPage key={subject.id} subject={subject} />}
        {subject && page === 'actions' && <Actions key={subject.id} subject={subject} onGo={go} />}
        {subject && page === 'content' && <Content key={subject.id} subject={subject} />}
        {subject && page === 'tasks' && <Schedules key={subject.id} subject={subject} />}
      </main>
    </div>
  )
}
