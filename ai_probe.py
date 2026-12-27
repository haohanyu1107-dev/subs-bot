"""AI API 地址 + Key 识别与探测（2026-12-26）

subs-bot（Python）与 substore-bot（Node，bot.mjs）使用同一套识别口径：
  - 从任意文本里识别成对的 (AI API 地址, API Key)：
      地址|Key、地址 Key、Key 地址、.env / JSON / YAML 片段、curl 命令、
      URL 里的 ?key= / ?api_key= 参数……
  - 识别「只有 AI API 地址」「只有 API Key」；已知前缀的 Key 自动推断官方地址
  - 对每组执行 GET {base}/models 探测（OpenAI 兼容；Anthropic / Gemini 走各自端点），
    返回 HTTP 状态、耗时、可用模型列表
  - Key 永不回显（报告里只出现地址、状态、模型名）

入口：
  parsed = parse_ai_input(text)
  report = await build_ai_report(text)   # 没有任何 AI 信号时返回 None
"""
from __future__ import annotations

import asyncio
import html
import json
import re
import time
from urllib.parse import parse_qsl, urlencode, urljoin, urlparse, urlunparse

import aiohttp

from convert import guard_url

MAX_PAIRS = 20
MAX_AI_URLS = 10
MAX_KEYS = 10
PROBE_TIMEOUT = 12.0
PROBE_CONCURRENCY = 5
PROBE_MAX_BYTES = 65536
AI_PROBE_UA = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/124.0 Safari/537.36 subs-bot-ai-probe/1.0"
)

# ── 地址识别 ────────────────────────────────────────────────
AI_HOSTS = frozenset({
    "api.openai.com", "api.anthropic.com", "api.deepseek.com",
    "generativelanguage.googleapis.com", "aiplatform.googleapis.com",
    "openrouter.ai", "api.groq.com", "api.mistral.ai", "api.x.ai",
    "api.together.xyz", "api.fireworks.ai", "api.perplexity.ai",
    "api.cohere.ai", "api.cohere.com", "api.cerebras.ai",
    "api.moonshot.cn", "api.moonshot.ai", "api.siliconflow.cn", "api.siliconflow.com",
    "api.deepinfra.com", "api.hyperbolic.xyz", "api.lingyiwanwu.com",
    "api.baichuan-ai.com", "api.01.ai", "api.minimax.chat", "api.minimaxi.com",
    "api.minimax.io", "api.stepfun.com", "api.hunyuan.cloud.tencent.com",
    "api.lkeap.cloud.tencent.com", "dashscope.aliyuncs.com", "dashscope-intl.aliyuncs.com",
    "open.bigmodel.cn", "ark.cn-beijing.volces.com", "ark.ap-southeast.bytepluses.com",
    "qianfan.baidubce.com", "aip.baidubce.com",
    "integrate.api.nvidia.com", "api.nvidia.com",
    "api.githubcopilot.com", "models.inference.ai.azure.com",
    "api.venice.ai", "api.novita.ai", "api.aimlapi.com", "api.302.ai",
    "api.ohmygpt.com", "api.chatanywhere.tech", "api.chatanywhere.com.cn",
    "api.closeai-asia.com", "api.jina.ai", "api.voyageai.com",
    "api.elevenlabs.io", "api.runpod.ai", "api.replicate.com",
    "api.sambanova.ai", "api.scaleway.ai", "api.targon.ai", "api.featherless.ai",
    "api.kluster.ai", "api.lambdalabs.com", "api.ai21.com", "api.coze.cn", "api.coze.com",
    "api.dify.ai", "api.longcat.chat", "api.intern-ai.org.cn", "api.sensenova.cn",
    "router.huggingface.co", "api.baseten.co", "api.anyscale.com",
    "api.endpoints.anyscale.com", "api.octoai.cloud", "api.mistral.com",
})
AI_HOST_SUFFIXES = (
    ".openai.azure.com", ".cognitiveservices.azure.com",
    ".models.ai.azure.com", ".ai.azure.com",
)
AI_HOST_KEYWORDS = (
    "openai", "anthropic", "claude", "deepseek", "moonshot", "kimi", "siliconflow",
    "dashscope", "bigmodel", "zhipu", "volces", "volcengine", "openrouter", "groq",
    "mistral", "perplexity", "gemini", "generativelanguage", "qwen", "doubao",
    "baichuan", "minimax", "stepfun", "hunyuan", "lingyiwanwu", "cohere", "cerebras",
    "together", "fireworks", "xai", "coze", "dify", "302.ai", "oneapi", "newapi",
    "chatgpt", "aihubmix", "ohmygpt", "chatanywhere", "closeai", "copilot", "nvidia",
    "sambanova", "novita", "aimlapi", "jina", "voyage", "elevenlabs", "huggingface",
    "ollama", "vllm", "litellm", "open-webui", "llm", "aiproxy",
)
AI_PATH_STRONG = (
    "/chat/completions", "/completions", "/responses", "/v1/messages",
    "/v1/models", "/v1beta/models", "/v1/embeddings", "/embeddings",
    "/v1/images/generations", "/images/generations", "/v1/audio/speech",
    "/audio/speech", "/v1/audio/transcriptions", "/v1/rerank", "/rerank",
    "/v1beta/openai", "/compatible-mode/v1", "/api/paas/v4", "/openai/v1",
    "/v1/chat", "/api/v1/chat",
)
AI_PATH_WEAK_RE = re.compile(
    r"/(?:v\d+(?:\.\d+)?(?:beta\d*)?|openai|compatible-mode|api/paas|chat|llm|ai)(?:/|$)",
    re.I,
)
# 订阅链接（/subscribe、/sub/xxx、短链 /s/xxx）即使域名里带 llm/openai 字样也不算 AI 地址
_SUB_PATH_RE = re.compile(r"/(?:subscribe|subscription|sub|s)(?:/|$)")


