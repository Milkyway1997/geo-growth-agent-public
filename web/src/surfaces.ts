export const apiNames: Record<string, string> = {
  openai_api: 'OpenAI API',
  claude_api: 'Claude API',
  gemini_api: 'Gemini API',
  grok_api: 'Grok API',
  deepseek_api: 'DeepSeek API 联网',
}

export const surfaceNames: Record<string, string> = {
  ...apiNames,
  qwen_web: '千问网页', deepseek_web: 'DeepSeek 网页', doubao_web: '豆包网页',
  chatgpt_manual: 'ChatGPT · 真人', claude_manual: 'Claude · 真人',
  gemini_manual: 'Gemini · 真人', grok_manual: 'Grok · 真人',
  doubao_manual: '豆包 · 真人', yuanbao_manual: '元宝 · 真人', qwen_manual: '千问 · 真人',
  deepseek_manual: 'DeepSeek · 真人', wenxin_manual: '文心 · 真人',
}
