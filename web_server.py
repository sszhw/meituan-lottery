"""FastAPI web console for multi-account Meituan QR lottery automation."""

from __future__ import annotations

from typing import Any

from fastapi import FastAPI, File, HTTPException, UploadFile
from fastapi.responses import FileResponse, HTMLResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel
import uvicorn

from backend_core import (
    PROJECT_DIR,
    RESULTS_DIR,
    AccountManager,
    CampaignStore,
    HistoryStore,
    LotteryJobManager,
    ScheduleManager,
    decode_qr_bytes,
    send_qq_bark_notify,
    sync_prizes_from_meituan,
    patrol_accounts_expiry,
    fetch_campaign_display,
)

WEB_DIR = PROJECT_DIR / "web"
RESULTS_DIR.mkdir(parents=True, exist_ok=True)

app = FastAPI(title="美团粉丝群多账号自动抽奖控制台")
app.mount("/results", StaticFiles(directory=str(RESULTS_DIR)), name="results")

account_mgr = AccountManager()
campaign_store = CampaignStore()
history_store = HistoryStore()
job_mgr = LotteryJobManager(account_mgr, history_store)
schedule_mgr = ScheduleManager(job_mgr, account_mgr)


class CreateAccountReq(BaseModel):
    name: str


class ImportCookieReq(BaseModel):
    cookie: str


class SmsSendReq(BaseModel):
    phone: str


class SmsVerifyReq(BaseModel):
    code: str


class ParseUrlReq(BaseModel):
    url: str


class StartJobReq(BaseModel):
    campaign: dict[str, Any]
    account_ids: list[str]
    headless: bool = False
    dry_run: bool = False
    lead_ms: int = 0
    stagger_ms: int = 150


@app.get("/favicon.ico")
def favicon():
    from fastapi.responses import Response
    return Response(status_code=204)


@app.get("/", response_class=HTMLResponse)
def index() -> FileResponse:
    return FileResponse(WEB_DIR / "index.html", headers={"Cache-Control": "no-store, no-cache, must-revalidate"})


@app.get("/api/accounts")
def api_list_accounts() -> dict[str, Any]:
    return {"accounts": account_mgr.list_accounts()}


@app.post("/api/accounts")
def api_create_account(req: CreateAccountReq) -> dict[str, Any]:
    acc = account_mgr.create_account(req.name)
    return {"account": acc}


@app.patch("/api/accounts/{acc_id}")
def api_rename_account(acc_id: str, req: CreateAccountReq) -> dict[str, Any]:
    try:
        acc = account_mgr.rename_account(acc_id, req.name)
        return {"account": acc}
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@app.delete("/api/accounts/{acc_id}")
def api_delete_account(acc_id: str) -> dict[str, Any]:
    ok = account_mgr.delete_account(acc_id)
    if not ok:
        raise HTTPException(status_code=404, detail="账号不存在")
    return {"ok": True}


@app.post("/api/accounts/{acc_id}/login")
def api_start_login(acc_id: str) -> dict[str, Any]:
    try:
        account_mgr.start_login(acc_id)
        return {"ok": True, "message": "已弹出 Edge 登录窗口，登录完成后点击「完成登录」或直接关闭窗口。"}
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@app.post("/api/accounts/{acc_id}/login/finish")
def api_finish_login(acc_id: str) -> dict[str, Any]:
    account_mgr.finish_login(acc_id)
    return {"ok": True}


@app.post("/api/accounts/{acc_id}/sms/send")
def api_sms_send(acc_id: str, req: SmsSendReq) -> dict[str, Any]:
    try:
        return account_mgr.sms_send(acc_id, req.phone)
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@app.post("/api/accounts/{acc_id}/sms/verify")
def api_sms_verify(acc_id: str, req: SmsVerifyReq) -> dict[str, Any]:
    try:
        return account_mgr.sms_verify(acc_id, req.code)
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@app.post("/api/accounts/{acc_id}/import-cookie")
def api_import_cookie(acc_id: str, req: ImportCookieReq) -> dict[str, Any]:
    try:
        acc = account_mgr.import_cookies(acc_id, req.cookie)
        return {"account": acc}
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@app.post("/api/accounts/{acc_id}/check")
def api_check_account(acc_id: str) -> dict[str, Any]:
    try:
        acc = account_mgr.check_account(acc_id)
        return {"account": acc}
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@app.post("/api/accounts/check-all")
def api_check_all_accounts() -> dict[str, Any]:
    return {"accounts": account_mgr.check_all_accounts()}