def clean_url(u: str) -> str:
    u = (u or "").strip().strip("<>\"'`")
    while u and u[-1] in ".,;:!?)]}>'\"，。；：！？）】」』":
        u = u[:-1]
    return u


def ai_url_level(url: str) -> str | None:
    """'strong' = 已知 AI 域名 / 明确的 AI 接口路径；'weak' = 只有 /v1、api. 前缀等弱特征。"""
    try:
        p = urlparse(url)
    except Exception:
        return None
    if p.scheme not in ("http", "https"):
        return None
    host = (p.hostname or "").lower()
    if not host:
        return None
    path = (p.path or "").lower()
    if _SUB_PATH_RE.search(path):
        return None
    if (
        host in AI_HOSTS
        or host.endswith(AI_HOST_SUFFIXES)
        or any(k in host for k in AI_HOST_KEYWORDS)
        or any(m in path for m in AI_PATH_STRONG)
    ):
        return "strong"
    if AI_PATH_WEAK_RE.search(path) or host.startswith(("api.", "ai.", "llm.", "chat.", "gpt.")):
        return "weak"
    return None


# 跨行兜底配对时，这些站点下的链接不算 API 地址（Telegram / 代码托管 / 视频 / 社交）
_PAIR_SKIP_HOSTS = (
    "t.me", "telegram.me", "telegram.dog", "github.com", "gist.github.com",
    "youtube.com", "youtu.be", "twitter.com", "x.com",
)


def _pair_candidate_url(url: str) -> bool:
    """强 Key 跨行配对用：域名不带 ai/api/v1 字样的普通 http 地址也可当 API 地址
    （中转站 / 自建网关常是裸域名，如 https://djb.yrr.bbroot.com），
    只排除订阅链接与明显的非 API 站点。"""
    try:
        p = urlparse(url)
    except Exception:
        return False
    if p.scheme not in ("http", "https"):
        return False
    host = (p.hostname or "").lower()
    if not host or "." not in host:
        return False
    if host in _PAIR_SKIP_HOSTS or host.endswith(".telegram.org"):
        return False
    path = (p.path or "").lower()
    if _SUB_PATH_RE.search(path) or "subscribe" in path:
        return False
    return True


# ── Key 识别 ────────────────────────────────────────────────
# 顺序：长前缀在前（正则交替是 leftmost-first）
KNOWN_KEY_RE = re.compile(
    r"sk-ant-[A-Za-z0-9_-]{20,}"
    r"|sk-proj-[A-Za-z0-9_-]{20,}"
    r"|sk-svcacct-[A-Za-z0-9_-]{20,}"
    r"|sk-or-v1-[A-Za-z0-9]{20,}"
    r"|sk-[A-Za-z0-9_-]{16,}"
    r"|AIza[0-9A-Za-z_-]{30,}"
    r"|xai-[A-Za-z0-9]{16,}"
    r"|gsk_[A-Za-z0-9]{20,}"
    r"|pplx-[A-Za-z0-9]{20,}"
    r"|nvapi-[A-Za-z0-9_-]{20,}"
)
INFER_URL_BY_PREFIX = (
    ("sk-ant-", "https://api.anthropic.com"),
    ("sk-proj-", "https://api.openai.com/v1"),
    ("sk-svcacct-", "https://api.openai.com/v1"),
    ("sk-or-v1-", "https://openrouter.ai/api/v1"),
    ("AIza", "https://generativelanguage.googleapis.com/v1beta"),
    ("xai-", "https://api.x.ai/v1"),
    ("gsk_", "https://api.groq.com/openai/v1"),
    ("pplx-", "https://api.perplexity.ai"),
    ("nvapi-", "https://integrate.api.nvidia.com/v1"),
)
_KEY_CHARS_RE = re.compile(r"^[A-Za-z0-9._~+/=-]{12,256}$")
_MODEL_NAME_RE = re.compile(
    r"^(?:gpt|chatgpt|claude|gemini|gemma|llama|qwen|deepseek|glm|moonshot|kimi|o[134]|"
    r"text-|davinci|whisper|tts-|embed|bge|mistral|mixtral|doubao|ernie|hunyuan|step-|"
    r"minimax|abab|yi-|baichuan|internlm)[-_a-z0-9.:]*$",
    re.I,
)

