"""Meituan POS Campaign persistent-login tester & scheduled lottery helper.

Usage:
    uv run python meituan_tool.py login [--url <campaign_url>]
    uv run python meituan_tool.py check [--url <campaign_url>] [--show]
    uv run python meituan_tool.py run [--url <url> | --image <qr.png> | --clipboard] [--lead-ms 0] [--headless] [--dry-run]
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

from PIL import Image, ImageGrab
from playwright.sync_api import BrowserContext, Page, Response, sync_playwright
import zxingcpp

DEFAULT_URL = (
    "https://pos.meituan.com/web/user/campaign/main/%7BtenantId%7D/%7BcampaignId%7D"
    "?poiId=0&tenantId=10089103&poiType=1&orgId=230546&campaignType=50003"
    "&campaignId=1013525445&from=qrcode&customChannel=-1"
)

PROJECT_DIR = Path(__file__).resolve().parent
PROFILE_DIR = PROJECT_DIR / "browser_profile"
RESULTS_DIR = PROJECT_DIR / "results"

WATCH_API_SUFFIXES = (
    "/api/v1/crm/frontend/campaign/display",
    "/api/v1/crm/frontend/campaign/available-card-count",
    "/api/v1/crm/frontend/campaign/query-user-campaign-assets",
    "/api/v1/crm/frontend/campaign/task/list",
    "/api/v1/crm/frontend/campaign/task/participate/pre-verify",
    "/api/v1/crm/frontend/campaign/task/participate",
    "/api/v1/crm/frontend/campaign/interactive/take-interactive-task",
    "/api/v1/crm/frontend/campaign/participate/pre-verify",
    "/api/v1/crm/frontend/campaign/draw/receive",
    "/api/v1/crm/frontend/campaign/interactive/apply",
    "/api/v1/crm/frontend/campaign/award-results",
)


def fmt_ts_ms(ts_ms: int | float | None) -> str:
    if not ts_ms:
        return "N/A"
    dt = datetime.fromtimestamp(ts_ms / 1000, tz=timezone.utc).astimezone()
    return dt.strftime("%Y-%m-%d %H:%M:%S %Z")


def fmt_cookie_expiry(expires: float) -> str:
    if not expires or expires <= 0:
        return "Session（关闭浏览器即失效）"
    now = time.time()
    dt = datetime.fromtimestamp(expires, tz=timezone.utc).astimezone()
    delta_hours = (expires - now) / 3600
    if delta_hours < 0:
        return f"{dt.strftime('%Y-%m-%d %H:%M:%S')} (已过期)"
    if delta_hours < 48:
        return f"{dt.strftime('%Y-%m-%d %H:%M:%S')} (约 {delta_hours:.1f} 小时)"
    return f"{dt.strftime('%Y-%m-%d %H:%M:%S')} (约 {delta_hours / 24:.1f} 天)"


def mask_value(val: str) -> str:
    if not val:
        return ""
    if len(val) <= 8:
        return "*" * len(val)
    return f"{val[:4]}...{val[-4:]} (len={len(val)})"


def decode_qr_from_pil(img: Image.Image) -> str | None:
    """Decode QR URL from a PIL image, preferring Meituan campaign links."""
    rgb = img.convert("RGB")
    results = zxingcpp.read_barcodes(rgb)
    if not results:
        # Fallback: upscale small images or try grayscale
        gray = img.convert("L")
        results = zxingcpp.read_barcodes(gray)
    if not results:
        return None
    texts = [r.text.strip() for r in results if r.text and r.text.strip()]
    for t in texts:
        if "meituan.com" in t:
            return t
    for t in texts:
        if t.startswith(("http://", "https://")):
            return t
    return texts[0] if texts else None


def decode_qr_from_file(image_path: str | Path) -> str:
    path = Path(str(image_path).strip().strip('"').strip("'"))
    if not path.exists():
        raise FileNotFoundError(f"找不到图片文件: {path}")
    with Image.open(path) as img:
        url = decode_qr_from_pil(img)
    if not url:
        raise ValueError(f"未能从图片中识别出二维码: {path}")
    return url


def decode_from_clipboard() -> str | None:
    """Read QR image, copied image file, or URL text from Windows clipboard."""
    clip = ImageGrab.grabclipboard()
    if isinstance(clip, Image.Image):
        return decode_qr_from_pil(clip)
    if isinstance(clip, list):
        for item in clip:
            p = Path(item)
            if p.is_file() and p.suffix.lower() in (".png", ".jpg", ".jpeg", ".bmp", ".webp"):
                url = decode_qr_from_file(p)
                if url:
                    return url
    # Fallback: check if clipboard holds plain text URL via tkinter
    try:
        import tkinter as tk

        root = tk.Tk()
        root.withdraw()
        text = root.clipboard_get().strip()
        root.destroy()
        if text.startswith(("http://", "https://")):
            return text
    except Exception:
        pass
    return None


def resolve_campaign_url(url: str | None, image: str | None, use_clipboard: bool, dry_run: bool) -> str:
    if url:
        return url.strip()
    if image:
        decoded = decode_qr_from_file(image)
        print(f"🔍 已从图片识别出链接:\n   {decoded}")
        return decoded
    if use_clipboard:
        decoded = decode_from_clipboard()
        if not decoded:
            raise ValueError("剪贴板里没有识别到二维码图片或活动链接，请先在微信里复制二维码图片或截图。")
        print(f"📋 已从剪贴板识别出链接:\n   {decoded}")
        return decoded
    if dry_run:
        return DEFAULT_URL

    # Interactive mode (great for double-clicking 开始抢抽.bat)
    print("💡 支持 3 种方式提供新一期活动：")
    print("   1) 在微信里【复制二维码图片】或截图后，直接按 Enter（自动识别剪贴板）")
    print("   2) 直接把二维码图片拖进本窗口后按 Enter")
    print("   3) 直接粘贴 https://... 活动链接后按 Enter")
    while True:
        raw = input("\n>>> 请直接按 Enter（读剪贴板），或拖入图片 / 粘贴链接: ").strip()
        if not raw:
            try:
                decoded = decode_from_clipboard()
            except Exception as exc:
                print(f"⚠️ 读取剪贴板失败: {exc}")
                continue
            if decoded:
                print(f"📋 已从剪贴板识别出链接:\n   {decoded}")
                return decoded
            print("⚠️ 剪贴板里暂未识别到二维码图片或链接，请重新复制二维码图片后再按 Enter。")
            continue

        cleaned = raw.strip('"').strip("'")
        if cleaned.startswith(("http://", "https://")):
            return cleaned
        if Path(cleaned).is_file():
            try:
                decoded = decode_qr_from_file(cleaned)
                print(f"🔍 已从图片识别出链接:\n   {decoded}")
                return decoded
            except Exception as exc:
                print(f"⚠️ 识别图片失败: {exc}")
                continue
        print("⚠️ 输入既不是链接也不是有效的本地图片路径，请重试。")


def inspect_auth_storage(context: BrowserContext, page: Page) -> None:
    cookies = [
        c
        for c in context.cookies()
        if "meituan" in c.get("domain", "").lower() or "dianping" in c.get("domain", "").lower()
    ]
    print("\n=== 1. Cookie 列表与有效期 ===")
    if not cookies:
        print("  (未检测到 meituan/dianping 相关 Cookie)")
    else:
        for c in sorted(cookies, key=lambda x: (x.get("domain", ""), x.get("name", ""))):
            name = c.get("name", "")
            domain = c.get("domain", "")
            exp = fmt_cookie_expiry(c.get("expires", -1))
            flags = []
            if c.get("httpOnly"):
                flags.append("HttpOnly")
            if c.get("secure"):
                flags.append("Secure")
            flag_str = f" [{', '.join(flags)}]" if flags else ""
            print(f"  - {name} ({domain}){flag_str} -> 过期时间: {exp}")

    print("\n=== 2. LocalStorage / SessionStorage 键名 ===")
    try:
        storage_info = page.evaluate(
            """() => {
                const ls = [];
                for (let i = 0; i < localStorage.length; i++) {
                    const k = localStorage.key(i);
                    const v = localStorage.getItem(k) || "";
                    ls.push({ key: k, length: v.length });
                }
                const ss = [];
                for (let i = 0; i < sessionStorage.length; i++) {
                    const k = sessionStorage.key(i);
                    const v = sessionStorage.getItem(k) || "";
                    ss.push({ key: k, length: v.length });
                }
                return { ls, ss };
            }"""
        )
        ls_items = storage_info.get("ls", [])
        ss_items = storage_info.get("ss", [])
        print(f"  localStorage ({len(ls_items)} 项):")
        for item in ls_items:
            print(f"    - {item['key']} (len={item['length']})")
        print(f"  sessionStorage ({len(ss_items)} 项):")
        for item in ss_items:
            print(f"    - {item['key']} (len={item['length']})")
    except Exception as exc:
        print(f"  读取 Storage 失败: {exc}")


def attach_api_observer(page: Page, captured: dict[str, Any], live_log: bool = False) -> None:
    def on_response(resp: Response) -> None:
        url = resp.url
        parsed = urlparse(url)
        path = parsed.path
        if not any(path.endswith(suffix) for suffix in WATCH_API_SUFFIXES):
            return
        try:
            body = resp.json()
        except Exception:
            body = {"_raw_status": resp.status}

        server_date = resp.headers.get("date")
        server_offset_ms = None
        if server_date:
            try:
                server_ts_ms = parsedate_to_datetime(server_date).timestamp() * 1000
                server_offset_ms = server_ts_ms - (time.time() * 1000)
            except Exception:
                pass

        req_headers = resp.request.headers
        auth_headers = {
            k: mask_value(v)
            for k, v in req_headers.items()
            if any(tok in k.lower() for tok in ("token", "auth", "cookie", "user", "member", "openid", "session"))
        }
        entry = {
            "status": resp.status,
            "auth_headers": auth_headers,
            "body": body,
            "server_offset_ms": server_offset_ms,
            "captured_at": time.time(),
        }
        captured[path] = entry

        if live_log and any(
            k in path for k in ("task/participate", "take-interactive-task", "draw/receive", "interactive/apply", "award-results")
        ):
            print(f"\n[接口响应] {path} (HTTP {resp.status})")
            print(f"  {json.dumps(body, ensure_ascii=False)[:600]}")

    page.on("response", on_response)


def get_available_chances(captured: dict[str, Any]) -> int:
    assets_resp = captured.get("/api/v1/crm/frontend/campaign/query-user-campaign-assets")
    if not assets_resp:
        return 0
    assets = ((assets_resp.get("body") or {}).get("data") or {}).get("assets") or []
    total = 0
    for item in assets:
        if item.get("marketingItemCode") == "chou_jiang_ji_hui" or item.get("type") == 62:
            total += int(item.get("availableMarketingItemAmount") or item.get("amount") or 0)
    return total


def is_logged_in(captured: dict[str, Any]) -> bool:
    card = captured.get("/api/v1/crm/frontend/campaign/available-card-count")
    if not card:
        return False
    body = card.get("body") or {}
    msg = body.get("message") or body.get("msg") or ""
    return "token为空" not in str(msg) and body.get("code") in (0, 200, "0", "200")


def print_captured_apis(captured: dict[str, Any]) -> None:
    print("\n=== 3. 核心接口检测结果 ===")
    if not captured:
        print("  (未捕获到核心接口响应，请确认页面是否已加载完成)")
        return

    display = captured.get("/api/v1/crm/frontend/campaign/display")
    if display:
        data = (display.get("body") or {}).get("data") or {}
        info = data.get("campaignInfo") or {}
        status_info = data.get("statusInfo") or {}
        print("  [display]")
        print(f"    活动名称: {info.get('name')}")
        print(f"    活动 ID : {info.get('id')}")
        print(f"    开始时间: {fmt_ts_ms(info.get('startTime'))}")
        print(f"    结束时间: {fmt_ts_ms(info.get('endTime'))}")
        print(f"    当前状态: {status_info.get('title')} ({status_info.get('subTitle')})")

    card = captured.get("/api/v1/crm/frontend/campaign/available-card-count")
    if card:
        body = card.get("body") or {}
        print("  [available-card-count]")
        print(f"    响应摘要: {json.dumps(body, ensure_ascii=False)[:300]}")
        print(f"    登录态判定: {'✅ 已登录有效' if is_logged_in(captured) else '❌ 未登录或已失效'}")

    assets = captured.get("/api/v1/crm/frontend/campaign/query-user-campaign-assets")
    if assets:
        body = assets.get("body") or {}
        print("  [query-user-campaign-assets]")
        print(f"    当前可用抽奖次数: {get_available_chances(captured)}")
        print(f"    响应摘要: {json.dumps(body, ensure_ascii=False)[:350]}")


def launch_context(playwright: Any, headless: bool) -> BrowserContext:
    PROFILE_DIR.mkdir(parents=True, exist_ok=True)
    return playwright.chromium.launch_persistent_context(
        user_data_dir=str(PROFILE_DIR),
        channel="msedge",
        headless=headless,
        viewport={"width": 430, "height": 900},
        locale="zh-CN",
    )


def cmd_login(url: str) -> None:
    print(f"持久化目录: {PROFILE_DIR}")
    print(f"打开活动页: {url}")
    print("\n请在弹出的 Edge 窗口里自行完成【手机号 + 验证码】登录。")
    print("登录完成后，可以刷新一下页面，再回到这里按 Enter 保存并检测登录态...")

    captured: dict[str, Any] = {}
    with sync_playwright() as p:
        context = launch_context(p, headless=False)
        page = context.pages[0] if context.pages else context.new_page()
        attach_api_observer(page, captured)
        page.goto(url, wait_until="domcontentloaded", timeout=60000)

        try:
            input("\n>>> 登录完成后请按 Enter 继续检测（Ctrl+C 取消）: ")
        except KeyboardInterrupt:
            print("\n已取消。")
            context.close()
            return

        captured.clear()
        print("\n正在刷新页面以验证登录后的接口与 Cookie...")
        page.reload(wait_until="networkidle", timeout=60000)
        page.wait_for_timeout(1500)

        inspect_auth_storage(context, page)
        print_captured_apis(captured)
        context.close()

    print("\n✅ 浏览器已关闭，登录态已保存在本地目录。你可以运行 `check` 或 `run` 命令！")


def cmd_check(url: str, show: bool) -> None:
    if not PROFILE_DIR.exists():
        print(f"尚未找到持久化目录 {PROFILE_DIR}，请先运行 `login` 命令登录。")
        sys.exit(1)

    parsed = urlparse(url)
    qs = parse_qs(parsed.query)
    print(f"正在使用已保存的登录态重新打开页面 (campaignId={qs.get('campaignId', ['?'])[0]})...")

    captured: dict[str, Any] = {}
    with sync_playwright() as p:
        context = launch_context(p, headless=not show)
        page = context.pages[0] if context.pages else context.new_page()
        attach_api_observer(page, captured)
        page.goto(url, wait_until="networkidle", timeout=60000)
        page.wait_for_timeout(2000)

        inspect_auth_storage(context, page)
        print_captured_apis(captured)
        context.close()


def wait_until_server_time(target_ts_ms: float, server_offset_ms: float, lead_ms: int) -> None:
    """Wait accurately until estimated server time reaches target_ts_ms - lead_ms."""
    trigger_ms = target_ts_ms - lead_ms
    last_sec = -1
    while True:
        now_server_ms = time.time() * 1000 + server_offset_ms
        remain_ms = trigger_ms - now_server_ms
        if remain_ms <= 0:
            break
        remain_sec = int(remain_ms // 1000)
        if remain_sec != last_sec:
            last_sec = remain_sec
            mins, secs = divmod(remain_sec, 60)
            hrs, mins = divmod(mins, 60)
            print(
                f"\r⏳ 距离开抢还有 {hrs:02d}:{mins:02d}:{secs:02d} (服务器时间偏差约 {server_offset_ms:+.0f}ms)...",
                end="",
                flush=True,
            )
        if remain_ms > 2000:
            time.sleep(0.5)
        elif remain_ms > 100:
            time.sleep(0.05)
        else:
            time.sleep(0.005)
    print("\n🚀 到点！开始执行刷新、领机会与抽奖...")


def try_claim_and_draw(page: Page, captured: dict[str, Any], dry_run: bool) -> None:
    task_btn = page.locator("common-task-card common-button .btn").first
    wheel_btn = page.locator("lottery-rotating-table .turntable-btn").first

    task_count = task_btn.count()
    wheel_count = wheel_btn.count()
    wheel_cls = wheel_btn.get_attribute("class") if wheel_count else ""
    task_txt = (task_btn.inner_text().strip() if task_count else "")
    chances = get_available_chances(captured)

    print(f"\n[页面元素检查]")
    print(f"  - 任务按钮: {'找到' if task_count else '未找到'} (文案: {task_txt!r})")
    print(f"  - 转盘 GO : {'找到' if wheel_count else '未找到'} (class: {wheel_cls!r})")
    print(f"  - 当前次数: {chances}")

    if dry_run:
        print("\n🧪 [演练模式 --dry-run] 已验证元素定位与接口读取正常，不执行真实点击。")
        return

    if chances <= 0 and task_count > 0:
        print(f"👉 尝试点击任务按钮 ({task_txt!r}) 领取抽奖机会...")
        try:
            task_btn.scroll_into_view_if_needed(timeout=3000)
            task_btn.click(timeout=3000)
            page.wait_for_timeout(1200)
        except Exception as exc:
            print(f"  ⚠️ 点击任务按钮失败: {exc}")

        chances = get_available_chances(captured)
        print(f"  点击后检测可用抽奖次数: {chances}")

    if wheel_count > 0:
        wheel_cls = wheel_btn.get_attribute("class") or ""
        if "disabled" in wheel_cls:
            print("  ⚠️ 转盘按钮仍处于 disabled 状态，尝试再刷新一次页面...")
            page.reload(wait_until="networkidle", timeout=30000)
            page.wait_for_timeout(800)
            wheel_cls = wheel_btn.get_attribute("class") or ""

        print(f"🎯 尝试点击转盘 GO 按钮 (class={wheel_cls!r})...")
        try:
            wheel_btn.scroll_into_view_if_needed(timeout=3000)
            wheel_btn.click(timeout=3000)
            page.wait_for_timeout(3500)
        except Exception as exc:
            print(f"  ⚠️ 点击转盘按钮失败: {exc}")

    RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    shot_path = RESULTS_DIR / f"lottery_{ts}.png"
    page.screenshot(path=str(shot_path), full_page=False)
    print(f"\n📸 已保存当前页面截图: {shot_path}")


def cmd_run(url: str, lead_ms: int, headless: bool, dry_run: bool) -> None:
    if not PROFILE_DIR.exists():
        print(f"尚未找到持久化目录 {PROFILE_DIR}，请先运行 `uv run python meituan_tool.py login` 登录。")
        sys.exit(1)

    captured: dict[str, Any] = {}
    with sync_playwright() as p:
        context = launch_context(p, headless=headless)
        page = context.pages[0] if context.pages else context.new_page()
        attach_api_observer(page, captured, live_log=True)

        print(f"\n正在打开活动页: {url}")
        page.goto(url, wait_until="networkidle", timeout=60000)
        page.wait_for_timeout(1500)

        print_captured_apis(captured)

        if not is_logged_in(captured):
            print("\n❌ 当前登录态已失效，请先运行 `uv run python meituan_tool.py login` 重新登录！")
            context.close()
            sys.exit(1)

        display = captured.get("/api/v1/crm/frontend/campaign/display") or {}
        info = ((display.get("body") or {}).get("data") or {}).get("campaignInfo") or {}
        status_info = ((display.get("body") or {}).get("data") or {}).get("statusInfo") or {}
        start_time = info.get("startTime")
        end_time = info.get("endTime")
        server_offset_ms = display.get("server_offset_ms") or 0.0

        now_server_ms = time.time() * 1000 + server_offset_ms

        if not dry_run:
            if end_time and now_server_ms > end_time:
                print(f"\n⚠️ 该活动已于 {fmt_ts_ms(end_time)} 结束 ({status_info.get('title')})，请换成新一期活动链接。")
                context.close()
                return

            if start_time and now_server_ms < start_time:
                print(f"\n⏰ 活动将于 {fmt_ts_ms(start_time)} 开始，保持页面在线等待中（请勿关闭窗口）...")
                wait_until_server_time(start_time, server_offset_ms, lead_ms=lead_ms)

                for attempt in range(1, 13):
                    captured.clear()
                    page.reload(wait_until="networkidle", timeout=30000)
                    page.wait_for_timeout(400)
                    new_display = captured.get("/api/v1/crm/frontend/campaign/display") or {}
                    new_status = ((new_display.get("body") or {}).get("data") or {}).get("statusInfo") or {}
                    title = new_status.get("title") or ""
                    if "未开始" not in title:
                        print(f"✅ 第 {attempt} 次刷新：活动已开启！")
                        break
                    print(f"  第 {attempt} 次刷新仍显示『{title}』，300ms 后重试...")
                    page.wait_for_timeout(300)

        try_claim_and_draw(page, captured, dry_run=dry_run)

        if not headless and not dry_run:
            try:
                input("\n>>> 流程结束（如遇验证码可在窗口中手动处理），按 Enter 关闭浏览器: ")
            except KeyboardInterrupt:
                pass
        context.close()


def main() -> None:
    parser = argparse.ArgumentParser(description="美团活动持久化登录与到点抽奖辅助工具")
    sub = parser.add_subparsers(dest="command", required=True)

    p_login = sub.add_parser("login", help="弹出 Edge 浏览器手动登录并保存持久化登录态")
    p_login.add_argument("--url", default=DEFAULT_URL, help="美团活动链接")

    p_check = sub.add_parser("check", help="关闭重开后验证登录态是否维持及 Cookie 有效期")
    p_check.add_argument("--url", default=DEFAULT_URL, help="美团活动链接")
    p_check.add_argument("--show", action="store_true", help="显示浏览器窗口（默认无头静默检测）")

    p_run = sub.add_parser("run", help="读取活动开始时间，到点自动刷新、领机会并点击转盘抽奖")
    p_run.add_argument("--url", default=None, help="新一期美团活动链接")
    p_run.add_argument("--image", default=None, help="包含活动二维码的图片路径")
    p_run.add_argument("--clipboard", action="store_true", help="直接从剪贴板读取二维码图片或链接")
    p_run.add_argument("--lead-ms", type=int, default=0, help="提前触发刷新的毫秒数（默认 0）")
    p_run.add_argument("--headless", action="store_true", help="无头静默运行（默认显示窗口，方便看结果或处理验证码）")
    p_run.add_argument("--dry-run", action="store_true", help="演练模式：只检测登录态和按钮定位，不执行真实点击")

    args = parser.parse_args()
    if args.command == "login":
        cmd_login(args.url)
    elif args.command == "check":
        cmd_check(args.url, show=args.show)
    elif args.command == "run":
        target_url = resolve_campaign_url(
            url=args.url,
            image=args.image,
            use_clipboard=args.clipboard,
            dry_run=args.dry_run,
        )
        cmd_run(target_url, lead_ms=args.lead_ms, headless=args.headless, dry_run=args.dry_run)


if __name__ == "__main__":
    main()
