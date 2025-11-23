import asyncio
import base64
import json
import logging
import os
import re
import urllib.parse
import tempfile
import time
from typing import Callable, Dict, List, Optional, Tuple

from docx import Document as load_docx
from docx.document import Document
from docx.oxml.ns import qn
from docx.oxml.table import CT_Tbl
from docx.oxml.text.paragraph import CT_P
from docx.table import Table, _Cell
from docx.text.paragraph import Paragraph
from fastapi import FastAPI, File, Form, HTTPException, UploadFile, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import StreamingResponse, JSONResponse
from openai import OpenAI
from pydantic import BaseModel


class Settings(BaseModel):
    openai_api_key: str = os.getenv("OPENAI_API_KEY", "EMPTY")
    openai_base_url: str = os.getenv("OPENAI_BASE_URL", "http://localhost:9090/v1")
    vision_model: str = os.getenv("VISION_MODEL", "qwen2-vl-7b-instruct-gptq-int4")
    postprocess_model: str = os.getenv("POSTPROCESS_MODEL", "")
    max_tokens: int = int(os.getenv("VISION_MAX_TOKENS", "256"))
    request_timeout: float = float(os.getenv("REQUEST_TIMEOUT", "60"))
    postprocess_timeout: float = float(os.getenv("POSTPROCESS_TIMEOUT", "30"))
    image_prompt: str = os.getenv(
        "VISION_PROMPT",
        "这是一份Python作业中键入的图片。\n1. 如果有Python代码，务必精确提取代码内容，并用如下markdown格式返回代码：\n```python\n<提取的代码内容>\n```\n2. 如果图片是执行效果，请用文字精确描述图片，为作业判断提供依据。",
    )
    postprocess_prompt: str = os.getenv(
        "POSTPROCESS_PROMPT",
        "最后整理 markdown 格式，不改动任何内容，仅做格式规范和代码块整洁。"
        "规则：1) 保持语义和顺序；2) 修正 Markdown 标题/列表/表格；"
        "3) 代码块按语言加围栏：Python 用 ```python```，HTML 用 ```html```，其他用 ```text```；"
        "4) 认真判断代码段边界，不要因为单个空行就结束代码块；结合上下文成段；"
        "5) 不修改代码内容；6) 保留图片描述；7) 输出纯 Markdown；"
        "8) 绝不要把本来连续的代码拆成多个 fenced 块（即使存在空行/注释/缩进），同一段保持一个 ```python``` 包裹；"
        "输出前做自检（cov）：是否有不必要的多次开关 fenced，若有请合并。",
    )


settings = Settings()
client = OpenAI(api_key=settings.openai_api_key, base_url=settings.openai_base_url)
logger = logging.getLogger("uvicorn.error")

app = FastAPI(title="Docx to Markdown (LLM Vision Aware)")
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


NSMAP = {
    "a": "http://schemas.openxmlformats.org/drawingml/2006/main",
    "r": "http://schemas.openxmlformats.org/officeDocument/2006/relationships",
    "pic": "http://schemas.openxmlformats.org/drawingml/2006/picture",
}


def build_client(api_key: Optional[str], base_url: Optional[str], timeout: float) -> OpenAI:
    if not base_url:
        raise HTTPException(status_code=400, detail="Base URL 不能为空")
    return OpenAI(api_key=api_key or "EMPTY", base_url=base_url, timeout=timeout)


def normalize_url(value: Optional[str], field: str, allow_empty: bool = True) -> Optional[str]:
    """Return a validated URL or raise; empty allowed when allow_empty=True."""
    if value is None or (allow_empty and str(value).strip() == ""):
        return None
    parsed = urllib.parse.urlparse(value)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        raise HTTPException(status_code=400, detail=f"{field} 不是合法的 http(s) URL")
    return value


def postprocess_markdown(
    markdown: str,
    client: OpenAI,
    model: str,
    prompt: str,
    timeout: float,
    raise_on_error: bool = True,
) -> str:
    """Send markdown to LLM for light formatting without altering meaning."""
    try:
        response = client.chat.completions.create(
            model=model,
            messages=[
                {"role": "system", "content": prompt},
                {"role": "user", "content": markdown},
            ],
            timeout=timeout,
        )
        cleaned = response.choices[0].message.content.strip()
        # 如果明显变短，回退原文以防误删
        if cleaned and len(cleaned) >= 0.5 * len(markdown):
            return cleaned
        return markdown
    except Exception as exc:  # noqa: BLE001
        logger.exception("Markdown 后处理失败")
        if raise_on_error:
            raise
        return markdown


