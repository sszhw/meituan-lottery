# Meituan POS Multi-Account Lottery Console (`meituan-lottery`)

面向美团 POS 粉丝群二维码转盘抽奖的**多账号自动化 Web 控制台**，同时支持 **Windows（Edge）** 与 **Linux 无头服务器（Chromium）** 部署。

> ⚠️ **免责声明**：本项目仅用于学习 Playwright 浏览器自动化与 FastAPI 工程实践。请遵守平台规则，合理使用，切勿用于恶意刷量或违反服务条款的用途。

## 核心特性

- **二维码 / 链接一键解析**：拖拽上传活动二维码图片（`zxing-cpp` 本地离线解码）或粘贴活动链接，自动提取活动 ID、品牌与精准开抢时间。
- **多账号隔离管理**：每个账号独立浏览器 Profile 与持久化会话（有效期最长 ~180 天），支持：
  - **网页 Cookie 导入**（兼容浏览器 F12 `Cookie` 请求头、Cookie-Editor JSON、Playwright `storage_state.json`）；
  - **网页 2 步手机验证码登录**（自动检测风控/滑块并截图提示，绝不绕过人机验证）；
  - **Windows 本地弹窗登录**与一键批量静默存活检测。
- **毫秒级校时 + 自动开抢**：基于服务端 HTTP `Date` 校准时钟偏差，支持多账号错峰并发、到点循环刷新解锁、自动领取「每日登录」机会、自动点击转盘并保存结果截图。
- **多活动 0 内存预约队列**：可一次预约多个不同时间的活动，平时零浏览器内存占用，开抢前 2 分钟自动拉起无头浏览器开抢（持久化在 `schedules.json`）。
- **结果自动推送**：支持通过 `BARK_URL` 或 `NOTIFY_WEBHOOK_URL`（JSON `{title, message}`）在抽奖结束后自动汇总每个账号的中奖结果并推送。
- **透明玻璃风格 & 反向代理友好**：前端自动适配子路径反代（如 `/meituan/`）与 iframe 透明嵌入，自适应高度，支持深浅色自动同步。

## 快速开始

### 1. 安装依赖（Python >= 3.10）

```bash
python3 -m venv .venv
source .venv/bin/activate   # Windows: .venv\Scripts\activate
pip install fastapi uvicorn python-multipart pillow zxing-cpp playwright
```

- **Linux 服务器**：安装系统 Chromium（如 `sudo apt install chromium`），程序会自动检测 `/usr/bin/chromium` 并以无头模式运行。
- **Windows**：自动调用本机已安装的 Microsoft Edge。

### 2. 启动控制台

```bash
python web_server.py
```

默认监听 `http://127.0.0.1:8765`（建议在公网或局域网环境下前置 Nginx / Caddy / Basic Auth 反向代理保护，勿直接裸奔公网）。

### 3. Linux systemd 后台常驻

参考仓库中的 [`meituan-lottery.service.example`](./meituan-lottery.service.example) 配置 systemd 服务与可选通知环境变量（`BARK_URL` 或 `NOTIFY_WEBHOOK_URL`）。

## License

[MIT](./LICENSE)
