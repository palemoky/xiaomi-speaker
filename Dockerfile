# syntax=docker/dockerfile:1

# ==========================================
# Stage 1: Builder (构建依赖环境)
# ==========================================
FROM python:3.15-slim-bookworm AS builder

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

# 3. 删掉运行时不会加载的文件
RUN <<'EOF'
set -eux

# miservice-fork 和 edge-tts 声明了这些依赖，但只有它们的命令行工具（micli、edge-tts）用得到，服务不导入。
uv pip uninstall --python /app/.venv rich pygments markdown-it-py mdurl mutagen setuptools tabulate

find /app/.venv -depth -type d \( -name __pycache__ -o -name tests -o -name test \) -exec rm -rf {} +
find /app/.venv -type f \( -name '*.pyc' -o -name '*.pyo' \) -delete
EOF

# 4. 确认删减之后依赖还能导入，Edge TTS 的请求还能构造出来（不联网）。
# 依赖升级后如果开始用到上面删掉的包，构建会在这里失败，而不是到运行时才出错。
RUN /app/.venv/bin/python -B - <<'EOF'
import aiohttp, edge_tts, fastapi, miservice, qrcode, uvicorn

edge_tts.Communicate("你好 hello", "zh-CN-XiaoxiaoNeural", rate="+0%", volume="+0%")
EOF

# ==========================================
# Stage 2: Runtime (运行时环境)
# ==========================================
FROM python:3.15-slim-bookworm

WORKDIR /app

# 1. 从 Builder 复制虚拟环境
COPY --from=builder /app/.venv /app/.venv

# 2. 设置环境变量
ENV PATH="/app/.venv/bin:$PATH"
ENV PYTHONPATH=/app
ENV PYTHONUNBUFFERED=1

# 3. 复制源代码
COPY src ./src

# 镜像里的源码没有作为包安装，也没有 git 历史，版本号由构建参数传入（发布时是 git tag）。
# 放在依赖和源码之后，版本号变化不会让前面的层缓存失效。
ARG VERSION=unknown
ENV APP_VERSION=${VERSION}

# 4. 创建数据目录
RUN mkdir -p /app/data /app/audio_cache

# 5. 端口与健康检查
# 用 Python 发请求，镜像里不需要为此安装 curl；HTTP 状态码 >= 400 时抛异常，检查失败。
EXPOSE 1810 2010

HEALTHCHECK --interval=30s --timeout=10s --start-period=10s --retries=3 \
  CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:2010/health', timeout=5)" || exit 1

CMD ["python", "-m", "src.main"]
