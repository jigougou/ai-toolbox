"""离线演示及 OpenAI 兼容的非流式聊天接口。"""

import math
import os
from copy import deepcopy
from dataclasses import dataclass
from threading import Lock

import httpx


@dataclass(frozen=True)
class LLMResponse:
    text: str
    cost_cny: float = 0.0
    model: str = "fake"


class FakeLLM:
    def __init__(self, responses: list[str] | None = None):
        self.responses = list(responses) if responses else []
        self.calls: list[dict] = []
        self._lock = Lock()

    def chat(self, messages, temperature=0.7) -> LLMResponse:
        with self._lock:
            index = len(self.calls)
            self.calls.append({"messages": deepcopy(messages), "temperature": temperature})
            text = (self.responses[min(index, len(self.responses) - 1)] if self.responses
                    else "FAKE:" + messages[-1]["content"][:50])
            return LLMResponse(text=text)

    __call__ = chat


class OpenAICompatLLM:
    def __init__(self, api_key: str, base_url: str, model: str):
        if not api_key:
            raise ValueError("未配置模型 API Key")
        self.api_key = api_key
        self.base_url = base_url.rstrip("/")
        self.model = model

    def chat(self, messages, temperature=0.7) -> LLMResponse:
        response = httpx.post(
            self.base_url + "/chat/completions",
            headers={"Authorization": f"Bearer {self.api_key}"},
            json={"model": self.model, "messages": messages, "temperature": temperature},
            timeout=httpx.Timeout(60, connect=10),
            follow_redirects=False,
        )
        response.raise_for_status()
        data = response.json()
        text = data["choices"][0]["message"]["content"]
        if not isinstance(text, str):
            raise TypeError("模型返回了无效内容")
        # 标准兼容 API 不提供人民币账单；缺失时记 0，不能虚构费用。
        usage = data.get("usage") or {}
        if not isinstance(usage, dict):
            raise TypeError("模型返回了无效用量")
        cost = float(usage.get("cost_cny", 0))
        if not math.isfinite(cost) or cost < 0:
            raise ValueError("模型返回了无效费用")
        return LLMResponse(text=text, cost_cny=cost, model=data.get("model") or self.model)

    __call__ = chat


def from_spec(spec: str):
    provider, _, custom_model = spec.partition(":")
    if provider == "fake":
        # 网站演示使用固定回复，避免调试回显把服务端提示词片段带到公开接口。
        return FakeLLM([("# 离线演示\n\n表单已提交成功，可以体验结果展示和复制。\n\n"
                         "当前未调用真实模型，接入模型服务后可生成与你的需求相关的内容。")])
    providers = {
        "deepseek": ("DEEPSEEK_API_KEY", "https://api.deepseek.com/v1", "deepseek-chat"),
        "qwen": ("DASHSCOPE_API_KEY", "https://dashscope.aliyuncs.com/compatible-mode/v1", "qwen-plus"),
        "openai": ("OPENAI_API_KEY", "https://api.openai.com/v1", "gpt-4o-mini"),
    }
    if provider not in providers:
        raise ValueError("llm_spec 必须是 fake、deepseek、qwen 或 openai，可附 :模型名")
    key_env, base_url, model = providers[provider]
    return OpenAICompatLLM(
        api_key=os.environ.get(key_env, ""),
        base_url=os.environ.get("TOOLBOX_BASE_URL") or base_url,
        model=custom_model or model,
    )
