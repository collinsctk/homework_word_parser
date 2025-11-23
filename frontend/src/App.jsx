import React, { useMemo, useState } from 'react'
import ReactMarkdown from 'react-markdown'
import remarkGfm from 'remark-gfm'
import { marked } from 'marked'

// 默认后台转换接口（同源反代），默认 LLM Base URL（OpenAI Chat Completions 兼容）
const DEFAULT_BACKEND_URL = import.meta.env.VITE_API_BASE || `${window.location.origin}/api`
const DEFAULT_LLM_BASE = import.meta.env.VITE_LLM_BASE || 'http://host.docker.internal:9090/v1'

export default function App() {
  const [file, setFile] = useState(null)
  const [markdown, setMarkdown] = useState('')
  const [renderedHtml, setRenderedHtml] = useState('')
  const [loading, setLoading] = useState(false)
  const [error, setError] = useState('')
  const [savedMsg, setSavedMsg] = useState('')
  const [logs, setLogs] = useState([])
  const [config, setConfig] = useState(() => {
    const stored = localStorage.getItem('docx-md-config')
    return (
      (stored && JSON.parse(stored)) || {
        llmBaseUrl: DEFAULT_LLM_BASE, // OpenAI Chat Completions 兼容地址
        apiKey: '',
        model: 'qwen2-vl-7b-instruct-gptq-int4',
        imagePrompt:
          '这是一份Python作业中键入的图片。\n1. 如果有Python代码，务必精确提取代码内容，并用如下markdown格式返回代码：\n```python\n<提取的代码内容>\n```\n2. 如果图片是执行效果，请用文字精确描述图片，为作业判断提供依据。',
        postprocessPrompt:
          '最后整理 markdown 格式，不改动任何内容，仅做格式规范和代码块整洁。规则：1) 保持语义和顺序；2) 修正 Markdown 标题/列表/表格；3) 代码块按语言加围栏：Python 用 ```python```，HTML 用 ```html```，其他用 ```text```；4) 认真判断代码段边界，不要因为单个空行就结束代码块；结合上下文成段；5) 不修改代码内容；6) 保留图片描述；7) 输出纯 Markdown。',
      }
    )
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
    if (!config.llmBaseUrl) {
      setError('请先填写 LLM Base URL')
      return
    }
    setLoading(true)
    setError('')
    setMarkdown('')
    setRenderedHtml('')
    setLogs([])
    try {
      const formData = new FormData()
      formData.append('file', file)
      formData.append('api_base', config.llmBaseUrl)
      if (config.apiKey) formData.append('api_key', config.apiKey)
      if (config.model) formData.append('vision_model', config.model)
      if (config.imagePrompt) formData.append('image_prompt', config.imagePrompt)
      if (config.postprocessPrompt) formData.append('postprocess_prompt', config.postprocessPrompt)

      const response = await fetch(`${DEFAULT_BACKEND_URL}/convert/stream`, {
        method: 'POST',
        body: formData,
      })
      if (!response.ok || !response.body) {
        const payload = await response.json().catch(() => ({}))
        throw new Error(payload.detail || '转换失败')
      }

      const reader = response.body.getReader()
      const decoder = new TextDecoder()
      let buffer = ''
      const handleBlock = (block) => {
        if (!block.trim()) return
        let ev = 'message'
        let dataStr = ''
        block.split('\n').forEach((line) => {
          if (line.startsWith('event:')) ev = line.replace('event:', '').trim()
          if (line.startsWith('data:')) dataStr += line.replace('data:', '').trim()
        })
        if (!dataStr) return
        const data = JSON.parse(dataStr)
        if (ev === 'progress') {
          appendLog(`阶段: ${data.stage}${data.filename ? ' · ' + data.filename : ''}`)
        } else if (ev === 'image_done') {
          appendLog(`图片处理完成 ${data.embed || ''} · ${data.ms}ms`)
        } else if (ev === 'summary') {
          appendLog(`图片总数 ${data.images || 0} · 总耗时 ${data.image_ms || 0}ms`)
        } else if (ev === 'done') {
          setMarkdown(data.markdown || '')
          setRenderedHtml(marked.parse(data.markdown || ''))
          appendLog(
            `完成 · 总耗时 ${data.timing_ms?.total || '-'}ms · 格式化耗时 ${data.timing_ms?.parse_post || '-'}ms`,
          )
        } else if (ev === 'error') {
          throw new Error(data.detail || '转换失败')
        }
      }

      while (true) {
        const { done, value } = await reader.read()
        if (done) break
        buffer += decoder.decode(value, { stream: true })
        let idx
        while ((idx = buffer.indexOf('\n\n')) >= 0) {
          const block = buffer.slice(0, idx)
          buffer = buffer.slice(idx + 2)
          handleBlock(block)
        }
      }
    } catch (err) {
      setError(err.message || '服务异常')
    } finally {
      setLoading(false)
    }
  }

  const downloadMd = () => {
    if (!markdown) return
    const blob = new Blob([markdown], { type: 'text/markdown' })
    const url = URL.createObjectURL(blob)
    const a = document.createElement('a')
    a.href = url
    a.download = (file?.name?.replace(/\.docx$/i, '') || 'document') + '.md'
    a.click()
    URL.revokeObjectURL(url)
  }

  const copyMd = async () => {
    if (!markdown) return
    try {
      await navigator.clipboard.writeText(markdown)
    } catch (err) {
      setError('复制失败，请手动复制')
    }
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
                  saveConfig({
                    llmBaseUrl: DEFAULT_LLM_BASE,
                    apiKey: '',
                    model: 'qwen2-vl-7b-instruct-gptq-int4',
                    imagePrompt: '请描述这张图片的主要内容，并提取其中可见文字。简洁回答。',
                  })
                }
              >
                重置
              </button>
            </div>
          </div>
          {savedMsg && <div className="save-hint">{savedMsg}</div>}
          <div className="inline-hint">下方即为当前生效的提示词，修改后可直接保存（右上“保存”写入本地）。</div>
          <div className="form-grid">
            <div className="field">
              <div className="label-row">
                <span>LLM Base URL</span>
                <span className="pill">OpenAI Chat Completions</span>
              </div>
              <input
                value={config.llmBaseUrl}
                onChange={(e) => saveConfig({ ...config, llmBaseUrl: e.target.value })}
                placeholder="http://your-llm-host:port"
              />
              <p className="hint-small">填完整 URL，无需补 /v1/chat/completions，后端用 base_url 直连。</p>
            </div>

            <div className="field">
              <div className="label-row">
                <span>API Key</span>
                <span className="pill muted">可选</span>
              </div>
              <input
                type="password"
                value={config.apiKey}
                onChange={(e) => saveConfig({ ...config, apiKey: e.target.value })}
                placeholder="本地 vLLM 可为空"
              />
            </div>

            <div className="field">
              <div className="label-row">
                <span>模型名称</span>
                <span className="pill muted">显式名称</span>
              </div>
              <input
                value={config.model}
                onChange={(e) => saveConfig({ ...config, model: e.target.value })}
                placeholder="qwen2-vl-7b-instruct-gptq-int4"
              />
            </div>

            <div className="field full">
              <div className="label-row">
                <span>图像提示词</span>
              </div>
              <textarea
                rows={3}
                value={config.imagePrompt}
                onChange={(e) => saveConfig({ ...config, imagePrompt: e.target.value })}
              />
            </div>

            <div className="field full">
              <div className="label-row">
                <span>Markdown 整理提示词</span>
              </div>
              <textarea
                rows={3}
                value={config.postprocessPrompt}
                onChange={(e) => saveConfig({ ...config, postprocessPrompt: e.target.value })}
              />
              <p className="hint-small">用于最终整理 Markdown：不改动内容，只做格式规范和代码块整洁。</p>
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
              <button onClick={copyMd} disabled={!markdown}>复制 Markdown</button>
              <button onClick={downloadMd} disabled={!markdown}>下载 .md</button>
            </div>
          </div>
          <div className="preview html" dangerouslySetInnerHTML={{ __html: renderedHtml || '<p>等待内容</p>' }} />
        </section>
      </div>
    </div>
  )
}
