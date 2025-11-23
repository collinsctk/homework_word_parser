import asyncio
import base64
import json
import logging
import os
import queue
import re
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
    max_tokens: int = int(os.getenv("VISION_MAX_TOKENS", "256"))
    request_timeout: float = float(os.getenv("REQUEST_TIMEOUT", "60"))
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
        "5) 不修改代码内容；6) 保留图片描述；7) 输出纯 Markdown。",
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


def build_client(api_key: Optional[str], base_url: Optional[str]) -> OpenAI:
    key = api_key or settings.openai_api_key
    url = base_url or settings.openai_base_url
    return OpenAI(api_key=key, base_url=url, timeout=settings.request_timeout)


def postprocess_markdown(
    markdown: str,
    client: OpenAI,
    model: str,
    prompt: str,
) -> str:
    """Send markdown to LLM for light formatting without altering meaning."""
    try:
        response = client.chat.completions.create(
            model=model,
            messages=[
                {"role": "system", "content": prompt},
                {"role": "user", "content": markdown},
            ],
        )
        cleaned = response.choices[0].message.content.strip()
        # 如果明显变短，回退原文以防误删
        if cleaned and len(cleaned) >= 0.5 * len(markdown):
            return cleaned
        return markdown
    except Exception as exc:  # noqa: BLE001
        logger.exception("Markdown 后处理失败")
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


def docx_to_markdown(
    doc_path: str,
    client: OpenAI,
    vision_model: str,
    prompt: str,
    post_prompt: str,
    emit: Optional[Callable[[str, Dict], None]] = None,
) -> str:
    """Parse a .docx file, convert text and image understanding into Markdown."""
    document = load_docx(doc_path)
    image_cache: Dict[str, str] = {}
    md_lines: List[str] = []
    stats: Dict[str, float] = {}

    for block in iter_block_items(document):
        if isinstance(block, Paragraph):
            md_lines.extend(
                render_paragraph(block, image_cache, client, vision_model, prompt, emit=emit, stats=stats)
            )
        elif isinstance(block, Table):
            md_lines.append(
                render_table(block, image_cache, client, vision_model, prompt, emit=emit, stats=stats)
            )

    raw_md = "\n\n".join([line for line in md_lines if line.strip()])
    fenced_md = enforce_code_fences(raw_md)
    post = postprocess_markdown(fenced_md, client, vision_model, post_prompt)
    if emit:
        emit("summary", {"images": int(stats.get("images", 0)), "image_ms": int(stats.get("image_time", 0) * 1000)})
    # 如果有图片但整理后丢失“图像内容”，回退未整理版本，避免结果缺失
    if stats.get("images", 0) and "图像内容" not in post:
        logger.warning("postprocess dropped image descriptions, falling back to fenced_md")
        post = fenced_md
    logger.info("docx_to_markdown done: images=%s, md_len=%s", int(stats.get("images", 0)), len(post))
    return post


