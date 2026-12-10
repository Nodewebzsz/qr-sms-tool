# 二维码短信指令提取器

> 完整的使用步骤、状态说明与常见问题见 [docs/user-guide.md](docs/user-guide.md)。

## 在线使用

https://8765-agqwwxd6iygdjxxwxvwcjnnx6q.instabox.tech/[打开公开工具](https://8765-agqwwxd6iygdjxxwxvwcjnnx6q.instabox.tech/)

在线使用时，二维码图片会发送到该工具服务器的内存中处理；请只在你信任的实例上传一次性验证二维码。

这个轻量网页工具也可在本机运行。选择、拖入或粘贴 Google 验证二维码截图后，自动在内存中识别链接、触发验证页进入“转圈待验证”状态并在后台保持等待 5 分钟，同时提取出「接收号码」和「发送内容」。用手机发完短信后，原电脑上的 Google 二维码页面即可自动跳转完成验证。工具绝不自动发送短信，也不保存截图、验证链接或短信内容。

## 快速启动教程

### 前置要求
- **Python 3.10+**
- 浏览器（**二选一**，无需强制安装 Google Chrome）：
  - 本机已安装 **Chrome / Microsoft Edge / Brave / Arc / Chromium** 任意一款（启动后自动识别）；
  - 若均未安装，只需运行一次 `python3 -m playwright install chromium` 使用内置无头内核。

### 1. 首次安装依赖（只需执行一次）

打开终端，进入项目目录并安装依赖：

```bash
cd /Users/zszweb/Desktop/qr-sms-tool
python3 -m pip install -r requirements.txt
# 若电脑未安装 Chrome / Edge 等浏览器，再额外执行这一行下载内置无头内核：
python3 -m playwright install chromium
```

### 2. 启动本机服务

```bash
cd /Users/zszweb/Desktop/qr-sms-tool
python3 app.py
```

启动后在浏览器打开：<http://127.0.0.1:8765>

> **提示**：
> - 停止服务：在终端按 `Ctrl + C`。
> - 端口被占用时可指定其他端口，例如：`PORT=8766 python3 app.py`（随后访问 <http://127.0.0.1:8766>）。
> - 如需指定特定浏览器路径，可设置环境变量启动：`CHROME_PATH="/你的浏览器路径" python3 app.py`。
> - 若电脑浏览器通过本地代理访问 Google，建议启动时配置相同代理以保持出口 IP 一致：`PROXY_URL="http://127.0.0.1:7890" python3 app.py`（也可通过 `SESSION_TTL_SECONDS=300` 调整后台保活时长）。

### 3. 日常使用步骤

1. 在 Google 验证页截取**最新生成**的二维码（建议直接复制截图，二维码一般仅几分钟有效）。
2. 打开本工具页面，按 `⌘V`（Windows 按 `Ctrl+V`）直接粘贴，或拖拽/点击上传图片。若为整屏大图，可直接在预览图上拖拽框选二维码局部区域自动重识别。
3. 右侧「提取结果」显示出 **接收号码** 和 **发送内容**，同时顶部横幅提示「验证页已在后台保持转圈等待（剩余 05:00）」；点击复制按钮（或按 `C` 复制内容、`N` 复制号码、`Esc` 清屏），核对无误后用手机发送短信。
4. 短信发出后保持等待，顶部横幅会自动切换为「验证已完成」，电脑上的原 Google 二维码页面随即自动跳转；如需提前结束，可点击横幅右侧的「停止等待」。

## Docker Compose 部署

镜像已内置 Python 3.12 与 Playwright Chromium，无需宿主机安装 Chrome：

```bash
docker compose up -d
```

启动后访问：<http://127.0.0.1:8765>（默认仅绑定宿主机 `127.0.0.1`）。停止服务可执行 `docker compose down`。

### 构建并推送多架构镜像到 Docker Hub

```bash
docker login
docker buildx build \
  --platform linux/amd64,linux/arm64 \
  -t zszken/qr-sms-tool:latest \
  --push .
```

## 安全与适用范围

- 支持 PNG、JPEG、WebP，单张图片最大 8 MB。
- 支持 Google 二维码中的 `g.co/verify/...` 短链接，即使二维码省略了 `https://`。
- 本地启动默认仅监听 `127.0.0.1`，浏览器访问资源限制在 Google 账号验证域名；公开站点的访问权限与运行环境由部署者管理。
- 若遇到 Google 限制自动浏览器，页面会提供验证链接供你在正常浏览器中手动查看；若二维码已过期会即时提示重新生成。