def _is_code_like(line: str) -> bool:
    stripped = line.lstrip()
    if not stripped:
        return False
    if stripped.startswith("# "):  # markdown heading, not code
        return False
    if stripped.startswith(("from ", "import ", "class ", "def ", "if ", "for ", "while ", "try", "except", "with ")):
        return True
    if stripped.startswith("#!"):  # shebang
        return True
    if stripped.startswith(("return", "pass", "break", "continue", "@", "elif ", "else:")):
        return True
    if line.startswith("    "):  # indented block
        return True
    if re.match(r"[A-Za-z_][\w]*\s*=\s*.+", stripped):
        return True
    return False


def enforce_code_fences(markdown: str) -> str:
    """Heuristic: wrap code-like chunks into ```python fences if not already fenced."""
    lines = markdown.splitlines()
    out: List[str] = []
    in_fence = False
    auto_fence = False

    def close_auto():
        nonlocal auto_fence
        if auto_fence:
            out.append("```")
            auto_fence = False

    for line in lines:
        striped = line.strip()
        if striped.startswith("```"):
            close_auto()
            out.append(line)
            in_fence = not in_fence
            continue

        if in_fence:
            out.append(line)
            continue

        if _is_code_like(line):
            if not auto_fence:
                out.append("```python")
                auto_fence = True
            out.append(line)
        elif auto_fence and striped == "":
            # 空行但仍在自动代码块内，保持代码块不中断
            out.append(line)
        else:
            close_auto()
            out.append(line)

    close_auto()
    return "\n".join(out)


def merge_python_fences(markdown: str) -> str:
    """Merge consecutive/fragmented ```python fences when code-like lines follow immediately."""
    lines = markdown.splitlines()
    out: List[str] = []
    in_py = False
    n = len(lines)
    for idx, line in enumerate(lines):
        stripped = line.strip()
        if stripped.startswith("```python"):
            if not in_py:
                in_py = True
                out.append(line)
            continue
        if stripped.startswith("```") and in_py:
            # Look ahead: if next non-empty line is still code-like, skip closing
            j = idx + 1
            while j < n and lines[j].strip() == "":
                j += 1
            if j < n:
                next_line = lines[j]
                if _is_code_like(next_line) or next_line.strip().startswith("#"):
                    continue
            in_py = False
            out.append(line)
            continue
        out.append(line)

    if in_py:
        out.append("```")

    return "\n".join(out)


async def describe_image_async(
    image_bytes: bytes,
    content_type: str,
    cache: Dict[str, str],
    cache_key: str,
    client: OpenAI,
    vision_model: str,
    prompt: str,
    semaphore: asyncio.Semaphore,
    emit: Optional[Callable[[str, Dict], None]] = None,
    stats: Optional[Dict] = None,
) -> str:
    """Use the vision model to describe an image; cache repeated embeds to save calls. (Async version)"""
    if cache_key in cache:
        return cache[cache_key]

    data_url = f"data:{content_type};base64,{base64.b64encode(image_bytes).decode('utf-8')}"
    start = time.perf_counter()
    
    async with semaphore:
        try:
            # Use asyncio.to_thread to run the sync blocking call in a thread
            response = await asyncio.to_thread(
                client.chat.completions.create,
                model=vision_model,
                messages=[
                    {
                        "role": "user",
                        "content": [
                            {
                                "type": "text",
                                "text": prompt,
                            },
                            {"type": "image_url", "image_url": {"url": data_url}},
                        ],
                    }
                ],
            )
            description = response.choices[0].message.content.strip()
            duration = time.perf_counter() - start
            if stats is not None:
                stats["images"] = stats.get("images", 0) + 1
                stats["image_time"] = stats.get("image_time", 0) + duration
            if emit:
                emit("image_done", {"embed": cache_key, "ms": int(duration * 1000)})
        except Exception as exc:  # noqa: BLE001
            logger.exception("图像描述失败 (模型=%s)", vision_model)
            description = f"图像描述失败：{exc}"
            if emit:
                emit("image_error", {"embed": cache_key, "error": str(exc)})

    cache[cache_key] = description
    return description


