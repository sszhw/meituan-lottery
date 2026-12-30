"""Core multi-account manager, QR decoder, campaign library, history store, and lottery runner."""

from __future__ import annotations

import hashlib
import io
import json
import re
import shutil
import queue
import threading
import time
import urllib.request
import uuid
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, unquote, urlparse

from PIL import Image
from playwright.sync_api import BrowserContext, Page, Response, sync_playwright
import zxingcpp

PROJECT_DIR = Path(__file__).resolve().parent
ACCOUNTS_FILE = PROJECT_DIR / "accounts.json"
CAMPAIGNS_FILE = PROJECT_DIR / "campaigns.json"
HISTORY_FILE = PROJECT_DIR / "history.json"
PROFILES_DIR = PROJECT_DIR / "profiles"
LEGACY_PROFILE_DIR = PROJECT_DIR / "browser_profile"
RESULTS_DIR = PROJECT_DIR / "results"
SCHEDULES_FILE = PROJECT_DIR / "schedules.json"

DEFAULT_URL = (
    "https://pos.meituan.com/web/user/campaign/main/%7BtenantId%7D/%7BcampaignId%7D"
    "?poiId=0&tenantId=10089103&poiType=1&orgId=230546&campaignType=50003"
    "&campaignId=1013525445&from=qrcode&customChannel=-1"
)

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
    "/api/v1/crm/frontend/campaign/task/browse/participate",
    "/api/v1/crm/frontend/campaign/incentive-records",
)



def launch_server_context(p, profile_dir: str, headless: bool = True) -> BrowserContext:
    """Cross-platform Playwright persistent context launcher (Linux Chromium + storage_state auto-import)."""
    import os as _os, sys as _sys
    Path(profile_dir).mkdir(parents=True, exist_ok=True)
    kwargs: dict[str, Any] = {
        "user_data_dir": profile_dir,
        "viewport": {"width": 430, "height": 900},
        "locale": "zh-CN",
    }
    if _sys.platform.startswith("linux"):
        if not _os.environ.get("DISPLAY"):
            headless = True
        kwargs["headless"] = headless
        kwargs["args"] = ["--no-sandbox", "--disable-dev-shm-usage", "--disable-gpu"]
        for cand in ("/usr/bin/chromium", "/usr/bin/chromium-browser", "/usr/bin/google-chrome"):
            if _os.path.exists(cand):
                kwargs["executable_path"] = cand
                break
    else:
        kwargs["channel"] = "msedge"
        kwargs["headless"] = headless

    ctx = p.chromium.launch_persistent_context(**kwargs)
    # Auto-import exported Windows storage_state.json cookies once into Linux Chromium profile
    st_file = Path(profile_dir) / "storage_state.json"
    done_flag = Path(profile_dir) / ".state_imported"
    if st_file.exists() and not done_flag.exists():
        try:
            st = json.loads(st_file.read_text(encoding="utf-8"))
            cookies = st.get("cookies") or []
            if cookies:
                ctx.add_cookies(cookies)
            done_flag.write_text(now_str(), encoding="utf-8")
        except Exception:
            pass
    return ctx


def now_str() -> str:
    return datetime.now().strftime("%H:%M:%S")


def fmt_ts_ms(ts_ms: int | float | None) -> str:
    if not ts_ms:
        return "N/A"
    dt = datetime.fromtimestamp(ts_ms / 1000, tz=timezone.utc).astimezone()
    return dt.strftime("%Y-%m-%d %H:%M:%S")


def decode_qr_bytes(raw_bytes: bytes) -> str:
    with Image.open(io.BytesIO(raw_bytes)) as img:
        results = []
        # Fast path: downscale huge phone photos/screenshots first
        if max(img.size) > 1600:
            thumb = img.copy()
            thumb.thumbnail((1400, 1400))
            results = zxingcpp.read_barcodes(thumb.convert("L"))
        if not results:
            results = zxingcpp.read_barcodes(img.convert("L"))
        if not results:
            results = zxingcpp.read_barcodes(img.convert("RGB"))
    if not results:
        raise ValueError("未在图片中识别到二维码，请确认图片清晰且包含完整二维码。")
    texts = [r.text.strip() for r in results if r.text and r.text.strip()]
    for t in texts:
        if "meituan.com" in t or "dpurl.cn" in t:
            return t
    for t in texts:
        if t.startswith(("http://", "https://")):
            return t
    if texts:
        return texts[0]
    raise ValueError("二维码内容为空。")


def parse_campaign_url_params(url: str) -> dict[str, str]:
    parsed = urlparse(url.strip())
    qs = parse_qs(parsed.query)
    return {
        "tenantId": (qs.get("tenantId") or ["10089103"])[0],
        "orgId": (qs.get("orgId") or ["230546"])[0],
        "poiId": (qs.get("poiId") or ["0"])[0],
        "poiType": (qs.get("poiType") or ["1"])[0],
        "campaignType": (qs.get("campaignType") or ["50003"])[0],
        "campaignId": (qs.get("campaignId") or [""])[0],
        "customChannel": (qs.get("customChannel") or ["-1"])[0],
    }


def resolve_campaign_redirect(url: str) -> str:
    """Follow short-link / 302 redirects (e.g. dpurl.cn) until campaignId appears."""
    current = url.strip()
    if "campaignId=" in current:
        return current

    qs = parse_qs(urlparse(current).query)
    for vals in qs.values():
        for v in vals:
            decoded_v = unquote(v)
            if "campaignId=" in decoded_v and decoded_v.startswith(("http://", "https://")):
                return decoded_v

    headers = {
        "User-Agent": (
            "Mozilla/5.0 (Linux; Android 13; Mobile) AppleWebKit/537.36 "
            "(KHTML, like Gecko) Chrome/126.0.0.0 Mobile Safari/537.36"
        )
    }
    try:
        req = urllib.request.Request(current, headers=headers, method="GET")
        with urllib.request.urlopen(req, timeout=12) as resp:
            final_url = resp.geturl()
            if "campaignId=" in final_url:
                return final_url
            body = resp.read(65536).decode("utf-8", errors="ignore")
            m = re.search(r"https?://pos\.meituan\.com/[^\s\"'<>]*campaignId=\d+[^\s\"'<>]*", body)
            if m:
                return m.group(0).replace("\\u002F", "/").replace("\\/", "/")
            return final_url
    except Exception:
        return current


