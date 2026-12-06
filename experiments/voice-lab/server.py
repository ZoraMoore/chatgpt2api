"""单账号语音实验接口；与生产应用、号池和任务存储独立。"""
from __future__ import annotations

import asyncio
import hmac
import json
import os
import re
import uuid
from contextlib import asynccontextmanager

from fastapi import FastAPI, Header, HTTPException
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field
from typing import Literal

from voice_client import ACCOUNT_PATH, RESULTS, run_test

KEY = os.environ.get("VOICE_LAB_KEY", "")
if len(KEY) < 16:
    raise RuntimeError("voice_lab_key_not_configured")
jobs: dict[str, dict] = {}
active: asyncio.Task | None = None


@asynccontextmanager
async def lifespan(_app):
    yield
    if active and not active.done():
        active.cancel()
        await asyncio.gather(active, return_exceptions=True)


app = FastAPI(title="隔离语音协议实验", docs_url=None, redoc_url=None, openapi_url=None, lifespan=lifespan)


def require_auth(authorization: str | None):
    supplied = (authorization or "").removeprefix("Bearer ")
    if not hmac.compare_digest(supplied.encode(), KEY.encode()):
        raise HTTPException(401, "unauthorized")


class TestRequest(BaseModel):
    prompt: str = Field(default="请生成一张白色背景上的可爱小猫图片。", min_length=1, max_length=4000)
    route: Literal["vp", "wm"] = "wm"
    model: Literal["gpt-6-thinking", "gpt-6", "auto", "gpt-4o"] = "gpt-6-thinking"
    image_requested: bool = True
    connect_only: bool = False


@app.get("/health")
def health():
    return {"status": "ok", "service": "voice-lab", "experimental": True}


@app.get("/")
def index():
    return {"service": "voice-lab", "experimental": True,
            "description": "纯 Python WebRTC 静音语音文字实验；服务健康不代表上游已连通。",
            "authentication": "测试接口使用 API 站管理员 Bearer 凭据",
            "endpoints": {"status": "GET status", "start_test": "POST tests", "test_result": "GET tests/{id}"}}


@app.get("/status")
def status(authorization: str | None = Header(default=None)):
    require_auth(authorization)
    return {"experimental": True, "account_count": 1 if ACCOUNT_PATH.is_file() else 0,
            "transport": "python-aiortc", "browser_required": False,
            "timezone": "America/Los_Angeles", "busy": bool(active and not active.done()), "tests": list(jobs.values())[-10:]}


@app.post("/tests", status_code=202)
async def start(body: TestRequest, authorization: str | None = Header(default=None)):
    global active
    require_auth(authorization)
    if not body.prompt.strip() or "\x00" in body.prompt:
        raise HTTPException(422, "invalid_prompt")
    if active and not active.done():
        raise HTTPException(409, "voice_test_busy")
    # 一个实验实例只有一个指定账号，拒绝并发，避免连接和提示词串到其他任务。
    task_id = str(uuid.uuid4())
    report = {"id": task_id, "stage": "queued", "route": body.route, "model": body.model,
              "timezone": "America/Los_Angeles", "image_requested": body.image_requested,
              "connect_only": body.connect_only, "text_submissions": 0, "successful": False}
    while len(jobs) >= 100:
        jobs.pop(next(iter(jobs)))
    jobs[task_id] = report
    active = asyncio.create_task(run_test(report, prompt=body.prompt, route=body.route, model=body.model,
                                          image_requested=body.image_requested, connect_only=body.connect_only))
    return {"id": task_id, "stage": report["stage"]}


@app.get("/tests/{task_id}")
def result(task_id: str, authorization: str | None = Header(default=None)):
    require_auth(authorization)
    if not re.fullmatch(r"[a-f0-9-]{36}", task_id):
        raise HTTPException(404, "test_not_found")
    if task_id in jobs:
        return jobs[task_id]
    path = RESULTS / (task_id + ".json")
    if path.is_file():
        return json.loads(path.read_text())
    raise HTTPException(404, "test_not_found")


@app.get("/tests/{task_id}/image")
def image(task_id: str, authorization: str | None = Header(default=None)):
    require_auth(authorization)
    if not re.fullmatch(r"[a-f0-9-]{36}", task_id):
        raise HTTPException(404, "image_not_found")
    path = RESULTS / (task_id + ".png")
    if not path.is_file():
        raise HTTPException(404, "image_not_found")
    return FileResponse(path, media_type="image/png", headers={"Cache-Control": "no-store"})
