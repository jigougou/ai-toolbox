"""验收之外的输入、隐私、代理和模型适配边界。"""

import asyncio
import hashlib
import json
import sqlite3
from datetime import datetime, timezone

import httpx
import pytest
import yaml
from fastapi.testclient import TestClient

from toolbox.app import Settings, create_app
from toolbox.engine import InputError, render_prompt, validate_inputs
from toolbox.limits import DailyQuota, RateLimiter
from toolbox.llm import FakeLLM, OpenAICompatLLM, from_spec
from toolbox.registry import ToolSpec, load_tools


@pytest.fixture()
def tool_data():
    return {
        "id": "safe-tool", "name": "测试工具", "description": "公开描述", "category": "测试",
        "inputs": [
            {"name": "topic", "label": "主题", "max_length": 100},
            {"name": "count", "label": "数量", "type": "number", "default": 0},
        ],
        "system": "PRIVATE_SYSTEM", "prompt": "PRIVATE_PROMPT {{ topic }} {{ count }}",
    }


def make_app(tmp_path, tool_data, llm=None, **kwargs):
    directory = tmp_path / "tools"
    directory.mkdir(exist_ok=True)
    (directory / "tool.yaml").write_text(yaml.safe_dump(tool_data), encoding="utf-8")
    settings = Settings(tools_dir=directory, db_path=tmp_path / "usage.sqlite",
                        burst=20, rate_per_min=60, **kwargs)
    return create_app(settings, llm=llm if llm is not None else FakeLLM(["result"]))


@pytest.mark.parametrize("value", [True, False, "NaN", "Infinity", float("inf"), {}, []])
def test_invalid_numeric_inputs(tool_data, value):
    with pytest.raises(InputError) as exc:
        validate_inputs(ToolSpec(**tool_data), {"topic": "hello", "count": value})
    assert exc.value.field == "count"


def test_inert_template_values_and_defaults(tool_data):
    tool = ToolSpec(**tool_data)
    values = validate_inputs(tool, {"topic": "{{ cycler.__init__.__globals__ }}", "extra": "x"})
    assert values["count"] == 0 and "extra" not in values
    assert "{{ cycler.__init__.__globals__ }}" in render_prompt(tool, values)[-1]["content"]
    values = validate_inputs(tool, {"topic": "x", "count": "-1.25"})
    assert values["count"] == -1.25
    tool.system = ""
    assert [m["role"] for m in render_prompt(tool, values)] == ["user"]


def test_registry_bad_select_and_order(tmp_path, tool_data):
    tool_data["inputs"].append({"name": "choice", "label": "选项", "type": "select"})
    with pytest.raises(ValueError):
        ToolSpec(**tool_data)
    tool_data["inputs"].pop()
    second = {**tool_data, "id": "other-tool"}
    (tmp_path / "z.yaml").write_text(yaml.safe_dump(second), encoding="utf-8")
    (tmp_path / "a.yaml").write_text(yaml.safe_dump(tool_data), encoding="utf-8")
    assert list(load_tools(tmp_path)) == ["safe-tool", "other-tool"]


def test_quota_shanghai_midnight_and_fractional_refill():
    now = [datetime(2026, 1, 1, 15, 59, 59, tzinfo=timezone.utc).timestamp()]
    quota = DailyQuota(1, clock=lambda: now[0])
    assert quota.consume("a") and not quota.consume("a")
    assert quota.consume("b")
    now[0] += 1
    assert quota.consume("a") and quota.consume("b")
    limiter = RateLimiter(30, 1, clock=lambda: now[0])
    assert limiter.allow("a")
    now[0] += 1
    assert not limiter.allow("a")
    now[0] += 1
    assert limiter.allow("a")


def test_api_metadata_escaping_and_private_files(tmp_path, tool_data):
    tool_data["name"] = '<script>alert("x")</script>'
    client = TestClient(make_app(tmp_path, tool_data))
    for path in ("/api/tools", "/api/tools/safe-tool", "/", "/t/safe-tool"):
        response = client.get(path)
        assert response.status_code == 200
        assert "PRIVATE_SYSTEM" not in response.text and "PRIVATE_PROMPT" not in response.text
    page = client.get("/t/safe-tool").text
    assert "<script>alert" not in page and "&lt;script&gt;" in page
    assert client.get("/tools/tool.yaml").status_code == 404
    assert client.get("/static/../registry.py").status_code == 404