_URL_LABEL = (
    r"(?:base[_-]?url|baseurl|api[_-]?base|api[_-]?url|apiurl|api[_-]?endpoint"
    r"|endpoint|host|url|uri)"
)
_KEY_LABEL = (
    r"(?:api[_-]?key|apikey|secret[_-]?key|access[_-]?token|auth[_-]?token"
    r"|api[_-]?token|bearer[_-]?token|client[_-]?secret|token|key)"
)
_LABEL_URL_RE = re.compile(
    r"(?<![\w?&/.-])[\"']?((?:[A-Za-z0-9]+[_-])*" + _URL_LABEL + r")[\"']?\s*[:=]\s*[\"']?"
    r"(https?://[^\s\"'<>|｜,，;；]+)",
    re.I,
)
_LABEL_KEY_RE = re.compile(
    r"(?<![\w?&/.-])[\"']?((?:[A-Za-z0-9]+[_-])*" + _KEY_LABEL + r")[\"']?\s*[:=]\s*[\"']?"
    r"([A-Za-z0-9._~+/=-]{12,256})[\"']?",
    re.I,
)
_BEARER_RE = re.compile(r"\bbearer\s+([A-Za-z0-9._~+/=-]{12,256})", re.I)
_URL_LABEL_TAIL_RE = re.compile(
    r"[_-]?(?:base[_-]?url|baseurl|api[_-]?base|api[_-]?url|apiurl|api[_-]?endpoint"
    r"|endpoint|host|url|uri)$",
    re.I,
)
_KEY_LABEL_TAIL_RE = re.compile(
    r"[_-]?(?:api[_-]?key|apikey|secret[_-]?key|access[_-]?token|auth[_-]?token"
    r"|api[_-]?token|bearer[_-]?token|client[_-]?secret|token|key)$",
    re.I,
)

URL_TOKEN_RE = re.compile(r"https?://[^\s<>\"'|｜,，;；、)\]}]+", re.I)
BARE_HOST_RE = re.compile(
    r"(?<![\w@./:-])((?:[a-zA-Z0-9](?:[a-zA-Z0-9-]{0,61}[a-zA-Z0-9])?\.)+[a-zA-Z]{2,}"
    r"(?::\d{1,5})?(?:/[^\s<>\"'|｜,，;；、)\]}]*)?)"
)
_FILE_TLDS = frozenset({
    "yaml", "yml", "json", "jsonl", "txt", "md", "js", "mjs", "ts", "py", "sh", "log",
    "conf", "cfg", "ini", "toml", "xml", "html", "htm", "css", "png", "jpg", "jpeg",
    "gif", "svg", "zip", "gz", "tar", "db", "sqlite", "sql", "pdf", "exe", "bin", "env",
    "lock", "csv", "tsv", "bak", "tmp", "local",
})
_QUERY_KEY_NAMES = frozenset({"key", "api_key", "apikey", "api-key"})
_AI_LABEL_PREFIX_RE = re.compile(
    r"^(?:API|AI|LLM|CHAT|GPT|MODEL|OPENAI|ANTHROPIC|CLAUDE|GEMINI|GOOGLE|VERTEX|DEEPSEEK|"
    r"MOONSHOT|KIMI|QWEN|DASHSCOPE|ALIYUN|ZHIPU|GLM|BIGMODEL|GROQ|MISTRAL|OPENROUTER|SILICON|"
    r"SILICONFLOW|XAI|PERPLEXITY|TOGETHER|FIREWORKS|COHERE|CEREBRAS|MINIMAX|HUNYUAN|BAIDU|"
    r"QIANFAN|VOLC|VOLCES|ARK|DOUBAO|STEP|AZURE|COPILOT|NVIDIA|GITHUB|HF|HUGGINGFACE|CODE|"
    r"CURSOR|WINDSURF|TABNINE|TRAE|CLINE|ROO)(?:_|$)"
)


def _label_ok(prefix: str) -> bool:
    return (not prefix) or bool(_AI_LABEL_PREFIX_RE.match(prefix))


def looks_like_key(v: str) -> bool:
    v = (v or "").strip().strip("\"'`")
    if not _KEY_CHARS_RE.match(v):
        return False
    if "://" in v or v.lower() in ("true", "false", "null", "none", "undefined"):
        return False
    if KNOWN_KEY_RE.fullmatch(v):
        return True
    if _MODEL_NAME_RE.match(v):
        return False
    if len(v) < 16:
        return False
    has_digit = any(c.isdigit() for c in v)
    has_alpha = any(c.isalpha() for c in v)
    return has_digit and has_alpha


def infer_url_for_key(key: str) -> str | None:
    for pre, url in INFER_URL_BY_PREFIX:
        if key.startswith(pre):
            return url
    return None


def _normalize_text(t: str) -> str:
    t = (t or "").replace("\u200b", "").replace("\u200c", "").replace("\u200d", "").replace("\ufeff", "")
    t = t.replace("｜", "|").replace("＝", "=").replace("：", ":").replace("\u3000", " ").replace("\xa0", " ")
    return t


def _label_prefix(label: str) -> str:
    p = label.strip("\"'").upper()
    p = _URL_LABEL_TAIL_RE.sub("", p)
    p = _KEY_LABEL_TAIL_RE.sub("", p)
    p = p.strip("_-")
    if p in ("X", "MY", "THE", "YOUR"):
        return ""
    if p.startswith(("MY_", "YOUR_", "THE_")):
        p = p.split("_", 1)[1]
    return p


def split_query_key(url: str) -> tuple[str, str | None]:
    """从 URL 查询串里摘出 key/api_key 参数（Gemini 风格），返回 (去掉该参数的地址, key)。"""
    try:
        p = urlparse(url)
    except Exception:
        return url, None
    if not p.query:
        return url, None
    kept, key = [], None
    for k, v in parse_qsl(p.query, keep_blank_values=True):
        if key is None and k.lower() in _QUERY_KEY_NAMES and looks_like_key(v):
            key = v
        else:
            kept.append((k, v))
    if key is None:
        return url, None
    new = urlunparse((p.scheme, p.netloc, p.path, p.params, urlencode(kept), ""))
    return new.rstrip("/"), key


