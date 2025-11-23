import React, { useMemo, useState } from 'react'
import { marked } from 'marked'

// 默认后台转换接口（同源反代），默认 LLM Base URL（OpenAI Chat Completions 兼容）
const DEFAULT_BACKEND_URL = import.meta.env.VITE_API_BASE || `${window.location.origin}/api`
const DEFAULT_LLM_BASE = import.meta.env.VITE_LLM_BASE || 'http://host.docker.internal:9090/v1'
const defaultConfig = {
  llmBaseUrl: DEFAULT_LLM_BASE, // 兼容旧字段；初始化时同步到 image/post
  apiKey: '',
  model: 'qwen2-vl-7b-instruct-gptq-int4',
  imageBaseUrl: DEFAULT_LLM_BASE,
  imageApiKey: '',
  imageModel: 'qwen2-vl-7b-instruct-gptq-int4',
  postBaseUrl: DEFAULT_LLM_BASE,
  postApiKey: '',
  postModel: 'qwen2-vl-7b-instruct-gptq-int4',
  imagePrompt:
    '这是一份Python作业中键入的图片。\n1. 如果有Python代码，务必精确提取代码内容，并用如下markdown格式返回代码：\n```python\n<提取的代码内容>\n```\n2. 如果图片是执行效果，请用文字精确描述图片，为作业判断提供依据。',
  postprocessPrompt:
    '最后整理 markdown 格式，不改动任何内容，仅做格式规范和代码块整洁。规则：1) 保持语义和顺序；2) 修正 Markdown 标题/列表/表格；3) 代码块按语言加围栏：Python 用 ```python```，HTML 用 ```html```，其他用 ```text```；4) 认真判断代码段边界，不要因为单个空行就结束代码块；结合上下文成段；5) 不修改代码内容；6) 保留图片描述；7) 输出纯 Markdown；8) 绝不要把本来连续的代码拆成多个 fenced 块（即使存在空行/注释/缩进），同一段保持一个 ```python``` 包裹；输出前做自检（cov）：是否有不必要的多次开关 fenced，若有请合并。',
}

