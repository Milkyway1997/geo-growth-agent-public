import { surfaceNames } from '../surfaces'
import { MediaImage } from '../MediaImage'
import { useCallback, useEffect, useState } from 'react'
import { api, post, fmtDate, fmtDateTime, type ContentRow, type Subject } from '../api'

type ChanRow = { channel: string; name: string; category: string; answers: number; share: number | null; p_smoothed: number }
type FamRow = { family_id: string; label: string; intent_group: string; priority: number; prompts: string[]; known_n: number; mention_n: number; unknown_n: number; p_mention: number; runs: number; citation_checked_n: number; channels: { channel: string; answers: number; share: number }[] }
type Attr = { surface: string | null; reference_surface: string | null; surfaces: Record<string, number>; business_type: string; runs: string[]; answers_known: number; answers_unknown: number; answers_citation_checked: number; channels_overall: ChanRow[]; families: FamRow[]; note: string }
type PlanItem = { family_id: string; label: string; channel: string; account_missing: boolean; accounts: string[]; need: number; p_mention: number; known_n: number; fit: number; fit_evidence: [number, number]; effect_mean: number; effect_weight?: number; effect_basis: { uplift?: number; treated: [number, number]; control: [number, number] | string; learned: boolean }; control_family_id: string | null; action_id?: string }
type Plan = { id: string; week: string; version: string; items: PlanItem[]; controls: { family_id: string; label: string; paired_with: string }[]; basis: { subject_remaining?: number; subject_weekly_cap?: number; reference_surface?: string | null; account_missing: boolean; capacity: Record<string, number>; no_current_data?: string; unused_capacity?: { channels: Record<string, number>; candidates: number; as_controls: number; excluded: { not_publishable: number; no_data: number; in_control: number }; why: string } | null; channel_effect: Record<string, { expected_uplift: number; treated: number[]; control: number[] }>; held_controls: string[]; recently_published: string[]; competitor_channels?: { answers: number; used: boolean; share: Record<string, number> }; winnable?: Record<string, number> }; created_at: string }
type ComparisonGroup = { paired_known: number; improved: number; worsened: number; unknown_pairs: number }
type LoopRow = { learning_eligible: boolean; learning_exclusions: string[]; by_surface: Record<string, { treated: ComparisonGroup; control: ComparisonGroup; difference_in_changes: number | null }>; retest_id: string; kind: string; status: string; due_at: string | null; action: string | null; channel: string | null; url: string | null; treated_n: number; control_n: number; surfaces?: string[] | null; replicates?: number | null; baseline_contaminated?: boolean; baseline_status?: string | null; baseline_phase?: string | null; blocked?: string | null; waiting?: string | null; paired: null | { room_to_improve: number; improved: number; worsened: number; unknown_pairs: number; control_room: number; control_improved: number; horizon_days: number } }

const CH: Record<string, string> = { tiktok: 'TikTok', instagram: 'Instagram', x: 'X', weibo: '微博', douyin: '抖音图文', baijiahao: '百家号', xiaohongshu: '小红书', bilibili: 'B站专栏', wechat: '微信公众号', zhihu: '知乎', toutiao: '头条号', sohu: '搜狐号' }
const KIND: Record<string, string> = { immediate: '立即（链路验证）', d7: '7 天（主观察期）', d14: '14 天（持续性）', scheduled: '延后' }
const REASON: Record<string, string> = {
  not_primary_horizon: '非主观察期', post_publication_reference: '发布后才采集基线', incomplete_run: '采样尚未完成',
  non_live: '非实测', no_single_surface: '缺少唯一可比平台', no_known_pairs: '没有可判读的配对',
  overlap: '处理组和对照组重叠', no_matched_control: '无匹配对照组', unverified_publication: '未核实发布',
  baseline_cites_publication: '基线已出现本次链接', missing_timestamps: '缺少时间记录', baseline_after_publication: '基线晚于发布',
  outside_d7_window: '超出第 6 至 8 天窗口', inactive_evidence: '原始证据已失效', legacy_unreviewed: '历史结果待复核',
  subject_mismatch: '关联记录不属于当前对象',
  stale_prepub_baseline: '基线距发布超过七天', prepub_action_mismatch: '基线对应其他行动',
  prepub_content_mismatch: '基线未绑定本次内容版本和渠道', unconfirmed_submit_time: '缺少原始提交时间',
  daily_budget: '本日额度已用完，次日续采', check_usage: '请核对调用用量与账本',
  api_config_changed: '基线用的 API 测量配置已升级，新旧回答不能配对', baseline_requires_manual_or_unavailable: '基线只能真人采或平台不可用',
}
const RT_ST: Record<string, string> = { planned: '待复测', running: '采样中', done: '已完成' }
const BASE_PHASE: Record<string, string> = { pre_publication: '发布前基线', post_publication: '发布后参照（仅诊断）' }
function Comparison({ row }: { row: LoopRow }) {
  return <>
    {Object.entries(row.by_surface ?? {}).map(([key, comparison]) => (
      <div key={key} className="small">
        <b>{surfaceNames[key] ?? key}</b>　
        {(['treated', 'control'] as const).map(group => {
          const x = comparison[group]
          return <div key={group}>{group === 'treated' ? '处理组' : '对照组'}　配对 {x.paired_known} · 改善 {x.improved} · 变差 {x.worsened} · 未知 {x.unknown_pairs}</div>
        })}
        同期净变化差 {comparison.difference_in_changes == null ? '无法计算' : (comparison.difference_in_changes * 100).toFixed(1) + ' 个百分点'}
      </div>
    ))}
    {row.status === 'done' && <div className={row.learning_eligible ? 'tag ok' : 'small muted'}>
      {row.learning_eligible ? '纳入效果记忆' : '仅供诊断 · ' + (row.learning_exclusions ?? []).map(code => REASON[code] ?? code).join('、')}
    </div>}
  </>
}
const p = (v: number | null | undefined) => (v == null ? 'N/A' : `${Math.round(v * 100)}%`)
type Pkg = { ok: boolean; caption?: string | null; channel: string; title?: string; body?: string; tags?: string[]; issues: { type: string; value?: unknown; category?: string }[]; images?: { slot: string; marker: string | null; asset_id: string; caption: string }[] }
const ISSUE_CAT: Record<string, string> = { quality: '质量门槛（先重新起草原稿）', fact: '事实（改内容）', wording: '措辞/合规', format: '格式/配图' }
const ISSUE: Record<string, string> = { semantic_unavailable: '事实核对未完成，请核查原稿与资料后重试', english_caption_required: '请改用英文正文', ascii_only: 'X 请使用英文半角字符', tags_not_allowed: '请删除标签', title_length: '标题超长', body_length: '正文长度不符合平台要求', link_not_allowed: '含外链/二维码', absolute_claim: '绝对化用语', tags_missing: '缺话题标签', number_not_in_facts: '数字不在资料里', wrong_name: '名称写错', model_output_not_json: '模型输出格式错误，请重试', unsupported_claim: '有资料不支持的说法', source_meta_leak: '写作依据外露', foreign_entity: '出现别家机构名', price_mention: '写了具体价格', contact_info: '写了电话/微信/二维码', ai_self_statement: '正文出现“AI/人工智能生成”等自述（绝不允许）', images_missing: '配图不足', images_similar: '配图近似重复（需换一张不同场景图）', no_media_assets: '素材库没有图片（请上传或从官网收图）', promo_wording: '促销用语（特惠/折扣/会员等）', quality_gate_failed: '原稿未过可发布门槛（编辑审稿未通过或硬检查未过）', content_not_ready: '内容不是“可发布”状态（待修改/草稿），请先重新起草', plan_archived: '旧计划已归档，请在新计划下重新起草' }
type Account = { id: string; channel_key: string; handle: string; role: string; verified_entity: boolean; mode: string; status: string; weekly_cap: number; declaration_status: string; note: string | null }
const EMPTY_ACC = { channel_key: 'tiktok', handle: '', role: 'secondary', verified_entity: false, mode: 'semi', status: 'active', weekly_cap: 2, declaration_status: 'unknown', note: '' }
const DECL: Record<string, string> = { unknown: '未核实（守卫会拦）', required: '需要标注 AI', not_required: '不需要标注' }
const STATUS: Record<string, string> = { active: '可用', login_required: '登录失效', paused: '暂停' }
const MODE: Record<string, string> = { semi: '半自动（人在平台点发布）', browser: '浏览器（Agent 发布）', api: '开放接口' }

