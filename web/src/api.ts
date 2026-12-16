export const requestHeaders = (): HeadersInit => {
  const t = localStorage.getItem('geo_public_token')
  return { 'Content-Type': 'application/json', ...(t ? { 'X-Token': t } : {}) }
}
export async function api<T = any>(path: string, init?: RequestInit): Promise<T> {
  const r = await fetch(`/api${path}`, { headers: requestHeaders(), ...init })
  if (r.status === 401) { window.dispatchEvent(new Event('geo-auth')) }
  if (!r.ok) {
    const detail = (await r.json().catch(() => null))?.detail
    const msg = typeof detail === 'string' ? detail : Array.isArray(detail)
      ? '请检查输入项 ' + detail.map((e: { loc?: string[] }) => e.loc?.at(-1)).join('、')
      : '请求未完成，请稍后重试。'
    throw new Error(r.status + ' ' + msg.slice(0, 200))
  }
  return r.json()
}
export type Media = { id: string; source: string; source_url: string | null; caption: string; use: string; width: number; height: number; status: string; url: string }

export const post = <T = any>(p: string, body?: unknown) =>
  api<T>(p, { method: 'POST', body: body === undefined ? undefined : JSON.stringify(body) })

export type Subject = { id: string; name: string; website: string; region: string; knowledge_count: number; query_set_version: number | null; runs: number }
export type Knowledge = { id: string; category: string; title: string; content: string; source_type: string; source_ref: string | null; quote: string | null; updated_at: string }
export type QItem = { prompt_revision_id: string; panel: string; keyword: string; prompt: string; intent: string; eligible: boolean; reason: string; priority: number; family: string; family_id: string; region: string | null; d_estimated: boolean }
export type Queries = { version: number | null; note?: string; items: QItem[]; counts: Record<string, number>; families?: number }
export type Metric = { name: string; scope: string; eligible_n: number; known_n: number; unknown_n: number; positive_n: number; conditional_n?: number; rate: number | null; metric_coverage: number | null; unknown_reasons: Record<string, number>; not_applicable_n: number; interval: number[] | null; interval_method: string | null; missingness_bounds?: [number, number] | null; notes: string[]; n_queries: number; n_families: number; family_level_rate: number | null }
export type RunMetrics = { run_id: string; purpose: string; planned_count: number; n_queries: number; n_families: number; n_surfaces: number; sampling_coverage: number | null; metrics: Metric[]; refusal?: Record<string, { answered: number; refused: number; rate: number | null }>; by_surface?: Record<string, { planned_count: number; sampling_coverage: number | null; metrics: Metric[] }> }
export type RunRow = { id: string; purpose: string; status: string; planned: number; finished: number; failed: number; created_at: string; job: { status: string; error: string | null } | null; pause?: { reason: string; resume_after_iso: string } | null }
export type Sample = { planned_id: string; surface: string; protocol_match: string | null; prompt: string; intent: string; panel: string; replicate: number; status: string; attempts: number; answer: string | null; citations: { rank: number; title: string; domain: string }[]; citations_complete: boolean | null; sources_total?: number | null; judgment: Record<string, any> | null; error: string | null; observed_config: Record<string, any> }

export const pct = (v: number | null | undefined, d = 1) => (v == null ? 'N/A' : `${(v * 100).toFixed(d)}%`)
export const CAT: Record<string, string> = { service: '服务', product: '产品', region: '地区', contact: '联系方式', hours: '营业时间', price: '价格', case: '案例', qualification: '资质', audience: '目标人群', brand: '品牌', other: '其他' }
export const METRIC_NAME: Record<string, string> = { non_brand_mention_rate: '非品牌提及率', non_brand_recommendation_rate: '非品牌推荐率', answer_citation_coverage: '有引用的回答占比', own_site_citation_rate: '官网引用率' }

export type Finding = { code: string; severity: string; url: string; observed: string; why: string; evidence: Record<string, any>; fix_hint: string }
export type PageRow = { url: string; final_url: string; status: number | null; title: string | null; word_count_zh: number; jsonld_types: string[]; canonical: string | null; redirects: string[] }
export type AuditResp = { audit: { id: string; root: string; version: string; created_at: string; pages: PageRow[]; findings: Finding[]; sitemap_urls: number } | null; job: { status: string; error: string | null } | null }

