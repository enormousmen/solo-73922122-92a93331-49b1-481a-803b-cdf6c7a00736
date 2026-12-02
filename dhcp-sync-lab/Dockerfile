FROM python:3.11-slim

# 演练状态保存在进程内存中，必须单 worker 运行（见 compose 的启动命令）
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY app ./app
COPY wsgi.py .

EXPOSE 8000

# 单 worker + 多线程：仿真器内部有 RLock 保护，线程安全
CMD ["gunicorn", "--bind", "0.0.0.0:8000", "--workers", "1", "--threads", "8", "--timeout", "60", "wsgi:app"]