function Accounts({ subject }: { subject: Subject }) {
  const [rows, setRows] = useState<Account[]>([])
  const [f, setF] = useState({ ...EMPTY_ACC })
  const [msg, setMsg] = useState('')
  const load = useCallback(() => api<Account[]>(`/subjects/${subject.id}/channel-accounts`).then(setRows).catch(() => setRows([])), [subject.id])
  useEffect(() => { const t = setTimeout(load, 0); return () => clearTimeout(t) }, [load])
  const save = async () => {
    setMsg('')
    try {
      await api(`/subjects/${subject.id}/channel-accounts`, { method: 'PUT', body: JSON.stringify({ ...f, handle: f.handle.trim(), note: f.note || null }) })
      setMsg('已保存'); setF({ ...EMPTY_ACC }); load()
    } catch (e) { setMsg(`保存失败：${String(e).replace(/^Error: \d+ /, '')}`) }
  }
  return (
    <div className="card">
      <h3 style={{ marginTop: 0 }}>⓪ 内容渠道账号（副账号跑闭环）</h3>
      <p className="small muted">只填公开账号名，不填密码/手机号。系统只跟踪<b>副账号</b>发布；主账号登记后只用于去重，守卫会拒绝用主账号发布。“AI 标注要求”需真人在平台创作后台核实后再改，未核实时守卫会拦。“发布方式”选“浏览器”才允许 Agent 在该副账号的专用窗口里发布。预热期（前 14 天）每周 ≤2 篇。</p>
      {rows.length > 0 && <table><thead><tr><th>渠道</th><th>账号名</th><th>身份</th><th>状态</th><th>发布方式</th><th>每周上限</th><th>AI 标注要求</th><th /></tr></thead>
        <tbody>{rows.map((a) => <tr key={a.id}><td>{CH[a.channel_key] ?? a.channel_key}</td><td>{a.handle}</td><td>{a.role === 'main' ? <span className="tag no">主账号</span> : <span className="tag ok">副账号</span>}{a.verified_entity ? <span className="small muted"> 已认证</span> : null}</td><td>{STATUS[a.status] ?? a.status}</td><td className="small">{MODE[a.mode] ?? a.mode}</td><td>{a.weekly_cap}</td><td className="small">{DECL[a.declaration_status] ?? a.declaration_status}</td>
          <td><button className="btn ghost" onClick={() => setF({ channel_key: a.channel_key, handle: a.handle, role: a.role, verified_entity: a.verified_entity, mode: a.mode, status: a.status, weekly_cap: a.weekly_cap, declaration_status: a.declaration_status, note: a.note ?? '' })}>修改</button></td></tr>)}</tbody></table>}
      <div className="kv" style={{ flexWrap: 'wrap', gap: 6, marginTop: 8 }}>
        <select value={f.channel_key} onChange={(e) => setF({ ...f, channel_key: e.target.value })}>{Object.entries(CH).map(([k, v]) => <option key={k} value={k}>{v}</option>)}</select>
        <input placeholder="公开账号名" value={f.handle} onChange={(e) => setF({ ...f, handle: e.target.value })} />
        <select value={f.role} onChange={(e) => setF({ ...f, role: e.target.value })}><option value="secondary">副账号</option><option value="main">主账号（仅去重）</option></select>
        <select value={f.status} onChange={(e) => setF({ ...f, status: e.target.value })}>{Object.entries(STATUS).map(([k, v]) => <option key={k} value={k}>{v}</option>)}</select>
        <select value={f.mode} title="Agent 发布只用“浏览器”方式的副账号（负责人授权后再选）" onChange={(e) => setF({ ...f, mode: e.target.value })}>{Object.entries(MODE).map(([k, v]) => <option key={k} value={k}>{v}</option>)}</select>
        <select value={f.declaration_status} onChange={(e) => setF({ ...f, declaration_status: e.target.value })}>{Object.entries(DECL).map(([k, v]) => <option key={k} value={k}>{v}</option>)}</select>
        <label className="small">每周上限 <input type="number" min={0} max={14} style={{ width: 56 }} value={f.weekly_cap} onChange={(e) => setF({ ...f, weekly_cap: Number(e.target.value) })} /></label>
        <label className="small"><input type="checkbox" checked={f.verified_entity} onChange={(e) => setF({ ...f, verified_entity: e.target.checked })} /> 已企业认证</label>
        <button className="btn" disabled={!f.handle.trim()} onClick={save}>保存（同渠道同账号名即修改）</button>
      </div>
      {msg && <div className="banner info small" style={{ marginTop: 8 }}>{msg}</div>}
    </div>
  )
}