def fetch_campaign_display(url: str) -> dict[str, Any]:
    """Fast HTTP call to Meituan display API (no browser needed)."""
    short_url = url.strip()
    resolved_url = resolve_campaign_redirect(short_url)
    params = parse_campaign_url_params(resolved_url)
    campaign_id = params["campaignId"]
    if not campaign_id:
        raise ValueError(f"链接中缺少 campaignId 参数（识别到的链接: {resolved_url[:120]}）")

    api_url = "https://pos.meituan.com/api/v1/crm/frontend/campaign/display"
    headers = {
        "Content-Type": "application/json",
        "Accept": "application/json, text/plain, */*",
        "User-Agent": (
            "Mozilla/5.0 (Linux; Android 13; Mobile) AppleWebKit/537.36 "
            "(KHTML, like Gecko) Chrome/126.0.0.0 Mobile Safari/537.36"
        ),
        "Referer": resolved_url,
        "Origin": "https://pos.meituan.com",
        "tenantid": params["tenantId"],
        "orgid": params["orgId"],
        "poiid": params["poiId"],
        "poitype": params["poiType"],
        "campaigntype": params["campaignType"],
        "campaignid": campaign_id,
        "m-appkey": "fe_com.sankuai.sjstcrm.usercampaign.h5",
        "app-container": "3",
        "app-platform": "99",
        "appcode": "50",
        "versioncode": "5361000",
        "x-platform": "81",
        "x-wxappversion": "5.43.02",
    }
    payload = json.dumps(
        {"campaignId": campaign_id, "containerCodes": ["1"], "styleVersion": 0}
    ).encode("utf-8")
    req = urllib.request.Request(api_url, data=payload, headers=headers, method="POST")
    server_offset_ms = 0.0
    with urllib.request.urlopen(req, timeout=12) as resp:
        date_hdr = resp.headers.get("Date")
        if date_hdr:
            try:
                server_ts_ms = parsedate_to_datetime(date_hdr).timestamp() * 1000
                server_offset_ms = server_ts_ms - (time.time() * 1000)
            except Exception:
                pass
        raw = json.loads(resp.read().decode("utf-8", errors="replace"))

    data = raw.get("data") or {}
    info = data.get("campaignInfo") or {}
    status_info = data.get("statusInfo") or {}
    attrs = {a.get("attributeKey"): a.get("attributeValue") for a in (info.get("attributes") or [])}

    prizes: list[str] = []
    for grp in data.get("incentiveRuleGroups") or []:
        for rule in grp.get("incentiveRules") or []:
            r_attrs = {a.get("attributeKey"): a.get("attributeValue") for a in (rule.get("attributes") or [])}
            name = r_attrs.get("LOTTERY_AWARD_NAME")
            if name and name not in prizes:
                prizes.append(name)

    start_ms = info.get("startTime")
    end_ms = info.get("endTime")
    now_ms = time.time() * 1000 + server_offset_ms
    if start_ms and now_ms < start_ms:
        phase = "upcoming"
    elif end_ms and now_ms > end_ms:
        phase = "ended"
    else:
        phase = "active"

    return {
        "url": resolved_url,
        "shortUrl": short_url if short_url != resolved_url else "",
        "campaignId": str(info.get("id") or campaign_id),
        "tenantId": params["tenantId"],
        "orgId": params["orgId"],
        "campaignType": params["campaignType"],
        "name": info.get("name") or f"活动 {campaign_id}",
        "startTime": start_ms,
        "endTime": end_ms,
        "startTimeStr": fmt_ts_ms(start_ms),
        "endTimeStr": fmt_ts_ms(end_ms),
        "statusTitle": status_info.get("title") or "",
        "statusSubTitle": status_info.get("subTitle") or "",
        "phase": phase,
        "stock": attrs.get("CAMPAIGN_STOCK") or "",
        "brandName": attrs.get("REGISTER_CARD_TYPE_NAME") or "",
        "prizes": prizes,
        "serverOffsetMs": round(server_offset_ms, 1),
        "savedAt": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
    }


def extract_token_expiry(context: BrowserContext) -> tuple[str | None, float | None]:
    for c in context.cookies():
        name = c.get("name", "")
        if name.startswith("UNI-TOKEN-"):
            exp = c.get("expires", -1)
            if exp and exp > 0:
                dt = datetime.fromtimestamp(exp, tz=timezone.utc).astimezone()
                days = round((exp - time.time()) / 86400, 1)
                return dt.strftime("%Y-%m-%d %H:%M"), days
    return None, None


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


def is_logged_in_captured(captured: dict[str, Any]) -> bool:
    card = captured.get("/api/v1/crm/frontend/campaign/available-card-count")
    if not card:
        return False
    body = card.get("body") or {}
    msg = body.get("message") or body.get("msg") or ""
    return "token为空" not in str(msg) and body.get("code") in (0, 200, "0", "200")


class CampaignStore:
    """Stores parsed campaigns so user can manage a schedule queue of multiple QR codes."""

    def __init__(self) -> None:
        self._lock = threading.RLock()

    def _load(self) -> list[dict[str, Any]]:
        if not CAMPAIGNS_FILE.exists():
            return []
        try:
            return json.loads(CAMPAIGNS_FILE.read_text(encoding="utf-8"))
        except Exception:
            return []

    def _save(self, items: list[dict[str, Any]]) -> None:
        CAMPAIGNS_FILE.write_text(json.dumps(items, ensure_ascii=False, indent=2), encoding="utf-8")

    def cleanup_ended(self) -> int:
        with self._lock:
            now_ms = int(time.time() * 1000)
            items = self._load()
            kept = []
            removed = 0
            for c in items:
                end_ms = c.get("endTime")
                is_ended = (c.get("phase") == "ended") or (end_ms is not None and now_ms > int(end_ms))
                if is_ended:
                    removed += 1
                else:
                    kept.append(c)
            if removed:
                self._save(kept)
            return removed

    def list_campaigns(self) -> list[dict[str, Any]]:
        with self._lock:
            items = self._load()
            now_ms = time.time() * 1000
            for c in items:
                s, e = c.get("startTime"), c.get("endTime")
                if s and now_ms < s:
                    c["phase"] = "upcoming"
                elif e and now_ms > e:
                    c["phase"] = "ended"
                elif s:
                    c["phase"] = "active"
            # Sort: upcoming/active first (soonest first), then ended (newest first)
            items.sort(key=lambda x: (0 if x.get("phase") in ("active", "upcoming") else 1, -(x.get("startTime") or 0)))
            return items

    def upsert(self, camp: dict[str, Any]) -> dict[str, Any]:
        with self._lock:
            items = [c for c in self._load() if str(c.get("campaignId")) != str(camp.get("campaignId"))]
            items.insert(0, camp)
            self._save(items[:30])
            return camp

    def delete(self, campaign_id: str) -> bool:
        with self._lock:
            items = self._load()
            new_items = [c for c in items if str(c.get("campaignId")) != str(campaign_id)]
            if len(new_items) == len(items):
                return False
            self._save(new_items)
            return True


class HistoryStore:
    """Stores completed lottery runs and screenshots for review."""

    def __init__(self) -> None:
        self._lock = threading.RLock()

    def list_history(self) -> list[dict[str, Any]]:
        with self._lock:
            if not HISTORY_FILE.exists():
                return []
            try:
                return json.loads(HISTORY_FILE.read_text(encoding="utf-8"))
            except Exception:
                return []

    def add_record(self, rec: dict[str, Any]) -> None:
        with self._lock:
            items = self.list_history()
            items.insert(0, rec)
            HISTORY_FILE.write_text(json.dumps(items[:80], ensure_ascii=False, indent=2), encoding="utf-8")

    def clear(self) -> None:
        with self._lock:
            HISTORY_FILE.write_text("[]", encoding="utf-8")


