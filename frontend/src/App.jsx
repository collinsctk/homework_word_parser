import React, { useMemo, useState } from 'react'
import ReactMarkdown from 'react-markdown'
import remarkGfm from 'remark-gfm'

const API_BASE = import.meta.env.VITE_API_BASE || 'http://localhost:8000'

export default function App() {
  const [file, setFile] = useState(null)
  const [markdown, setMarkdown] = useState('')
  const [loading, setLoading] = useState(false)
  const [error, setError] = useState('')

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

  const convert = async () => {
    if (!file) {
      setError('请先选择 .docx 文件')
      return
    }
    setLoading(true)
    setError('')
    setMarkdown('')
    try {
      const formData = new FormData()
      formData.append('file', file)
      const response = await fetch(`${API_BASE}/convert`, {
        method: 'POST',
        body: formData,
      })
      if (!response.ok) {
        const payload = await response.json().catch(() => ({}))
        throw new Error(payload.detail || '转换失败')
      }
      const payload = await response.json()
      setMarkdown(payload.markdown || '')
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
              <p className="eyebrow">Markdown 结果</p>
              <h2>实时预览</h2>
            </div>
            <div className="panel-actions">
              <button onClick={copyMd} disabled={!markdown}>复制</button>
              <button onClick={downloadMd} disabled={!markdown}>下载 .md</button>
            </div>
          </div>
          <div className="preview">
            {loading && <div className="hint">AI 正在理解图片与文本…</div>}
            {!loading && !markdown && <div className="hint">等待上传并转换的文档</div>}
            {!loading && markdown && (
              <ReactMarkdown remarkPlugins={[remarkGfm]} className="markdown-body">
                {markdown}
              </ReactMarkdown>
            )}
          </div>
        </section>
      </div>
    </div>
  )
}