def describe_image(
    image_bytes: bytes,
    content_type: str,
    cache: Dict[str, str],
    cache_key: str,
    client: OpenAI,
    vision_model: str,
    prompt: str,
    emit: Optional[Callable[[str, Dict], None]] = None,
    stats: Optional[Dict] = None,
) -> str:
    """Use the vision model to describe an image; cache repeated embeds to save calls."""
    if cache_key in cache:
        return cache[cache_key]

    data_url = f"data:{content_type};base64,{base64.b64encode(image_bytes).decode('utf-8')}"
    start = time.perf_counter()
    try:
        response = client.chat.completions.create(
            model=vision_model,
            messages=[
                {
                    "role": "user",
                    "content": [
                        {
                            "type": "text",
                            "text": prompt,
                        },
                        {"type": "image_url", "image_url": {"url": data_url}},
                    ],
                }
            ],
        )
        description = response.choices[0].message.content.strip()
        duration = time.perf_counter() - start
        if stats is not None:
            stats["images"] = stats.get("images", 0) + 1
            stats["image_time"] = stats.get("image_time", 0) + duration
        if emit:
            emit("image_done", {"embed": cache_key, "ms": int(duration * 1000)})
    except Exception as exc:  # noqa: BLE001
        logger.exception("图像描述失败 (模型=%s)", vision_model)
        description = f"图像描述失败：{exc}"
        if emit:
            emit("image_error", {"embed": cache_key, "error": str(exc)})

    cache[cache_key] = description
    return description


def iter_block_items(parent):
    """Yield each paragraph and table child within document or table cell in order."""
    if isinstance(parent, Document):
        parent_elm = parent.element.body
    elif isinstance(parent, _Cell):
        parent_elm = parent._tc
    else:
        raise ValueError("Unsupported parent type")

    for child in parent_elm.iterchildren():
        if isinstance(child, CT_P):
            yield Paragraph(child, parent)
        elif isinstance(child, CT_Tbl):
            yield Table(child, parent)


def extract_image_from_run(run) -> List[Tuple[bytes, str, str]]:
    """Return image bytes, mime type, and embed key for each image inside a run."""
    images = []
    blips = run._element.xpath(".//*[local-name()='blip']")
    for blip in blips:
        embed = blip.get(qn("r:embed"))
        if not embed:
            continue
        image_part = run.part.related_parts.get(embed)
        if not image_part:
            continue
        content_type = image_part.content_type  # e.g. image/png
        images.append((image_part.blob, content_type, embed))
    return images


def is_list_paragraph(paragraph: Paragraph) -> Tuple[bool, int]:
    """Detect if paragraph is part of a list; return flag and indent level."""
    pPr = paragraph._p.pPr  # noqa: N816
    if pPr is None or pPr.numPr is None:
        return False, 0
    ilvl = pPr.numPr.ilvl
    level = int(ilvl.val) if ilvl is not None else 0
    return True, level


def render_paragraph(
    paragraph: Paragraph,
    image_cache: Dict[str, str],
    client: OpenAI,
    vision_model: str,
    prompt: str,
    emit: Optional[Callable[[str, Dict], None]] = None,
    stats: Optional[Dict] = None,
) -> List[str]:
    """Convert a paragraph (text + images) to markdown lines."""
    text_parts: List[str] = []
    image_descriptions: List[str] = []
    for run in paragraph.runs:
        if run.text:
            text_parts.append(run.text)
        for img_bytes, content_type, embed_key in extract_image_from_run(run):
            desc = describe_image(
                img_bytes,
                content_type,
                image_cache,
                embed_key,
                client,
                vision_model,
                prompt,
                emit=emit,
                stats=stats,
            )
            image_descriptions.append(desc)

    para_text = "".join(text_parts).strip()
    lines: List[str] = []

    style = paragraph.style.name if paragraph.style else ""
    is_heading = style.startswith("Heading")
    if is_heading:
        try:
            level = int(style.split()[-1])
        except (ValueError, IndexError):
            level = 1
        hashes = "#" * max(1, min(level, 6))
        content = para_text or " "
        lines.append(f"{hashes} {content}".rstrip())
    else:
        is_list, level = is_list_paragraph(paragraph)
        prefix = ""
        if is_list:
            prefix = "  " * level + "- "
        content_line = f"{prefix}{para_text}".rstrip()
        if para_text:
            lines.append(content_line)
        for desc in image_descriptions:
            lines.append(f"{prefix}> 图像内容：{desc}")

    # If paragraph only contained images, ensure we still emit descriptions
    if not lines and image_descriptions:
        for desc in image_descriptions:
            lines.append(f"> 图像内容：{desc}")

    return lines


