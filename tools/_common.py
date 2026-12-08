"""tools/ 共用：exit code、.env 讀取、HTTP（可注入以便測試）、rate limiter、JSON 輸出。

刻意只用標準函式庫：tools 要能在醫院內網、無法裝套件的環境下單獨執行。
"""

from __future__ import annotations

import json
import os
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable
from pathlib import Path

EXIT_OK = 0
EXIT_USAGE = 1
EXIT_EXTERNAL = 2
EXIT_GUARDRAIL = 3

REPO_ROOT = Path(__file__).resolve().parent.parent
USER_AGENT = "ebm-agent/0.1 (evidence-based medicine research assistant)"


class ExternalServiceError(RuntimeError):
    """外部服務失敗（網路、HTTP 錯誤、回應格式錯誤）→ exit 2。"""


class GuardrailError(RuntimeError):
    """護欄攔截（查無資料、比對失敗、未經確認）→ exit 3。"""


def load_dotenv(path: Path | None = None) -> None:
    """極簡 .env 讀取：KEY=VALUE，不覆蓋已存在的環境變數。"""
    path = path or REPO_ROOT / ".env"
    if not path.is_file():
        return
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        os.environ.setdefault(key.strip(), value.strip().strip("'\""))


HttpGet = Callable[[str, dict[str, str]], bytes]


def http_get(
    url: str,
    params: dict[str, str],
    headers: dict[str, str] | None = None,
    timeout: float = 30.0,
) -> bytes:
    """GET；錯誤訊息只含不帶 query 的 url，避免把金鑰類參數寫進 log。"""
    full = f"{url}?{urllib.parse.urlencode(params)}" if params else url
    req = urllib.request.Request(full, headers={"User-Agent": USER_AGENT, **(headers or {})})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.read()
    except urllib.error.HTTPError as e:
        raise ExternalServiceError(f"HTTP {e.code} from {url}") from e
    except (urllib.error.URLError, TimeoutError) as e:
        raise ExternalServiceError(f"無法連線 {url}: {e}") from e


HttpPost = Callable[[str, dict[str, str], bytes], bytes]


def http_post(url: str, headers: dict[str, str], body: bytes, timeout: float = 300.0) -> bytes:
    """POST；錯誤訊息附回應前 300 字（供除錯），不含請求 headers（可能含金鑰）。"""
    req = urllib.request.Request(
        url, data=body, method="POST", headers={"User-Agent": USER_AGENT, **headers}
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.read()
    except urllib.error.HTTPError as e:
        detail = e.read()[:300].decode("utf-8", "replace")
        raise ExternalServiceError(f"HTTP {e.code} from {url}: {detail}") from e
    except (urllib.error.URLError, TimeoutError) as e:
        raise ExternalServiceError(f"無法連線 {url}: {e}") from e


class RateLimiter:
    """最小間隔節流（thread-safe）。NCBI：無 key 3 req/s、有 key 10 req/s。"""

    def __init__(self, per_second: float) -> None:
        self.interval = 1.0 / per_second
        self._last = 0.0
        self._lock = threading.Lock()

    def wait(self) -> None:
        with self._lock:
            now = time.monotonic()
            delay = self._last + self.interval - now
            if delay > 0:
                time.sleep(delay)
            self._last = time.monotonic()


def log(tool: str, msg: str) -> None:
    print(f"{tool}: {msg}", file=sys.stderr)


def emit(obj: object) -> None:
    json.dump(obj, sys.stdout, ensure_ascii=False, indent=2)
    sys.stdout.write("\n")


def read_stdin_json() -> object | None:
    """若 stdin 是 pipe 且有內容，解析為 JSON；否則回傳 None。"""
    if sys.stdin is None or sys.stdin.isatty():
        return None
    raw = sys.stdin.read()
    if not raw.strip():
        return None
    try:
        return json.loads(raw)
    except json.JSONDecodeError as e:
        raise ValueError(f"stdin 不是合法 JSON：{e}") from e