type AgentCh = { verified: boolean; editor_url: string; target: string | null; environment?: string; write_enabled: boolean; submit_enabled: boolean }
type Mismatch = { failed?: string[]; title_len?: [number, number]; body_len?: [number, number]; images?: [number, number] }
type AgentSt = { job: { status?: string; error?: string | null; result?: { status: string; reason?: string | null; url?: string } }; accounts: Pick<Account, "id" | "handle" | "mode" | "status">[]; previews: Record<string, { identity?: string; mode?: string; error?: string; material?: { title: string; text: string; tags: string[]; asset_ids: string[] } }>; operation: { id: string; status: string; phase: string; last: string | null; reason: string | null; draft_parts?: string[] | null; mismatch?: Mismatch | null } | null; publication: { id?: string; verification: string; url: string | null; remote_state?: string } | null }
const AGENT_ST: Record<string, string> = { done: '已发布并回读', draft_saved: '已存草稿（未提交）', paused: '已暂停，等真人处理', needs_verification: '已提交，待核对/回读未通过（不会重复提交）', failed: '失败', interrupted: '服务重启，任务中断，请重试', already_published: '该版本已发布过', abandoned: '已放弃（未提交）' }
const AGENT_WHY: Record<string, string> = { captcha_required: '窗口里出现了验证，请真人完成', login_required: '副账号未登录，请点“打开登录窗口”登录', human_verification: '平台要求本人短信验证码/原设备扫码：请在已打开的副账号窗口完成验证（不要关窗口），之后点“已处理，继续”只读核对', link_not_found: '没找到作品链接', readback_pending: '平台审核中/读不到页面，待核对', readback_failed: '回读内容对不上，待核对', readback_needs_verification: '回读未通过，待核对', existing_draft: '编辑器里已有上次留下的内容（系统不沿用、也不替你删）：请在副账号窗口清空或点平台的“放弃”，再点“已处理，继续”', editor_mismatch: '提交前核对：编辑器里的内容和图文包对不上，没有提交。请看窗口里哪一项不对，清空后重新发布', draft_save_unverified: '点了存草稿，但没看到平台的成功提示：请在平台草稿箱核对', confirmation_missing: '点了发布，没找到确认按钮：结果未知，请在平台核对，不会重复提交', declaration_unconfirmed: '没确认 AI 声明已勾选，不登记：请在平台核对作品的声明', receipt_changed: '执行中发布记录有变化，请刷新核对', abandoned_by_user: '这次尝试已放弃，可重新发布', title_failed: '填标题没成功（可能超出平台字数）', body_failed: '填正文没成功', images_failed: '上传图片没成功', tags_failed: '加标签没成功', ai_label_failed: 'AI 声明没勾上或勾选态核对不到，没有提交', cover_failed: '设置封面没成功', submit_button_not_found: '没找到发布按钮，没有提交，可重试', draft_button_not_found: '没找到存草稿按钮，可重试' }
const PART: Record<string, string> = { title: '标题', body: '正文', images: '图片', label: 'AI 声明', resume_prompt: '平台提示有未发布的草稿', error: '页面读取出错' }
const mismatchText = (m?: Mismatch | null) => m?.failed?.length ? `不一致：${m.failed.map((k) => { const n = k === 'title' ? m.title_len : k === 'body' ? m.body_len : k === 'images' ? m.images : undefined; return (PART[k] ?? k) + (n ? `（应 ${n[0]}，实际 ${n[1]}）` : '') }).join('、')}` : ''
const PHASE: Record<string, string> = { prepare: '准备', open: '打开后台', title: '填标题', body: '填正文', images: '上传图片', tags: '标签', ai_label: 'AI 声明', committing: '正在提交', committed: '已提交', cover: '设置封面' }