def render_table(
    table: Table,
    image_cache: Dict[str, str],
    client: OpenAI,
    vision_model: str,
    prompt: str,
    emit: Optional[Callable[[str, Dict], None]] = None,
    stats: Optional[Dict] = None,
) -> str:
    """Render a table to markdown using cell text plus embedded image descriptions."""
    rows_content: List[List[str]] = []
    for row in table.rows:
        row_cells: List[str] = []
        for cell in row.cells:
            cell_lines: List[str] = []
            for item in iter_block_items(cell):
                if isinstance(item, Paragraph):
                    cell_lines.extend(
                        render_paragraph(item, image_cache, client, vision_model, prompt, emit=emit, stats=stats)
                    )
                elif isinstance(item, Table):
                    nested = render_table(item, image_cache, client, vision_model, prompt, emit=emit, stats=stats)
                    cell_lines.append(nested)
            cell_text = " ".join(cell_lines).strip()
            row_cells.append(cell_text)
        rows_content.append(row_cells)

    if not rows_content:
        return ""

    header = rows_content[0]
    md_lines = [
        "| " + " | ".join(header) + " |",
        "| " + " | ".join("---" for _ in header) + " |",
    ]
    for row in rows_content[1:]:
        md_lines.append("| " + " | ".join(row) + " |")
    return "\n".join(md_lines)


async def docx_to_markdown(
    doc_path: str,
    vision_client: OpenAI,
    vision_model: str,
    vision_prompt: str,
    post_client: OpenAI,
    post_model: str,
    post_prompt: str,
    emit: Optional[Callable[[str, Dict], None]] = None,
    post_timeout: float = 30.0,
    raise_on_post_error: bool = True,
) -> Tuple[str, str, Dict[str, float]]:
    """Parse a .docx file, convert text and image understanding into Markdown. (Async)"""
    document = load_docx(doc_path)
    image_cache: Dict[str, str] = {}
    stats: Dict[str, float] = {}

    # 1. Scan document to collect all unique images first
    unique_images = {}  # embed_key -> (bytes, content_type)
    
    # Helper to scan recursive structures
    def scan_images_recursive(parent):
        for child in iter_block_items(parent):
            if isinstance(child, Paragraph):
                for run in child.runs:
                    for img_bytes, ctype, embed in extract_image_from_run(run):
                        if embed not in unique_images:
                            unique_images[embed] = (img_bytes, ctype)
            elif isinstance(child, Table):
                for row in child.rows:
                    for cell in row.cells:
                        scan_images_recursive(cell)

    scan_images_recursive(document)

    # 2. Process images concurrently with semaphore
    if unique_images:
        # Concurrency limit (default 3)
        sem = asyncio.Semaphore(3)
        tasks = []
        for embed_key, (img_bytes, ctype) in unique_images.items():
            tasks.append(
                describe_image_async(
                    img_bytes,
                    ctype,
                    image_cache,
                    embed_key,
                    vision_client,
                    vision_model,
                    vision_prompt,
                    sem,
                    emit,
                    stats
                )
            )
        if tasks:
            await asyncio.gather(*tasks)

    # 3. Render markdown (now using populated cache, so describe_image is instant)
    md_lines: List[str] = []
    for block in iter_block_items(document):
        if isinstance(block, Paragraph):
            md_lines.extend(
                render_paragraph(block, image_cache, vision_client, vision_model, vision_prompt, emit=emit, stats=stats)
            )
        elif isinstance(block, Table):
            md_lines.append(
                render_table(block, image_cache, vision_client, vision_model, vision_prompt, emit=emit, stats=stats)
            )

    raw_md = "\n\n".join([line for line in md_lines if line.strip()])
    fenced_md = enforce_code_fences(raw_md)
    if emit:
        emit(
            "postprocess_start",
            {"model": post_model, "base_url": str(getattr(post_client, "base_url", ""))},
        )
    
    # Start timing post-processing
    t_post = time.perf_counter()
    
    try:
        # Run post-processing in thread to avoid blocking event loop
        post = await asyncio.to_thread(
            postprocess_markdown,
            fenced_md,
            post_client,
            post_model,
            post_prompt,
            timeout=post_timeout,
            raise_on_error=raise_on_post_error,
        )
    except Exception as exc:  # noqa: BLE001
        stats["post_error"] = str(exc)
        if emit:
            emit("post_error", {"error": str(exc)})
        logger.warning("postprocess failed: %s", exc)
        if raise_on_post_error:
            raise
        post = fenced_md
        
    # Calculate post-processing duration
    post_duration = (time.perf_counter() - t_post) * 1000
    stats["post_ms"] = stats.get("post_ms", 0) + post_duration
    
    # Log the duration explicitly
    logger.info("Markdown 整理耗时: %.2fms (模型: %s)", post_duration, post_model)

    post = merge_python_fences(post)
    if emit:
        emit(
            "summary",
            {
                "images": int(stats.get("images", 0)),
                "image_ms": int(stats.get("image_time", 0) * 1000),
                "post_ms": int(stats.get("post_ms", 0)),
            },
        )
    # 如果有图片但整理后丢失“图像内容”，回退未整理版本，避免结果缺失
    if stats.get("images", 0) and "图像内容" not in post:
        logger.warning("postprocess dropped image descriptions, falling back to fenced_md")
        post = fenced_md
    logger.info("docx_to_markdown done: images=%s, md_len=%s", int(stats.get("images", 0)), len(post))
    return post, fenced_md, stats