class AccountManager:
    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._login_sessions: dict[str, threading.Event] = {}
        self._sms_sessions: dict[str, dict[str, Any]] = {}
        PROFILES_DIR.mkdir(parents=True, exist_ok=True)
        RESULTS_DIR.mkdir(parents=True, exist_ok=True)
        self._ensure_initialized()

    def _ensure_initialized(self) -> None:
        with self._lock:
            if not ACCOUNTS_FILE.exists():
                accounts: list[dict[str, Any]] = []
                if LEGACY_PROFILE_DIR.exists():
                    accounts.append(
                        {
                            "id": "acc_default",
                            "name": "账号1 (默认已登录)",
                            "profile_dir": str(LEGACY_PROFILE_DIR),
                            "status": "unknown",
                            "token_expires_at": None,
                            "token_days_left": None,
                            "last_checked": None,
                        }
                    )
                self._save(accounts)

    def _load(self) -> list[dict[str, Any]]:
        if not ACCOUNTS_FILE.exists():
            return []
        return json.loads(ACCOUNTS_FILE.read_text(encoding="utf-8"))

    def _save(self, accounts: list[dict[str, Any]]) -> None:
        ACCOUNTS_FILE.write_text(json.dumps(accounts, ensure_ascii=False, indent=2), encoding="utf-8")

    def list_accounts(self) -> list[dict[str, Any]]:
        with self._lock:
            items = self._load()
            for acc in items:
                acc["is_logging_in"] = acc["id"] in self._login_sessions
            return items

    def get_account(self, acc_id: str) -> dict[str, Any] | None:
        with self._lock:
            for acc in self._load():
                if acc["id"] == acc_id:
                    return acc
            return None

    def create_account(self, name: str) -> dict[str, Any]:
        with self._lock:
            accounts = self._load()
            acc_id = f"acc_{uuid.uuid4().hex[:8]}"
            profile_path = PROFILES_DIR / acc_id
            profile_path.mkdir(parents=True, exist_ok=True)
            acc = {
                "id": acc_id,
                "name": name.strip() or f"账号{len(accounts) + 1}",
                "profile_dir": str(profile_path),
                "status": "unverified",
                "token_expires_at": None,
                "token_days_left": None,
                "last_checked": None,
            }
            accounts.append(acc)
            self._save(accounts)
            return acc

    def rename_account(self, acc_id: str, name: str) -> dict[str, Any]:
        new_name = (name or "").strip()
        if not new_name:
            raise ValueError("名称不能为空")
        updated = self._update_account(acc_id, name=new_name)
        if not updated:
            raise ValueError("账号不存在")
        return updated

    def delete_account(self, acc_id: str) -> bool:
        with self._lock:
            if acc_id in self._login_sessions:
                self._login_sessions[acc_id].set()
            accounts = self._load()
            target = next((a for a in accounts if a["id"] == acc_id), None)
            if not target:
                return False
            accounts = [a for a in accounts if a["id"] != acc_id]
            self._save(accounts)
            p = Path(target["profile_dir"])
            if p.exists() and p.resolve().parent == PROFILES_DIR.resolve():
                shutil.rmtree(p, ignore_errors=True)
            return True

    def _update_account(self, acc_id: str, **fields: Any) -> dict[str, Any] | None:
        with self._lock:
            accounts = self._load()
            for acc in accounts:
                if acc["id"] == acc_id:
                    acc.update(fields)
                    self._save(accounts)
                    return acc
            return None

    def start_login(self, acc_id: str, url: str | None = None) -> None:
        acc = self.get_account(acc_id)
        if not acc:
            raise ValueError("账号不存在")
        with self._lock:
            if acc_id in self._login_sessions:
                return
            done_event = threading.Event()
            self._login_sessions[acc_id] = done_event
        self._update_account(acc_id, status="logging_in")

        target_url = url or DEFAULT_URL
        profile_dir = acc["profile_dir"]

        def worker() -> None:
            try:
                Path(profile_dir).mkdir(parents=True, exist_ok=True)
                with sync_playwright() as p:
                    ctx = launch_server_context(p, profile_dir, headless=False)
                    page = ctx.pages[0] if ctx.pages else ctx.new_page()
                    page.goto(target_url, wait_until="domcontentloaded", timeout=60000)

                    while not done_event.is_set():
                        if page.is_closed():
                            break
                        time.sleep(0.5)

                    captured: dict[str, Any] = {}
                    if not page.is_closed():
                        def on_resp(resp: Response) -> None:
                            path = urlparse(resp.url).path
                            if any(path.endswith(s) for s in WATCH_API_SUFFIXES):
                                try:
                                    captured[path] = {"status": resp.status, "body": resp.json()}
                                except Exception:
                                    pass

                        page.on("response", on_resp)
                        try:
                            page.reload(wait_until="networkidle", timeout=20000)
                            page.wait_for_timeout(1000)
                        except Exception:
                            pass

                    exp_str, days_left = extract_token_expiry(ctx)
                    logged = is_logged_in_captured(captured) if captured else (exp_str is not None)
                    ctx.close()

                self._update_account(
                    acc_id,
                    status="valid" if logged else "expired",
                    token_expires_at=exp_str,
                    token_days_left=days_left,
                    last_checked=datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                )
            except Exception:
                self._update_account(
                    acc_id,
                    status="expired",
                    last_checked=datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                )
            finally:
                with self._lock:
                    self._login_sessions.pop(acc_id, None)

        threading.Thread(target=worker, daemon=True).start()

    def finish_login(self, acc_id: str) -> None:
        with self._lock:
            ev = self._login_sessions.get(acc_id)
            if ev:
                ev.set()

    def check_account(self, acc_id: str, url: str | None = None) -> dict[str, Any]:
        acc = self.get_account(acc_id)
        if not acc:
            raise ValueError("账号不存在")
        target_url = url or DEFAULT_URL
        profile_dir = acc["profile_dir"]
        if not Path(profile_dir).exists():
            updated = self._update_account(
                acc_id,
                status="expired",
                token_expires_at=None,
                token_days_left=None,
                last_checked=datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            )
            return updated or acc

        captured: dict[str, Any] = {}
        with sync_playwright() as p:
            ctx = launch_server_context(p, profile_dir, headless=True)
            page = ctx.pages[0] if ctx.pages else ctx.new_page()

            def on_resp(resp: Response) -> None:
                path = urlparse(resp.url).path
                if any(path.endswith(s) for s in WATCH_API_SUFFIXES):
                    try:
                        captured[path] = {"status": resp.status, "body": resp.json()}
                    except Exception:
                        pass

            page.on("response", on_resp)
            page.goto(target_url, wait_until="networkidle", timeout=45000)
            page.wait_for_timeout(1200)
            exp_str, days_left = extract_token_expiry(ctx)
            logged = is_logged_in_captured(captured)
            ctx.close()

        updated = self._update_account(
            acc_id,
            status="valid" if logged else "expired",
            token_expires_at=exp_str,
            token_days_left=days_left,
            last_checked=datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        )
        return updated or acc



    def _close_sms_session(self, acc_id: str) -> None:
        with self._lock:
            sess = self._sms_sessions.pop(acc_id, None)
        if sess:
            try:
                sess["cmd_q"].put(("cancel", None, None))
            except Exception:
                pass

    def sms_send(self, acc_id: str, phone: str, url: str | None = None) -> dict[str, Any]:
        """Start headless Chromium, fill phone, tick agreement, click 获取验证码, keep session alive for 3 min."""
        acc = self.get_account(acc_id)
        if not acc:
            raise ValueError("账号不存在")
        phone = re.sub(r"\D", "", phone or "")
        if len(phone) != 11:
            raise ValueError("请输入 11 位中国大陆手机号")
        phone_masked = f"{phone[:3]}****{phone[-4:]}"
        phone_hash = hashlib.sha256(phone.encode("utf-8")).hexdigest()[:16]
        for other in self.list_accounts():
            if other["id"] == acc_id:
                continue
            if other.get("phone_hash") == phone_hash or (other.get("phone_masked") == phone_masked and other.get("status") == "valid"):
                raise ValueError(f"手机号 {phone_masked} 已在「{other['name']}」中登录过，无需重复登录！")

        # Close any previous SMS session for this account
        self._close_sms_session(acc_id)

        cmd_q: queue.Queue = queue.Queue()
        init_q: queue.Queue = queue.Queue()
        profile_dir = acc["profile_dir"]
        target_url = url or DEFAULT_URL

        def worker() -> None:
            ctx = None
            try:
                with sync_playwright() as p_pw:
                    ctx = launch_server_context(p_pw, profile_dir, headless=True)
                    page = ctx.pages[0] if ctx.pages else ctx.new_page()
                    page.goto(target_url, wait_until="networkidle", timeout=45000)
                    page.wait_for_timeout(1200)

                    phone_inp = page.locator('input[placeholder="请输入注册手机号"]').first
                    if phone_inp.count() == 0:
                        # Maybe already logged in?
                        exp_str, days_left = extract_token_expiry(ctx)
                        if exp_str:
                            init_q.put({"ok": True, "already_logged_in": True, "message": "该账号已处于登录状态，无需验证码"})
                            return
                        init_q.put({"ok": False, "error": "未找到手机号输入框，美团页面结构可能已变更"})
                        return

                    # Tick agreement checkbox if unchecked
                    cb = page.locator(".agreements-check-box").first
                    if cb.count() > 0:
                        try:
                            unchecked = page.locator(".agreements-check-box-unchecked, [class*='check-box-unc']").count()
                            if unchecked > 0:
                                cb.click(force=True, timeout=3000)
                                page.wait_for_timeout(300)
                        except Exception:
                            pass

                    # Fill phone
                    phone_inp.click(force=True, timeout=3000)
                    phone_inp.fill(phone)
                    page.wait_for_timeout(400)

                    # Capture all network responses triggered by clicking 获取验证码
                    sms_resps: list[dict[str, Any]] = []
                    def on_sms_resp(resp: Response) -> None:
                        u = resp.url
                        if any(k in u.lower() for k in ("code", "sms", "verify", "yoda", "login", "captcha", "passport", "member")):
                            try:
                                body_j = resp.json()
                            except Exception:
                                body_j = None
                            sms_resps.append({"url": u.split("?")[0][-60:], "status": resp.status, "body": body_j})
                    page.on("response", on_sms_resp)

                    # Click 获取验证码 (real click first, fallback force)
                    send_btn = page.locator(".verification-code-btn").first
                    try:
                        send_btn.click(timeout=4000)
                    except Exception:
                        send_btn.click(force=True, timeout=4000)
                    page.wait_for_timeout(3000)

                    shot_name = f"sms_state_{acc_id}_{int(time.time())}.png"
                    shot_url = f"/results/{shot_name}"
                    try:
                        page.screenshot(path=str(RESULTS_DIR / shot_name))
                    except Exception:
                        shot_url = None

                    btn_txt = ""
                    try:
                        btn_txt = (send_btn.inner_text(timeout=2000) or "").strip()
                    except Exception:
                        pass
                    all_txt = ""
                    try:
                        all_txt = page.evaluate("""() => {
                            const texts = [];
                            const walk = (r) => {
                                if (!r) return;
                                for (const el of r.querySelectorAll('*')) {
                                    if (el.shadowRoot) walk(el.shadowRoot);
                                }
                                if (r.innerText) texts.push(r.innerText);
                            };
                            walk(document);
                            return texts.join(' ').slice(0, 1200);
                        }""")
                    except Exception:
                        pass

                    print(f"[SMS_SEND] acc={acc_id} btn={btn_txt!r} resps={json.dumps(sms_resps, ensure_ascii=False)[:400]}", flush=True)

                    resp_dump = json.dumps(sms_resps, ensure_ascii=False)
                    has_captcha = (
                        any(k in all_txt for k in ("拖动滑块", "安全验证", "请完成验证", "向右滑动", "图形验证码", "点击验证"))
                        or any(k in resp_dump.lower() for k in ("yoda", "captcha")) or any(isinstance(rr.get("body"), dict) and isinstance(rr["body"].get("data"), dict) and bool(rr["body"]["data"].get("requestCode")) for rr in sms_resps)
                        or page.locator("iframe[src*='verify'], iframe[src*='captcha'], [class*='yoda'], [class*='captcha']").count() > 0
                    )
                    if has_captcha and not re.search(r"\d+\s*[s秒]", btn_txt):
                        init_q.put({
                            "ok": False,
                            "captcha": True,
                            "screenshot": shot_url,
                            "error": "美团触发了人机/滑块验证（程序不自动绕过验证码），请改用浏览器登录后点「Cookie」导入。",
                        })
                        return

                    if not re.search(r"\d+\s*[s秒]", btn_txt):
                        api_msg = ""
                        for rr in sms_resps:
                            b = rr.get("body")
                            if isinstance(b, dict):
                                m = b.get("message") or b.get("msg") or (b.get("error") or {}).get("message")
                                if m:
                                    api_msg = str(m)
                                    break
                        init_q.put({
                            "ok": False,
                            "screenshot": shot_url,
                            "error": f"未能发出短信（按钮仍为「{btn_txt or '获取验证码'}」{('，美团返回：' + api_msg) if api_msg else ''}），请看下方页面截图。",
                        })
                        return

                    init_q.put({
                        "ok": True,
                        "already_logged_in": False,
                        "button_text": btn_txt,
                        "screenshot": shot_url,
                        "message": f"已向 {phone[:3]}****{phone[-4:]} 发送验证码（倒计时：{btn_txt}），请在 3 分钟内输入。",
                    })

                    # Wait up to 180s for verify or cancel command
                    try:
                        action, payload, res_q = cmd_q.get(timeout=180)
                    except queue.Empty:
                        return

                    if action != "verify" or res_q is None:
                        return

                    code = re.sub(r"\D", "", str(payload or ""))
                    if len(code) < 4:
                        res_q.put({"ok": False, "error": "请输入有效的短信验证码"})
                        return

                    code_inp = page.locator('input[placeholder="请输入验证码"]').first
                    code_inp.click(force=True, timeout=3000)
                    code_inp.fill(code)
                    page.wait_for_timeout(400)

                    # Ensure agreement is ticked before clicking 确定
                    try:
                        if page.locator(".agreements-check-box-unchecked, [class*='check-box-unc']").count() > 0:
                            page.locator(".agreements-check-box").first.click(force=True, timeout=2000)
                            page.wait_for_timeout(200)
                    except Exception:
                        pass

                    captured: dict[str, Any] = {}
                    def on_resp(resp: Response) -> None:
                        path = urlparse(resp.url).path
                        if any(path.endswith(sfx) for sfx in WATCH_API_SUFFIXES):
                            try:
                                captured[path] = {"status": resp.status, "body": resp.json()}
                            except Exception:
                                pass
                    page.on("response", on_resp)

                    submit_btn = page.locator(".login-comp-button").first
                    submit_btn.click(force=True, timeout=5000)
                    page.wait_for_timeout(3000)

                    # Reload campaign page to verify login & capture cookies
                    try:
                        page.reload(wait_until="networkidle", timeout=25000)
                        page.wait_for_timeout(1200)
                    except Exception:
                        pass

                    exp_str, days_left = extract_token_expiry(ctx)
                    logged = is_logged_in_captured(captured) if captured else (exp_str is not None)
                    shot_url = None
                    if not logged:
                        shot_name = f"sms_fail_{acc_id}_{int(time.time())}.png"
                        try:
                            page.screenshot(path=str(RESULTS_DIR / shot_name))
                            shot_url = f"/results/{shot_name}"
                        except Exception:
                            pass

                    ctx.close()
                    ctx = None
                    extra_phone = {"phone_masked": phone_masked, "phone_hash": phone_hash} if logged else {}
                    updated = self._update_account(
                        acc_id,
                        status="valid" if logged else "expired",
                        token_expires_at=exp_str,
                        token_days_left=days_left,
                        last_checked=datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                        **extra_phone,
                    )
                    if logged:
                        res_q.put({"ok": True, "account": updated})
                    else:
                        res_q.put({"ok": False, "account": updated, "screenshot": shot_url, "error": "验证码登录未成功（可能验证码错误、已过期或触发风控）"})
            except Exception as exc:
                if init_q.empty():
                    init_q.put({"ok": False, "error": f"浏览器启动/操作异常: {exc}"})
                else:
                    try:
                        # drain pending verify waiter if any
                        _, _, rq = cmd_q.get_nowait()
                        if rq:
                            rq.put({"ok": False, "error": f"验证异常: {exc}"})
                    except Exception:
                        pass
            finally:
                if ctx is not None:
                    try:
                        ctx.close()
                    except Exception:
                        pass
                with self._lock:
                    cur = self._sms_sessions.get(acc_id)
                    if cur and cur.get("cmd_q") is cmd_q:
                        self._sms_sessions.pop(acc_id, None)

        th = threading.Thread(target=worker, daemon=True)
        with self._lock:
            self._sms_sessions[acc_id] = {"cmd_q": cmd_q, "thread": th, "phone": phone}
        th.start()

        try:
            res = init_q.get(timeout=55)
        except queue.Empty:
            self._close_sms_session(acc_id)
            raise ValueError("打开美团登录页超时，请稍后重试")

        if not res.get("ok"):
            self._close_sms_session(acc_id)
            return res
        if res.get("already_logged_in"):
            self._close_sms_session(acc_id)
            self.check_account(acc_id, url=target_url)
        return res

    def sms_verify(self, acc_id: str, code: str) -> dict[str, Any]:
        with self._lock:
            sess = self._sms_sessions.get(acc_id)
        if not sess:
            raise ValueError("登录会话不存在或已超时（超过 3 分钟），请重新点击「发送验证码」")
        res_q: queue.Queue = queue.Queue()
        sess["cmd_q"].put(("verify", code, res_q))
        try:
            res = res_q.get(timeout=45)
        except queue.Empty:
            self._close_sms_session(acc_id)
            raise ValueError("提交验证码超时，请重试")
        if not res.get("ok"):
            raise ValueError(res.get("error") or "验证码登录失败")
        return res

    def import_cookies(self, acc_id: str, raw_text: str, url: str | None = None) -> dict[str, Any]:
        """Import cookies from Cookie header string, Cookie-Editor JSON array, or Playwright storage_state JSON."""
        acc = self.get_account(acc_id)
        if not acc:
            raise ValueError("账号不存在")
        raw = (raw_text or "").strip()
        if not raw:
            raise ValueError("请粘贴 Cookie 或 JSON 内容")

        cookies: list[dict[str, Any]] = []
        # Format 1 & 2: JSON (storage_state dict or Cookie-Editor array)
        if raw.startswith("{") or raw.startswith("["):
            try:
                parsed = json.loads(raw)
                items = parsed.get("cookies", []) if isinstance(parsed, dict) else parsed
                if not isinstance(items, list):
                    raise ValueError("JSON 中未找到 cookies 列表")
                for c in items:
                    if not isinstance(c, dict) or not c.get("name"):
                        continue
                    domain = str(c.get("domain") or ".meituan.com")
                    entry: dict[str, Any] = {
                        "name": str(c["name"]),
                        "value": str(c.get("value", "")),
                        "domain": domain,
                        "path": str(c.get("path") or "/"),
                    }
                    exp = c.get("expires") or c.get("expirationDate")
                    if isinstance(exp, (int, float)) and exp > 0:
                        entry["expires"] = float(exp)
                    if "httpOnly" in c:
                        entry["httpOnly"] = bool(c["httpOnly"])
                    if "secure" in c:
                        entry["secure"] = bool(c["secure"])
                    ss = str(c.get("sameSite") or "").capitalize()
                    if ss in ("Strict", "Lax", "None"):
                        entry["sameSite"] = ss
                    cookies.append(entry)
            except json.JSONDecodeError as exc:
                raise ValueError(f"JSON 格式无效: {exc}")
        else:
            # Format 3: Standard HTTP Cookie header string (k1=v1; k2=v2)
            # Strip optional leading "Cookie:" prefix
            if raw.lower().startswith("cookie:"):
                raw = raw.split(":", 1)[1].strip()
            for part in raw.split(";"):
                part = part.strip()
                if not part or "=" not in part:
                    continue
                k, v = part.split("=", 1)
                k = k.strip()
                v = v.strip()
                if not k:
                    continue
                cookies.append({
                    "name": k,
                    "value": v,
                    "domain": ".meituan.com",
                    "path": "/",
                    "expires": time.time() + 180 * 86400,
                })

        if not cookies:
            raise ValueError("未能解析出任何有效 Cookie，请检查粘贴内容")

        profile_dir = acc["profile_dir"]
        target_url = url or DEFAULT_URL
        captured: dict[str, Any] = {}
        with sync_playwright() as p_pw:
            ctx = launch_server_context(p_pw, profile_dir, headless=True)
            ctx.add_cookies(cookies)
            page = ctx.pages[0] if ctx.pages else ctx.new_page()

            def on_resp(resp: Response) -> None:
                path = urlparse(resp.url).path
                if any(path.endswith(sfx) for sfx in WATCH_API_SUFFIXES):
                    try:
                        captured[path] = {"status": resp.status, "body": resp.json()}
                    except Exception:
                        pass

            page.on("response", on_resp)
            page.goto(target_url, wait_until="networkidle", timeout=45000)
            page.wait_for_timeout(1200)
            exp_str, days_left = extract_token_expiry(ctx)
            logged = is_logged_in_captured(captured)
            ctx.close()

        updated = self._update_account(
            acc_id,
            status="valid" if logged else "expired",
            token_expires_at=exp_str,
            token_days_left=days_left,
            last_checked=datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        )
        return updated or acc

    def check_all_accounts(self) -> list[dict[str, Any]]:
        results = []
        for acc in self.list_accounts():
            if not acc.get("is_logging_in"):
                try:
                    results.append(self.check_account(acc["id"]))
                except Exception:
                    results.append(acc)
            else:
                results.append(acc)
        return results


