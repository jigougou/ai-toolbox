"""读取并验证服务端工具定义。"""

from pathlib import Path
from typing import Any, Literal

import yaml
from jinja2 import StrictUndefined, TemplateError, meta
from jinja2.sandbox import SandboxedEnvironment
from pydantic import BaseModel, ConfigDict, Field, model_validator


def template_environment() -> SandboxedEnvironment:
    env = SandboxedEnvironment(undefined=StrictUndefined, autoescape=False)
    env.globals.clear()
    return env


class InputSpec(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = Field(pattern=r"^[a-zA-Z_][a-zA-Z0-9_]*$")
    label: str = Field(min_length=1)
    type: Literal["text", "textarea", "select", "number"] = "text"
    required: bool = True
    max_length: int = Field(default=500, ge=1)
    options: list[str] = Field(default_factory=list)
    placeholder: str = ""
    default: str | int | float | None = None

    @model_validator(mode="after")
    def check_select(self):
        if self.type == "select":
            if not self.options:
                raise ValueError(f"select 字段 {self.name} 必须提供 options")
            if self.default is not None and self.default not in self.options:
                raise ValueError(f"字段 {self.name} 的默认值必须在 options 中")
        return self


class ToolSpec(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str = Field(pattern=r"^[a-z0-9][a-z0-9-]{1,40}$")
    name: str = Field(min_length=1)
    description: str = Field(min_length=1)
    category: str = Field(min_length=1)
    inputs: list[InputSpec] = Field(min_length=1)
    system: str = ""
    prompt: str = Field(min_length=1)
    output: Literal["markdown", "text"] = "markdown"
    temperature: float = Field(default=0.7, ge=0, le=2)
    examples: list[dict[str, Any]] = Field(default_factory=list)
    seo: dict[str, str | list[str]] = Field(default_factory=dict)
    disclaimer: str = ""

    @model_validator(mode="after")
    def check_templates(self):
        names = [item.name for item in self.inputs]
        if len(set(names)) != len(names):
            raise ValueError("输入字段 name 不得重复")
        env = template_environment()
        for template in (self.prompt, self.system):
            try:
                unknown = meta.find_undeclared_variables(env.parse(template)) - set(names)
            except TemplateError as exc:
                raise ValueError("提示词模板语法无效") from exc
            if unknown:
                raise ValueError(f"提示词引用未声明变量：{', '.join(sorted(unknown))}")
        if not self.seo.get("title"):
            self.seo["title"] = self.name
        return self


def load_tools(directory: str | Path) -> dict[str, ToolSpec]:
    directory = Path(directory)
    if not directory.is_dir():
        raise ValueError(f"工具目录不存在：{directory}")
    tools = {}
    for path in sorted(directory.glob("*.yaml")):
        try:
            data = yaml.safe_load(path.read_text(encoding="utf-8"))
            tool = ToolSpec.model_validate(data)
        except (ValueError, yaml.YAMLError, OSError) as exc:
            raise ValueError(f"工具配置无效：{path.name}: {exc}") from exc
        if tool.id in tools:
            raise ValueError(f"重复的工具 id：{tool.id}")
        tools[tool.id] = tool
    return tools