@app.post("/convert")
async def convert_docx(
    file: UploadFile = File(...),
    api_base: Optional[str] = Form(None),
    api_key: Optional[str] = Form(None),
    vision_model: Optional[str] = Form(None),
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
    client_runtime = build_client(api_key=api_key, base_url=api_base)
    vision_model_runtime = vision_model or settings.vision_model
    prompt_runtime = image_prompt or settings.image_prompt
    postprocess_runtime = postprocess_prompt or settings.postprocess_prompt

    try:
        markdown = docx_to_markdown(
            tmp_path,
            client_runtime,
            vision_model_runtime,
            prompt_runtime,
            postprocess_runtime,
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

    return {"markdown": markdown}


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
    image_prompt: Optional[str] = Form(None),
    postprocess_prompt: Optional[str] = Form(None),
):
    if not file.filename.lower().endswith(".docx"):
        raise HTTPException(status_code=400, detail="仅支持 .docx 文件")

    content_bytes = await file.read()
    logger.info("SSE convert start: name=%s size=%s bytes", file.filename, len(content_bytes))

    # 若是 SSE，返回简化的流式；否则同步 JSON
    is_sse = "text/event-stream" in request.headers.get("accept", "")

    if not is_sse:
        with tempfile.NamedTemporaryFile(delete=False, suffix=".docx") as tmp:
            tmp.write(content_bytes)
            tmp_path = tmp.name
        try:
            client_runtime = build_client(api_key=api_key, base_url=api_base)
            vision_model_runtime = vision_model or settings.vision_model
            prompt_runtime = image_prompt or settings.image_prompt
            postprocess_runtime = postprocess_prompt or settings.postprocess_prompt
            md = docx_to_markdown(
                tmp_path,
                client_runtime,
                vision_model_runtime,
                prompt_runtime,
                postprocess_runtime,
                emit=None,
            )
            img_count = md.count("图像内容")
            logger.info("convert sync done: name=%s len=%s images=%s", file.filename, len(md), img_count)
            return JSONResponse({"markdown": md, "images": img_count})
        except Exception as exc:  # noqa: BLE001
            logger.exception("convert stream(sync) failed")
            raise HTTPException(status_code=500, detail=f"解析失败: {exc}") from exc
        finally:
            try:
                os.remove(tmp_path)
            except OSError:
                pass

    async def sse_gen():
        t0 = time.perf_counter()
        with tempfile.NamedTemporaryFile(delete=False, suffix=".docx") as tmp:
            tmp.write(content_bytes)
            tmp_path = tmp.name
        yield sse_event(
            "progress",
            {
                "stage": "start",
                "filename": file.filename,
                "base_url": str(api_base or settings.openai_base_url),
                "model": vision_model or settings.vision_model,
            },
        )
        try:
            client_runtime = build_client(api_key=api_key, base_url=api_base)
            vision_model_runtime = vision_model or settings.vision_model
            prompt_runtime = image_prompt or settings.image_prompt
            postprocess_runtime = postprocess_prompt or settings.postprocess_prompt
            md = docx_to_markdown(
                tmp_path,
                client_runtime,
                vision_model_runtime,
                prompt_runtime,
                postprocess_runtime,
                emit=None,
            )
            img_count = md.count("图像内容")
            yield sse_event("summary", {"images": img_count})
            t_end = time.perf_counter()
            yield sse_event(
                "done",
                {
                    "markdown": md,
                    "images": img_count,
                    "timing_ms": {"total": int((t_end - t0) * 1000)},
                },
            )
        except Exception as exc:  # noqa: BLE001
            logger.exception("convert stream(sse) failed")
            yield sse_event("error", {"detail": str(exc)})
        finally:
            try:
                os.remove(tmp_path)
            except OSError:
                pass

    return StreamingResponse(sse_gen(), media_type="text/event-stream")

    async def event_gen():
        t0 = time.perf_counter()
        with tempfile.NamedTemporaryFile(delete=False, suffix=".docx") as tmp:
            tmp.write(content_bytes)
            tmp_path = tmp.name

        client_runtime = build_client(api_key=api_key, base_url=api_base)
        vision_model_runtime = vision_model or settings.vision_model
        prompt_runtime = image_prompt or settings.image_prompt
        postprocess_runtime = postprocess_prompt or settings.postprocess_prompt
        q: "queue.Queue[str]" = queue.Queue()

        def emit(ev: str, payload: Dict):
            q.put(sse_event(ev, payload))

        try:
            yield sse_event(
                "progress",
                {
                    "stage": "start",
                    "filename": file.filename,
                    "base_url": str(getattr(client_runtime, "base_url", "")),
                    "model": vision_model_runtime,
                },
            )
            t_parse = time.perf_counter()
            loop = asyncio.get_event_loop()
            future = loop.run_in_executor(
                None,
                docx_to_markdown,
                tmp_path,
                client_runtime,
                vision_model_runtime,
                prompt_runtime,
                postprocess_runtime,
                emit,
            )
            last_emit = time.perf_counter()
            while True:
                try:
                    ev = q.get(timeout=0.05)
                    yield ev
                    last_emit = time.perf_counter()
                except queue.Empty:
                    if future.done():
                        break
                    now = time.perf_counter()
                    if now - last_emit > 2:
                        yield sse_event("heartbeat", {})
                        last_emit = now
                    continue
            if future.exception():
                err = future.exception()
                logger.exception("docx_to_markdown failed: %s", err)
                yield sse_event("error", {"detail": str(err)})
                return
            markdown = await future
            while not q.empty():
                yield q.get()
            t_end = time.perf_counter()
            yield sse_event(
                "done",
                {
                    "markdown": markdown,
                    "timing_ms": {
                        "total": int((t_end - t0) * 1000),
                        "parse_post": int((t_end - t_parse) * 1000),
                    },
                },
            )
        except Exception as exc:  # noqa: BLE001
            logger.exception("流式转换失败")
            yield sse_event("error", {"detail": str(exc)})
        finally:
            try:
                os.remove(tmp_path)
            except OSError:
                pass

    return StreamingResponse(event_gen(), media_type="text/event-stream")
