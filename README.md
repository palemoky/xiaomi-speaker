<div align="center">
    <img src="https://raw.githubusercontent.com/palemoky/xiaomi-speaker/main/docs/logo.png" alt="Logo" width="100" />

The Voice of Your Code. <br/>你的代码，掷地有声！

# Xiaomi Speaker 智能语音播报系统

通过 Docker 运行的智能语音播报系统，使用 MiService + Edge TTS 实现小米音箱播报任何自定义消息。支持 GitHub Actions 集成、API 调用等多种触发方式。

[![Docker Hub](https://img.shields.io/docker/v/palemoky/xiaomi-speaker?label=Docker%20Hub&logo=docker)](https://hub.docker.com/r/palemoky/xiaomi-speaker)
[![Docker Image Size](https://img.shields.io/docker/image-size/palemoky/xiaomi-speaker/latest)](https://hub.docker.com/r/palemoky/xiaomi-speaker)
[![Tests](https://github.com/palemoky/xiaomi-speaker/actions/workflows/test.yml/badge.svg)](https://github.com/palemoky/xiaomi-speaker/actions/workflows/test.yml)
[![Python 3.15](https://img.shields.io/badge/python-3.15-blue.svg)](https://www.python.org/downloads/)

</div>

## ✨ 功能特性

- 🔊 **语音播报** - 通过小米音箱播报任何自定义消息
- 🎙 **神经语音** - 使用 Edge TTS 生成自然的语音，一个音色读中英混排，无需下载模型
- 🔄 **智能回退** - Edge TTS 不可用时自动使用音箱内置 TTS
- 🔑 **登录持久化** - 自动保存小米账号 token，避免频繁登录，提升稳定性
- 🎯 **GitHub 集成** - 接收 GitHub webhook 事件(workflow_run, workflow_job, check_run)
- 📲 **HTTP API** - 通过 RESTful API 发送自定义通知
- 🔐 **安全认证** - 支持 API Key 和 GitHub Webhook 签名验证
- 🐳 **容器化部署** - Docker 多架构支持(amd64, arm64)
- 📦 **音频缓存** - 自动缓存生成的音频文件，采用 LRU 缓存策略
- 📬 **并发队列** - 采用队列机制，确保消息处理的顺序性和可靠性
- 🚀 **CI/CD** - GitHub Actions 自动化测试和构建

## 📊 系统架构

```mermaid
graph TD
    A[External Trigger] -->|Webhook/API| B[Tailscale Funnel / Cloudflare Tunnel]
    B -->|HTTPS| C[FastAPI Server :2010]
    C -->|Generate| D[Edge TTS]
    D -->|Save| E[Audio Cache]
    C -->|Control| F[MiService]
    E -->|HTTP :1810| G[Static Server]
    G -->|Download| F
    F -->|Play| H[Xiaomi Speaker]

    C -->|Fallback| I[Speaker Built-in TTS]
    I -->|Play| H

    A1[GitHub Actions] -.->|Example| A
    A2[Custom Scripts] -.->|Example| A
    A3[Other Services] -.->|Example| A

    style C fill:#e1f5ff
    style D fill:#d4f1d4
    style G fill:#fff4e1
    style H fill:#ffe1e1
```

## 🚀 快速开始

### 前提条件

- Docker 和 Docker Compose
- 小米音箱
- 小米账号
- Tailscale 或 Cloudflare 账号（可选，用于公网访问）

### 1. 配置环境变量

```bash
cp .env.example .env
vim .env
```

### 2. 填写音箱名称

在 `.env` 的 `MI_DID` 中填写音箱在米家 App 里的设备名称（也支持 UUID 或数字 DID）。

### 3. 启动服务

```bash
docker-compose up -d
```

服务将在以下端口启动：

- Webhook 服务器: `http://localhost:2010`
- 静态文件服务器: `http://localhost:1810`

### 4. 扫码登录小米账号

```bash
docker exec -it speaker python -m src.qr_login
```

终端会显示一个二维码，用米家 App 扫码并确认登录即可，不需要重启服务：命令会通知正在运行的服务立即用新凭证登录，并显示登录结果。二维码 5 分钟内有效，过期或命令报错时重新运行一次。

扫码得到的 `passToken` 是小米直接签发给这台机器的，保存在数据卷里，之后由服务自动续期。请确保 `/app/data` 挂载了持久化卷，否则重建容器后需要重新扫码。

### 5. 测试通知

```bash
curl -X POST http://localhost:2010/webhook/custom \
  -H "Content-Type: application/json" \
  -H "Speaker-API-Secret: your_api_secret" \
  -d '{"message": "测试通知"}'
```

如果配置正确,音箱应该会播报"测试通知"。

### 6. 登录状态与排查

- **凭证单独保存**：`userId`、`passToken` 和 `deviceId` 保存在 `MI_TOKEN_PATH` 同目录下的 `.mi.token.credentials`。短期的 `serviceToken` 过期后，服务会用保存的 `passToken` 自动重新登录，不需要重启。
- **定时保活**：启动时以及之后每隔 `MI_KEEPALIVE_INTERVAL` 秒（默认 6 小时，设为 `0` 关闭）检查一次登录，失效能及时发现。
- **失败可见**：登录失败时 `/webhook/custom` 返回 `503`，`/health` 的返回内容里 `status` 变为 `degraded`、`xiaomi_login` 变为 `failed`（HTTP 状态码仍是 `200`，以免影响依赖容器健康状态的 tunnel）。`/health/ready` 返回同样的内容，但登录失败时状态码是 `503`，Uptime Kuma 等监控工具直接监控这个地址即可。
- **登录失效时**：日志出现 `Xiaomi rejected the passToken` 时，重新运行第 4 步的扫码命令。在小米账号页面修改密码或移除登录设备会让 `passToken` 失效。

不建议再从浏览器 cookie 复制 `passToken`：小米会把在另一台设备上出现的浏览器 `passToken` 判为异常并作废，连同浏览器里的登录一起失效。`MI_USER_ID` / `MI_PASS_TOKEN` 仍然可用，但只在值发生变化时才会覆盖已保存的凭证，使用扫码登录时请留空。

## 🎯 使用场景

### 场景一:自定义脚本通知

在任何脚本中发送语音通知:

```bash
#!/bin/bash
# 备份完成后通知
./backup.sh
if [ $? -eq 0 ]; then
  curl -X POST http://localhost:2010/webhook/custom \
    -H "Content-Type: application/json" \
    -H "Speaker-API-Secret: your_api_secret" \
    -d '{"message": "备份任务完成"}'
fi
```

### 场景二:服务器监控告警

```python
import requests

def send_alert(message):
    requests.post(
        "http://localhost:2010/webhook/custom",
        headers={"Speaker-API-Secret": "your_api_secret"},
        json={"message": message}
    )

# CPU 使用率过高时告警
if cpu_usage > 90:
    send_alert("服务器 CPU 使用率超过 90%")
```

### 场景三:定时任务通知

```bash
# 添加到 crontab
0 9 * * * curl -X POST http://localhost:2010/webhook/custom -H "Content-Type: application/json" -H "Speaker-API-Secret: your_api_secret" -d '{"message": "早上好,开始新的一天"}'
```

### 场景四:GitHub Actions 集成

使用官方 [xiaomi-speaker-action](https://github.com/palemoky/xiaomi-speaker-action) 可以更方便地在 GitHub Actions 中发送通知。

## 🌐 公网访问（可选）

如果需要从公网访问服务（例如在 GitHub Actions 里发送通知），有两种方式：

|            | Tailscale Funnel                   | Cloudflare Tunnel                            |
| ---------- | ---------------------------------- | -------------------------------------------- |
| 需要域名   | 否，使用 `ts.net` 子域名           | 是                                           |
| 配置       | 宿主机上一条命令                   | Zero Trust 后台 + compose 里的 `tunnel` 容器 |
| 未授权请求 | 会到达服务，只靠 `API_SECRET` 拦截 | 配合 Cloudflare Access 可以在边缘拦截        |

> ⚠️ **无论哪种方式都请设置 `API_SECRET`**。未配置时服务会跳过鉴权；使用 Funnel 时地址对整个公网开放，任何知道地址的人都能让音箱播报。

### 方式一：Tailscale Funnel（最简单）

[Tailscale Funnel](https://tailscale.com/kb/1223/funnel) 会给这台机器分配一个固定的 HTTPS 地址，不需要自己的域名，也不需要配置 DNS 或反向代理。

1. **在运行服务的机器上安装并登录 Tailscale**

   ```bash
   curl -fsSL https://tailscale.com/install.sh | sh
   sudo tailscale up
   ```

2. **开启 Funnel，把公网的 443 端口转发到本机的 2010 端口**

   ```bash
   sudo tailscale funnel --bg 2010
   ```

   第一次运行时如果 tailnet 还没有启用 HTTPS 证书或 Funnel，命令会给出一个链接，在浏览器里确认即可。`--bg` 让配置在后台持续生效，重启后也会自动恢复。

3. **查看公网地址并测试**

   ```bash
   tailscale funnel status
   # https://<机器名>.<tailnet 名>.ts.net (Funnel on)

   curl -X POST https://<机器名>.<tailnet 名>.ts.net/webhook/custom \
     -H "Content-Type: application/json" \
     -H "Speaker-API-Secret: your_api_secret" \
     -d '{"message": "公网测试通知"}'
   ```

把这个 `https://<机器名>.<tailnet 名>.ts.net` 地址填到 [xiaomi-speaker-action](https://github.com/palemoky/xiaomi-speaker-action) 的 `webhook_url` 即可。

关闭公网访问：

```bash
sudo tailscale funnel --https=443 off
```

使用这种方式时不需要 `tunnel` 容器，只启动 speaker 即可：

```bash
docker compose up -d speaker
```

### 方式二：Cloudflare Tunnel（更安全）

适合已有域名、希望在请求到达家里之前就完成鉴权的场景。

1. **获取 Tunnel Token**
   - 登录 [Cloudflare Zero Trust Dashboard](https://one.dash.cloudflare.com/)
   - 进入 **Networks** > **Connectors** > **Create a tunnel** > **Select Cloudflared**
   - 命名你的 Tunnel（例如 `xiaomi-speaker`）并保存
   - 在 "Install and run a connector" 页面，找到 Docker 命令中的 token 部分：
     `tunnel run --token <EY...>`
   - 复制这个长字符串 Token

2. **配置 Public Routes**
   - 在 Tunnel 配置页面的 "Published application routes" 标签
   - 添加一个 Hostname（例如 `speaker.yourdomain.com`）
   - **Service** 选择 `HTTP`，URL 填 `localhost:2010`（`docker-compose.yml` 里两个容器都使用宿主机网络）

3. **更新 .env 文件**
   在 `.env` 文件中添加 Token：

   ```bash
   TUNNEL_TOKEN=eyJhIjoi...
   ```

4. **启动服务**

   ```bash
   docker compose up -d
   ```

5. **（推荐）用 Cloudflare Access 保护这个 Hostname**

   在 Zero Trust Dashboard 的 **Access** 里为它创建应用和 Service Token，调用时带上 `CF-Access-Client-Id` 和 `CF-Access-Client-Secret` 请求头（[xiaomi-speaker-action](https://github.com/palemoky/xiaomi-speaker-action) 对应 `cf_client_id` 和 `cf_client_secret` 两个输入）。

## 🔗 相关项目

- [Xiaomi Speaker Action](https://github.com/palemoky/xiaomi-speaker-action) - GitHub Action 集成
- [MiService](https://github.com/yihong0618/MiService) - 小米云服务接口
- [edge-tts](https://github.com/rany2/edge-tts) - 微软 Edge 在线神经语音的 Python 客户端

---

**⭐ 如果这个项目对你有帮助，请给个 Star！**
