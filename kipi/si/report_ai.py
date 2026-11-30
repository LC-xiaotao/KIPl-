"""Optional report summaries via a user-configured Chat Completions endpoint."""

from dataclasses import dataclass, field
import json
import os
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener


@dataclass(frozen=True)
class AssistantConfig:
    endpoint: str
    model: str
    api_key: str = field(default="", repr=False)

    @classmethod
    def from_environment(cls):
        base = os.environ.get("KIPI_AI_BASE_URL", "").strip().rstrip("/")
        model = os.environ.get("KIPI_AI_MODEL", "").strip()
        try:
            url = urlsplit(base)
            valid = (url.hostname and url.port != 0 and not url.username and not url.password
                     and not url.query and not url.fragment and
                     (url.scheme == "https" or url.scheme == "http" and
                      url.hostname in ("localhost", "127.0.0.1", "::1")))
        except ValueError:
            return None
        if not model or not valid:
            return None
        endpoint = base if base.endswith("/chat/completions") else base+"/chat/completions"
        return cls(endpoint, model, os.environ.get("KIPI_AI_API_KEY", "").strip())


class SummaryError(RuntimeError):
    pass


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def summarize(config, facts):
    """Call the selected provider with bounded metrics and fixed result-state flags."""
    system = (
        "你是 KiPI 信号完整性报告助手。仅根据提供的已计算指标和状态，用简短中文总结观察、"
        "缺失结果及下一项验证。引用指标时保留数值及单位。仿真、夹具重放与实测有不同用途。"
        "网格一致性只是数值检查。没有明确验收指标时，不给合格判定，不推测 BER、器件型号或实际设计裕量。"
        "将标为空的值视为缺失。用纯文本输出，总长约 250 字。"
    )
    body = json.dumps(dict(model=config.model, max_completion_tokens=640, messages=[
        dict(role="system", content=system), dict(role="user", content=json.dumps(facts, ensure_ascii=False)),
    ]), ensure_ascii=False).encode("utf8")
    headers = {"Content-Type": "application/json", "Accept": "application/json"}
    if config.api_key:
        headers["Authorization"] = "Bearer "+config.api_key
    try:
        req = Request(config.endpoint, data=body, headers=headers, method="POST")
        with build_opener(_NoRedirect()).open(req, timeout=15) as response:
            answer = json.loads(response.read(256*1024+1))
        text = answer["choices"][0]["message"]["content"].strip()
    except HTTPError as error:
        error.close()
        raise SummaryError(f"服务返回 HTTP {error.code}。") from None
    except (AttributeError, KeyError, IndexError, TypeError, ValueError, URLError, OSError):
        raise SummaryError("服务连接失败、超时或返回了无法读取的响应。") from None
    if not text:
        raise SummaryError("服务没有返回摘要文本。")
    return text[:3200]
