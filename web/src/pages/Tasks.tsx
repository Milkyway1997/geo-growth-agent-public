import { useCallback, useEffect, useRef, useState } from 'react'
import { api, post } from '../api'

type Step = { seq: number; kind: string; summary: string | null; tool: string | null; status: string | null }
type Task = { id: string; goal: string; status: string; status_reason: string | null; result: unknown; steps?: Step[] }
const LOGIN_PROFILES = [
  { name: '千问', profile: 'qwen', url: 'https://www.qianwen.com/' },
  { name: 'DeepSeek', profile: 'deepseek', url: 'https://chat.deepseek.com/' },
  { name: '豆包', profile: 'doubao', url: 'https://www.doubao.com/chat/' },
]
type Session = { worker_enabled: boolean; active: boolean; control_owner: 'agent' | 'human' | null; profile: string | null }

export default function Tasks() {
  const [goal, setGoal] = useState('')
  const [tasks, setTasks] = useState<Task[]>([])
  const [sel, setSel] = useState<Task | null>(null)
  const [session, setSession] = useState<Session | null>(null)
  const owner = session?.control_owner
  const [err, setErr] = useState('')
  const [login, setLogin] = useState(LOGIN_PROFILES[0])
  const [notice, setNotice] = useState('')
  const [pending, setPending] = useState(false)
  const latest = useRef(0)
  const [frame, setFrame] = useState('')
  const img = useRef<HTMLImageElement>(null)
  const selectedId = sel?.id
  const refresh = useCallback(async () => {
    const id = ++latest.current
    try {
      const [list, current, details] = await Promise.all([
        api<Task[]>('/tasks'),
        api<Session>('/session'),
        selectedId ? api<Task>('/tasks/' + selectedId) : null,
      ])
      if (id !== latest.current) return
      setTasks(list)
      setSession(current)
      if (current.control_owner !== 'human') setFrame('')
      if (details) setSel(prev => prev?.id === selectedId ? details : prev)
      setErr('')
    } catch {
      if (id !== latest.current) return
      setSession(null)
      setFrame('')
      setErr('无法加载任务或接管状态，请检查服务。')
    }
  }, [selectedId])
  useEffect(() => {
    let timer: number
    let stopped = false
    const poll = async () => {
      await refresh()
      if (!stopped) timer = window.setTimeout(poll, 2000)
    }
    timer = window.setTimeout(poll, 0)
    return () => { stopped = true; clearTimeout(timer) }
  }, [refresh])
  useEffect(() => {
    if (owner !== 'human') return
    let stopped = false
    let timer: number
    const update = async () => {
      try {
        const { jpeg_b64 } = await api('/session/frame')
        if (!stopped) setFrame(jpeg_b64)
      } catch {
        if (!stopped) { setFrame(''); setErr('未收到接管画面，请核对控制权。') }
      }
      if (!stopped) timer = window.setTimeout(update, 700)
    }
    void update()
    return () => { stopped = true; clearTimeout(timer) }
  }, [owner])
  const action = async (path: string, body?: unknown) => {
    setPending(true)
    setNotice('')
    try {
      const r = await post(path, body)
      if (path === '/session/open') setNotice(r.tabs?.[0]?.error ? '无法打开登录窗口，请核对当前环境。' : '已请求打开 ' + login.name + ' 独立窗口。请在本机窗口完成登录。')
      if (path === '/tasks') setGoal('')
      if (path === '/session/return') setFrame('')
      await refresh()
    } catch (e) { setNotice(String(e)) } finally { setPending(false) }
  }
  const input = (body: unknown) => post('/session/input', body).catch(() => setNotice('输入未送达，请核对当前页面和控制权。'))
  const click = (e: React.MouseEvent<HTMLImageElement>) => {
    const r = e.currentTarget.getBoundingClientRect()
    input({ type: 'click', x: ((e.clientX - r.left) / r.width) * 1280, y: ((e.clientY - r.top) / r.height) * 800 })
  }
  const key = (e: React.KeyboardEvent) => { e.preventDefault(); input(e.key.length === 1 ? { type: 'type', text: e.key } : { type: 'key', key: e.key }) }
  return (
    <>
      {err && <div role="alert" className="banner">{err}</div>}
      {notice && <div role="status" className="banner info">{notice}</div>}
      {session && !session.worker_enabled && <div className="banner info">Worker 未启动，通用任务和接管暂不可用。</div>}
      <div className="card">
        <h3>通用 Agent 任务</h3>
        <textarea value={goal} onChange={(e) => setGoal(e.target.value)} rows={2} style={{ width: '100%' }} placeholder="用自然语言描述目标，例如：打开某网页读取信息。遇到验证码/登录会转为“等待人工接管”。" />
        <button className="btn" style={{ marginTop: 8 }} disabled={!session?.worker_enabled || !goal.trim() || pending} onClick={() => action('/tasks', { goal })}>执行</button>
      </div>
      <div className="task-details" style={{ display: 'flex', gap: 14 }}>
        <div className="card" style={{ flex: 1, padding: 0, maxHeight: 520, overflow: 'auto' }}>
          {tasks.map((t) => <div key={t.id} onClick={() => setSel(t)} style={{ padding: '10px 14px', cursor: 'pointer', borderBottom: '1px solid var(--line)', background: sel?.id === t.id ? '#eef2ff' : undefined }}><span className={`tag ${t.status === 'succeeded' ? 'ok' : t.status === 'failed' ? 'bad' : ''}`}>{t.status}</span>{t.goal.slice(0, 40)}</div>)}
        </div>
        <div className="card" style={{ flex: 2 }}>
          {!sel && <span className="muted">选择任务查看步骤与结果</span>}
          {sel && (<>
            <div>状态 <b>{sel.status}</b> <span className="muted">{sel.status_reason}</span></div>
            <div style={{ margin: '8px 0' }}>
              <button className="btn ghost" disabled={pending} onClick={() => action(`/tasks/${sel.id}/pause`)}>暂停</button>{' '}
              <button className="btn ghost" disabled={pending} onClick={() => action(`/tasks/${sel.id}/resume`)}>恢复</button>{' '}
              <button className="btn ghost" disabled={pending} onClick={() => action(`/tasks/${sel.id}/cancel`)}>取消</button>
            </div>
            <ol className="small">{sel.steps?.map((s, i) => <li key={`${s.seq}-${i}`}>{s.kind} {s.tool} {s.status} {s.summary}</li>)}</ol>
            {sel.result ? <pre className="ans">{JSON.stringify(sel.result, null, 2)}</pre> : null}
          </>)}
        </div>
      </div>
      <div className="card">
        <h3>浏览器接管</h3>
        {session?.worker_enabled && <div className="kv">
          <span>{session.profile} · {owner === 'human' ? '人工接管中' : session.active ? 'Agent 控制' : '未启动浏览器'}</span>
          <button className="btn" disabled={pending} onClick={() => action(owner === 'human' ? '/session/return' : '/session/takeover')}>
            {owner === 'human' ? '归还' : '接管'}
          </button>
          <span className="muted small">接管画面属于当前任务窗口，登录请使用对应平台的独立窗口。</span>
        </div>}
        <div className="kv">
          <select aria-label="平台登录窗口" value={login.profile} onChange={e => setLogin(LOGIN_PROFILES[e.target.selectedIndex])}>
            {LOGIN_PROFILES.map(x => <option key={x.profile} value={x.profile}>{x.name}</option>)}
          </select>
          <button className="btn ghost" disabled={!session || pending || owner === 'human'} onClick={() => action('/session/open', { profile: login.profile, urls: [login.url] })}>打开登录窗口</button>
        </div>
        {owner === 'human' && frame && <img ref={img} tabIndex={0} onClick={click} onKeyDown={key} src={`data:image/jpeg;base64,${frame}`} style={{ width: '100%', marginTop: 10, border: '2px solid var(--bad)', outline: 'none' }} />}
      </div>
    </>
  )
}