function AgentPublish({ cid, channel }: { cid: string; channel: string }) {
  const [ch, setCh] = useState<AgentCh | null | undefined>(undefined)
  const [st, setSt] = useState<AgentSt | null>(null)
  const [msg, setMsg] = useState('')
  const [baseWait, setBaseWait] = useState(false)
  const [selected, setSelected] = useState('')
  const [sending, setSending] = useState(false)
  const [confirmed, setConfirmed] = useState('')
  const accounts = st?.accounts ?? []
  const accountId = accounts.length === 1 ? accounts[0].id : (accounts.find(a => a.id === selected)?.id ?? '')
  const refresh = useCallback(async () => { const x = await api<AgentSt>(`/content/${cid}/agent-publish?channel_key=${channel}`); setConfirmed(''); setSt(x); return x }, [cid, channel])
  useEffect(() => { api<Record<string, AgentCh>>('/agent-publish/channels').then((m) => setCh(m[channel] ?? null)); const t = setTimeout(refresh, 0); return () => clearTimeout(t) }, [channel, refresh])
  if (ch === undefined) return null
  if (ch === null) return <span className="muted">该渠道还没有 Agent 发布技能：用图文包半自动发布，再在下方登记链接。</span>
  const running = sending || st?.job.status === 'running'
  const preview = st?.previews?.[accountId]
  const submitting = preview?.mode === 'submit'
  const material = preview?.material
  const review = async () => {
    setMsg('')
    setConfirmed('')
    setBaseWait(false)
    setSending(true)
    try {
      const next = await api<AgentSt>(`/content/${cid}/agent-publish?channel_key=${channel}&review_account=${accountId}`)
      setSt(next)
    } catch (e) { setMsg(String(e)) } finally { setSending(false) }
  }
  const start = async (skip = false) => {
    if (!accountId || !preview?.identity || !material || confirmed !== preview.identity || running) return
    setSending(true)
    setMsg('')
    setBaseWait(false)
    try {
      await post(`/content/${cid}/agent-publish`, { channel_key: channel, account_id: accountId, preview: preview.identity, skip_baseline_wait: skip })
      for (let i = 0; i < 200; i++) { await new Promise((r) => setTimeout(r, 3000)); const x = await refresh(); if (x.job.status !== 'running') break }
    } catch (e) { const m = String(e); setBaseWait(m.includes('发布前基线')); setMsg(m.replace(/^Error: \d+ /, '')) } finally { setSending(false) }
  }
  const op = st?.operation
  const res = st?.job.result
  const can = !!material && confirmed === preview?.identity && !!preview?.identity && submitting === ch.submit_enabled && ch.write_enabled && (ch.verified || ch.environment === 'test')
  return (
    <div style={{ border: '1px dashed #cbd5e1', borderRadius: 6, padding: 6, maxWidth: 420 }}>
      <div><b>Agent 发布</b> <span className="muted">{!ch.verified ? '技能未经实测' : '技能已实测'} · {ch.write_enabled ? (ch.submit_enabled ? '可提交发布' : '只存草稿（提交开关未开）') : '写入开关未开（负责人设置）'}</span></div>
      <div style={{ display: 'flex', flexWrap: 'wrap', gap: 4, marginTop: 4 }}>
        <select aria-label="本次发布副账号" value={accountId} disabled={running || accounts.length < 2} onChange={e => { setSelected(e.target.value); setConfirmed(''); setBaseWait(false); setMsg('') }}>
          {accounts.length !== 1 && <option value="">{accounts.length ? '请选择副账号' : '暂无可用副账号'}</option>}
          {accounts.map(a => <option key={a.id} value={a.id}>{a.handle}（{MODE[a.mode] ?? a.mode}{a.status === 'login_required' ? '，需重新登录' : ''}）</option>)}
        </select>
        <button className="btn ghost" disabled={!accountId || running} onClick={async () => { try { await post(`/content/${cid}/agent-publish/login-window`, { channel_key: channel, account_id: accountId }); setMsg('已打开副账号专用窗口：请真人登录一次（系统不代为登录），登录后保持窗口') } catch (e) { setMsg(String(e).replace(/^Error: \d+ /, '')) } }}>打开登录窗口</button>
        <button className="btn ghost" disabled={running || !accountId || !ch.write_enabled} onClick={review}>核对本次图文</button>
        <button className="btn" disabled={!can || running || !accountId} title={can ? '' : '请先核对本次图文、账号和发布方式，并确认渠道已授权'} onClick={() => start()}>{running ? '执行中…' : op?.status === 'paused' ? '已处理，继续' : ch.submit_enabled ? 'Agent 发布' : 'Agent 存草稿'}</button>
      </div>
      {material && preview?.identity && <div style={{ overflowWrap: 'anywhere' }}>
        <b>{material.title}</b>
        <div style={{ whiteSpace: 'pre-wrap', maxHeight: 180, overflow: 'auto' }}>{material.text}</div>
        <div>{material.tags.join(' · ')}</div>
        {material.asset_ids.map((id, i) => <MediaImage key={id + i} id={id} alt={`配图 ${i + 1}`} style={{ width: 110, height: 80, objectFit: 'contain' }} />)}
        <label><input type="checkbox" disabled={running} checked={confirmed === preview.identity}
          onChange={e => setConfirmed(e.target.checked ? preview.identity! : '')} />
          已核对以上图文和副账号，确认本次{submitting ? '提交发布' : '仅存草稿'}</label>
      </div>}
      {preview?.error && <div className="small">{preview.error}</div>}
      {preview?.identity && submitting !== ch.submit_enabled && <div className="small">发布模式有变化，请刷新后核对</div>}
      {op && <div className="muted" style={{ marginTop: 4 }}>进度：{PHASE[op.phase] ?? op.phase}{op.last ? ` · ${AGENT_ST[op.last] ?? op.last}` : ''}{op.reason ? `（${AGENT_WHY[op.reason] ?? op.reason}）` : ''}</div>}
      {op?.draft_parts?.length ? <div className="small">编辑器里已有：{op.draft_parts.map((k) => PART[k] ?? k).join('、')}</div> : null}
      {op?.mismatch?.failed?.length ? <div className="small">{mismatchText(op.mismatch)}</div> : null}
      {op && !running && (op.status === 'paused' || op.status === 'intent') && op.phase !== 'committing' && op.phase !== 'committed' && <button className="btn ghost" title="这次还没点发布/存草稿：放弃后可重新开始（编辑器里的半成品请在窗口里自己清掉）" onClick={async () => { try { await post(`/content/${cid}/agent-publish/abandon`, { channel_key: channel, operation_id: op.id }); await refresh() } catch (e) { setMsg(String(e).replace(/^Error: \d+ /, '')) } }}>放弃这次尝试</button>}
      {res?.url && <div><a href={res.url} target="_blank" rel="noreferrer">作品链接</a> · 回读：{st?.publication?.verification}</div>}
      {st?.publication?.id && st.publication.verification !== 'passed' && st.publication.url && <button className="btn ghost" onClick={async () => { try { await post(`/publications/${st.publication!.id}/recheck`); await refresh() } catch (e) { setMsg(String(e).replace(/^Error: \d+ /, '')) } }}>重新核对（不会重复提交）</button>}
      {(st?.job.status === 'failed' || st?.job.status === 'interrupted') && <div className="banner small">执行出错：{st.job.error}</div>}
      {msg && <div className="banner small">{msg}</div>}
      {baseWait && can && submitting && !running && <button className="btn ghost" onClick={() => start(true)} title="不等发布前基线：7 天后的复测只能拿发布后参照，仅供诊断，不进效果记忆">不等基线直接发布</button>}
    </div>
  )
}