class LotteryJobManager:
    def __init__(self, account_mgr: AccountManager, history_store: HistoryStore) -> None:
        self.account_mgr = account_mgr
        self.history_store = history_store
        self._lock = threading.RLock()
        self.current_job: dict[str, Any] | None = None
        self._stop_event: threading.Event | None = None

    def get_status(self) -> dict[str, Any] | None:
        with self._lock:
            if not self.current_job:
                return None
            return json.loads(json.dumps(self.current_job, ensure_ascii=False))

    def stop_job(self) -> bool:
        with self._lock:
            if self._stop_event and not self._stop_event.is_set():
                self._stop_event.set()
                if self.current_job:
                    self.current_job["status"] = "stopping"
                return True
            return False

    def _log(self, acc_id: str, msg: str, state: str | None = None, level: str = "info", **extra: Any) -> None:
        with self._lock:
            if not self.current_job:
                return
            task = self.current_job["tasks"].get(acc_id)
            if not task:
                return
            if state:
                task["state"] = state
            task["message"] = msg
            task["logs"].append({"time": now_str(), "level": level, "text": msg})
            if len(task["logs"]) > 50:
                task["logs"] = task["logs"][-50:]
            for k, v in extra.items():
                task[k] = v

    def start_job(
        self,
        campaign: dict[str, Any],
        account_ids: list[str],
        headless: bool = False,
        dry_run: bool = False,
        lead_ms: int = 0,
        stagger_ms: int = 150,
    ) -> dict[str, Any]:
        with self._lock:
            if self.current_job and self.current_job["status"] in ("running", "waiting"):
                raise ValueError("当前已有正在运行的抽奖任务，请先停止后再启动新任务。")

            accounts = []
            for aid in account_ids:
                acc = self.account_mgr.get_account(aid)
                if acc:
                    accounts.append(acc)
            if not accounts:
                raise ValueError("请至少选择一个账号。")

            stop_event = threading.Event()
            self._stop_event = stop_event
            job_id = uuid.uuid4().hex[:8]
            tasks: dict[str, Any] = {}
            for acc in accounts:
                tasks[acc["id"]] = {
                    "account_id": acc["id"],
                    "account_name": acc["name"],
                    "state": "queued",
                    "step": 0,
                    "message": "准备启动...",
                    "chances": None,
                    "api_events": [],
                    "screenshot": None,
                    "logs": [{"time": now_str(), "level": "info", "text": "任务已创建，准备启动"}],
                }

            self.current_job = {
                "job_id": job_id,
                "status": "running",
                "campaign": campaign,
                "dry_run": dry_run,
                "headless": headless,
                "created_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                "tasks": tasks,
            }

        def coordinator() -> None:
            threads: list[threading.Thread] = []
            for idx, acc in enumerate(accounts):
                t = threading.Thread(
                    target=self._run_single_account,
                    args=(acc, campaign, stop_event, headless, dry_run, lead_ms, idx * stagger_ms),
                    daemon=True,
                )
                threads.append(t)
                t.start()
            for t in threads:
                t.join()
            job_snap = None
            with self._lock:
                if self.current_job and self.current_job["job_id"] == job_id:
                    self.current_job["status"] = "cancelled" if stop_event.is_set() else "finished"
                    job_snap = json.loads(json.dumps(self.current_job))
            if job_snap and not stop_event.is_set():
                try:
                    notify_job_finished(job_snap)
                except Exception as _ne:
                    print(f"[NOTIFY] err: {_ne}", flush=True)

        threading.Thread(target=coordinator, daemon=True).start()
        return self.get_status() or {}

    def _run_single_account(
        self,
        acc: dict[str, Any],
        campaign: dict[str, Any],
        stop_event: threading.Event,
        headless: bool,
        dry_run: bool,
        lead_ms: int,
        extra_delay_ms: int,
    ) -> None:
        acc_id = acc["id"]
        url = campaign["url"]
        profile_dir = acc["profile_dir"]
        captured: dict[str, Any] = {}
        api_events: list[dict[str, Any]] = []
        shot_url: str | None = None

        try:
            self._log(acc_id, "正在启动 Edge 浏览器...", state="launching", step=1)
            with sync_playwright() as p:
                ctx = launch_server_context(p, profile_dir, headless=headless)
                page = ctx.pages[0] if ctx.pages else ctx.new_page()

                def on_resp(resp: Response) -> None:
                    path = urlparse(resp.url).path
                    if not any(path.endswith(s) for s in WATCH_API_SUFFIXES):
                        return
                    try:
                        body = resp.json()
                    except Exception:
                        body = {"_status": resp.status}
                    server_offset = None
                    date_hdr = resp.headers.get("date")
                    if date_hdr:
                        try:
                            server_offset = parsedate_to_datetime(date_hdr).timestamp() * 1000 - time.time() * 1000
                        except Exception:
                            pass
                    captured[path] = {"status": resp.status, "body": body, "server_offset_ms": server_offset}
                    if any(
                        k in path
                        for k in ("task/participate", "task/browse/participate", "take-interactive-task", "draw/", "interactive/apply", "award-results", "incentive-records", "lottery", "prize")
                    ):
                        evt = {"path": path, "status": resp.status, "body": body, "time": now_str()}
                        api_events.append(evt)
                        self._log(
                            acc_id,
                            f"接口 {path.split('/')[-1]} 返回: {json.dumps(body, ensure_ascii=False)[:180]}",
                            level="success",
                            api_events=list(api_events),
                        )

                page.on("response", on_resp)
                page.goto(url, wait_until="networkidle", timeout=60000)
                page.wait_for_timeout(1200)

                if not is_logged_in_captured(captured):
                    self._log(acc_id, "登录态已失效，请重新登录该账号！", state="error", level="error")
                    ctx.close()
                    return

                display = captured.get("/api/v1/crm/frontend/campaign/display") or {}
                info = ((display.get("body") or {}).get("data") or {}).get("campaignInfo") or {}
                start_ms = info.get("startTime") or campaign.get("startTime")
                end_ms = info.get("endTime") or campaign.get("endTime")
                server_offset_ms = display.get("server_offset_ms")
                if server_offset_ms is None:
                    server_offset_ms = float(campaign.get("serverOffsetMs") or 0.0)

                now_server_ms = time.time() * 1000 + server_offset_ms
                chances = get_available_chances(captured)
                self._log(acc_id, f"登录有效，当前可用抽奖次数: {chances}", level="success", chances=chances)

                if not dry_run:
                    if end_ms and now_server_ms > end_ms:
                        self._log(acc_id, "该活动已结束，请切换或上传新一期二维码。", state="done", level="warn", step=5)
                        ctx.close()
                        return

                    if start_ms and now_server_ms < start_ms:
                        trigger_ms = start_ms - lead_ms + extra_delay_ms
                        self._log(
                            acc_id,
                            f"等待开抢 ({fmt_ts_ms(start_ms)})，偏差校准 {server_offset_ms:+.0f}ms...",
                            state="countdown",
                            step=2,
                        )
                        while not stop_event.is_set():
                            remain = trigger_ms - (time.time() * 1000 + server_offset_ms)
                            if remain <= 0:
                                break
                            time.sleep(0.25 if remain > 1500 else 0.02)

                        if stop_event.is_set():
                            self._log(acc_id, "已手动取消等待。", state="cancelled", level="warn")
                            ctx.close()
                            return

                        self._log(acc_id, "到点！正在刷新活动状态（最长重试 60s）...", state="refreshing", level="action", step=3)
                        retry_deadline = time.time() + 60.0
                        attempt = 0
                        while not stop_event.is_set() and time.time() < retry_deadline:
                            attempt += 1
                            captured.clear()
                            try:
                                page.reload(wait_until="domcontentloaded", timeout=15000)
                            except Exception as exc:
                                self._log(acc_id, f"第 {attempt} 次刷新超时/异常，继续重试: {exc}", level="warn")
                                page.wait_for_timeout(400)
                                continue
                            # 等待 /campaign/display 接口返回（最多等 2.5s，每 150ms 检查一次）
                            for _ in range(17):
                                if "/api/v1/crm/frontend/campaign/display" in captured or stop_event.is_set():
                                    break
                                page.wait_for_timeout(150)
                            disp = captured.get("/api/v1/crm/frontend/campaign/display")
                            if disp:
                                st = ((disp.get("body") or {}).get("data") or {}).get("statusInfo") or {}
                                if "未开始" not in (st.get("title") or ""):
                                    self._log(acc_id, f"第 {attempt} 次刷新：活动已开启！", level="success")
                                    break
                            page.wait_for_timeout(400)

                if stop_event.is_set():
                    self._log(acc_id, "已取消。", state="cancelled", level="warn")
                    ctx.close()
                    return

                task_btn = page.locator("common-task-card common-button .btn").first
                wheel_btn = page.locator("lottery-rotating-table .turntable-btn").first
                has_task = task_btn.count() > 0
                has_wheel = wheel_btn.count() > 0
                chances = get_available_chances(captured)

                if dry_run:
                    task_txt = task_btn.inner_text().strip() if has_task else "未找到"
                    wheel_cls = wheel_btn.get_attribute("class") if has_wheel else "未找到"
                    self._log(
                        acc_id,
                        f"演练通过：任务按钮({task_txt}) | 转盘({wheel_cls}) | 次数={chances}",
                        state="done",
                        level="success",
                        step=5,
                        chances=chances,
                    )
                else:
                    # 检查是否已达上限或未开通该店会员卡
                    pv_body = (captured.get("/api/v1/crm/frontend/campaign/participate/pre-verify") or {}).get("body") or {}
                    pv_title = ((pv_body.get("data") or {}).get("guideTitle") or "").strip()
                    card_cnt = ((captured.get("/api/v1/crm/frontend/campaign/available-card-count") or {}).get("body") or {}).get("count")
                    if pv_title and "上限" in pv_title:
                        self._log(acc_id, f"提示：{pv_title}（本账号已抽过这期活动）", level="warn")
                    elif card_cnt == 0:
                        self._log(acc_id, "提示：该账号尚未开通此商家免费会员卡，需先在手机扫活动码免费入会一次", level="warn")

                    if chances <= 0 and has_task:
                        self._log(acc_id, "正在点击「每日登录」领取抽奖机会...", state="claiming", level="action", step=4)
                        try:
                            task_btn.scroll_into_view_if_needed(timeout=3000)
                            task_btn.click(timeout=3000)
                            page.wait_for_timeout(1200)
                        except Exception as exc:
                            self._log(acc_id, f"点击任务按钮异常: {exc}", level="warn")
                        chances = get_available_chances(captured)
                        self._log(acc_id, f"领机会后可用次数: {chances}", chances=chances)

                    if has_wheel:
                        self._log(acc_id, "正在点击转盘 GO 抽奖...", state="drawing", level="action", step=5)
                        try:
                            wheel_btn.scroll_into_view_if_needed(timeout=3000)
                            wheel_btn.click(timeout=3000)
                            page.wait_for_timeout(3500)
                        except Exception as exc:
                            self._log(acc_id, f"点击转盘异常: {exc}", level="warn")

                    # 抽完自动点一次「我的」标签，读取美团官方 incentive-records 精确奖品名
                    try:
                        my_tab = page.get_by_text("我的", exact=True)
                        if my_tab.count() > 0:
                            my_tab.first.click(force=True, timeout=2500)
                            page.wait_for_timeout(1800)
                    except Exception:
                        pass

                    award_result = ""
                    inc_body = (captured.get("/api/v1/crm/frontend/campaign/incentive-records") or {}).get("body") or {}
                    parsed_prizes = parse_incentive_records(inc_body, campaign)
                    if parsed_prizes:
                        names = []
                        for pr in parsed_prizes[:3]:
                            nm = pr.get("couponName") or pr.get("awardName") or ""
                            vt = pr.get("validTime") or ""
                            if nm:
                                names.append(f"{nm}" + (f" [有效期 {vt}]" if vt else ""))
                        if names:
                            award_result = "🎁 中奖：" + " / ".join(names)
                    if not award_result:
                        if card_cnt == 0:
                            award_result = "⚠️ 未开通该商家免费会员卡，需先手机扫活动码免费入会一次"
                        elif pv_title and "上限" in pv_title:
                            award_result = f"ℹ️ {pv_title}"
                        else:
                            award_result = "未中奖（暂无奖品记录）"

                    self._log(
                        acc_id,
                        f"抽奖完成 → {award_result}",
                        state="done",
                        level="success" if "中奖" in award_result else "info",
                        step=5,
                        award_result=award_result,
                        api_events=list(api_events),
                    )
                    self.history_store.add_record(
                        {
                            "id": uuid.uuid4().hex[:8],
                            "time": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                            "accountId": acc["id"],
                            "accountName": acc["name"],
                            "campaignId": campaign.get("campaignId"),
                            "campaignName": campaign.get("name"),
                            "brandName": campaign.get("brandName"),
                            "awardResult": award_result,
                            "prizes": parsed_prizes,
                            "apiEvents": api_events,
                        }
                    )
                    if not headless:
                        for _ in range(30):
                            if stop_event.is_set() or page.is_closed():
                                break
                            time.sleep(0.5)

                ctx.close()
        except Exception as exc:
            self._log(acc_id, f"执行出错: {exc}", state="error", level="error")