def _assignments(block: str) -> tuple[list[tuple[int, str, str]], list[tuple[int, str, str]]]:
    """抽出 block 里带标签的 URL 赋值与 Key 赋值：(pos, prefix, value)。"""
    urls: list[tuple[int, str, str]] = []
    keys: list[tuple[int, str, str]] = []
    for m in _LABEL_URL_RE.finditer(block):
        u = clean_url(m.group(2))
        if re.match(r"^https?://", u, re.I):
            urls.append((m.start(), _label_prefix(m.group(1)), u))
    for m in _LABEL_KEY_RE.finditer(block):
        v = m.group(2).strip("\"'`")
        if looks_like_key(v):
            keys.append((m.start(), _label_prefix(m.group(1)), v))
    for m in _BEARER_RE.finditer(block):
        v = m.group(1).strip("\"'`")
        if looks_like_key(v):
            keys.append((m.start(), "", v))
    return urls, keys


def _pair_by_prefix(urls, keys, add_pair) -> tuple[set[int], set[int]]:
    used_u: set[int] = set()
    used_k: set[int] = set()
    # 第一轮只认同前缀（OPENAI_* 配 OPENAI_*，DEEPSEEK_* 配 DEEPSEEK_*）
    for strict in (True, False):
        for ui, (_, upre, uval) in enumerate(urls):
            if ui in used_u or (strict and not upre):
                continue
            for ki, (_, kpre, kval) in enumerate(keys):
                if ki in used_k or kpre != upre:
                    continue
                if add_pair(uval, kval):
                    used_u.add(ui)
                    used_k.add(ki)
                    break
    rem_u = [i for i in range(len(urls)) if i not in used_u]
    rem_k = [i for i in range(len(keys)) if i not in used_k]
    if rem_u and rem_k:
        if len(rem_u) == len(rem_k):
            for ui, ki in zip(rem_u, rem_k):
                if add_pair(urls[ui][2], keys[ki][2]):
                    used_u.add(ui)
                    used_k.add(ki)
        elif len(rem_u) == 1:
            for ki in rem_k:
                if add_pair(urls[rem_u[0]][2], keys[ki][2]):
                    used_k.add(ki)
        elif len(rem_k) == 1:
            pick = next((i for i in rem_u if ai_url_level(urls[i][2])), rem_u[0])
            if add_pair(urls[pick][2], keys[rem_k[0]][2]):
                used_u.add(pick)
                used_k.add(rem_k[0])
        else:
            for ui in rem_u:
                for ki in rem_k:
                    if ki in used_k:
                        continue
                    if add_pair(urls[ui][2], keys[ki][2]):
                        used_u.add(ui)
                        used_k.add(ki)
                        break
    return used_u, used_k


def _blank(text: str, spans: list[tuple[int, int]]) -> str:
    chars = list(text)
    for a, b in spans:
        for i in range(max(0, a), min(len(chars), b)):
            chars[i] = " "
    return "".join(chars)


