# DOCX → Markdown（图文理解版）

前后端分离的作业解析工具：上传 `.docx`，提取文字、表格，并把嵌入的图片交给视觉大模型描述/提取文字，最终输出 Markdown。可分别配置“图像解析 LLM”和“Markdown 整理 LLM”，均支持 OpenAI Chat Completions 兼容接口。SSE 实时日志便于定位进度/耗时。

## 运行

```bash
docker-compose up -d --build
```

前端：`http://localhost:8088`（Nginx 反代 API `/api` → 后端 8000）  
后端：`http://localhost:8000`

## 核心功能

- 仅支持 `.docx`。
- 图像解析：提取嵌入图片 → data URL → 视觉模型描述/提取文字，结果以 `> 图像内容：...` 写入 Markdown。
- 文本整理：可选独立 LLM 做 Markdown 规范化、代码块围栏、代码块合并。
- SSE 日志：`start → image_done/error → postprocess_start/post_error → summary → done`，显示模型、Base URL、耗时（image/post/total）。
- 导出：同时返回未整理(`raw_markdown`)与整理后(`markdown`)两份，可在 UI 下载/预览/复制。

## 前端配置（均必填）

“图像解析 LLM”与“Markdown 整理 LLM”完全独立，需各自填写：

- Base URL：完整 `http(s)://host:port[/v1]`，必须合法。
- API Key：可留空（本地 vLLM）。
- 模型名称：必须填写。
- 提示词：分别用于图片理解 / Markdown 整理。

说明：
- URL/模型缺失或非法会返回 400。
- 不再有默认回退；你填什么就调用什么，整理失败会直接报错。

## 后端设计要点

- 框架：FastAPI + SSE，接口：
  - `POST /convert`：同步 JSON，返回 `markdown` 与 `raw_markdown`。
  - `POST /convert/stream`：SSE 事件流，最后 `done` 携带 `markdown/raw_markdown` 与耗时。
  - `GET /health`
- 超时：
  - 图像解析请求超时：`REQUEST_TIMEOUT`（默认 60s）。
  - Markdown 整理超时：`POSTPROCESS_TIMEOUT`（默认 30s，超时抛错，不回退）。
- 代码块处理：
  - `enforce_code_fences` 在解析阶段包裹代码为 ```python。
  - 整理后再执行 `merge_python_fences` 合并被拆分的 Python 代码块。
- 错误策略：
  - 整理阶段 `raise_on_post_error=True`，出错/超时直接报错；`post_error` 事件包含原因。
  - 无自动回退到未整理版本（除非未来显式放宽）。

## 前端要点

- 进度日志：显示当前使用的模型/URL/提示词片段，逐步记录图片完成、整理开始、耗时等。
- 预览：默认不渲染；点击“渲染 HTML”可选择“整理后/未整理”渲染。
- 下载/复制：支持整理后与未整理两份。

## 常见问题与排查

- `network error`：多数是必填字段缺失或 URL 不合法，后端返回 400；查看 `docker logs word_system-api-1` 获取 detail。
- 整理超时：日志显示 `post_ms` 很大或出现 `post_error`。可调小 `POSTPROCESS_TIMEOUT`，或改用本地更快模型，或暂时简化整理提示词。
- 图片/文本模型混淆：前端填写的两套配置完全分离，日志会分别打印模型/URL。确认日志中的模型与期望一致。

## 环境变量（后端）

- `OPENAI_API_KEY`：默认 `EMPTY`。
- `OPENAI_BASE_URL`：默认 `http://localhost:9090/v1`。
- `VISION_MODEL`：默认 `qwen2-vl-7b-instruct-gptq-int4`。
- `POSTPROCESS_MODEL`：默认空（需前端填写）。
- `REQUEST_TIMEOUT`：图像解析超时，默认 60。
- `POSTPROCESS_TIMEOUT`：整理超时，默认 30。

## 作者

- 乾颐堂（现任明教教主）
- License: MIT