# ========== QQ + Bark 推送通知（复用本机 bili-tool-notify 桥接） ==========
def send_qq_bark_notify(title: str, message: str) -> tuple[bool, str]:
    import os as _os
    token = (_os.environ.get("LIVE_NOTIFY_TOKEN") or "").strip()
    if not token:
        return False, "未配置 LIVE_NOTIFY_TOKEN"
    payload = json.dumps({"title": title, "message": message}, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        f"http://127.0.0.1:18999/live/{token}",
        data=payload,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            r.read()
        return True, "QQ + Bark 推送成功"
    except Exception as exc:
        return False, f"推送失败: {exc}"


def _extract_award_summary(task: dict[str, Any]) -> str:
    if task.get("award_result"):
        return str(task["award_result"])
    state = task.get("state")
    events = task.get("api_events") or []
    for ev in reversed(events):
        if "incentive-records" in str(ev.get("path") or ""):
            recs = (((ev.get("body") or {}).get("data") or {}).get("incentiveRecords")) or []
            if recs and recs[0].get("awardName"):
                return f"🎁 中奖：{recs[0]['awardName']}"
    # Check draw/receive, interactive/apply, award-results bodies
    for ev in reversed(events):
        path = str(ev.get("path") or "")
        body = ev.get("body")
        if not isinstance(body, dict):
            continue
        if any(k in path for k in ("draw/receive", "interactive/apply", "award-results")):
            data = body.get("data")
            if isinstance(data, dict):
                # Common Meituan POS award fields
                for key in ("awardName", "prizeName", "couponName", "name", "title", "giftName"):
                    if data.get(key):
                        return f"🎁 中奖：{data[key]}"
                prize = data.get("prizeInfo") or data.get("awardInfo") or data.get("lotteryResult")
                if isinstance(prize, dict):
                    for key in ("awardName", "prizeName", "couponName", "name", "title"):
                        if prize.get(key):
                            return f"🎁 中奖：{prize[key]}"
                if data.get("win") is False or data.get("isWin") is False:
                    return "未中奖（谢谢参与）"
            msg = body.get("message") or body.get("msg")
            if msg:
                return f"接口返回：{str(msg)[:40]}"
    if state == "error":
        last_log = (task.get("logs") or [{}])[-1].get("text", "执行异常")
        return f"❌ {str(last_log)[:45]}"
    if state == "cancelled":
        return "已取消"
    return "已完成（详情见面板截图）"


def notify_job_finished(job: dict[str, Any]) -> None:
    if not job or job.get("dry_run"):
        return
    camp = job.get("campaign") or {}
    cname = camp.get("name") or camp.get("brandName") or f"活动 {camp.get('campaignId', '')}"
    tasks = job.get("tasks") or {}
    lines = [f"活动：{cname}"]
    win_cnt = 0
    for t in tasks.values():
        res_txt = _extract_award_summary(t)
        if "中奖" in res_txt:
            win_cnt += 1
        lines.append(f"· {t.get('name', t.get('id'))}：{res_txt}")
    lines.append(f"时间：{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}")
    title = f"🎉 美团抽奖中奖 ({win_cnt}份)!" if win_cnt > 0 else f"🎯 美团抽奖已完成：{cname[:18]}"
    ok, msg = send_qq_bark_notify(title, "\n".join(lines))
    print(f"[NOTIFY] {ok} {msg}", flush=True)


# ========== 多活动预约队列（平时 0 浏览器内存，开抢前 2 分钟自动启动） ==========


PATROL_STATE_FILE = PROJECT_DIR / ".last_patrol_date"


def patrol_accounts_expiry(account_mgr: AccountManager, warn_days: float = 7.0, send_alert: bool = True) -> dict[str, Any]:
    """Check all accounts and alert via QQ+Bark if any account is expired or < warn_days remaining."""
    accs = account_mgr.check_all_accounts()
    warnings: list[str] = []
    for a in accs:
        st = a.get("status")
        dl = a.get("token_days_left")
        name = a.get("name") or a.get("id")
        if st != "valid":
            warnings.append(f"· {name}：已失效（状态: {st}），请重新登录")
        elif dl is not None and float(dl) < warn_days:
            warnings.append(f"· {name}：Cookie 仅剩 {float(dl):.1f} 天，建议尽快续期")
    notified = False
    notify_msg = "全部账号有效且未临期"
    if warnings and send_alert:
        title = f"美团抽奖账号预警（{len(warnings)} 个需关注）"
        body = "每日巡检发现以下账号需要处理：\n" + "\n".join(warnings)
        notified, notify_msg = send_qq_bark_notify(title, body)
    return {
        "checked": len(accs),
        "warnings": warnings,
        "notified": notified,
        "notify_msg": notify_msg,
    }


class ScheduleManager:
    PRE_WAKE_MS = 120_000  # 开抢前 2 分钟自动拉起浏览器

    def __init__(self, job_mgr: LotteryJobManager, account_mgr: AccountManager) -> None:
        self.job_mgr = job_mgr
        self.account_mgr = account_mgr
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._loop, daemon=True)
        self._thread.start()

    def _load(self) -> list[dict[str, Any]]:
        if not SCHEDULES_FILE.exists():
            return []
        try:
            data = json.loads(SCHEDULES_FILE.read_text(encoding="utf-8"))
            return data if isinstance(data, list) else []
        except Exception:
            return []

    def _save(self, items: list[dict[str, Any]]) -> None:
        SCHEDULES_FILE.write_text(json.dumps(items, ensure_ascii=False, indent=2), encoding="utf-8")

    def list_schedules(self) -> list[dict[str, Any]]:
        with self._lock:
            items = self._load()
        items.sort(key=lambda x: (0 if x.get("status") in ("pending", "running") else 1, x.get("start_ms") or 0))
        return items

    def add_schedule(
        self,
        campaign: dict[str, Any],
        account_ids: list[str],
        lead_ms: int = 0,
        stagger_ms: int = 150,
    ) -> dict[str, Any]:
        start_ms = campaign.get("startTime")
        end_ms = campaign.get("endTime")
        now_ms = int(time.time() * 1000)
        if end_ms and now_ms > int(end_ms):
            raise ValueError("该活动已结束，无法预约")
        if not start_ms:
            raise ValueError("该活动未解析出开抢时间，请直接点击「进入自动化抽奖流程」")
        start_ms = int(start_ms)
        trigger_ms = max(now_ms, start_ms - self.PRE_WAKE_MS)

        cid = str(campaign.get("campaignId") or campaign.get("url") or "")
        with self._lock:
            items = self._load()
            # Replace existing pending schedule for the same campaignId
            items = [x for x in items if not (x.get("status") == "pending" and str(x.get("campaign_id")) == cid)]
            entry = {
                "id": f"sch_{uuid.uuid4().hex[:8]}",
                "campaign_id": cid,
                "campaign_name": campaign.get("name") or campaign.get("brandName") or f"活动 {cid}",
                "brand_name": campaign.get("brandName") or "",
                "campaign": campaign,
                "account_ids": list(account_ids),
                "lead_ms": int(lead_ms),
                "stagger_ms": int(stagger_ms),
                "start_ms": start_ms,
                "start_text": fmt_ts_ms(start_ms),
                "trigger_ms": trigger_ms,
                "trigger_text": fmt_ts_ms(trigger_ms),
                "status": "pending",
                "created_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                "note": "",
            }
            items.append(entry)
            self._save(items[-50:])
        return entry

    def delete_schedule(self, sch_id: str) -> bool:
        with self._lock:
            items = self._load()
            new_items = [x for x in items if x.get("id") != sch_id]
            if len(new_items) == len(items):
                return False
            self._save(new_items)
            return True

    def _update(self, sch_id: str, **fields: Any) -> None:
        with self._lock:
            items = self._load()
            for x in items:
                if x.get("id") == sch_id:
                    x.update(fields)
                    break
            self._save(items)

    def _loop(self) -> None:
        while not self._stop.is_set():
            try:
                now_ms = int(time.time() * 1000)
                due = None
                with self._lock:
                    items = self._load()
                    for x in items:
                        if x.get("status") != "pending":
                            continue
                        end_ms = (x.get("campaign") or {}).get("endTime")
                        if end_ms and now_ms > int(end_ms):
                            x["status"] = "expired"
                            x["note"] = "活动已过期"
                            continue
                        if now_ms >= int(x.get("trigger_ms") or 0):
                            due = x
                            break
                    self._save(items)

                # Daily 09:05 Cookie expiry patrol (once per calendar day)
                now_dt = datetime.now()
                if now_dt.hour == 9 and now_dt.minute >= 5:
                    today_s = now_dt.strftime("%Y-%m-%d")
                    last_s = PATROL_STATE_FILE.read_text(encoding="utf-8").strip() if PATROL_STATE_FILE.exists() else ""
                    if last_s != today_s:
                        PATROL_STATE_FILE.write_text(today_s, encoding="utf-8")
                        threading.Thread(
                            target=patrol_accounts_expiry,
                            args=(self.account_mgr, 7.0, True),
                            daemon=True,
                        ).start()

                if due:
                    cur = self.job_mgr.get_status()
                    if not (cur and cur.get("status") == "running"):
                        acc_ids = due.get("account_ids") or [a["id"] for a in self.account_mgr.list_accounts() if a.get("status") == "valid"]
                        if not acc_ids:
                            self._update(due["id"], status="failed", note="无可用有效账号")
                        else:
                            try:
                                self._update(due["id"], status="running", note="已自动启动抢抽")
                                self.job_mgr.start_job(
                                    campaign=due["campaign"],
                                    account_ids=acc_ids,
                                    headless=True,
                                    dry_run=False,
                                    lead_ms=int(due.get("lead_ms") or 0),
                                    stagger_ms=int(due.get("stagger_ms") or 150),
                                )
                                # Wait for job completion in background
                                while True:
                                    st = self.job_mgr.get_status()
                                    if not st or st.get("status") != "running":
                                        self._update(due["id"], status="done", note=f"已执行 ({datetime.now().strftime('%H:%M:%S')})")
                                        break
                                    time.sleep(2)
                            except Exception as exc:
                                self._update(due["id"], status="failed", note=str(exc)[:80])
            except Exception as exc:
                print(f"[SCHEDULE_LOOP] err: {exc}", flush=True)
            time.sleep(5)