def parse_ai_input(text: str) -> dict:
    """识别文本里的 AI API 地址 + Key。

    返回 {"pairs": [{url, key, source}], "ai_urls": [str], "keys": [str]}；
    pairs 含 source ∈ text|env|json|query|inferred。
    """
    out: dict = {"pairs": [], "ai_urls": [], "keys": []}
    if not text or not text.strip():
        return out
    work = _normalize_text(text)
    seen: set[tuple[str, str]] = set()
    left_urls: list[str] = []
    left_keys: list[tuple[str, bool]] = []   # (key, 标签/格式是否 AI 相关)

    def add_pair(url: str, key: str, source: str) -> bool:
        url = normalize_base(url)
        key = (key or "").strip().strip("\"'`")
        if not url or not key or not re.match(r"^https?://", url, re.I) or not looks_like_key(key):
            return False
        k = (url, key)
        if k in seen:
            return False
        seen.add(k)
        out["pairs"].append({"url": url, "key": key, "source": source})
        return True

    def add_ai_url(url: str) -> None:
        raw = clean_url(url).rstrip("/")
        u = normalize_base(raw)
        if (ai_url_level(raw) == "strong" or ai_url_level(u) == "strong") and u not in out["ai_urls"]:
            out["ai_urls"].append(u)

    def add_left_url(u: str) -> None:
        u = clean_url(u).rstrip("/")
        if u and u not in left_urls:
            left_urls.append(u)

    def add_left_key(k: str, ok: bool) -> None:
        for i, (ek, eok) in enumerate(left_keys):
            if ek == k:
                if ok and not eok:
                    left_keys[i] = (k, True)
                return
        left_keys.append((k, ok))

    # ── 1) JSON 对象块：{"base_url": "...", "api_key": "..."} ──
    spans: list[tuple[int, int]] = []
    for m in re.finditer(r"\{[^{}]*\}", work):
        block = m.group(0)
        if "://" not in block:
            continue
        urls, keys = _assignments(block)
        if not urls and not keys:
            continue
        used_u, used_k = _pair_by_prefix(urls, keys, lambda u, k: add_pair(u, k, "json"))
        for i, (_, _, uval) in enumerate(urls):
            if i not in used_u:
                add_left_url(uval)
        for i, (_, pre, kval) in enumerate(keys):
            if i not in used_k:
                add_left_key(kval, _label_ok(pre))
        spans.append((m.start(), m.end()))
    if spans:
        work = _blank(work, spans)

    # ── 2) 带标签的赋值（.env / YAML / JSON 残留 / curl -H）──
    urls_a, keys_a = _assignments(work)
    if urls_a or keys_a:
        used_u, used_k = _pair_by_prefix(urls_a, keys_a, lambda u, k: add_pair(u, k, "env"))
        for i, (_, _, uval) in enumerate(urls_a):
            if i not in used_u:
                add_left_url(uval)
        for i, (_, pre, kval) in enumerate(keys_a):
            if i not in used_k:
                add_left_key(kval, _label_ok(pre))
        # 赋值片段已处理完，抹掉避免行级再配一次
        spans = []
        for m in _LABEL_URL_RE.finditer(work):
            spans.append((m.start(), m.end()))
        for m in _LABEL_KEY_RE.finditer(work):
            spans.append((m.start(), m.end()))
        for m in _BEARER_RE.finditer(work):
            spans.append((m.start(), m.end()))
        work = _blank(work, spans)

    # ── 3) 逐行配对：地址|Key、地址 Key、Key 地址、curl、裸域名 ──
    for raw_line in work.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        urls: list[str] = []
        spans = []
        for m in URL_TOKEN_RE.finditer(line):
            u = clean_url(m.group(0))
            if u:
                urls.append(u)
                spans.append((m.start(), m.end()))
        for m in BARE_HOST_RE.finditer(line):
            if any(a <= m.start() < b for a, b in spans):
                continue
            host = m.group(1)
            tld = host.split("/", 1)[0].split(":", 1)[0].rsplit(".", 1)[-1].lower()
            if tld in _FILE_TLDS:
                continue
            cand = "https://" + host
            if ai_url_level(cand) or KNOWN_KEY_RE.search(line):
                urls.append(cand)
                spans.append((m.start(), m.end()))
        rest = _blank(line, spans)

        keys: list[tuple[str, bool]] = []

        def _addk(v: str, ok: bool) -> None:
            v = (v or "").strip().strip("\"'`")
            if not v or not looks_like_key(v):
                return
            for i, (ek, eok) in enumerate(keys):
                if ek == v:
                    if ok and not eok:
                        keys[i] = (v, True)
                    return
            keys.append((v, ok))

        for m in KNOWN_KEY_RE.finditer(rest):
            _addk(m.group(0), True)
        for m in _BEARER_RE.finditer(rest):
            _addk(m.group(1), True)
        for m in _LABEL_KEY_RE.finditer(rest):
            _addk(m.group(2), _label_ok(_label_prefix(m.group(1))))
        for tok in re.split(r"[\s|,，;；、]+", rest):
            tok = tok.strip().strip("\"'`()[]{}")
            if not tok or "=" in tok or ":" in tok or len(tok) < 16:
                continue
            _addk(tok, bool(KNOWN_KEY_RE.fullmatch(tok)))

        # URL 查询串里的 key（Gemini 风格）：只在地址本身够像 AI、或 key 是已知格式时采纳
        line_urls: list[str] = []
        for u in urls:
            base_u, qkey = split_query_key(u)
            if qkey and (ai_url_level(base_u) == "strong" or KNOWN_KEY_RE.fullmatch(qkey)):
                add_pair(base_u, qkey, "query")
            else:
                line_urls.append(u)

        used_k: set[int] = set()
        paired_urls: set[int] = set()
        key_vals = [k for k, _ in keys]
        if line_urls and key_vals:
            if len(line_urls) == 1:
                for ki, k in enumerate(key_vals):
                    if add_pair(line_urls[0], k, "text"):
                        used_k.add(ki)
                paired_urls.add(0)
            elif len(line_urls) == len(key_vals):
                for ui, (u, k) in enumerate(zip(line_urls, key_vals)):
                    if add_pair(u, k, "text"):
                        used_k.add(ui)
                        paired_urls.add(ui)
            elif len(key_vals) == 1:
                pick = next((i for i, u in enumerate(line_urls) if ai_url_level(u)), 0)
                if add_pair(line_urls[pick], key_vals[0], "text"):
                    used_k.add(0)
                    paired_urls.add(pick)
            else:
                for ui, u in enumerate(line_urls):
                    for ki, k in enumerate(key_vals):
                        if ki in used_k:
                            continue
                        if add_pair(u, k, "text"):
                            used_k.add(ki)
                            paired_urls.add(ui)
                            break
        for ui, u in enumerate(line_urls):
            if ui not in paired_urls:
                add_left_url(u)
        for ki, (k, ok) in enumerate(keys):
            if ki not in used_k:
                add_left_key(k, ok)

    # ── 4) 跨行兜底：一行只有地址、下一行只有 Key ──
    ai_left = [u for u in left_urls if ai_url_level(u)]
    rem_u = list(ai_left)
    rem_k = list(left_keys)
    if rem_u and rem_k:
        if len(rem_u) == len(rem_k):
            for u, (k, _ok) in zip(rem_u, rem_k):
                add_pair(u, k, "text")
            rem_u, rem_k = [], []
        elif len(rem_u) == 1:
            for item in list(rem_k):
                if add_pair(rem_u[0], item[0], "text"):
                    rem_k.remove(item)
            rem_u = []
        elif len(rem_k) == 1:
            k0 = rem_k[0][0]
            for u in list(rem_u):
                if add_pair(u, k0, "text"):
                    rem_u.remove(u)
            rem_k = []
    for u in rem_u:
        add_ai_url(u)

    # ── 4b) 强 Key + 域名不带 AI 特征的地址（如 https://djb.yrr.bbroot.com）──
    #   很多中转站 / 自建网关就是裸域名。Key 是已知格式（sk-… 等）或标签像 AI 时，
    #   同条消息里任意一条不像订阅链接的 http 地址都拿来配。
    strong_k = [item for item in rem_k if KNOWN_KEY_RE.fullmatch(item[0]) or item[1]]
    if strong_k and left_urls:
        paired_urls = {p["url"] for p in out["pairs"]}
        cand = [
            u for u in left_urls
            if u not in rem_u and u not in paired_urls and normalize_base(u) not in paired_urls
            and _pair_candidate_url(u)
        ]
        if cand:
            if len(cand) == 1:
                for item in list(strong_k):
                    if add_pair(cand[0], item[0], "text"):
                        rem_k.remove(item)
            elif len(strong_k) == 1:
                if add_pair(cand[0], strong_k[0][0], "text"):
                    rem_k.remove(strong_k[0])
            elif len(cand) == len(strong_k):
                for u, item in zip(cand, strong_k):
                    if add_pair(u, item[0], "text"):
                        rem_k.remove(item)

    # ── 5) 只有 Key：已知前缀推断官方地址；其余只在格式/标签像 AI Key 时提示 ──
    final_keys: list[str] = []
    for k, ok in rem_k:
        if any(p["key"] == k for p in out["pairs"]):
            continue
        iu = infer_url_for_key(k)
        if iu and add_pair(iu, k, "inferred"):
            continue
        if (KNOWN_KEY_RE.fullmatch(k) or ok) and k not in final_keys:
            final_keys.append(k)
    out["keys"] = final_keys[:MAX_KEYS]
    out["ai_urls"] = [u for u in out["ai_urls"] if not any(p["url"] == u for p in out["pairs"])][:MAX_AI_URLS]
    out["pairs"] = out["pairs"][:MAX_PAIRS]
    return out


