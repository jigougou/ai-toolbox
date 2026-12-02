"""HTTP API、服务端页面与匿名用量记录。"""

import hashlib
import ipaddress
import json
import os
import sqlite3
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlsplit
from xml.etree import ElementTree as ET

import httpx
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse, PlainTextResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from jinja2 import TemplateError
from pydantic import BaseModel, ConfigDict, Field, field_validator
from starlette.concurrency import run_in_threadpool

from .engine import InputError, run_tool
from .limits import DailyQuota, RateLimiter
from .llm import from_spec
from .registry import load_tools

ROOT = Path(__file__).resolve().parent.parent
PACKAGE = Path(__file__).resolve().parent


class Settings(BaseModel):
    model_config = ConfigDict(extra="forbid")

    tools_dir: Path = ROOT / "tools"
    db_path: Path = ROOT / "data" / "usage.sqlite"
    llm_spec: str = "fake"
    rate_per_min: float = Field(default=10, gt=0, allow_inf_nan=False)
    burst: int = Field(default=5, ge=1)
    daily_quota: int = Field(default=50, ge=0)
    max_request_bytes: int = Field(default=64 * 1024, gt=0)
    site_url: str = ""
    trust_proxy: bool = False
    site_name: str = "AI 小工具箱"

    @field_validator("site_url")
    @classmethod
    def valid_site_url(cls, value):
        value = value.rstrip("/")
        if value:
            parts = urlsplit(value)
            if (parts.scheme not in {"http", "https"} or not parts.netloc
                    or parts.query or parts.fragment or parts.username or parts.password):
                raise ValueError("site_url 必须是无认证、查询参数和片段的 HTTP(S) 地址")
        return value

    @classmethod
    def from_env(cls):
        return cls(**{
            name: os.environ[f"TOOLBOX_{name.upper()}"]
            for name in cls.model_fields if f"TOOLBOX_{name.upper()}" in os.environ
        })