@app.get("/api/campaigns")
def api_list_campaigns() -> dict[str, Any]:
    return {"campaigns": campaign_store.list_campaigns()}


@app.post("/api/campaigns/cleanup-ended")
def api_cleanup_ended_campaigns() -> dict[str, Any]:
    removed = campaign_store.cleanup_ended()
    return {"ok": True, "removed": removed, "campaigns": campaign_store.list_campaigns()}


@app.post("/api/accounts/patrol")
def api_patrol_accounts() -> dict[str, Any]:
    return patrol_accounts_expiry(account_mgr, warn_days=7.0, send_alert=True)


@app.delete("/api/campaigns/{campaign_id}")
def api_delete_campaign(campaign_id: str) -> dict[str, Any]:
    campaign_store.delete(campaign_id)
    return {"ok": True}


@app.post("/api/parse-qr")
async def api_parse_qr(file: UploadFile = File(...)) -> dict[str, Any]:
    import asyncio
    raw = await file.read()
    if not raw:
        raise HTTPException(status_code=400, detail="上传文件为空")
    try:
        def _work() -> dict[str, Any]:
            url = decode_qr_bytes(raw)
            campaign = fetch_campaign_display(url)
            campaign_store.upsert(campaign)
            return campaign
        campaign = await asyncio.to_thread(_work)
        return {"campaign": campaign, "campaigns": campaign_store.list_campaigns()}
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@app.post("/api/parse-url")
def api_parse_url(req: ParseUrlReq) -> dict[str, Any]:
    try:
        campaign = fetch_campaign_display(req.url.strip())
        campaign_store.upsert(campaign)
        return {"campaign": campaign, "campaigns": campaign_store.list_campaigns()}
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@app.post("/api/jobs/start")
def api_start_job(req: StartJobReq) -> dict[str, Any]:
    try:
        job = job_mgr.start_job(
            campaign=req.campaign,
            account_ids=req.account_ids,
            headless=req.headless,
            dry_run=req.dry_run,
            lead_ms=req.lead_ms,
            stagger_ms=req.stagger_ms,
        )
        return {"job": job}
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@app.post("/api/jobs/stop")
def api_stop_job() -> dict[str, Any]:
    return {"stopped": job_mgr.stop_job()}


@app.get("/api/jobs/status")
def api_job_status() -> dict[str, Any]:
    return {"job": job_mgr.get_status()}


class CreateScheduleReq(BaseModel):
    campaign: dict[str, Any]
    account_ids: list[str]
    lead_ms: int = 0
    stagger_ms: int = 150


@app.get("/api/schedules")
def api_list_schedules() -> dict[str, Any]:
    return {"schedules": schedule_mgr.list_schedules()}


@app.post("/api/schedules")
def api_create_schedule(req: CreateScheduleReq) -> dict[str, Any]:
    try:
        item = schedule_mgr.add_schedule(
            campaign=req.campaign,
            account_ids=req.account_ids,
            lead_ms=req.lead_ms,
            stagger_ms=req.stagger_ms,
        )
        return {"schedule": item, "schedules": schedule_mgr.list_schedules()}
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@app.delete("/api/schedules/{sch_id}")
def api_delete_schedule(sch_id: str) -> dict[str, Any]:
    ok = schedule_mgr.delete_schedule(sch_id)
    if not ok:
        raise HTTPException(status_code=404, detail="预约记录不存在")
    return {"ok": True, "schedules": schedule_mgr.list_schedules()}


@app.post("/api/notify/test")
def api_test_notify() -> dict[str, Any]:
    ok, msg = send_qq_bark_notify(
        "🔔 美团抽奖通知测试",
        f"美团多账号抽奖已接入 QQ + Bark 双通道通知！\n当前有效账号：{sum(1 for a in account_mgr.list_accounts() if a.get('status')=='valid')} 个",
    )
    if not ok:
        raise HTTPException(status_code=500, detail=msg)
    return {"ok": True, "message": msg}


@app.post("/api/prizes/sync")
def api_sync_prizes() -> dict[str, Any]:
    try:
        return sync_prizes_from_meituan(account_mgr, campaign_store, history_store)
    except Exception as exc:
        raise HTTPException(status_code=500, detail=str(exc))


@app.get("/api/history")
def api_history() -> dict[str, Any]:
    return {"history": history_store.list_history()}


@app.delete("/api/history")
def api_clear_history() -> dict[str, Any]:
    history_store.clear()
    return {"ok": True}


def main() -> None:
    uvicorn.run(app, host="127.0.0.1", port=8765, log_level="info")


if __name__ == "__main__":
    main()
