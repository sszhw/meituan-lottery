# meituan-lottery

## 1. 环境准备（Python >= 3.10）

```bash
git clone https://github.com/sszhw/meituan-lottery.git
cd meituan-lottery

python3 -m venv .venv
source .venv/bin/activate        # Windows: .venv\Scripts\activate
pip install fastapi uvicorn python-multipart pillow zxing-cpp playwright
```

- **Windows**：自动调用本机已安装的 Microsoft Edge，无需额外安装浏览器。
- **Linux 服务器**：安装系统 Chromium：
  ```bash
  sudo apt update && sudo apt install -y chromium
  ```

## 2. 启动服务

```bash
python web_server.py
```

启动后访问：`http://127.0.0.1:8765`

> 若需公网或局域网访问，建议在前面配置带鉴权的反向代理（如 Nginx / Caddy），不要将 8765 端口直接暴露到公网。

## 3. 使用流程

### 添加与登录账号
1. 在「账号管理」输入框填写备注名，点击 **添加**；
2. 任选一种登录方式（成功后会话自动缓存约 180 天）：
   - **📱 登录**：输入 11 位手机号 → 点击「发送验证码」→ 填写短信验证码 → 点击「确认登录」；
   - **Cookie 导入**：点击「Cookie」按钮，粘贴浏览器 F12 请求头 `Cookie`、Cookie-Editor JSON 或 Playwright `storage_state.json`，点击「导入并在线验证」。
3. 点击 **一键全检** 可随时批量验证所有账号登录态。

### 解析活动与开抢
1. 拖拽/上传美团活动二维码图片，或直接粘贴活动链接点击 **解析链接**；
2. 勾选要参与的账号；
3. 选择执行方式：
   - **立即开抢 / 挂机**：点击「🚀 立即开抢 / 挂机」，后台自动校时倒计时、到点刷新、领每日机会、点转盘抽奖并保存结果截图；
   - **多活动定时预约**：点击「⏰ 加入预约队列（前2分自启）」，平时 0 浏览器内存占用，开抢前 2 分钟自动启动。

### 查看历史与截图
切换到 **历史战绩** 标签页，查看每次抽奖的接口返回与结果截图。

## 4. Linux 后台常驻与结果推送（可选）

复制并修改 `meituan-lottery.service.example`：

```bash
sudo cp meituan-lottery.service.example /etc/systemd/system/meituan-lottery.service
sudo nano /etc/systemd/system/meituan-lottery.service
sudo systemctl daemon-reload
sudo systemctl enable --now meituan-lottery.service
```

如需在抽奖完成后自动推送结果，在 service 文件中取消注释并填写其一：
- `BARK_URL=https://api.day.app/你的Key`
- `NOTIFY_WEBHOOK_URL=http://127.0.0.1:18999/live/你的Token`（接收 JSON `{"title", "message"}`）