def create_app(settings: Settings, llm=None) -> FastAPI:
    tools = load_tools(settings.tools_dir)
    model = llm if llm is not None else from_spec(settings.llm_spec)
    limiter = RateLimiter(settings.rate_per_min, settings.burst)
    quota = DailyQuota(settings.daily_quota)
    settings.db_path.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(settings.db_path)) as db, db:
        db.execute("""CREATE TABLE IF NOT EXISTS usage (
            id INTEGER PRIMARY KEY, tool_id TEXT NOT NULL, created_at TEXT NOT NULL,
            ip_hash TEXT NOT NULL, success INTEGER NOT NULL, cost_cny REAL NOT NULL
        )""")

    app = FastAPI(title=settings.site_name, docs_url=None, redoc_url=None, openapi_url=None)
    app.mount("/static", StaticFiles(directory=PACKAGE / "static"), name="static")
    templates = Jinja2Templates(directory=PACKAGE / "templates")
    templates.env.autoescape = True

    def get_tool(tool_id):
        if tool_id not in tools:
            raise HTTPException(404, "工具不存在")
        return tools[tool_id]

    def record(tool_id, key, success, cost=0.0):
        with closing(sqlite3.connect(settings.db_path, timeout=10)) as db, db:
            db.execute(
                "INSERT INTO usage (tool_id, created_at, ip_hash, success, cost_cny) "
                "VALUES (?, ?, ?, ?, ?)",
                (tool_id, datetime.now(timezone.utc).isoformat(),
                 hashlib.sha256(key.encode()).hexdigest()[:16], int(success), cost),
            )

    def client_key(request):
        direct = request.client.host if request.client else "unknown"
        if settings.trust_proxy:
            forwarded = request.headers.get("x-forwarded-for", "").split(",")[0].strip()
            try:
                return str(ipaddress.ip_address(forwarded))
            except ValueError:
                pass
        return direct

    def site_url(request):
        return settings.site_url or str(request.base_url).rstrip("/")

    @app.get("/api/tools")
    def list_tools():
        return [t.model_dump(include={"id", "name", "description", "category"})
                for t in tools.values()]

    @app.get("/api/tools/{tool_id}")
    def tool_detail(tool_id: str):
        return get_tool(tool_id).model_dump(include={
            "id", "name", "description", "category", "inputs", "output", "examples", "disclaimer",
        })

    @app.post("/api/tools/{tool_id}/run")
    async def execute_tool(tool_id: str, request: Request):
        tool = get_tool(tool_id)
        key = client_key(request)
        if not limiter.allow(key):
            await run_in_threadpool(record, tool_id, key, False)
            return JSONResponse({"detail": "请求过于频繁，请稍后重试"}, status_code=429)
        if not quota.consume(key):
            await run_in_threadpool(record, tool_id, key, False)
            return JSONResponse({"detail": "今日配额已用完，上海时间零点后恢复"}, status_code=429)
        raw = bytearray()
        async for chunk in request.stream():
            if len(raw) + len(chunk) > settings.max_request_bytes:
                await run_in_threadpool(record, tool_id, key, False)
                return JSONResponse({"detail": "请求体过大"}, status_code=413)
            raw.extend(chunk)
        try:
            try:
                body = json.loads(raw)
            except (ValueError, RecursionError):
                raise InputError("inputs", "请求必须是有效 JSON") from None
            if not isinstance(body, dict) or not isinstance(body.get("inputs"), dict):
                raise InputError("inputs", "请提供 inputs 对象")
            result = await run_in_threadpool(run_tool, tool, body["inputs"], model)
        except InputError as exc:
            await run_in_threadpool(record, tool_id, key, False)
            return JSONResponse({"field": exc.field, "message": exc.message}, status_code=422)
        except (httpx.HTTPError, TemplateError, ValueError, TypeError, KeyError,
                IndexError, RuntimeError):
            # 不将上游响应、异常文本或模板内容返回客户端。
            await run_in_threadpool(record, tool_id, key, False)
            return JSONResponse({"detail": "生成服务暂时不可用，请稍后重试"}, status_code=502)
        await run_in_threadpool(record, tool_id, key, True, result.cost_cny)
        return {"output": result.text, "tool": tool.id}

    @app.get("/")
    def home(request: Request):
        groups = {}
        for tool in tools.values():
            groups.setdefault(tool.category, []).append(tool)
        return templates.TemplateResponse(request=request, name="index.html", context={
            "site_name": settings.site_name, "groups": groups,
            "title": settings.site_name + " · 让日常工作轻一点",
            "description": "面向中小商家与上班族的 AI 工具箱，快速生成文案、周报、邮件与客服话术。",
            "keywords": "AI工具,小红书文案,周报生成,电商文案,办公效率",
            "canonical": site_url(request) + "/",
        })

    @app.get("/t/{tool_id}")
    def tool_page(tool_id: str, request: Request):
        tool = get_tool(tool_id)
        keywords = tool.seo.get("keywords", "")
        return templates.TemplateResponse(request=request, name="tool.html", context={
            "site_name": settings.site_name, "tool": tool,
            "title": tool.seo["title"],
            "description": tool.seo.get("description") or tool.description,
            "keywords": ",".join(keywords) if isinstance(keywords, list) else keywords,
            "canonical": site_url(request) + "/t/" + tool.id,
        })

    @app.get("/sitemap.xml")
    def sitemap(request: Request):
        root = ET.Element("urlset", xmlns="http://www.sitemaps.org/schemas/sitemap/0.9")
        for path in ["/"] + ["/t/" + tool_id for tool_id in tools]:
            node = ET.SubElement(root, "url")
            ET.SubElement(node, "loc").text = site_url(request) + path
        return Response(ET.tostring(root, encoding="utf-8", xml_declaration=True),
                        media_type="application/xml")

    @app.get("/robots.txt", response_class=PlainTextResponse)
    def robots(request: Request):
        return "User-agent: *\nAllow: /\nDisallow: /api/\nSitemap: " + site_url(request) + "/sitemap.xml\n"

    return app


def app_from_env() -> FastAPI:
    return create_app(Settings.from_env())