@app.post("/convert")
async def convert_docx(
    file: UploadFile = File(...),
    api_base: Optional[str] = Form(None),
    api_key: Optional[str] = Form(None),
    vision_model: Optional[str] = Form(None),
    image_api_base: Optional[str] = Form(None),
    image_api_key: Optional[str] = Form(None),
    image_model: Optional[str] = Form(None),
    post_api_base: Optional[str] = Form(None),
    post_api_key: Optional[str] = Form(None),
    post_model: Optional[str] = Form(None),
    image_prompt: Optional[str] = Form(None),
    postprocess_prompt: Optional[str] = Form(None),
):
    if not file.filename.lower().endswith(".docx"):
        raise HTTPException(status_code=400, detail="仅支持 .docx 文件")

    with tempfile.NamedTemporaryFile(delete=False, suffix=".docx") as tmp:
        content = await file.read()
        tmp.write(content)
        tmp_path = tmp.name

    logger.info("开始解析 docx: name=%s size=%s bytes", file.filename, len(content))

    # 构建本次请求使用的 client / 配置
    vision_base = normalize_url(image_api_base or api_base, "图像解析 Base URL", allow_empty=False)
    post_base = normalize_url(post_api_base or api_base, "Markdown 整理 Base URL", allow_empty=False)
    vision_key = image_api_key or api_key
    post_key = post_api_key or api_key
    vision_model_runtime = (image_model or vision_model or "").strip()
    post_model_runtime = (post_model or "").strip()

    if not vision_model_runtime:
        raise HTTPException(status_code=400, detail="图像解析模型不可为空")
    if not post_model_runtime:
        raise HTTPException(status_code=400, detail="Markdown 整理模型不可为空")

    vision_client = build_client(api_key=vision_key, base_url=vision_base, timeout=settings.request_timeout)
    post_client = build_client(api_key=post_key, base_url=post_base, timeout=settings.postprocess_timeout)

    prompt_runtime = image_prompt or settings.image_prompt
    postprocess_runtime = postprocess_prompt or settings.postprocess_prompt

    try:
        markdown, raw_markdown, _stats = await docx_to_markdown(
            tmp_path,
            vision_client,
            vision_model_runtime,
            prompt_runtime,
            post_client,
            post_model_runtime,
            postprocess_runtime,
            raise_on_post_error=True,
            post_timeout=settings.postprocess_timeout,
        )
    except Exception as exc:  # noqa: BLE001
        logger.exception("解析失败: %s", file.filename)
        raise HTTPException(status_code=500, detail=f"解析失败: {exc}") from exc
    finally:
        try:
            os.remove(tmp_path)
        except OSError:
            pass

    logger.info("解析完成 docx: name=%s length=%s chars", file.filename, len(markdown))

    return {"markdown": markdown, "raw_markdown": raw_markdown}


@app.get("/health")
async def health():
    return {"status": "ok"}


def sse_event(event: str, data: Dict) -> str:
    return f"event: {event}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n"


