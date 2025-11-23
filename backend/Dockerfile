FROM python:3.11-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

WORKDIR /app
COPY backend/requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt

COPY backend/app ./app

ENV OPENAI_BASE_URL=http://host.docker.internal:9090/v1
ENV OPENAI_API_KEY=EMPTY
ENV VISION_MODEL=qwen2-vl-7b-instruct-gptq-int4

EXPOSE 8000
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000"]