def parse_incentive_records(inc_body: dict[str, Any], campaign: dict[str, Any] | None = None) -> list[dict[str, Any]]:
    """Extract structured prize items (name, couponName, typeName, validTime, issueTime) from Meituan incentive-records."""
    camp = campaign or {}
    recs = ((inc_body or {}).get("data") or {}).get("incentiveRecords") or []
    out: list[dict[str, Any]] = []
    for rec in recs:
        if not isinstance(rec, dict):
            continue
        award_name = str(rec.get("awardName") or "").strip()
        issue_time = str(rec.get("issueTime") or "").strip()
        coupons = rec.get("coupons") or []
        if coupons and isinstance(coupons, list):
            for c in coupons:
                if not isinstance(c, dict):
                    continue
                od = c.get("originData") or {}
                dd = c.get("displayData") or {}
                cname = ((dd.get("name") or {}).get("value") or award_name or "").strip()
                tname = ((dd.get("typeName") or {}).get("value") or "").strip()
                vtime = ((dd.get("time") or {}).get("value") or "").strip()
                cid = od.get("couponId")
                out.append({
                    "couponId": str(cid) if cid is not None else "",
                    "awardName": award_name or cname,
                    "couponName": cname or award_name,
                    "typeName": tname,
                    "validTime": vtime,
                    "issueTime": issue_time,
                    "campaignId": str(camp.get("campaignId") or ""),
                    "campaignName": str(camp.get("name") or ""),
                    "brandName": str(camp.get("brandName") or ""),
                })
        elif award_name:
            out.append({
                "couponId": "",
                "awardName": award_name,
                "couponName": award_name,
                "typeName": "奖品",
                "validTime": "",
                "issueTime": issue_time,
                "campaignId": str(camp.get("campaignId") or ""),
                "campaignName": str(camp.get("name") or ""),
                "brandName": str(camp.get("brandName") or ""),
            })
    return out