def has_ai_signal(parsed: dict | None) -> bool:
    return bool(parsed and (parsed.get("pairs") or parsed.get("ai_urls") or parsed.get("keys")))


# ── 探测 ────────────────────────────────────────────────────
_ENDPOINT_SUFFIXES = (
    "/chat/completions", "/completions", "/responses", "/messages", "/embeddings",
    "/images/generations", "/audio/speech", "/audio/transcriptions", "/rerank", "/models",
)


def _strip_endpoint_suffix(url: str) -> str:
    u = url.rstrip("/")
    low = u.lower()
    for suf in _ENDPOINT_SUFFIXES:
        if low.endswith(suf):
            return u[: -len(suf)].rstrip("/")
    return u


_GEMINI_BASE_RE = re.compile(
    r"^(https?://generativelanguage\.googleapis\.com(?:/v1(?:beta|alpha)?\d*)?)(?:/models(?:/.*)?)?$",
    re.I,
)


def normalize_base(url: str) -> str:
    """把任意 AI 接口地址归一成探测用的 base：去掉 /chat/completions 等端点后缀，
    Gemini 的 /v1beta/models/xxx:generateContent 收成 /v1beta。"""
    u = _strip_endpoint_suffix(clean_url(url).rstrip("/"))
    try:
        host = (urlparse(u).hostname or "").lower()
    except Exception:
        return u
    if host == "generativelanguage.googleapis.com":
        m = _GEMINI_BASE_RE.match(u)
        if m:
            root = m.group(1)
            if not re.search(r"/v1(?:beta|alpha)?\d*$", root, re.I):
                root += "/v1beta"
            return root
    return u


def build_probe_targets(url: str, key: str) -> list[tuple[str, dict]]:
    """返回 [(探测地址, 请求头)]；按顺序尝试，404/405 换下一个候选。"""
    base = normalize_base(url)
    try:
        p = urlparse(base)
    except Exception:
        return []
    if p.scheme not in ("http", "https") or not p.hostname:
        return []
    host = (p.hostname or "").lower()
    if host == "generativelanguage.googleapis.com" and not base.lower().endswith("/openai"):
        return [(base + "/models", {"x-goog-api-key": key, "Accept": "application/json", "User-Agent": AI_PROBE_UA})]
    headers = {
        "Authorization": f"Bearer {key}",
        "X-API-Key": key,
        "Accept": "application/json",
        "User-Agent": AI_PROBE_UA,
    }
    if host == "api.anthropic.com":
        headers["x-api-key"] = key
        headers["anthropic-version"] = "2023-06-01"
    versioned = bool(
        re.search(r"/v\d+(?:\.\d+)?(?:beta\d*)?(?:/openai)?$", base, re.I)
        or base.lower().endswith(("/openai/v1", "/compatible-mode/v1", "/api/paas/v4", "/api/v1"))
    )
    if versioned:
        return [(base + "/models", headers)]
    return [(base + "/v1/models", headers), (base + "/models", headers)]


async def _guarded_get(session: aiohttp.ClientSession, url: str, headers: dict, timeout: float) -> tuple[int, str]:
    """GET，限制重定向只跟同主机（最多 3 跳），每一跳都过内网闸门，响应体最多读 64KB。"""
    cur = url
    first = True
    for _ in range(4):
        if not first:
            try:
                guard_url(cur)
            except ValueError:
                return 0, "redirect to blocked target"
        first = False
        req_timeout = aiohttp.ClientTimeout(total=timeout, connect=6)
        async with session.get(cur, headers=headers, allow_redirects=False, timeout=req_timeout) as resp:
            if resp.status in (301, 302, 303, 307, 308):
                loc = resp.headers.get("Location")
                if not loc:
                    return resp.status, ""
                nxt = urljoin(cur, loc)
                if (urlparse(nxt).hostname or "").lower() != (urlparse(cur).hostname or "").lower():
                    return resp.status, f"redirect -> {urlparse(nxt).hostname}"
                cur = nxt
                continue
            raw = await resp.content.read(PROBE_MAX_BYTES)
            return resp.status, raw.decode("utf-8", "replace")
    return 0, "too many redirects"


