"""Typed wrappers for the kagent CRDs we use (kagent.dev/v1alpha2).

Hand-written on purpose: crd2pulumi's output for these CRDs is a thin wrapper over
CustomResource in 32 generated files. These dataclasses cover only the fields this program
sets; the API server validates the rest at `pulumi up`.
"""

from dataclasses import dataclass, field
from typing import Optional

import pulumi
import pulumi_kubernetes as k8s

API_VERSION = "kagent.dev/v1alpha2"


def _drop_none(d: dict) -> dict:
    return {k: v for k, v in d.items() if v is not None}


@dataclass
class OpenAIParams:
    base_url: Optional[str] = None
    reasoning_effort: Optional[str] = None  # none|minimal|low|medium|high
    temperature: Optional[str] = None
    max_completion_tokens: Optional[int] = None
    timeout: Optional[int] = None

    def spec(self) -> dict:
        return _drop_none({
            "baseUrl": self.base_url,
            "reasoningEffort": self.reasoning_effort,
            "temperature": self.temperature,
            "maxCompletionTokens": self.max_completion_tokens,
            "timeout": self.timeout,
        })


class ModelConfig(k8s.apiextensions.CustomResource):
    """An OpenAI-compatible model endpoint (OpenAI, Groq, OpenRouter, ...)."""

    def __init__(self, name: str, *, namespace, model: str, api_key_secret: str,
                 api_key_secret_key: str, openai: OpenAIParams = OpenAIParams(),
                 default_headers: Optional[dict] = None,
                 opts: Optional[pulumi.ResourceOptions] = None):
        super().__init__(
            name,
            api_version=API_VERSION,
            kind="ModelConfig",
            metadata={"name": name, "namespace": namespace},
            spec=_drop_none({
                "provider": "OpenAI",
                "model": model,
                "apiKeySecret": api_key_secret,
                "apiKeySecretKey": api_key_secret_key,
                "openAI": openai.spec(),
                "defaultHeaders": default_headers,
            }),
            opts=opts,
        )


class RemoteMCPServer(k8s.apiextensions.CustomResource):
    def __init__(self, name: str, *, namespace, url: str, description: str,
                 timeout: str = "60s", opts: Optional[pulumi.ResourceOptions] = None):
        super().__init__(
            name,
            api_version=API_VERSION,
            kind="RemoteMCPServer",
            metadata={"name": name, "namespace": namespace},
            spec={
                "description": description,
                "protocol": "STREAMABLE_HTTP",
                "url": url,
                "timeout": timeout,
            },
            opts=opts,
        )


@dataclass
class McpTools:
    """Tools the agent gets from one RemoteMCPServer."""
    server: str
    tool_names: list
    require_approval: list = field(default_factory=list)

    def spec(self) -> dict:
        return {
            "type": "McpServer",
            "mcpServer": _drop_none({
                "kind": "RemoteMCPServer",
                "apiGroup": "kagent.dev",
                "name": self.server,
                "toolNames": self.tool_names,
                "requireApproval": self.require_approval or None,
            }),
        }


@dataclass
class Compaction:
    """ADK event compaction: every `interval` user turns, summarize the older events with
    `summarizer_model` using `prompt_template`, keeping the last `retention` events raw."""
    interval: int
    overlap: int
    retention: int
    summarizer_model: str
    prompt_template: str
    token_threshold: Optional[int] = None

    def spec(self) -> dict:
        return _drop_none({
            "compactionInterval": self.interval,
            "overlapSize": self.overlap,
            "eventRetentionSize": self.retention,
            "tokenThreshold": self.token_threshold,
            "summarizer": {"modelConfig": self.summarizer_model, "promptTemplate": self.prompt_template},
        })


class Agent(k8s.apiextensions.CustomResource):
    """A declarative agent: model + system message + tools, run by kagent's built-in runtime."""

    def __init__(self, name: str, *, namespace, description: str, model_config: str,
                 system_message: str, tools: list, compaction: Optional[Compaction] = None,
                 stream: bool = True, runtime: str = "python", resources: Optional[dict] = None,
                 opts: Optional[pulumi.ResourceOptions] = None):
        # python = Google ADK, the runtime that implements context compaction. The Go runtime
        # (0.10.3 default) ignores it.
        declarative = {
            "runtime": runtime,
            "modelConfig": model_config,
            "systemMessage": system_message,
            "stream": stream,
            "tools": [t.spec() for t in tools],
        }
        if compaction:
            declarative["context"] = {"compaction": compaction.spec()}
        if resources:
            declarative["deployment"] = {"resources": resources}
        super().__init__(
            name,
            api_version=API_VERSION,
            kind="Agent",
            metadata={"name": name, "namespace": namespace},
            spec={"type": "Declarative", "description": description, "declarative": declarative},
            opts=opts,
        )
