import { MediaImage, DraftPreview } from '../MediaImage'
import { useCallback, useEffect, useState } from 'react'
import { api, post, type Action, type ContentRow, type Subject, type Target } from '../api'
import MediaLibrary from './MediaLibrary'

const REMOTE: Record<string, string> = { not_created: '未创建', draft: '远端草稿', processing: '处理中', pending: '待核对', published: '已发布', unpublished: '已撤回', unknown: '状态不明' }
const VER: Record<string, string> = { pending: '待核对', passed: '回读通过', failed: '回读未通过', not_applicable: '不适用' }
const DECL: Record<string, string> = { pending: '未执行', submitted: '已提交（未核对）', verified: '平台已核对', failed: '核对失败', not_applicable: '不需要', unsupported: '渠道不支持' }

const EDITOR: Record<string, string> = { professional: '专业', useful: '有用', structure: '结构', style: '平台风格', images: '图文', ad_tone: '不像广告' }
const ISSUE: Record<string, string> = { price_mention: '写了具体价格', contact_info: '写了电话/微信/二维码', ai_self_statement: '正文出现“AI/人工智能生成”等自述（绝不允许）', images_similar: '配图近似重复', structure_thin: '小标题太少', no_checklist: '缺清单', no_faq: '缺常见问题', too_few_images: '配图不足', too_short: '太短', number_not_in_facts: '数字无依据', wrong_name: '名称写错', foreign_entity: '出现他家机构', source_meta_leak: '泄露写作依据', claim_quote_not_in_source: '主张引文不符', claim_unknown_source: '主张无出处', missing_added_value: '缺增量价值' }