def test_invalid_json_and_usage_privacy(tmp_path, tool_data):
    client = TestClient(make_app(tmp_path, tool_data))
    secret = "PRIVATE_CUSTOMER_TEXT"
    assert client.post("/api/tools/safe-tool/run", json={"inputs": {"topic": secret}}).status_code == 200
    for body in ("{", "[]", '{"inputs": []}'):
        response = client.post("/api/tools/safe-tool/run", content=body)
        assert response.status_code == 422 and response.json()["field"] == "inputs"
    with sqlite3.connect(tmp_path / "usage.sqlite") as db:
        rows = db.execute("SELECT ip_hash, success, cost_cny FROM usage ORDER BY id").fetchall()
        assert secret not in "\n".join(db.iterdump())
    assert [r[1] for r in rows] == [1, 0, 0, 0]
    assert all(r[0] == hashlib.sha256(b"testclient").hexdigest()[:16] for r in rows)


@pytest.mark.parametrize("trust_proxy", [False, True])
def test_proxy_trust_controls_quota_key(tmp_path, tool_data, trust_proxy):
    client = TestClient(make_app(tmp_path, tool_data, daily_quota=1, trust_proxy=trust_proxy))
    endpoint = "/api/tools/safe-tool/run"
    first = client.post(endpoint, json={"inputs": {"topic": "a"}},
                        headers={"X-Forwarded-For": "192.0.2.1, 10.0.0.1"})
    second = client.post(endpoint, json={"inputs": {"topic": "b"}},
                         headers={"X-Forwarded-For": "192.0.2.2, 10.0.0.1"})
    assert first.status_code == 200
    assert second.status_code == (200 if trust_proxy else 429)


def test_failed_validation_consumes_quota_before_model(tmp_path, tool_data):
    llm = FakeLLM(["ok"])
    client = TestClient(make_app(tmp_path, tool_data, llm=llm, daily_quota=1))
    assert client.post("/api/tools/safe-tool/run", json={"inputs": {}}).status_code == 422
    assert client.post("/api/tools/safe-tool/run", json={"inputs": {"topic": "x"}}).status_code == 429
    assert llm.calls == []


def test_upstream_error_is_not_exposed(tmp_path, tool_data):
    class BrokenLLM:
        def chat(self, *args, **kwargs):
            raise RuntimeError("SECRET_KEY_AND_PROMPT")

    client = TestClient(make_app(tmp_path, tool_data, llm=BrokenLLM()))
    response = client.post("/api/tools/safe-tool/run", json={"inputs": {"topic": "x"}})
    assert response.status_code == 502 and "SECRET" not in response.text
    with sqlite3.connect(tmp_path / "usage.sqlite") as db:
        assert db.execute("SELECT success, cost_cny FROM usage").fetchone() == (0, 0.0)


def test_settings_env_and_provider_selection(monkeypatch):
    monkeypatch.setenv("TOOLBOX_TRUST_PROXY", "false")
    monkeypatch.setenv("TOOLBOX_BURST", "7")
    settings = Settings.from_env()
    assert settings.trust_proxy is False and settings.burst == 7
    monkeypatch.setenv("DEEPSEEK_API_KEY", "test-key")
    monkeypatch.setenv("TOOLBOX_BASE_URL", "https://gateway.example/v1/")
    provider = from_spec("deepseek:custom-model")
    assert provider.model == "custom-model"
    assert provider.base_url == "https://gateway.example/v1"
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    with pytest.raises(ValueError):
        from_spec("openai")