function ItemFlow({ it, content, reload }: { it: PlanItem; content: ContentRow | undefined; reload: () => void }) {
  const [msg, setMsg] = useState('')
  const [pkg, setPkg] = useState<Pkg | null>(null)
  const [guard, setGuard] = useState<{ allowed: boolean; reasons: string[]; account?: { handle: string; role: string } | null } | null>(null)
  const [busy, setBusy] = useState('')
  const err = (e: unknown) => setMsg(String(e).replace(/^Error: \d+ /, ''))
  const draft = async () => {
    if (!it.action_id) return
    setBusy('draft'); setMsg('')
    try {
      await post(`/actions/${it.action_id}/draft`)
      for (let i = 0; i < 90; i++) {
        await new Promise((r) => setTimeout(r, 2000))
        const j = await api<{ status: string; error: string | null }>(`/jobs/draft:${it.action_id}`)
        if (j.status !== 'running') { if (j.status === 'failed' || j.status === 'interrupted') setMsg(`起草${j.status === 'interrupted' ? '中断，请重试' : '失败'}：${j.error}`); break }
      }
      reload()
    } catch (e) { err(e) }
    setBusy('')
  }
  const pack = async () => {
    if (!content) return
    setBusy('pack'); setMsg('')
    try { setPkg(await post<Pkg>(`/content/${content.id}/package?channel_key=${it.channel}`)) } catch (e) { err(e) }
    setBusy('')
  }
  const check = async () => {
    if (!content) return
    try { setGuard(await api(`/content/${content.id}/guard?channel_key=${it.channel}`)) } catch (e) { err(e) }
  }
  const ready = content && (content.status === 'ready' || content.status === 'published')
  return (
    <div className="small" style={{ display: 'flex', flexDirection: 'column', gap: 4 }}>
      <div style={{ display: 'flex', gap: 4, flexWrap: 'wrap' }}>
        <button className="btn ghost" disabled={!!busy || !it.action_id} onClick={draft}>{busy === 'draft' ? '起草中…' : content ? '重新起草' : '起草'}</button>
        <button className="btn ghost" disabled={!!busy || !ready} title={ready ? '' : '内容通过事实检查后才能生成图文包'} onClick={pack}>{busy === 'pack' ? '生成中…' : '图文包'}</button>
        <button className="btn ghost" disabled={!content} onClick={check}>发布守卫</button>
      </div>
      {content && <span className="muted">稿件：{content.title}（{content.status === 'ready' ? '已通过检查' : content.status === 'published' ? '已发布' : '需修改'}）</span>}
      {guard && (guard.allowed ? <span className="tag ok">可以发布{guard.account ? `（${guard.account.handle}）` : ''}</span> : <span className="muted">不能发布{guard.account ? `（检查账号：${guard.account.handle}）` : ''}：{guard.reasons.join('；')}</span>)}
      {pkg && <div style={{ border: '1px solid #e2e8f0', borderRadius: 6, padding: 6, maxWidth: 420 }}>
        <b>手动复制用图文包 · Agent 操作前请单独核对本次图文</b>
        {pkg.issues.length ? <div className="banner small">检查未通过（可再点一次重新生成）：{(['quality', 'fact', 'wording', 'format'] as const).filter((c) => pkg.issues.some((x) => (x.category ?? 'format') === c)).map((c) => <div key={c}><b>{ISSUE_CAT[c]}</b>：{pkg.issues.filter((x) => (x.category ?? 'format') === c).map((x) => ISSUE[x.type] ?? x.type).join('、')}</div>)}</div> : <span className="tag ok">平台格式检查通过</span>}
        {pkg.title && <><div><b>{pkg.title}</b></div><div style={{ whiteSpace: 'pre-wrap', maxHeight: 160, overflow: 'auto' }}>{pkg.caption ?? pkg.body}</div>{pkg.tags?.length ? <div className="muted">{pkg.tags.map((t) => `#${t}`).join(' ')}</div> : null}
          {pkg.images?.length ? <div style={{ display: 'flex', gap: 6, flexWrap: 'wrap', margin: '6px 0' }}>{pkg.images.map((im) => <figure key={im.asset_id} style={{ margin: 0, width: 120 }}><MediaImage id={im.asset_id} alt={im.caption} style={{ width: 120, height: 80, objectFit: 'cover', borderRadius: 4 }} /><figcaption className="muted" style={{ fontSize: 11 }}>{im.slot === 'cover' ? '封面' : im.marker} {im.caption.slice(0, 16)}</figcaption></figure>)}</div> : null}
          <button className="btn ghost" disabled={!pkg.ok} onClick={() => navigator.clipboard?.writeText(pkg.caption ?? `${pkg.title}\n\n${pkg.body}${pkg.tags?.length ? '\n\n' + pkg.tags.map((t) => `#${t}`).join(' ') : ''}`)}>{pkg.caption ? '复制英文正文' : '复制全文'}</button></>}
      </div>}
      {content && ready && !busy && <AgentPublish key={content.id + it.channel} cid={content.id} channel={it.channel} />}
      {msg && <span className="banner small">{msg}</span>}
    </div>
  )
}

type Retr = { status: string; reason?: string | null; batch?: string; checked_at?: string; families?: { eligible_n: number; known_n: number; unknown_n: number; positive_n: number }; own_rate?: number | null; top_sites?: { site: string; channel: string | null; families: number; share: number | null; avg_rank: number; authority: number | null }[]; by_family?: { family: string; query: string; status: string; error: string | null; best_own_rank: number | null; own: { rank: number; url: string; kind: string }[]; top: { rank: number; title: string; url: string; site_name: string | null }[] }[]; note?: string; job?: { status: string; error: string | null } | null }

function EffectEstimate({ item }: { item: PlanItem }) {
  const { learned, treated, control } = item.effect_basis
  if (!learned) return <span className="muted">先验（无处理数据）</span>
  // Old plans stored a positive ranking floor in effect_mean. Never
  // reinterpret it as a causal gain or use the stochastic draw instead.
  if (item.effect_weight == null) return <span className="muted">旧版估计，请重新排期</span>
  const delta = item.effect_mean * 100
  return <>{delta > 0 ? '+' : ''}{delta.toFixed(1)} 个百分点
    <div className="small muted">处理 {treated.join('/')} · 对照{typeof control === 'string' ? '采用假设值' : ' ' + control.join('/')}</div>
  </>
}

function Retrieval({ subject }: { subject: Subject }) {
  const [r, setR] = useState<Retr | null>(null)
  const [msg, setMsg] = useState('')
  const load = useCallback(() => { api<Retr>(`/subjects/${subject.id}/retrieval`).then(setR).catch(() => {}) }, [subject.id])
  useEffect(() => { const t = setTimeout(load, 0); return () => clearTimeout(t) }, [load])
  useEffect(() => { if (r?.job?.status !== 'running') return; const t = setTimeout(load, 4000); return () => clearTimeout(t) }, [r, load])
  if (!r) return null
  const f = r.families
  return (
    <div className="card">
      <div className="top" style={{ marginBottom: 0 }}>
        <h3 style={{ margin: 0 }}>①b 搜索候选池（检索轨道，先行指标）</h3><span className="grow" />
        <button className="btn ghost" disabled={r.job?.status === 'running'} onClick={async () => { setMsg(''); try { await post(`/subjects/${subject.id}/retrieval`, {}); load() } catch (e) { setMsg(String(e).replace(/^Error: \d+ /, '')) } }}>{r.job?.status === 'running' ? '检查中…' : '现在检查一次'}</button>
      </div>
      <p className="small muted">检索结果会列出固定题对应的前 20 条候选，便于核对官网或已登记内容的位置。该结果不能证明 AI 采用了这些来源。按次计费，每周自动检查需要单独启用。</p>
      {msg && <div className="banner small">{msg}</div>}
      {r.job?.status === 'failed' && <div className="banner small">检查失败：{r.job.error}</div>}
      {r.status === 'none' && <div className="small muted">还没检查过{r.reason ? `（${r.reason}）` : ''}。</div>}
      {r.job?.status === 'skipped' && <div className="banner small">本次跳过，未更新结果。请核对当前题单与检索配置。</div>}
      {r.status === 'partial' && <div className="banner small">本轮检索不完整。{r.reason}</div>}
      {(r.status === 'done' || r.status === 'partial') && f && (
        <>
          <div className="small">进入候选的问题族 <b>{f.known_n ? f.positive_n + '/' + f.known_n : '未知'}</b>{f.unknown_n ? <span className="muted">（另 {f.unknown_n} 个查询失败，记未知）</span> : null}　检查于 {fmtDateTime(r.checked_at)}</div>
          <table style={{ marginTop: 6 }}><thead><tr><th>候选里常见的站点</th><th>出现在几个问题族</th><th>平均排名</th><th>权威度（0–4）</th></tr></thead>
            <tbody>{(r.top_sites ?? []).slice(0, 8).map((x) => <tr key={x.site}><td>{x.channel ? (CH[x.channel] ?? x.channel) : x.site}{x.channel ? <span className="tag ok" style={{ marginLeft: 6 }}>可发布渠道</span> : null}</td><td>{x.families}{x.share != null ? `（${p(x.share)}）` : ''}</td><td>{x.avg_rank}</td><td>{x.authority ?? '—'}</td></tr>)}</tbody></table>
          <details style={{ marginTop: 8 }}><summary>按问题族看</summary>
            <table><thead><tr><th>问题族</th><th>我方最好排名</th><th>前 3 条候选</th></tr></thead>
              <tbody>{(r.by_family ?? []).map((b, i) => <tr key={i}><td>{b.family}<div className="small muted">{b.query}</div></td><td>{b.status === 'failed' ? <span className="tag bad">失败（未知）</span> : b.best_own_rank ? `第 ${b.best_own_rank}（${b.own.map((o) => (o.kind === 'publication' ? '发布内容' : '官网')).join('、')}）` : '前 20 没有'}</td><td className="small">{b.top.slice(0, 3).map((t) => <div key={t.rank}>{t.rank}. {t.site_name ?? ''} {t.title.slice(0, 26)}</div>)}</td></tr>)}</tbody></table>
          </details>
          <p className="small muted" style={{ marginBottom: 0 }}>{r.note}</p>
        </>
      )}
    </div>
  )
}

export default function PlanPage({ subject }: { subject: Subject }) {
  const [attr, setAttr] = useState<Attr | null>(null)
  const [plan, setPlan] = useState<Plan | null>(null)
  const [loop, setLoop] = useState<LoopRow[]>([])
  const [content, setContent] = useState<ContentRow[]>([])
  const [err, setErr] = useState('')
  const [busy, setBusy] = useState(false)
  const [reg, setReg] = useState({ cid: '', channel_key: 'tiktok', url: '', title: '', ai: false, published_at: '' })
  const [regMsg, setRegMsg] = useState('')
  const [registering, setRegistering] = useState(false)
  const [surface, setSurface] = useState('')
  const [stale, setStale] = useState<string | null>(null)
  const load = useCallback(async () => {
    setErr('')
    try {
      setAttr(await api<Attr>(`/subjects/${subject.id}/attribution?surface=${encodeURIComponent(surface)}`))
      const pr = await api<{ plan: Plan | null; stale: string | null }>(`/subjects/${subject.id}/plan`)
      setPlan(pr.plan); setStale(pr.stale)
      setLoop((await api<{ retests: LoopRow[] }>(`/subjects/${subject.id}/loop`)).retests)
      setContent((await api<{ items: ContentRow[] }>(`/subjects/${subject.id}/content`)).items)
    } catch (e) { setErr(String(e).replace(/^Error: \d+ /, '')) }
  }, [subject.id, surface])
  useEffect(() => { const t = setTimeout(load, 0); return () => clearTimeout(t) }, [load])
  const famLabel = (id: string | null) => (id ? attr?.families.find((f) => f.family_id === id)?.label ?? id.slice(0, 8) : '—')
  if (!attr) return <div className="muted">{err || '加载中…'}</div>
  return (
    <>
      {err && <div className="banner">{err}</div>}
      <div className="card">
        <h3 style={{ marginTop: 0 }}>① 平台展示了哪些来源</h3>
        {Object.keys(attr.surfaces).length > 0 && <label>查看平台　<select value={attr.surface ?? ''} onChange={e => setSurface(e.target.value)}>
          {Object.entries(attr.surfaces).map(([key, n]) => <option key={key} value={key}>{surfaceNames[key] ?? key} · 计划 {n} 条</option>)}
        </select></label>}
        {attr.reference_surface && <div className="small muted">本次排期参考 {surfaceNames[attr.reference_surface] ?? attr.reference_surface}。切换上方平台仅影响本表。</div>}
        <p className="small muted">最近 {attr.runs.length} 次真实采样：可判读回答 {attr.answers_known} 条、未知 {attr.answers_unknown} 条（失败/超时不算未提及）；引用可核对 {attr.answers_citation_checked} 条。{attr.note}</p>
        <table><thead><tr><th>渠道</th><th>类别</th><th>出现在几条回答</th><th>占比</th></tr></thead>
          <tbody>{attr.channels_overall.slice(0, 12).map((c) => <tr key={c.channel}><td>{c.name}</td><td className="small muted">{c.category}</td><td>{c.answers}</td><td>{p(c.share)}</td></tr>)}</tbody></table>
        <details style={{ marginTop: 8 }}><summary>按问题族看（最少被提及的在前）</summary>
          <table><thead><tr><th>问题族</th><th>提及（可判读）</th><th>主要信源渠道</th><th>示例问题</th></tr></thead>
            <tbody>{attr.families.map((f) => <tr key={f.family_id}><td>{f.label}</td><td>{f.mention_n}/{f.known_n}{f.unknown_n ? <span className="small muted">（未知 {f.unknown_n}）</span> : null}</td><td className="small">{f.channels.map((c) => `${c.channel} ${c.answers}/${f.citation_checked_n}`).join('、') || '—'}</td><td className="small muted">{f.prompts[0]}</td></tr>)}</tbody></table>
        </details>
      </div>

      <Retrieval subject={subject} />

      <div className="card">
        <div className="top" style={{ marginBottom: 0 }}>
          <h3 style={{ margin: 0 }}>② 本周发布计划</h3><span className="grow" />
          <button className="btn" disabled={busy} onClick={async () => { setBusy(true); setErr(''); try { setPlan(await post<Plan>(`/subjects/${subject.id}/plan`, {})); load() } catch (e) { setErr(String(e).replace(/^Error: \d+ /, '')) } setBusy(false) }}>{busy ? '计算中…' : plan ? '重新生成本周计划' : '生成本周计划'}</button>
        </div>
        <p className="small muted">优先检查重要且较少被提及的问题。渠道建议结合来源、登记产能和历史观察，需人工核实。复测时尽量保留同期不发布的对照问题族。</p>
        {stale && <div className="banner">{stale}</div>}
        {plan?.basis.no_current_data && !(stale ?? '').includes('当前问题集已有') && <div className="banner info">{plan.basis.no_current_data}</div>}
        {plan?.basis.account_missing && <div className="banner info">还没有登记副账号：下面是按各 AI 平台来源覆盖最高的渠道给出的<b>建议计划</b>，不会发布。登记副账号后重新生成即按真实账号产能（预热期每周 ≤2 篇）。</div>}
        {plan && <>
          {plan.items.length === 0 && <p className="small muted">本周没有可排主题（原因见下方）。</p>}
          <table><thead><tr><th>主题（问题族）</th><th>渠道</th><th>平滑提及率</th><th>该主题回答里出现此渠道</th><th>改善率差估计（不证明因果）</th><th>对照问题族</th><th>执行（起草 → 图文包 → 守卫 → 人工发布 → ③登记）</th></tr></thead>
            <tbody>{plan.items.map((i) => <tr key={i.family_id}><td>{i.label}</td><td>{CH[i.channel] ?? i.channel}{i.accounts.length ? <div className="small muted">{i.accounts.join('、')}</div> : null}</td><td>{p(i.p_mention)}<span className="small muted">（{i.known_n} 条）</span></td><td>{i.fit_evidence[0]}/{i.fit_evidence[1]}<span className="small muted">（收缩后 {p(i.fit)}）</span></td><td><EffectEstimate item={i} /></td><td className="small">{famLabel(i.control_family_id)}</td><td><ItemFlow it={i} content={content.find((c) => c.action_id === i.action_id)} reload={load} /></td></tr>)}</tbody></table>
          <p className="small muted">{plan.basis.reference_surface && (surfaceNames[plan.basis.reference_surface] ?? plan.basis.reference_surface) + ' · '}计划 {plan.week} 周 · {plan.version}{plan.basis.subject_remaining != null && <> · 排期时跨渠道剩余 {plan.basis.subject_remaining}/{plan.basis.subject_weekly_cap} 篇</>} · 各渠道产能 {Object.entries(plan.basis.capacity).map(([k, v]) => `${CH[k] ?? k} ${v}`).join('、')}。计划条目已生成为“优化行动”（类型：发布到渠道），在“优化行动”页起草内容。</p>
          {plan.basis.unused_capacity && <p className="small muted"><b>产能未排满：</b>{Object.entries(plan.basis.unused_capacity.channels).map(([k, v]) => `${CH[k] ?? k} 剩 ${v} 篇`).join('、')}。原因：{plan.basis.unused_capacity.why}{(() => { const x = plan.basis.unused_capacity!.excluded; const parts = [x.no_data ? `${x.no_data} 个问题族还没有有效监测数据` : '', x.in_control ? `${x.in_control} 个正在给进行中的复测做对照` : '', x.not_publishable ? `${x.not_publishable} 个不适合发内容（品牌核验等）` : ''].filter(Boolean); return parts.length ? `；另有 ${parts.join('、')}` : '' })()}。</p>}
          {plan.basis.competitor_channels && plan.basis.competitor_channels.answers > 0 && <p className="small muted">AI 推荐同类商家的 {plan.basis.competitor_channels.answers} 条回答里引用的渠道：{Object.entries(plan.basis.competitor_channels.share).slice(0, 5).map(([k, v]) => `${CH[k] ?? k} ${p(v)}`).join('、')}{plan.basis.competitor_channels.used ? '（已并入选渠道，权重 20%）' : '（不足 5 条，暂不参与选渠道）'}。{Object.keys(plan.basis.winnable ?? {}).length > 0 && '选题已考虑“同行被推荐的理由里我方有事实可写的程度”。'}</p>}
        </>}
      </div>

      <Accounts subject={subject} />

      <div className="card">
        <h3 style={{ marginTop: 0 }}>③ 登记已发布（半自动）</h3>
        <p className="small muted">真人在副账号完成发布后，按实际情况登记链接、时间和 AI 标注。通过回读并找到合适基线后才安排复测，自动执行需要单独启用。</p>
        {['instagram', 'tiktok', 'x'].includes(reg.channel_key) && <div className="banner info">当前渠道只支持人工登记。官方授权回读尚未接入，链接会保持待核对，不安排复测。</div>}
        <div className="kv" style={{ flexWrap: 'wrap', gap: 6 }}>
          <select value={reg.cid} onChange={(e) => setReg({ ...reg, cid: e.target.value })}><option value="">选择内容</option>{content.filter((c) => !c.archived && (c.status === 'ready' || c.status === 'published')).map((c) => <option key={c.id} value={c.id}>{c.title}</option>)}</select>
          <select value={reg.channel_key} onChange={(e) => setReg({ ...reg, channel_key: e.target.value })}>{Object.entries(CH).map(([k, v]) => <option key={k} value={k}>{v}</option>)}</select>
          <input style={{ minWidth: 280 }} placeholder="线上链接 https://…" value={reg.url} onChange={(e) => setReg({ ...reg, url: e.target.value })} />
          <input placeholder="已审核的标题（留空使用当前发布包或原稿）" value={reg.title} onChange={(e) => setReg({ ...reg, title: e.target.value })} />
          <label className="small">实际发布时间（可留空=现在；补录旧内容时填）<input type="datetime-local" value={reg.published_at} onChange={(e) => setReg({ ...reg, published_at: e.target.value })} /></label>
          <label className="small"><input type="checkbox" checked={reg.ai} onChange={(e) => setReg({ ...reg, ai: e.target.checked })} /> 已按平台功能标注 AI 生成</label>
          <button className="btn" disabled={registering || !reg.cid || !reg.url.trim()} onClick={async () => { setRegMsg(''); setRegistering(true); try { const published_at = reg.published_at ? new Date(reg.published_at).toISOString() : null; const r = await post<{ verification: string; readback?: { error?: string }; guard_violations: string[]; retests: unknown[] }>(`/content/${reg.cid}/manual-publication`, { channel_key: reg.channel_key, url: reg.url.trim(), title: reg.title || null, ai_label_applied: reg.ai, published_at }); setRegMsg(r.readback?.error === 'official_readback_required' ? '登记已保存，等待官方授权回读。未安排复测。' : `核对结果：${r.verification}${r.guard_violations.length ? `；节奏/历史提示：${r.guard_violations.join('；')}（已记录，不安排复测）` : ''}；已安排复测 ${r.retests.length} 次`); load() } catch (e) { setRegMsg(String(e).replace(/^Error: \d+ /, '')) } finally { setRegistering(false) } }}>{registering ? '保存中…' : '登记并核对'}</button>
        </div>
        {regMsg && <div className="banner info small" style={{ marginTop: 8 }}>{regMsg}</div>}
      </div>

      <div className="card">
        <h3 style={{ marginTop: 0 }}>④ 闭环进度（复测与效果）</h3>
        {loop.length === 0 ? <p className="muted small">还没有已核对通过的发布，所以没有复测。</p> :
          <table><thead><tr><th>行动</th><th>渠道</th><th>复测</th><th>状态</th><th>同平台配对与学习资格</th></tr></thead>
            <tbody>{loop.map((r) => <tr key={r.retest_id}><td className="small">{r.action}</td><td>{r.url ? <a href={r.url} target="_blank" rel="noreferrer">{CH[r.channel ?? ''] ?? r.channel}</a> : r.channel}</td><td className="small">{KIND[r.kind] ?? r.kind}<div className="muted">{fmtDate(r.due_at)}</div></td><td>{r.status === 'blocked' ? <span title={REASON[r.blocked ?? ''] ?? r.blocked ?? ''}>无法对比</span> : (r.status === 'running' || r.status === 'planned') && r.baseline_status && r.baseline_status !== 'done' && r.baseline_status !== 'partial' ? '等基线采样' : RT_ST[r.status] ?? r.status}{r.status === 'blocked' && <div className="small muted">{REASON[r.blocked ?? ''] ?? r.blocked}</div>}{r.waiting && <div className="small muted" title={r.waiting}>等待：{r.waiting.startsWith('api_baseline_unavailable') ? 'API Key 未配置或不可用' : REASON[r.waiting] ?? r.waiting}</div>}{r.baseline_phase && <div className="small muted">{BASE_PHASE[r.baseline_phase] ?? r.baseline_phase}</div>}{r.surfaces?.some((s) => s.endsWith('_api')) && <div className="small muted">API 轨道{r.replicates ? ` ×${r.replicates}` : ''}</div>}{r.baseline_contaminated && <div className="small" style={{ color: '#b54708' }} title="d0 基线回答已引用本次发布的链接：页面收录比基线采样早，前后对比会低估效果">基线已受影响</div>}</td><td><Comparison row={r} /></td></tr>)}</tbody></table>}
        <p className="small muted">净变化等于改善数减去变差数，再除以可比问题数。两组变化差只描述同期变化，无法单独证明发布带来增长。</p>
      </div>
    </>
  )
}