export default function Content({ subject }: { subject: Subject }) {
  const [d, setD] = useState<{ items: ContentRow[]; jobs: Record<string, { status: string; error: string | null }> } | null>(null)
  const [targets, setTargets] = useState<Target[]>([])
  const [actions, setActions] = useState<Action[]>([])
  const [open, setOpen] = useState('')
  const [target, setTarget] = useState('test_cms')
  const [pubErr, setPubErr] = useState<Record<string, string>>({})
  const [showArchived, setShowArchived] = useState(false)
  const load = useCallback(async () => {
    const [dd, tt, aa] = await Promise.all([api<{ items: ContentRow[]; jobs: Record<string, { status: string; error: string | null }> }>(`/subjects/${subject.id}/content`), api<Target[]>('/targets'), api<Action[]>(`/subjects/${subject.id}/actions`)])
    setD(dd); setTargets(tt); setActions(aa)
  }, [subject.id])
  useEffect(() => { load(); const t = setInterval(load, 4000); return () => clearInterval(t) }, [load])
  const tg = targets.find((t) => t.key === target)
  const jobEntries = Object.entries(d?.jobs ?? {})
  const actionVisible = (id: string) => { const a = actions.find((x) => x.id === id); return a ? a.status !== 'superseded' : true }
  const failedJobs = jobEntries.filter(([k, j]) => {
    if (j.status !== 'failed' && j.status !== 'interrupted') return false
    const [kind, id] = k.split(':')
    const items = d?.items ?? []
    // 只提示当前可见内容的失败/中断；旧计划/已归档内容的旧作业不长期占屏（仍可在 /jobs 查）。
    // draft 失败可能尚未创建 ContentItem：按行动是否存在且未 superseded 判断，否则失败完全不可见。
    return kind === 'publish' ? items.some((it) => it.id === id && !it.archived) : kind === 'draft' ? (actionVisible(id) || items.some((it) => it.action_id === id && !it.archived)) : true
  })
  const runningDrafts = jobEntries.filter(([k, j]) => k.startsWith('draft:') && j.status === 'running' && actionVisible(k.slice(6)))
  const jobLabel = (k: string) => (k.startsWith('draft:') ? '起草内容' : '发布')
  const allItems = d?.items ?? []
  const archivedCount = allItems.filter((it) => it.archived).length
  const visibleItems = showArchived ? allItems : allItems.filter((it) => !it.archived)
  return (
    <>
      {failedJobs.map(([k, j]) => <div className="banner" key={k}>{jobLabel(k)}{j.status === 'interrupted' ? '中断' : '失败'}：{j.error ?? '未知原因'}（可重试；失败不会写入任何远端内容）</div>)}
      {runningDrafts.length > 0 && <div className="banner info">正在起草内容（{runningDrafts.length} 个）…完成后会自动出现在下方列表。</div>}
      <div className="card">
        <div className="top" style={{ marginBottom: 0 }}>
          <b>发布目标</b>
          <select value={target} onChange={(e) => setTarget(e.target.value)}>{targets.map((t) => <option key={t.key} value={t.key}>{t.name}（{t.environment === 'test' ? '测试' : '生产'}）</option>)}</select>
          {tg && (tg.kind === 'read_only'
            ? <span className="tag no">只读（仅抓取/审计，永不写入）</span>
            : <span className={`tag ${tg.writable ? 'ok' : 'bad'}`}>{tg.writable ? '可写入' : '未启用，拒绝写入'}</span>)}
          <span className="grow" />
        </div>
        <p className="small muted" style={{ marginBottom: 0 }}>内容在「优化行动」里点“起草内容”生成。发布后必须回读远端页面核对才算完成；“已发布”只说明远端状态，不代表已被收录或被 AI 引用。生产目标需负责人在配置里开通，系统不能自行打开。{tg?.environment === 'test' && ' 当前是自建测试 CMS，不是官网。'}</p>
      </div>
      <MediaLibrary subject={subject} />
      {d && allItems.length > 0 && (
        <div className="top" style={{ marginBottom: 6 }}>
          <label className="small"><input type="checkbox" checked={showArchived} onChange={(e) => setShowArchived(e.target.checked)} /> 显示旧计划内容（{archivedCount}）</label>
          <span className="grow" />
          <span className="small muted">未归档 {allItems.length - archivedCount} 条</span>
        </div>
      )}
      {d && allItems.length === 0 && <div className="banner info">还没有内容。到「优化行动」选一项行动，点“起草内容”。</div>}
      {d && allItems.length > 0 && visibleItems.length === 0 && <div className="banner info">当前没有未归档内容；旧计划内容 {archivedCount} 条已默认隐藏，勾选上方“显示旧计划内容”可查看。</div>}
      {visibleItems.map((it) => {
        const job = d?.jobs[`publish:${it.id}:${target}`]
        const canPub = (it.status === 'ready' || it.status === 'published') && !it.publish_block
        const pub = it.publications.find((p) => p.target === target)
        const rep = it.check_report
        const archPlan = (it.publish_block ?? '').startsWith('plan_archived')
        const blockedText = archPlan ? '旧计划已归档，不再发布（请在新计划下重新起草）' : it.status === 'ready' || it.status === 'published' ? '未过可发布门槛，不会发布（请重新起草）' : '需修订，不会发布'
        return (
          <div className="card" key={it.id} style={it.archived ? { opacity: 0.72 } : undefined}>
            <div className="top" style={{ marginBottom: 6 }}>
              <div style={{ flex: 1 }}><b>{it.title}</b><div className="small muted">版本 {it.version} · {it.origin === 'ai_generated' ? 'AI 生成' : it.origin} · 事实检查 {(rep.hard_ok ?? rep.final_ok) ? '通过' : '未通过'}{rep.quality_gate && ` · 可发布 ${rep.quality_gate.passed ? '是' : '否'}`}{it.archived && ' · 旧计划'}</div></div>
              <span className={`tag ${canPub ? 'ok' : 'bad'}`} title={it.publish_block ?? ''}>{canPub ? (it.status === 'published' ? '可发布/可更新' : '可发布') : blockedText}</span>
              <button className="btn ghost" onClick={() => setOpen(open === it.id ? '' : it.id)}>{open === it.id ? '收起' : '预览与检查'}</button>
              <button className="btn" disabled={!canPub || job?.status === 'running' || !tg?.writable} title={!tg?.writable ? '该目标只读或未启用，系统不会写入' : ''} onClick={async () => { try { await post(`/content/${it.id}/publish`, { target }); setPubErr((m) => ({ ...m, [it.id]: '' })) } catch (e) { setPubErr((m) => ({ ...m, [it.id]: String(e).replace(/^Error: \d+ /, '') })) } load() }}>{!tg?.writable ? '目标不可写' : job?.status === 'running' ? '发布中…' : pub ? '更新到该目标' : '发布到该目标'}</button>
            </div>
            {(job?.status === 'failed' || job?.status === 'interrupted') && <div className="banner">{job.status === 'interrupted' ? '任务中断，请重试：' : ''}{job.error}</div>}
            {pubErr[it.id] && <div className="banner">{pubErr[it.id]}</div>}
            {it.publications.filter((p) => !p.target.startsWith('test') && p.ai_trace && !p.ai_trace.skipped).map((p) => {
              const t = p.ai_trace!
              return (
                <div key={p.target} className="small" style={{ marginBottom: 6 }}>
                  <span className="tag">{p.target}</span>
                  {t.cited
                    ? <span className="tag ok" title={t.match === 'title' ? '按标题匹配（较弱）' : '按链接/内容 ID 匹配'}>已出现在 AI 回答的来源里：{t.answers_cited} 条回答（{Object.entries(t.surfaces).filter(([, v]) => v.cited).map(([k, v]) => `${k} ${v.cited}`).join('、')}）{t.match === 'title' ? '·按标题' : ''}</span>
                    : <span className="tag">暂未出现在 AI 回答的来源里（发布后已查 {t.checked_complete} 条引用完整的回答{t.checked_incomplete ? `，另 ${t.checked_incomplete} 条引用没抓全、无法判断` : ''}）</span>}
                  {t.retrieval && <span className={`tag ${t.retrieval.families_in_candidates ? 'ok' : ''}`}>搜索候选：{t.retrieval.families_in_candidates}/{t.retrieval.families_checked} 个问题族{t.retrieval.best_rank ? `，最好第 ${t.retrieval.best_rank}` : ''}</span>}
                  <span className="muted">　已发布 ≠ 已收录 ≠ 已被 AI 引用；这里看搜索候选（先行）和 AI 回答来源（结果），不额外提问。</span>
                </div>
              )
            })}
            {pub && (
              <div className="small" style={{ marginBottom: 6 }}>
                <span className="tag">{REMOTE[pub.remote_state]}</span><span className={`tag ${pub.verification === 'passed' ? 'ok' : pub.verification === 'failed' ? 'bad' : ''}`}>{VER[pub.verification]}</span>
                <span className="tag">AI 声明：{DECL[pub.declaration.actual_result] ?? pub.declaration.actual_result}</span>
                {pub.url && <a href={pub.url} target="_blank" rel="noreferrer">{pub.url}</a>}
                <span className="muted">　远端 ID {pub.remote_id?.slice(0, 8)} · 已发布版本 {pub.published_version}</span>
                {pub.published_version != null && pub.published_version !== it.version && <span className="tag bad" title="本地有更新的草稿，线上仍是旧版本">线上是第 {pub.published_version} 版，当前第 {it.version} 版{canPub ? '还没更新到线上' : '未过门槛，不会更新到线上'}</span>}
                {pub.remote_state === 'not_created' && <span className="tag bad">上次发布没成功（远端未创建），可重新点发布</span>}
              </div>
            )}
            {open === it.id && (
              <div style={{ marginTop: 8 }}>
                <div className="small"><b>增加的价值：</b>{it.brief.added_value}</div>
                <div className="small"><b>目标问题：</b>{it.brief.target_question ?? '—'}</div>
                <div style={{ border: '1px solid var(--line)', borderRadius: 8, padding: '4px 14px', margin: '8px 0' }} ><DraftPreview html={it.body_html ?? ''} /></div>
                {rep.images?.find((x: any) => x.slot === 'cover') && <div className="small muted">封面：<MediaImage id={rep.images.find((x: any) => x.slot === 'cover').asset_id} alt="封面" style={{ height: 60, verticalAlign: 'middle', borderRadius: 4 }} /> {rep.images.find((x: any) => x.slot === 'cover').caption}</div>}
                {rep.quality_gate && ((g) => <div className="small"><b>可发布门槛：</b>{g.passed ? <span className="tag ok">通过（硬检查 + 编辑审稿均通过）</span> : <span className="tag bad">未通过：{(g.reasons ?? []).map((r: string) => r.startsWith('editor_below_bar') ? `编辑审稿未达标（平均需 ≥${g.pass_min} 且无单项 ≤2；${r.split(':')[1] ?? ''}）` : r === 'hard_checks_failed' ? '硬检查未通过' : r === 'editor_unavailable' ? '编辑审稿无结果' : r === 'editor_not_run' ? '未做编辑审稿' : r.startsWith('no_media_for_channel') ? `目标渠道至少要 ${r.split(':')[1]} 张真实图片，素材库没有（请上传或从官网收图）` : r).join('；')} → 按下方审稿意见重新起草</span>}</div>)(rep.quality_gate)}
                {rep.editor_review?.scores && <div className="small"><b>编辑审稿（模型估计）：</b>平均 {rep.editor_review.avg} 分 · {Object.entries(rep.editor_review.scores).map(([k, v]) => `${EDITOR[k] ?? k} ${v}`).join('、')}{rep.editor_review.problems?.length > 0 && <ul className="muted">{rep.editor_review.problems.map((p: string, i: number) => <li key={i}>{p}</li>)}</ul>}</div>}
                <details className="small"><summary>关键主张与资料依据（{it.claims.length}）</summary>
                  <ul>{it.claims.map((c, i) => <li key={i}>{c.text}<div className="muted">依据原文：“{c.quote}”</div></li>)}</ul>
                </details>
                <details className="small"><summary>检查与修订记录</summary>
                  {rep.rounds?.map((r: any) => <div key={r.round}>第 {r.round} 轮：{r.editor ? `编辑审稿 ${r.editor.avg ?? '—'} 分` : r.editor_rewrite ? `按审稿改写后 ${r.editor_rewrite.avg} 分${r.chosen ? '（采用）' : '（未采用）'}` : r.editor_rewrite_rejected ? `审稿改写未通过检查（${r.editor_rewrite_rejected.join('、')}），保留原稿` : r.ok ? '通过' : `${r.issues?.length ?? 0} 个问题：${(r.issues ?? []).map((i: any) => ISSUE[i.type] ?? i.type).join('、')}`}{r.removed_paragraphs?.length ? `；删除无依据段落 ${r.removed_paragraphs.length} 个` : ''}{r.removed_price_contact?.length ? `；删除含价格/联系方式段落 ${r.removed_price_contact.length} 个` : ''}</div>)}
                </details>
              </div>
            )}
          </div>
        )
      })}
    </>
  )
}
