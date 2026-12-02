"""输入边界校验、沙箱模板渲染与模型调用。"""

import math
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from .registry import ToolSpec, template_environment


class InputError(ValueError):
    def __init__(self, field: str, message: str):
        self.field = field
        self.message = message
        super().__init__(message)


def validate_inputs(tool: ToolSpec, raw: Mapping[str, Any]) -> dict[str, Any]:
    if not isinstance(raw, Mapping):
        raise InputError("inputs", "输入必须是对象")
    values = {}
    for spec in tool.inputs:
        value = raw.get(spec.name, spec.default)
        empty = value is None or (isinstance(value, str) and not value.strip())
        if empty:
            if spec.required:
                raise InputError(spec.name, f"请填写{spec.label}")
            values[spec.name] = None if spec.type == "number" else ""
            continue
        if isinstance(value, bool) or not isinstance(value, (str, int, float)):
            raise InputError(spec.name, f"{spec.label}格式不正确")
        if len(str(value)) > spec.max_length:
            raise InputError(spec.name, f"{spec.label}最多 {spec.max_length} 个字符")
        if spec.type == "number":
            try:
                if isinstance(value, str):
                    try:
                        value = int(value)
                    except ValueError:
                        value = float(value)
                if isinstance(value, float) and not math.isfinite(value):
                    raise ValueError("not finite")
            except (ValueError, OverflowError):
                raise InputError(spec.name, f"{spec.label}必须是有效数字") from None
        elif not isinstance(value, str):
            raise InputError(spec.name, f"{spec.label}必须是文本")
        if spec.type == "select" and value not in spec.options:
            raise InputError(spec.name, f"请选择有效的{spec.label}")
        values[spec.name] = value
    return values


def render_prompt(tool: ToolSpec, values: Mapping[str, Any]) -> list[dict[str, str]]:
    env = template_environment()
    messages = []
    if tool.system:
        messages.append({"role": "system", "content": env.from_string(tool.system).render(values)})
    messages.append({"role": "user", "content": env.from_string(tool.prompt).render(values)})
    return messages


@dataclass(frozen=True)
class RunResult:
    text: str
    cost_cny: float
    model: str


def run_tool(tool: ToolSpec, raw: Mapping[str, Any], llm: Any) -> RunResult:
    values = validate_inputs(tool, raw)
    response = llm.chat(render_prompt(tool, values), temperature=tool.temperature)
    return RunResult(text=response.text, cost_cny=response.cost_cny, model=response.model)