/** 后端时间统一为 UTC ISO；界面统一按浏览器本地时区显示（避免 run 列表 UTC、暂停/月报本地混用）。 */
export function fmtDateTime(iso?: string | null): string {
  if (!iso) return '—'
  const d = new Date(iso)
  if (Number.isNaN(d.getTime())) return iso
  return d.toLocaleString('zh-CN', { month: '2-digit', day: '2-digit', hour: '2-digit', minute: '2-digit', hour12: false })
}

export function fmtDate(iso?: string | null): string {
  if (!iso) return '—'
  const d = new Date(iso)
  if (Number.isNaN(d.getTime())) return iso
  return d.toLocaleDateString('zh-CN')
}
export type Action = { id: string; kind: string; target: string; title: string; observation: string; judgment: string; judgment_status: string; steps: string[]; done_criteria: string; evidence: any[]; factors: Record<string, any>; score: number; effort: { minutes: number; E: number; estimated: boolean }; status: string; seen_count: number; last_seen: string }

export type SourceGap = { by_surface?: Record<string, SourceGap>; answers_checked: number; own_domain_cited_answers: number | null; top_domains: { domain: string; citations: number; answers: number; example_title: string; own: boolean }[]; note: string }

export type AiTrace = { retrieval?: { checked_at: string; families_checked: number; families_in_candidates: number; best_rank: number | null } | null; cited: boolean; answers_cited: number; checked_complete: number; checked_incomplete: number; surfaces: Record<string, { checked: number; cited: number; incomplete: number }>; match: 'id' | 'url' | 'title' | null; first_seen_at: string | null; skipped?: string }
export type Pub = { target: string; remote_state: string; verification: string; url: string | null; remote_id: string | null; published_version: number | null; ai_trace?: AiTrace | null; declaration: { requirement_status: string; actual_result: string; methods: string[]; evidence_ref: string | null } }
export type ContentRow = { id: string; action_id: string | null; status: string; publish_block?: string | null; archived?: boolean; in_current_plan?: boolean; action_status?: string | null; version: number; brief: Record<string, any>; title: string | null; body_html: string | null; meta_description: string | null; claims: { text: string; knowledge_id: string; quote: string }[]; check_report: { final_ok?: boolean; hard_ok?: boolean; rounds?: any[]; claims_dropped?: number; images?: any[]; editor_review?: any; quality_gate?: { passed: boolean; reasons: string[]; pass_min: number } }; origin: string | null; publications: Pub[] }
export type Target = { key: string; name: string; environment: string; kind?: string; writable: boolean; declaration: string }

export type Usage = { tokens_used: number; calls: number; daily_tokens: number | null; daily_cny: number | null; cost_note: string; cost_cny: number | null; unknown_calls: number; pending_calls: number; block_reason: string | null; blocked: boolean; by_purpose: { purpose: string; model: string; calls: number; tokens: number; avg_latency_ms: number; fallbacks: number }[] }

export async function download(path: string, filename: string) {
  const r = await fetch(`/api${path}`, { headers: requestHeaders() })
  if (r.status === 401) { window.dispatchEvent(new Event('geo-auth')); return }
  const b = await r.blob()
  const a = document.createElement('a'); a.href = URL.createObjectURL(b); a.download = filename; a.click(); URL.revokeObjectURL(a.href)
}

/** 后台作业状态（读取官网/生成推荐等）：轮询单任务 /jobs/{key}，直到 done/failed/interrupted。 */
export type Job = { status: string; error: string | null }
export async function waitJob(key: string, onTick?: (j: Job) => void): Promise<Job> {
  for (let i = 0; i < 200; i++) {
    const raw = await api<Job>(`/jobs/${encodeURIComponent(key)}`)
    if (raw?.status === 'none') return { status: 'failed', error: '作业不存在或已过期，请重试' }
    const j = raw ?? { status: 'running', error: null }
    onTick?.(j)
    if (j.status !== 'running') {
      // 服务重启后任务会被标 interrupted：统一按失败提示“中断，请重试”，可重新发起。
      return j.status === 'interrupted' ? { ...j, status: 'failed', error: j.error ?? '服务重启，任务中断，请重试' } : j
    }
    await new Promise((r) => setTimeout(r, 1500))
  }
  return { status: 'failed', error: '作业超时：后台没有在预期时间内返回结果，请查看后端日志' }
}