def sync_prizes_from_meituan(account_mgr: AccountManager, campaign_store: CampaignStore, history_store: HistoryStore) -> dict[str, Any]:
    """Visit active/recent campaigns for all valid accounts concurrently, click '我的', and sync structured prize records."""
    from concurrent.futures import ThreadPoolExecutor

    camps = campaign_store.list_campaigns()
    if not camps:
        camps = [{"campaignId": "", "name": "美团活动", "brandName": "", "url": DEFAULT_URL}]
    accs = [a for a in account_mgr.list_accounts() if a.get("status") == "valid"]
    existing = history_store.list_history()

    seen_keys = set()
    for h in existing:
        aid = h.get("accountId") or h.get("accountName") or ""
        for pr in (h.get("prizes") or []):
            k = (aid, pr.get("couponId") or f"{pr.get('campaignId')}:{pr.get('couponName')}:{pr.get('issueTime')}")
            seen_keys.add(k)

    def _sync_one(acc: dict[str, Any]) -> list[tuple[dict[str, Any], list[dict[str, Any]]]]:
        found: list[tuple[dict[str, Any], list[dict[str, Any]]]] = []
        with sync_playwright() as p_pw:
            ctx = None
            try:
                ctx = launch_server_context(p_pw, acc["profile_dir"], headless=True)
                page = ctx.pages[0] if ctx.pages else ctx.new_page()
                for camp in camps[:3]:
                    inc_holder: dict[str, Any] = {}

                    def on_resp(resp: Response) -> None:
                        if "incentive-records" in resp.url:
                            try:
                                inc_holder["body"] = resp.json()
                            except Exception:
                                pass

                    page.on("response", on_resp)
                    try:
                        page.goto(camp["url"], wait_until="domcontentloaded", timeout=15000)
                        my_tab = page.get_by_text("我的", exact=True).first
                        try:
                            my_tab.wait_for(state="visible", timeout=7000)
                            my_tab.click(force=True, timeout=3000)
                        except Exception:
                            # Fallback: click any element whose text is 我的
                            page.evaluate("""() => {
                                const els = Array.from(document.querySelectorAll('div,span,button,a'));
                                const el = els.find(e => (e.textContent || '').trim() === '我的');
                                if (el) el.click();
                            }""")
                        # Wait up to 4s for incentive-records response
                        for _ in range(20):
                            if inc_holder.get("body"):
                                break
                            page.wait_for_timeout(200)
                    except Exception as exc:
                        print(f"[PRIZE_SYNC] {acc.get('name')} camp err: {exc}", flush=True)
                    finally:
                        try:
                            page.remove_listener("response", on_resp)
                        except Exception:
                            pass

                    prizes = parse_incentive_records(inc_holder.get("body") or {}, camp)
                    if prizes:
                        found.append((camp, prizes))
            except Exception as exc:
                print(f"[PRIZE_SYNC] {acc.get('name')} err: {exc}", flush=True)
            finally:
                if ctx is not None:
                    try:
                        ctx.close()
                    except Exception:
                        pass
        return found

    added = 0
    if accs:
        with ThreadPoolExecutor(max_workers=min(3, len(accs))) as ex:
            futs = [(acc, ex.submit(_sync_one, acc)) for acc in accs]
            for acc, fut in futs:
                try:
                    results = fut.result(timeout=45)
                except Exception as exc:
                    print(f"[PRIZE_SYNC] {acc.get('name')} future err: {exc}", flush=True)
                    continue
                for camp, prizes in results:
                    new_prizes = []
                    for pr in prizes:
                        k = (acc["id"], pr.get("couponId") or f"{pr.get('campaignId')}:{pr.get('couponName')}:{pr.get('issueTime')}")
                        if k not in seen_keys:
                            seen_keys.add(k)
                            new_prizes.append(pr)
                    if new_prizes:
                        names = [pr.get("couponName") or pr.get("awardName") for pr in new_prizes]
                        history_store.add_record({
                            "id": uuid.uuid4().hex[:8],
                            "time": new_prizes[0].get("issueTime") or datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                            "accountId": acc["id"],
                            "accountName": acc["name"],
                            "campaignId": camp.get("campaignId"),
                            "campaignName": camp.get("name"),
                            "brandName": camp.get("brandName"),
                            "awardResult": "🎁 中奖：" + " / ".join(names),
                            "prizes": new_prizes,
                            "apiEvents": [],
                        })
                        added += len(new_prizes)

    return {"added": added, "history": history_store.list_history()}
