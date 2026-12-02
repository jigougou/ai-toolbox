"""验收测试：AI 小工具站（ai-toolbox）。由总指挥编写，执行者不得修改。"""
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from toolbox.app import Settings, create_app
from toolbox.engine import InputError, render_prompt, validate_inputs
from toolbox.limits import DailyQuota, RateLimiter
from toolbox.llm import FakeLLM
from toolbox.registry import load_tools

ROOT = Path(__file__).resolve().parents[2]
TOOLS_DIR = ROOT / "tools"

GOOD = """\
id: echo-tool
name: 复述工具
description: 测试用
category: 测试
inputs:
  - {name: topic, label: 主题, type: text, required: true, max_length: 20}
  - {name: tone, label: 语气, type: select, options: [正式, 轻松], required: false, default: 正式}
  - {name: count, label: 数量, type: number, required: false, default: 3}
system: 你是助手
prompt: "主题：{{ topic }}；语气：{{ tone }}；数量：{{ count }}"
output: markdown
seo: {title: 复述工具 - 免费在线, description: 一个测试工具}
"""


def write_tool(d: Path, name: str, text: str):
    d.mkdir(exist_ok=True)
    (d / name).write_text(text, encoding="utf-8")


def test_bundled_tools_load():
    tools = load_tools(TOOLS_DIR)
    assert len(tools) >= 8
    for t in tools.values():
        assert t.name and t.description and t.inputs and t.seo["title"]


def test_registry_validation(tmp_path):
    write_tool(tmp_path / "ok", "a.yaml", GOOD)
    assert "echo-tool" in load_tools(tmp_path / "ok")
    write_tool(tmp_path / "undeclared", "a.yaml", GOOD.replace("{{ count }}", "{{ secret }}"))
    with pytest.raises(ValueError):
        load_tools(tmp_path / "undeclared")
    write_tool(tmp_path / "badid", "a.yaml", GOOD.replace("id: echo-tool", "id: Echo Tool!"))
    with pytest.raises(ValueError):
        load_tools(tmp_path / "badid")
    write_tool(tmp_path / "dup", "a.yaml", GOOD)
    write_tool(tmp_path / "dup", "b.yaml", GOOD)
    with pytest.raises(ValueError):
        load_tools(tmp_path / "dup")


def test_validate_and_render(tmp_path):
    write_tool(tmp_path, "a.yaml", GOOD)
    t = load_tools(tmp_path)["echo-tool"]
    v = validate_inputs(t, {"topic": "接单", "extra": "忽略"})
    assert v == {"topic": "接单", "tone": "正式", "count": 3}
    for bad, field in [({}, "topic"), ({"topic": "长" * 21}, "topic"),
                       ({"topic": "a", "tone": "愤怒"}, "tone"), ({"topic": "a", "count": "abc"}, "count")]:
        with pytest.raises(InputError) as e:
            validate_inputs(t, bad)
        assert e.value.field == field
    msgs = render_prompt(t, validate_inputs(t, {"topic": "{{ 7*7 }}", "count": "5"}))
    assert msgs[0] == {"role": "system", "content": "你是助手"}
    assert msgs[1]["content"] == "主题：{{ 7*7 }}；语气：正式；数量：5"


def test_rate_limiter_and_quota():
    now = {"t": 1000.0}
    rl = RateLimiter(rate_per_min=60, burst=2, clock=lambda: now["t"])
    assert rl.allow("ip1") and rl.allow("ip1") and not rl.allow("ip1")
    assert rl.allow("ip2")
    now["t"] += 1.0
    assert rl.allow("ip1")
    q = DailyQuota(limit=2, clock=lambda: now["t"])
    assert q.consume("u") and q.consume("u") and not q.consume("u")
    now["t"] += 86400
    assert q.consume("u")


@pytest.fixture()
def client(tmp_path):
    write_tool(tmp_path / "tools", "a.yaml", GOOD)
    s = Settings(tools_dir=tmp_path / "tools", db_path=tmp_path / "usage.sqlite", llm_spec="fake",
                 rate_per_min=60, burst=3, daily_quota=100, site_url="https://example.com")
    return TestClient(create_app(s, llm=FakeLLM(["# 结果\n正文"])))


def test_api(client):
    lst = client.get("/api/tools").json()
    assert lst == [{"id": "echo-tool", "name": "复述工具", "description": "测试用", "category": "测试"}]
    d = client.get("/api/tools/echo-tool").json()
    assert d["inputs"][0]["name"] == "topic"
    assert "prompt" not in d and "system" not in d  # 提示词不对外暴露
    r = client.post("/api/tools/echo-tool/run", json={"inputs": {"topic": "接单"}})
    assert r.status_code == 200 and r.json()["output"] == "# 结果\n正文"
    r = client.post("/api/tools/echo-tool/run", json={"inputs": {}})
    assert r.status_code == 422 and r.json()["field"] == "topic"
    assert client.post("/api/tools/nope/run", json={"inputs": {}}).status_code == 404
    assert client.get("/api/tools/nope").status_code == 404


def test_api_rate_limited(client):
    codes = [client.post("/api/tools/echo-tool/run", json={"inputs": {"topic": "x"}}).status_code
             for _ in range(5)]
    assert codes[:3] == [200, 200, 200] and 429 in codes[3:]


def test_pages_and_seo(client):
    home = client.get("/")
    assert home.status_code == 200 and "复述工具" in home.text
    page = client.get("/t/echo-tool")
    assert page.status_code == 200 and "<title>复述工具 - 免费在线" in page.text
    assert 'name="description"' in page.text
    assert client.get("/t/nope").status_code == 404
    sm = client.get("/sitemap.xml")
    assert sm.status_code == 200 and "https://example.com/t/echo-tool" in sm.text
    assert "Sitemap: https://example.com/sitemap.xml" in client.get("/robots.txt").text