def test_compat_request_and_accounting(monkeypatch):
    requests = []

    def handler(request):
        requests.append(request)
        return httpx.Response(200, json={
            "model": "actual-model", "choices": [{"message": {"content": "answer"}}],
            "usage": {"cost_cny": 0.012},
        })

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        monkeypatch.setattr(httpx, "post", client.post)
        response = OpenAICompatLLM("test-key", "https://gateway.example/v1", "model").chat(
            [{"role": "user", "content": "hello"}], temperature=0.2)
    assert response.text == "answer" and response.model == "actual-model"
    assert response.cost_cny == 0.012
    assert str(requests[0].url) == "https://gateway.example/v1/chat/completions"
    assert requests[0].headers["authorization"] == "Bearer test-key"


def test_all_bundled_examples_validate():
    from pathlib import Path

    for tool in load_tools(Path(__file__).resolve().parents[1] / "tools").values():
        assert tool.seo.get("description") and tool.examples
        for example in tool.examples:
            validate_inputs(tool, example["inputs"])


def test_fake_demo_does_not_echo_private_prompt(tmp_path, tool_data):
    client = TestClient(make_app(tmp_path, tool_data, llm=from_spec("fake")))
    response = client.post("/api/tools/safe-tool/run", json={"inputs": {"topic": "hello"}})
    assert response.status_code == 200
    assert "PRIVATE_PROMPT" not in response.json()["output"]
    messages = [{"role": "user", "content": "x" * 60}]
    debug = FakeLLM()
    assert debug(messages).text == "FAKE:" + "x" * 50
    fake = FakeLLM(["first", "last"])
    assert [fake.chat(messages).text for _ in range(3)] == ["first", "last", "last"]


@pytest.mark.parametrize("headers", [[], [(b"content-length", b"1")],
                                     [(b"transfer-encoding", b"chunked")]])
def test_body_limit_counts_stream_bytes_before_json(tmp_path, tool_data, monkeypatch, headers):
    llm = FakeLLM(["ok"])
    app = make_app(tmp_path, tool_data, llm=llm)
    parsed = []
    original_loads = json.loads

    def track_json(*args, **kwargs):
        parsed.append(True)
        return original_loads(*args, **kwargs)

    monkeypatch.setattr(json, "loads", track_json)
    prefix = b'{"inputs":{"topic":"hello"},"extra":"'
    chunks = iter([prefix, b"x" * (64 * 1024), b'"}'])
    received, sent = [], []

    async def receive():
        received.append(True)
        chunk = next(chunks)
        return {"type": "http.request", "body": chunk, "more_body": chunk != b'"}'}

    async def send(message):
        sent.append(message)

    asyncio.run(app({"type": "http", "method": "POST", "scheme": "http",
                     "path": "/api/tools/safe-tool/run", "raw_path": b"/api/tools/safe-tool/run",
                     "query_string": b"", "headers": headers, "server": ("test", 80),
                     "client": ("testclient", 1)}, receive, send))
    assert sent[0]["status"] == 413
    assert len(received) == 2  # 超限立即停止读取，不等待流结束。
    assert parsed == [] and llm.calls == []


@pytest.mark.parametrize("extra_bytes, expected", [(0, 200), (1, 413)])
def test_body_limit_exact_utf8_boundary(tmp_path, tool_data, extra_bytes, expected):
    client = TestClient(make_app(tmp_path, tool_data))
    body = json.dumps({"inputs": {"topic": "中文"}, "extra": ""}, ensure_ascii=False).encode()
    body = body[:-2] + b"x" * (64 * 1024 - len(body) + extra_bytes) + body[-2:]
    response = client.post("/api/tools/safe-tool/run", content=body)
    assert response.status_code == expected


def test_configured_body_limit(tmp_path, tool_data, monkeypatch):
    monkeypatch.setenv("TOOLBOX_MAX_REQUEST_BYTES", "32")
    limit = Settings.from_env().max_request_bytes
    client = TestClient(make_app(tmp_path, tool_data, max_request_bytes=limit))
    body = b'{"inputs":{"topic":"hello"}}'
    assert client.post("/api/tools/safe-tool/run", content=body).status_code == 200
    assert client.post("/api/tools/safe-tool/run", content=body + b" " * 32).status_code == 413