def summarize_models(body: str) -> list[str]:
    try:
        data = json.loads(body)
    except Exception:
        return []
    arr = None
    if isinstance(data, dict):
        arr = data.get("data") or data.get("models") or data.get("result")
        if isinstance(arr, dict):
            arr = arr.get("data") or arr.get("models") or []
    elif isinstance(data, list):
        arr = data
    ids: list[str] = []
    if isinstance(arr, list):
        for it in arr:
            if isinstance(it, dict):
                mid = it.get("id") or it.get("name") or it.get("model")
                if isinstance(mid, str) and mid.strip():
                    mid = mid.strip()
                    if mid.startswith("models/"):
                        mid = mid.split("/", 1)[1]
                    if mid not in ids:
                        ids.append(mid)
            elif isinstance(it, str) and it.strip():
                ids.append(it.strip())
    return ids


def extract_error(body: str) -> str:
    body = (body or "").strip()
    if not body:
        return ""
    try:
        data = json.loads(body)
    except Exception:
        s = re.sub(r"<[^>]+>", " ", body)
        return " ".join(s.split())[:100]
    msg = ""
    if isinstance(data, dict):
        err = data.get("error")
        if isinstance(err, dict):
            msg = err.get("message") or err.get("msg") or err.get("type") or err.get("code") or ""
        elif isinstance(err, str):
            msg = err
        else:
            msg = data.get("message") or data.get("msg") or data.get("detail") or data.get("error_msg") or ""
    elif isinstance(data, str):
        msg = data
    if isinstance(msg, (dict, list)):
        msg = json.dumps(msg, ensure_ascii=False)
    return " ".join(str(msg).split())[:100]


STATUS_HINTS = {
    400: "请求被拒",
    401: "Key 无效或已失效",
    403: "Key 无权限或地区受限",
    404: "地址不对（未找到模型列表）",
    405: "方法不被允许",
    429: "限流或额度不足",
    500: "上游错误",
    502: "上游网关错误",
    503: "上游不可用",
}


async def probe_ai_pair(session: aiohttp.ClientSession, url: str, key: str) -> dict:
    t0 = time.monotonic()
    targets = build_probe_targets(url, key)
    if not targets:
        return {"ok": False, "url": url, "status": None, "elapsed": 0.0, "error": "地址格式不对",
                "models": [], "total": 0, "msg": ""}
    last = None
    for idx, (probe_url, headers) in enumerate(targets):
        try:
            guard_url(probe_url)
        except ValueError as exc:
            return {"ok": False, "url": url, "status": None, "elapsed": time.monotonic() - t0,
                    "error": f"拒绝：{exc}", "models": [], "total": 0, "msg": ""}
        try:
            status, body = await _guarded_get(session, probe_url, headers, PROBE_TIMEOUT)
        except Exception as exc:  # noqa: BLE001
            last = {"ok": False, "url": url, "status": None, "elapsed": time.monotonic() - t0,
                    "error": type(exc).__name__, "models": [], "total": 0, "msg": ""}
            continue
        elapsed = time.monotonic() - t0
        if status in (404, 405) and idx + 1 < len(targets):
            last = {"ok": False, "url": url, "status": status, "elapsed": elapsed, "error": "",
                    "models": [], "total": 0, "msg": extract_error(body)}
            continue
        ok = 200 <= status < 300
        models = summarize_models(body) if ok else []
        return {"ok": ok, "url": url, "status": status, "elapsed": elapsed, "error": "",
                "models": models[:8], "total": len(models), "msg": "" if ok else extract_error(body)}
    return last or {"ok": False, "url": url, "status": None, "elapsed": 0.0, "error": "请求失败",
                    "models": [], "total": 0, "msg": ""}


async def run_ai_probe(parsed: dict) -> list[dict]:
    pairs = (parsed.get("pairs") or [])[:MAX_PAIRS]
    if not pairs:
        return []
    sem = asyncio.Semaphore(PROBE_CONCURRENCY)

    async def one(p: dict) -> dict:
        async with sem:
            return await probe_ai_pair(session, p["url"], p["key"])

    timeout = aiohttp.ClientTimeout(total=PROBE_TIMEOUT + 5, connect=6)
    async with aiohttp.ClientSession(timeout=timeout) as session:
        return list(await asyncio.gather(*(one(p) for p in pairs)))


def format_probe_result(r: dict) -> str:
    url = r.get("url") or ""
    el = float(r.get("elapsed") or 0.0)
    if r.get("ok"):
        head = f"✅ {url} → HTTP {r.get('status')} ({el:.1f}s)"
        total = int(r.get("total") or 0)
        models = r.get("models") or []
        if total and models:
            shown = "、".join(models[:6])
            tail = f" 等 {total} 个" if total > len(models[:6]) else f"（共 {total} 个）"
            return f"{head} · 模型：{shown}{tail}"
        return f"{head} · 接口可用"
    status = r.get("status")
    if status is None:
        return f"❌ {url} → {r.get('error') or '请求失败'} ({el:.1f}s)"
    hint = STATUS_HINTS.get(int(status), "")
    msg = (r.get("msg") or "").strip()
    tail = f"：{msg}" if msg else ""
    return f"❌ {url} → HTTP {status} ({el:.1f}s) {hint}{tail}".rstrip()


