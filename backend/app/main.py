import base64
import os
import tempfile
from typing import Dict, List, Optional, Tuple

from docx import Document
from docx.oxml.ns import qn
from docx.oxml.table import CT_Tbl
from docx.oxml.text.paragraph import CT_P
from docx.table import Table, _Cell
from docx.text.paragraph import Paragraph
from fastapi import FastAPI, File, HTTPException, UploadFile
from fastapi.middleware.cors import CORSMiddleware
from openai import OpenAI
from pydantic import BaseModel


class Settings(BaseModel):
    openai_api_key: str = os.getenv("OPENAI_API_KEY", "EMPTY")
    openai_base_url: str = os.getenv("OPENAI_BASE_URL", "http://localhost:9090/v1")
    vision_model: str = os.getenv("VISION_MODEL", "qwen2-vl-7b-instruct-gptq-int4")
    max_tokens: int = int(os.getenv("VISION_MAX_TOKENS", "256"))


settings = Settings()
client = OpenAI(api_key=settings.openai_api_key, base_url=settings.openai_base_url)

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


def describe_image(image_bytes: bytes, content_type: str, cache: Dict[str, str], cache_key: str) -> str:
    """Use the vision model to describe an image; cache repeated embeds to save calls."""
    if cache_key in cache:
        return cache[cache_key]

    data_url = f"data:{content_type};base64,{base64.b64encode(image_bytes).decode('utf-8')}"
    try:
        response = client.chat.completions.create(
            model=settings.vision_model,
            messages=[
                {
                    "role": "user",
                    "content": [
                        {
                            "type": "text",
                            "text": "请描述这张图片的主要内容，并提取其中可见文字。简洁回答。",
                        },
                        {"type": "image_url", "image_url": {"url": data_url}},
                    ],
                }
            ],
            temperature=0.1,
            max_tokens=settings.max_tokens,
        )
        description = response.choices[0].message.content.strip()
    except Exception as exc:  # noqa: BLE001
        description = f"图像描述失败：{exc}"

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
    blips = run._element.xpath(".//a:blip", namespaces=NSMAP)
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


def render_paragraph(paragraph: Paragraph, image_cache: Dict[str, str]) -> List[str]:
    """Convert a paragraph (text + images) to markdown lines."""
    text_parts: List[str] = []
    image_descriptions: List[str] = []
    for run in paragraph.runs:
        if run.text:
            text_parts.append(run.text)
        for img_bytes, content_type, embed_key in extract_image_from_run(run):
            desc = describe_image(img_bytes, content_type, image_cache, embed_key)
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


def render_table(table: Table, image_cache: Dict[str, str]) -> str:
    """Render a table to markdown using cell text plus embedded image descriptions."""
    rows_content: List[List[str]] = []
    for row in table.rows:
        row_cells: List[str] = []
        for cell in row.cells:
            cell_lines: List[str] = []
            for item in iter_block_items(cell):
                if isinstance(item, Paragraph):
                    cell_lines.extend(render_paragraph(item, image_cache))
                elif isinstance(item, Table):
                    nested = render_table(item, image_cache)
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


def docx_to_markdown(doc_path: str) -> str:
    """Parse a .docx file, convert text and image understanding into Markdown."""
    document = Document(doc_path)
    image_cache: Dict[str, str] = {}
    md_lines: List[str] = []

    for block in iter_block_items(document):
        if isinstance(block, Paragraph):
            md_lines.extend(render_paragraph(block, image_cache))
        elif isinstance(block, Table):
            md_lines.append(render_table(block, image_cache))

    return "\n\n".join([line for line in md_lines if line.strip()])


@app.post("/convert")
async def convert_docx(file: UploadFile = File(...)):
    if not file.filename.lower().endswith(".docx"):
        raise HTTPException(status_code=400, detail="仅支持 .docx 文件")

    with tempfile.NamedTemporaryFile(delete=False, suffix=".docx") as tmp:
        content = await file.read()
        tmp.write(content)
        tmp_path = tmp.name

    try:
        markdown = docx_to_markdown(tmp_path)
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=500, detail=f"解析失败: {exc}") from exc
    finally:
        try:
            os.remove(tmp_path)
        except OSError:
            pass

    return {"markdown": markdown}


@app.get("/health")
async def health():
    return {"status": "ok"}
