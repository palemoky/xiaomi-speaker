# syntax=docker/dockerfile:1

# ==========================================
# Stage 1: Builder (构建依赖环境)
# ==========================================
FROM python:3.14-slim-bookworm AS builder

WORKDIR /app

# 1. 安装 uv
COPY --from=ghcr.io/astral-sh/uv:latest /uv /bin/uv

# 2. 安装 Python 依赖
# 所有依赖在 amd64 和 arm64 上都有预编译的 wheel，不需要编译器。
# 不预编译字节码：下一步会把 .pyc 全部删掉。
ENV UV_PYTHON_DOWNLOADS=never

COPY pyproject.toml uv.lock ./
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --frozen --no-install-project --no-dev --no-editable

# 3. 优化虚拟环境大小
RUN find /app/.venv -type d -name "__pycache__" -exec rm -rf {} + 2>/dev/null || true \
    && find /app/.venv -type f -name "*.pyc" -delete \
    && find /app/.venv -type f -name "*.pyo" -delete \
    && find /app/.venv -type d -name "tests" -exec rm -rf {} + 2>/dev/null || true \
    && find /app/.venv -type d -name "test" -exec rm -rf {} + 2>/dev/null || true

# ==========================================
# Stage 2: Runtime (运行时环境)
# ==========================================
FROM python:3.14-slim-bookworm

WORKDIR /app

# 1. 从 Builder 复制虚拟环境
COPY --from=builder /app/.venv /app/.venv

# 2. 设置环境变量
ENV PATH="/app/.venv/bin:$PATH"
ENV PYTHONPATH=/app
ENV PYTHONUNBUFFERED=1

# 3. 复制源代码
COPY src ./src

# 4. 创建数据目录
RUN mkdir -p /app/data /app/audio_cache /root/.local/share/piper-voices

# 5. 端口与健康检查
# 用 Python 发请求，镜像里不需要为此安装 curl；HTTP 状态码 >= 400 时抛异常，检查失败。
EXPOSE 1810 2010

HEALTHCHECK --interval=30s --timeout=10s --start-period=10s --retries=3 \
  CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:2010/health', timeout=5)" || exit 1

CMD ["python", "-m", "src.main"]