@app.post("/convert/stream")
async def convert_stream(
    request: Request,
    file: UploadFile = File(...),
    api_base: Optional[str] = Form(None),
    api_key: Optional[str] = Form(None),
    vision_model: Optional[str] = Form(None),
    image_api_base: Optional[str] = Form(None),
    image_api_key: Optional[str] = Form(None),
    image_model: Optional[str] = Form(None),
    post_api_base: Optional[str] = Form(None),
    post_api_key: Optional[str] = Form(None),
    post_model: Optional[str] = Form(None),
    image_prompt: Optional[str] = Form(None),
    postprocess_prompt: Optional[str] = Form(None),
):
    if not file.filename.lower().endswith(".docx"):
        raise HTTPException(status_code=400, detail="仅支持 .docx 文件")

    content_bytes = await file.read()
    logger.info("SSE convert start: name=%s size=%s bytes", file.filename, len(content_bytes))

    # SSE 流式：后台线程执行，前端实时事件；若前端不是 SSE 接受，也依然能读到事件文本
    async def sse_gen():
        t0 = time.perf_counter()
        with tempfile.NamedTemporaryFile(delete=False, suffix=".docx") as tmp:
            tmp.write(content_bytes)
            tmp_path = tmp.name

        vision_base = normalize_url(image_api_base or api_base, "图像解析 Base URL", allow_empty=False)
        post_base = normalize_url(post_api_base or api_base, "Markdown 整理 Base URL", allow_empty=False)
        vision_key = image_api_key or api_key
        post_key = post_api_key or api_key
        vision_model_runtime = (image_model or vision_model or "").strip()
        post_model_runtime = (post_model or "").strip()

        if not vision_model_runtime:
            raise HTTPException(status_code=400, detail="图像解析模型不可为空")
        if not post_model_runtime:
            raise HTTPException(status_code=400, detail="Markdown 整理模型不可为空")

        vision_client = build_client(api_key=vision_key, base_url=vision_base, timeout=settings.request_timeout)
        post_client = build_client(api_key=post_key, base_url=post_base, timeout=settings.postprocess_timeout)

        prompt_runtime = image_prompt or settings.image_prompt
        postprocess_runtime = postprocess_prompt or settings.postprocess_prompt
        q: "asyncio.Queue[str]" = asyncio.Queue()
        loop = asyncio.get_running_loop()

        def emit(ev: str, payload: Dict):
            loop.call_soon_threadsafe(q.put_nowait, sse_event(ev, payload))

        async def worker():
            try:
                result = await docx_to_markdown(
                    tmp_path,
                    vision_client,
                    vision_model_runtime,
                    prompt_runtime,
                    post_client,
                    post_model_runtime,
                    postprocess_runtime,
                    emit,
                    settings.postprocess_timeout,
                    True,
                )
                final_md, raw_md, stats = result
                t_end = time.perf_counter()
                await q.put(
                    sse_event(
                        "done",
                        {
                            "markdown": final_md,
                            "raw_markdown": raw_md,
                            "images": final_md.count("图像内容"),
                            "timing_ms": {
                                "total": int((t_end - t0) * 1000),
                                "post_ms": int(stats.get("post_ms", 0)),
                                "image_ms": int(stats.get("image_time", 0) * 1000),
                            },
                        },
                    )
                )
            except Exception as exc:  # noqa: BLE001
                logger.exception("convert stream(sse) failed")
                await q.put(sse_event("error", {"detail": str(exc)}))
            finally:
                try:
                    os.remove(tmp_path)
                except OSError:
                    pass

        # 敏感信息打码
        safe_vision_base = str(vision_base or settings.openai_base_url)
        if "api_key" in safe_vision_base: 
             # 简单的防守，防止 URL 里直接带 key 的情况被打印
             safe_vision_base = re.sub(r'key=[^&]+', 'key=***', safe_vision_base)

        yield sse_event(
            "progress",
            {
                "stage": "start",
                "filename": file.filename,
                "base_url": safe_vision_base,
                "model": vision_model_runtime,
            },
        )
        task = asyncio.create_task(worker())
        last_emit = time.perf_counter()
        while True:
            try:
                ev = await asyncio.wait_for(q.get(), timeout=2)
                yield ev
                last_emit = time.perf_counter()
                if ev.startswith("event: done") or ev.startswith("event: error"):
                    break
            except asyncio.TimeoutError:
                # 保活
                yield sse_event("heartbeat", {})
                # 如果任务已结束且队列为空，退出
                if task.done() and q.empty():
                    break
                # 避免无限等待
                if task.done():
                    break

        await task

    return StreamingResponse(sse_gen(), media_type="text/event-stream")