def format_ai_report(parsed: dict, results: list[dict]) -> str:
    lines: list[str] = []
    pairs = parsed.get("pairs") or []
    if pairs:
        lines.append(f"🤖 识别到 {len(pairs)} 组 AI API 地址 + Key，测试结果：")
        lines.extend(format_probe_result(r) for r in results)
    for u in (parsed.get("ai_urls") or [])[:MAX_AI_URLS]:
        lines.append(
            f"🔎 识别到 AI API 地址：{u}\n"
            f"   缺少 Key —— 请发送「地址|Key」测试，例如：\n"
            f"   {u}|sk-xxxx"
        )
    for _k in (parsed.get("keys") or [])[:MAX_KEYS]:
        lines.append(
            "🔑 识别到 API Key（已隐藏），但未找到 API 地址。\n"
            "   请一并发送地址，例如：https://api.deepseek.com/v1|sk-xxxx"
        )
    return "\n".join(lines)


async def build_ai_report(text: str) -> str | None:
    """识别 + 探测 + 格式化。没有任何 AI 信号时返回 None（调用方按原逻辑继续）。"""
    parsed = parse_ai_input(text)
    if not has_ai_signal(parsed):
        return None
    results = await run_ai_probe(parsed)
    return format_ai_report(parsed, results)


# ── Rich Message 原生表格（sendRichMessage，与 probe_rich 同一套样式）──────────
# 表格直接显示在对话框里：带边框、斑马纹，列宽超出时表格本身左右滑动。
RICH_MAX_MODEL_ROWS = 60
RICH_MAX_CHARS = 32000


def _rich_e(v) -> str:
    s = "" if v is None else str(v)
    s = re.sub(r"\s+", " ", s).strip()
    return html.escape(s if s else "-", quote=False)


def _rich_table(head: list[str], rows: list[list]) -> str:
    h = "<tr>" + "".join(f"<th>{_rich_e(x)}</th>" for x in head) + "</tr>"
    body = "".join(
        "<tr>" + "".join(f"<td>{_rich_e(c)}</td>" for c in row) + "</tr>" for row in rows
    )
    return f"<table bordered striped>{h}{body}</table>"


def _rich_assemble(api_rows: list[list], shown: list[list], extra: int,
                   n_groups: int, ok_n: int, total_models: int) -> str:
    parts = [
        "<p><b>🤖 AI API 可用性测试</b></p>",
        f"<p>📋 共 {n_groups} 组 · 可用 {ok_n} · 不可用 {n_groups - ok_n} · 模型 {total_models} 个</p>",
        "<h3>接口可用性</h3>",
        _rich_table(["接口地址", "可用性", "HTTP", "耗时", "说明"], api_rows),
        "<h3>模型清单</h3>",
    ]
    if shown:
        parts.append(_rich_table(["模型", "可用性", "来源接口"], shown))
    if extra > 0:
        parts.append(
            f"<p><i>另有 {extra} 个模型未列出（每个接口最多列 8 个，表内最多列 {RICH_MAX_MODEL_ROWS} 行）</i></p>"
        )
    elif not shown:
        parts.append("<p><i>没有可用的模型列表</i></p>")
    parts.append("<p><i>可用性按 GET /models 的 HTTP 状态判定（2xx = 可用）· Key 已隐藏</i></p>")
    return "".join(parts)


def build_ai_rich_html(parsed: dict, results: list[dict]) -> str:
    """探测结果 → Rich Message 原生表格（接口可用性表 + 模型清单表）。

    没有探测结果、或整条超过 Rich Message 长度上限时返回 ""，调用方回退到 format_ai_report 文本。
    """
    results = results or []
    if not results:
        return ""
    ok_n = sum(1 for r in results if r.get("ok"))
    total_models = sum(int(r.get("total") or 0) for r in results if r.get("ok"))
    api_rows: list[list] = []
    model_rows: list[list] = []
    for r in results:
        url = r.get("url") or "-"
        el = f"{float(r.get('elapsed') or 0.0):.1f}s"
        status = r.get("status")
        if r.get("ok"):
            total = int(r.get("total") or 0)
            models = r.get("models") or []
            note = f"{total} 个模型" if total else "接口可用（未返回模型列表）"
            api_rows.append([url, "✅ 可用", str(status), el, note])
            for m in models[:8]:
                model_rows.append([m, "✅ 可用", url])
        else:
            if status is None:
                http = "-"
                note = str(r.get("error") or "请求失败")
            else:
                http = str(status)
                hint = STATUS_HINTS.get(int(status), "")
                msg = str(r.get("msg") or "").strip()
                note = "：".join(x for x in (hint, msg) if x) or "请求失败"
            api_rows.append([url, "❌ 不可用", http, el, note])
    shown = model_rows[:RICH_MAX_MODEL_ROWS]
    while True:
        out = _rich_assemble(api_rows, shown, len(model_rows) - len(shown),
                             len(results), ok_n, total_models)
        if len(out) <= RICH_MAX_CHARS:
            return out
        if not shown:
            return ""
        shown = shown[: len(shown) // 2]