export default function App() {
  const [file, setFile] = useState(null)
  const [markdown, setMarkdown] = useState('')
  const [rawMarkdown, setRawMarkdown] = useState('')
  const [renderedHtml, setRenderedHtml] = useState('')
  const [hasRendered, setHasRendered] = useState(false)
  const [renderSource, setRenderSource] = useState('final')
  const [loading, setLoading] = useState(false)
  const [error, setError] = useState('')
  const [savedMsg, setSavedMsg] = useState('')
  const [logs, setLogs] = useState([])
  const [config, setConfig] = useState(() => {
    const stored = localStorage.getItem('docx-md-config')
    const parsed = (stored && JSON.parse(stored)) || {}
    // 兼容旧字段：如果没有拆分的字段，用旧值填充
    const merged = { ...defaultConfig, ...parsed }
    merged.imageBaseUrl = merged.imageBaseUrl || merged.llmBaseUrl || DEFAULT_LLM_BASE
    merged.postBaseUrl = merged.postBaseUrl || merged.llmBaseUrl || DEFAULT_LLM_BASE
    merged.imageApiKey = merged.imageApiKey || merged.apiKey || ''
    merged.postApiKey = merged.postApiKey || merged.apiKey || ''
    merged.imageModel = merged.imageModel || merged.model || defaultConfig.imageModel
    merged.postModel = merged.postModel || merged.model || defaultConfig.postModel
    return merged
  })

  const saveConfig = (next) => {
    setConfig(next)
    localStorage.setItem('docx-md-config', JSON.stringify(next))
    setSavedMsg('配置已保存')
    setTimeout(() => setSavedMsg(''), 1500)
  }

  const fileLabel = useMemo(() => {
    if (!file) return '选择或拖拽 .docx 文件'
    return file.name
  }, [file])

  const onDrop = (event) => {
    event.preventDefault()
    const droppedFile = event.dataTransfer.files?.[0]
    if (droppedFile) handleFile(droppedFile)
  }

  const handleFile = (selected) => {
    if (!selected.name.toLowerCase().endsWith('.docx')) {
      setError('仅支持 .docx 文件')
      return
    }
    setError('')
    setFile(selected)
  }

  const onFileChange = (event) => {
    const selected = event.target.files?.[0]
    if (selected) handleFile(selected)
  }

  const appendLog = (msg) => {
    setLogs((prev) => [...prev, { ts: Date.now(), msg }])
  }

  const convert = async () => {
    if (!file) {
      setError('请先选择 .docx 文件')
      return
    }
    if (!config.imageBaseUrl) {
      setError('请先填写 图像解析 LLM Base URL')
      return
    }
    setLoading(true)
    setError('')
    setMarkdown('')
    setRawMarkdown('')
    setRenderedHtml('')
    setHasRendered(false)
    setRenderSource('final')
    setLogs([])
    try {
      appendLog(
        `图像解析：${config.imageModel || '未填模型'} @ ${config.imageBaseUrl || '未填 URL'} | prompt: ${
          (config.imagePrompt || '').slice(0, 32) || '无'
        }...`
      )
      appendLog(
        `Markdown 整理：${config.postModel || '未填模型'} @ ${config.postBaseUrl || '未填 URL'} | prompt: ${
          (config.postprocessPrompt || '').slice(0, 32) || '无'
        }...`
      )

      const formData = new FormData()
      formData.append('file', file)
      // 图像解析 LLM
      formData.append('image_api_base', config.imageBaseUrl)
      if (config.imageApiKey) formData.append('image_api_key', config.imageApiKey)
      if (config.imageModel) formData.append('image_model', config.imageModel)
      // 兼容旧字段
      formData.append('api_base', config.imageBaseUrl)
      if (config.imageApiKey) formData.append('api_key', config.imageApiKey)
      if (config.imageModel) formData.append('vision_model', config.imageModel)
      // Markdown 整理 LLM
      if (config.postBaseUrl) formData.append('post_api_base', config.postBaseUrl)
      if (config.postApiKey) formData.append('post_api_key', config.postApiKey)
      if (config.postModel) formData.append('post_model', config.postModel)
      if (config.imagePrompt) formData.append('image_prompt', config.imagePrompt)
      if (config.postprocessPrompt) formData.append('postprocess_prompt', config.postprocessPrompt)

      const response = await fetch(`${DEFAULT_BACKEND_URL}/convert/stream`, {
        method: 'POST',
        body: formData,
        headers: { Accept: 'text/event-stream' },
        cache: 'no-store',
      })
      if (!response.ok || !response.body) {
        const payload = await response.json().catch(() => ({}))
        throw new Error(payload.detail || '转换失败')
      }

      appendLog('流式连接已建立，等待事件…')
      const reader = response.body.getReader()
      const decoder = new TextDecoder('utf-8')
      let buffer = ''

      const handleEvent = (raw) => {
        if (!raw.trim()) return
        const lines = raw.split('\n')
        let eventName = 'message'
        let dataText = ''
        for (const line of lines) {
          if (line.startsWith('event:')) eventName = line.replace('event:', '').trim()
          if (line.startsWith('data:')) dataText += line.replace('data:', '').trim()
        }
        if (!dataText) return
        let payload
        try {
          payload = JSON.parse(dataText)
        } catch (err) {
          appendLog(`事件解析失败: ${eventName}`)
          return
        }

        switch (eventName) {
          case 'progress':
            appendLog(`开始解析：${payload.filename || ''} ${payload.model ? `| 模型 ${payload.model}` : ''}`)
            break
          case 'image_done':
            appendLog(`图像完成 #${payload.embed || ''} · ${payload.ms || 0}ms`)
            break
          case 'image_error':
            appendLog(`图像失败 #${payload.embed || ''} · ${payload.error || ''}`)
            break
          case 'postprocess_start':
            appendLog(
              `开始整理：${payload.model || '未填模型'} @ ${payload.base_url || '未填 URL'}`
            )
            break
          case 'summary':
            appendLog(
              `总结：图片 ${payload.images ?? '?'} 张，耗时 image ${payload.image_ms ?? 0} ms | post ${payload.post_ms ?? 0} ms`
            )
            break
          case 'done':
            appendLog(
              `解析完成：图片 ${payload.images ?? '?'} 张，总耗时 ${payload.timing_ms?.total ?? '?'} ms（image ${payload.timing_ms?.image_ms ?? 0} ms，post ${payload.timing_ms?.post_ms ?? 0} ms）`
            )
            setMarkdown(payload.markdown || '')
            setRawMarkdown(payload.raw_markdown || '')
            setRenderedHtml('')
            setHasRendered(false)
            setLoading(false)
            break
          case 'error':
            setError(payload.detail || '转换失败')
            appendLog(`失败：${payload.detail || '未知错误'}`)
            setLoading(false)
            break
          default:
            break
        }
      }

      while (true) {
        const { value, done } = await reader.read()
        if (done) break
        buffer += decoder.decode(value, { stream: true })
        let boundary
        while ((boundary = buffer.indexOf('\n\n')) !== -1) {
          const chunk = buffer.slice(0, boundary)
          buffer = buffer.slice(boundary + 2)
          handleEvent(chunk)
        }
      }
      if (buffer.trim()) handleEvent(buffer)
    } catch (err) {
      setError(err.message || '服务异常')
      appendLog(err.message || '服务异常')
    } finally {
      setLoading(false)
    }
  }

  const downloadMd = (content, suffix) => {
    if (!content) return
    const blob = new Blob([content], { type: 'text/markdown' })
    const url = URL.createObjectURL(blob)
    const a = document.createElement('a')
    a.href = url
    a.download = (file?.name?.replace(/\.docx$/i, '') || 'document') + suffix
    a.click()
    URL.revokeObjectURL(url)
  }

  const copyMd = async (content) => {
    if (!content) return
    try {
      await navigator.clipboard.writeText(content)
    } catch (err) {
      setError('复制失败，请手动复制')
    }
  }

  const renderHtml = () => {
    const targetMd = renderSource === 'raw' ? rawMarkdown : markdown
    if (!targetMd) return
    appendLog(`渲染 HTML 预览（${renderSource === 'raw' ? '未整理' : '整理后'}）…`)
    setTimeout(() => {
      setRenderedHtml(marked.parse(targetMd || ''))
      setHasRendered(true)
      appendLog('预览完成')
    }, 0)
  }

  return (
    <div className="page" onDragOver={(e) => e.preventDefault()} onDrop={onDrop}>
      <div className="grid">
        <header className="hero">
          <div>
            <p className="eyebrow">DOCX → Markdown</p>
            <h1>一键解析 · 图像理解版</h1>
            <p className="sub">上传 .docx，文本与图片内容即时转成 Markdown，方便 AI 批改与审阅。</p>
            <div className="actions">
              <label className="upload" htmlFor="file-input">
                <input id="file-input" type="file" accept=".docx" onChange={onFileChange} />
                <span>{fileLabel}</span>
              </label>
              <button className="primary" onClick={convert} disabled={loading}>
                {loading ? '正在解析…' : '开始转换'}
              </button>
            </div>
            {error && <p className="error">{error}</p>}
          </div>
          <div className="tag">前端/后端分离 · 端口 8088</div>
        </header>

        <section className="panel">
          <div className="panel-header">
            <div>
              <p className="eyebrow">连接配置</p>
              <h2>LLM / API 参数</h2>
            </div>
            <div className="panel-actions">
              <button onClick={() => saveConfig({ ...config })}>保存</button>
              <button
                onClick={() =>
                  saveConfig({ ...defaultConfig })
                }
              >
                重置
              </button>
            </div>
          </div>
          {savedMsg && <div className="save-hint">{savedMsg}</div>}
          <div className="inline-hint">
            图像解析与 Markdown 整理的 LLM 完全独立：各自有 Base URL / Key / 模型 / 提示词。修改后点击右上“保存”写入本地。
          </div>
          <div className="form-stack">
            <div className="subcard">
              <div className="label-row">
                <span>图像解析 LLM（图片 → 描述/代码提取）</span>
                <span className="pill">OpenAI Chat Completions 兼容</span>
              </div>
              <div className="triple">
                <input
                  value={config.imageBaseUrl}
                  onChange={(e) => saveConfig({ ...config, imageBaseUrl: e.target.value })}
                  placeholder="http://your-vision-host:port"
                />
                <input
                  type="password"
                  value={config.imageApiKey}
                  onChange={(e) => saveConfig({ ...config, imageApiKey: e.target.value })}
                  placeholder="API Key（可选）"
                />
                <input
                  value={config.imageModel}
                  onChange={(e) => saveConfig({ ...config, imageModel: e.target.value })}
                  placeholder="模型名称"
                />
              </div>
              <p className="hint-small">填完整 Base URL，无需补 /v1/chat/completions。</p>
              <div className="field full compact">
                <div className="label-row">
                  <span>图像提示词（仅用于图片理解）</span>
                </div>
                <textarea
                  rows={3}
                  value={config.imagePrompt}
                  onChange={(e) => saveConfig({ ...config, imagePrompt: e.target.value })}
                />
              </div>
            </div>

            <div className="subcard">
              <div className="label-row">
                <span>Markdown 整理 LLM（最终格式化）</span>
                <span className="pill muted">可与上方不同</span>
              </div>
              <div className="triple">
                <input
                  value={config.postBaseUrl}
                  onChange={(e) => saveConfig({ ...config, postBaseUrl: e.target.value })}
                  placeholder="http://your-text-host:port"
                />
                <input
                  type="password"
                  value={config.postApiKey}
                  onChange={(e) => saveConfig({ ...config, postApiKey: e.target.value })}
                  placeholder="API Key（可选）"
                />
                <input
                  value={config.postModel}
                  onChange={(e) => saveConfig({ ...config, postModel: e.target.value })}
                  placeholder="模型名称"
                />
              </div>
              <p className="hint-small">若留空，后端将回落到图像解析的 LLM 配置。</p>
              <div className="field full compact">
                <div className="label-row">
                  <span>Markdown 整理提示词（仅用于最终整理）</span>
                </div>
                <textarea
                  rows={3}
                  value={config.postprocessPrompt}
                  onChange={(e) => saveConfig({ ...config, postprocessPrompt: e.target.value })}
                />
                <p className="hint-small">用于最终整理 Markdown：不改动内容，只做格式规范和代码块整洁。</p>
              </div>
            </div>
          </div>
        </section>

        <section className="panel">
          <div className="panel-header">
            <div>
              <p className="eyebrow">进度日志</p>
              <h2>流式事件</h2>
            </div>
          </div>
          <div className="logs">
            {logs.length === 0 && <div className="hint">等待开始…</div>}
            {logs.map((item) => (
              <div className="log-line" key={item.ts + item.msg}>
                <span className="dot" />
                <span>{item.msg}</span>
              </div>
            ))}
          </div>
        </section>

        <section className="panel">
          <div className="panel-header">
            <div>
              <p className="eyebrow">最终渲染</p>
              <h2>HTML 预览</h2>
            </div>
            <div className="panel-actions">
              <button
                onClick={() => {
                  setRenderSource('final')
                  // 由于 react state 异步，这里直接用 'final' 逻辑调用
                  if (markdown) {
                    appendLog('渲染 HTML 预览（整理后）…')
                    setTimeout(async () => {
                      try {
                        const html = await marked.parse(markdown || '')
                        setRenderedHtml(html)
                        setHasRendered(true)
                        appendLog('预览完成')
                      } catch (e) {
                        appendLog(`预览失败: ${e.message}`)
                      }
                    }, 0)
                  }
                }}
                disabled={!markdown}
              >
                渲染 HTML (整理后)
              </button>
              <button
                onClick={() => {
                  setRenderSource('raw')
                  if (rawMarkdown) {
                    appendLog('渲染 HTML 预览（未整理）…')
                    setTimeout(async () => {
                      try {
                        const html = await marked.parse(rawMarkdown || '')
                        setRenderedHtml(html)
                        setHasRendered(true)
                        appendLog('预览完成')
                      } catch (e) {
                        appendLog(`预览失败: ${e.message}`)
                      }
                    }, 0)
                  }
                }}
                disabled={!rawMarkdown}
              >
                渲染 HTML (未整理)
              </button>

              <button onClick={() => downloadMd(rawMarkdown, '-raw.md')} disabled={!rawMarkdown}>
                下载未整理
              </button>
              <button onClick={() => downloadMd(markdown, '.md')} disabled={!markdown}>
                下载整理后
              </button>
            </div>
          </div>
          <div
            className="preview html"
            dangerouslySetInnerHTML={{
              __html:
                renderedHtml ||
                `<p>${hasRendered ? '预览为空' : '未渲染，点击右上“渲染 HTML”'}</p>`,
            }}
          />
        </section>
      </div>
    </div>
  )
}
