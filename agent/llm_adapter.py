#!/usr/bin/env python3
"""LLM adapter：全專案唯一呼叫 LLM 的地方。其餘程式只看到「prompt in → text out」。

刻意只用標準函式庫（urllib），不 import 任何廠商 SDK；換模型 = 換環境變數。

Provider（EBM_LLM_PROVIDER）：
- anthropic：Claude Messages API（ANTHROPIC_API_KEY；預設模型 claude-opus-5-5）
- openai：OpenAI 相容 /chat/completions（OPENAI_API_KEY 選填）。以 EBM_LLM_BASE_URL 指向
          Ollama（http://localhost:11434/v1）、vLLM、LM Studio 即可跑地端模型。
- gemini：Google Generative Language API（GEMINI_API_KEY）

其他環境變數：EBM_LLM_MODEL（anthropic 以外必填）、EBM_LLM_BASE_URL、EBM_LLM_MAX_TOKENS。

PHI 護欄（程式碼，不是 prompt）：送往非本機端點前，整段 prompt 再過一次 phi_scrubber；
只要偵測到任何識別子或疑似殘留姓名 → GuardrailError（exit 3），**不送出**。
本機端點（localhost / 127.0.0.1 / ::1）不受此限（PHI 不出本機）。

CLI：
    echo "..." | uv run agent/llm_adapter.py complete --system-file SOUL.md [--json]
stdout：{"tool": "llm_adapter", "action": "complete",
         "result": {"text" 或 "json", "provider", "model", "usage"}}
exit code：0 成功、1 設定錯誤、2 外部服務失敗、3 護欄攔截（PHI、拒答、--json 解析失敗）。
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import urllib.parse
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from tools import phi_scrubber
from tools._common import (
    EXIT_EXTERNAL,
    EXIT_GUARDRAIL,
    EXIT_OK,
    EXIT_USAGE,
    ExternalServiceError,
    GuardrailError,
    HttpPost,
    emit,
    http_post,
    load_dotenv,
    log,
)

TOOL = "llm_adapter"
PROVIDERS = ("anthropic", "openai", "gemini")
ANTHROPIC_VERSION = "2026-10-21"
DEFAULT_BASE = {
    "anthropic": "https://api.anthropic.com",
    "openai": "https://api.openai.com/v1",
    "gemini": "https://generativelanguage.googleapis.com",
}
DEFAULT_MODEL = {"anthropic": "claude-opus-5-5"}
KEY_ENV = {"anthropic": "ANTHROPIC_API_KEY", "openai": "OPENAI_API_KEY", "gemini": "GEMINI_API_KEY"}
LOCAL_HOSTS = {"localhost", "127.0.0.1", "::1"}


@dataclass
class LLMConfig:
    provider: str
    model: str
    base_url: str
    api_key: str | None = None
    max_tokens: int = 16000

    @property
    def is_local(self) -> bool:
        return (urllib.parse.urlparse(self.base_url).hostname or "") in LOCAL_HOSTS


@dataclass
class Completion:
    text: str
    provider: str
    model: str
    usage: dict = field(default_factory=dict)


# 給 runner 與測試注入用：(system, prompt) -> text
Completer = Callable[[str, str], str]


def config_from_env(provider: str | None = None, model: str | None = None) -> LLMConfig:
    load_dotenv()
    provider = provider or os.environ.get("EBM_LLM_PROVIDER", "")
    if provider not in PROVIDERS:
        raise ValueError(f"EBM_LLM_PROVIDER 需為 {PROVIDERS} 之一（目前：{provider!r}）")
    model = model or os.environ.get("EBM_LLM_MODEL") or DEFAULT_MODEL.get(provider, "")
    if not model:
        raise ValueError(f"provider {provider} 需設定 EBM_LLM_MODEL")
    base = (os.environ.get("EBM_LLM_BASE_URL") or DEFAULT_BASE[provider]).rstrip("/")
    cfg = LLMConfig(
        provider=provider,
        model=model,
        base_url=base,
        api_key=os.environ.get(KEY_ENV[provider]) or None,
        max_tokens=int(os.environ.get("EBM_LLM_MAX_TOKENS", "16000")),
    )
    if cfg.api_key is None and not (provider == "openai" and cfg.is_local):
        raise ValueError(f"缺少 {KEY_ENV[provider]}（寫在 .env，不進版控）")
    return cfg


# ---------------------------------------------------------------- PHI 護欄


def assert_phi_free(text: str) -> None:
    """再掃一次；任何命中都代表上游漏了去識別化，寧可中止也不外送。"""
    r = phi_scrubber.scrub(text)
    if r.counts or phi_scrubber.has_residual_risk(r):
        kinds = sorted(r.counts) or ["RESIDUAL_NAME"]
        raise GuardrailError(f"prompt 含疑似 PHI（{kinds}），拒絕送往外部 LLM")


# ---------------------------------------------------------------- 各家 wire format


def _build(cfg: LLMConfig, system: str, prompt: str) -> tuple[str, dict[str, str], dict]:
    h = {"Content-Type": "application/json"}
    if cfg.provider == "anthropic":
        h |= {"x-api-key": cfg.api_key or "", "anthropic-version": ANTHROPIC_VERSION}
        body = {
            "model": cfg.model,
            "max_tokens": cfg.max_tokens,
            "system": system,
            "messages": [{"role": "user", "content": prompt}],
        }
        return f"{cfg.base_url}/v1/messages", h, body
    if cfg.provider == "openai":
        if cfg.api_key:
            h["Authorization"] = f"Bearer {cfg.api_key}"
        body = {
            "model": cfg.model,
            "max_tokens": cfg.max_tokens,
            "messages": [
                {"role": "system", "content": system},
                {"role": "user", "content": prompt},
            ],
        }
        return f"{cfg.base_url}/chat/completions", h, body
    h["x-goog-api-key"] = cfg.api_key or ""
    body = {
        "systemInstruction": {"parts": [{"text": system}]},
        "contents": [{"role": "user", "parts": [{"text": prompt}]}],
        "generationConfig": {"maxOutputTokens": cfg.max_tokens},
    }
    return f"{cfg.base_url}/v1beta/models/{cfg.model}:generateContent", h, body


def _parse(cfg: LLMConfig, data: dict) -> tuple[str, dict]:
    try:
        if cfg.provider == "anthropic":
            if data.get("stop_reason") == "refusal":
                raise GuardrailError(f"模型拒答：{data.get('stop_details')}")
            text = "".join(b["text"] for b in data["content"] if b.get("type") == "text")
            stop = data.get("stop_reason")
        elif cfg.provider == "openai":
            ch = data["choices"][0]
            text, stop = ch["message"].get("content") or "", ch.get("finish_reason")
        else:
            cand = data["candidates"][0]
            text = "".join(p.get("text", "") for p in cand["content"]["parts"])
            stop = cand.get("finishReason")
    except (KeyError, IndexError, TypeError) as e:
        raise ExternalServiceError(f"{cfg.provider} 回應格式錯誤：{e}") from e
    if stop in ("max_tokens", "length", "MAX_TOKENS"):
        raise ExternalServiceError("輸出被 max_tokens 截斷；請調高 EBM_LLM_MAX_TOKENS")
    return text, data.get("usage") or data.get("usageMetadata") or {}


def complete(system: str, prompt: str, cfg: LLMConfig, poster: HttpPost = http_post) -> Completion:
    if not cfg.is_local:
        assert_phi_free(system + "\n" + prompt)
    url, headers, body = _build(cfg, system, prompt)
    raw = poster(url, headers, json.dumps(body, ensure_ascii=False).encode("utf-8"))
    try:
        data = json.loads(raw)
    except json.JSONDecodeError as e:
        raise ExternalServiceError(f"{cfg.provider} 回應不是 JSON：{e}") from e
    text, usage = _parse(cfg, data)
    return Completion(text=text, provider=cfg.provider, model=cfg.model, usage=usage)


def completer_from_env() -> Completer:
    cfg = config_from_env()
    return lambda system, prompt: complete(system, prompt, cfg).text


# ---------------------------------------------------------------- 輸出解析


def extract_json(text: str) -> dict:
    """從模型輸出取出第一個 JSON 物件（容忍 ```json 圍欄與前後說明文字）。"""
    dec = json.JSONDecoder()
    i = text.find("{")
    while i != -1:
        try:
            obj, _ = dec.raw_decode(text, i)
            if isinstance(obj, dict):
                return obj
        except json.JSONDecodeError:
            pass
        i = text.find("{", i + 1)
    raise GuardrailError("模型輸出中找不到合法 JSON 物件")


# ---------------------------------------------------------------- CLI


def main(argv: list[str] | None = None, poster: HttpPost = http_post) -> int:
    ap = argparse.ArgumentParser(prog=TOOL, description="平台無關 LLM adapter")
    sub = ap.add_subparsers(dest="cmd", required=True)
    c = sub.add_parser("complete", help="stdin = user prompt")
    c.add_argument("--system-file", type=Path)
    c.add_argument("--json", action="store_true", help="要求輸出為 JSON 物件並解析")
    c.add_argument("--provider", choices=PROVIDERS)
    c.add_argument("--model")
    args = ap.parse_args(argv)
    try:
        cfg = config_from_env(args.provider, args.model)
        prompt = sys.stdin.read()
        if not prompt.strip():
            raise ValueError("請由 stdin 提供 prompt")
        system = args.system_file.read_text(encoding="utf-8") if args.system_file else ""
        comp = complete(system, prompt, cfg, poster)
        result: dict = {"provider": comp.provider, "model": comp.model, "usage": comp.usage}
        if args.json:
            result["json"] = extract_json(comp.text)
        else:
            result["text"] = comp.text
        emit({"tool": TOOL, "action": "complete", "result": result})
        return EXIT_OK
    except (ValueError, OSError) as e:
        log(TOOL, str(e))
        return EXIT_USAGE
    except ExternalServiceError as e:
        log(TOOL, str(e))
        return EXIT_EXTERNAL
    except GuardrailError as e:
        log(TOOL, f"護欄攔截：{e}")
        return EXIT_GUARDRAIL


if __name__ == "__main__":
    sys.exit(main())
