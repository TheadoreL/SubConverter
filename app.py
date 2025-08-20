import os
import urllib.parse
from typing import Optional, Set, Dict

import requests
from fastapi import FastAPI, Query, HTTPException
from fastapi.responses import PlainTextResponse
import configparser

TOKENS_FILE = os.environ.get("TOKENS_FILE", "tokens.txt")
SETTINGS_FILE = os.environ.get("SETTINGS_FILE", "settings.ini")

app = FastAPI(title="SubConverter URL Gateway", version="1.0.0")


class Settings:
    def __init__(self, base_url: str, timeout: int,
                 allowed_targets: Optional[Set[str]],
                 global_extra: str,
                 config_map: Dict[str, str],
                 source_map: Dict[str, str],
                 per_config_extra: Dict[str, str]):
        self.base_url = base_url
        self.timeout = timeout
        self.allowed_targets = allowed_targets
        self.global_extra = global_extra
        self.config_map = config_map
        self.source_map = source_map
        self.per_config_extra = per_config_extra


def load_tokens(path: str) -> Set[str]:
    tokens = set()
    if not os.path.exists(path):
        return tokens
    with open(path, "r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            uuid = line.split(",")[0].strip()
            if uuid:
                tokens.add(uuid)
    return tokens


def load_settings(path: str) -> Settings:
    if not os.path.exists(path):
        raise RuntimeError(f"settings.ini 不存在：{path}")

    cfg = configparser.ConfigParser()
    cfg.read(path, encoding="utf-8")

    if "server" not in cfg or "base_url" not in cfg["server"]:
        raise RuntimeError("settings.ini 缺少 [server] 或 base_url")

    base_url = cfg["server"]["base_url"].strip()
    timeout = int(cfg["server"].get("timeout", "20").strip())
    allowed_targets_raw = cfg["server"].get("allowed_targets", "").strip()
    allowed_targets = (
        {t.strip() for t in allowed_targets_raw.split(",") if t.strip()}
        if allowed_targets_raw else None
    )

    global_extra = ""
    if "global_params" in cfg:
        global_extra = cfg["global_params"].get("extra", "").strip()

    if "config" not in cfg:
        raise RuntimeError("settings.ini 缺少 [config] 段")
    config_map = {k.strip(): v.strip() for k, v in cfg["config"].items()}

    source_map = {}
    if "sources" in cfg:
        source_map = {k.strip(): v.strip() for k, v in cfg["sources"].items()}

    per_config_extra = {}
    for section in cfg.sections():
        if section.startswith("params:"):
            name = section.split("params:", 1)[1].strip()
            per_config_extra[name] = cfg[section].get("extra", "").strip()

    return Settings(
        base_url=base_url,
        timeout=timeout,
        allowed_targets=allowed_targets,
        global_extra=global_extra,
        config_map=config_map,
        source_map=source_map,
        per_config_extra=per_config_extra,
    )


# 启动时加载
TOKENS = load_tokens(TOKENS_FILE)
SETTINGS = load_settings(SETTINGS_FILE)


def parse_inline_params(s: str) -> (str, Dict[str, str]):
    """
    解析像 'surge&ver=4&foo=bar' 的 target：
    返回 ('surge', {'ver': '4', 'foo': 'bar'})
    """
    if "&" not in s:
        return s, {}
    head, *rest = s.split("&")
    extras = {}
    for pair in rest:
        if not pair:
            continue
        if "=" in pair:
            k, v = pair.split("=", 1)
            extras[k.strip()] = v.strip()
        else:
            extras[pair.strip()] = ""
    return head.strip(), extras


def parse_kvstring(kv: str) -> Dict[str, str]:
    out = {}
    if not kv:
        return out
    for pair in kv.split("&"):
        pair = pair.strip()
        if not pair:
            continue
        if "=" in pair:
            k, v = pair.split("=", 1)
            out[k.strip()] = v.strip()
        else:
            out[pair] = ""
    return out


@app.get("/health")
def health():
    return {"ok": True}


@app.get(
    "/sub",
    response_class=PlainTextResponse,
    summary="生成并代理 subconverter 请求",
    description="参数：token, config, target。支持 target=surge&ver=4 这种写法。",
)
def sub(
    token: str = Query(..., description="用户 token（uuid）"),
    config: str = Query(..., description="配置名（对应 settings.ini 的 [config] 键）"),
    target: str = Query(..., description="subconverter 的 target，比如 clash/surge，也支持 surge&ver=4"),
):
    # 1) 校验 token
    if token not in TOKENS:
        raise HTTPException(status_code=401, detail="无效的 token")

    # 2) 解析 target
    base_target, target_inline = parse_inline_params(target)

    if SETTINGS.allowed_targets and (base_target not in SETTINGS.allowed_targets):
        raise HTTPException(status_code=400, detail=f"不被允许的 target：{base_target}")

    # 3) config URL
    config_url = SETTINGS.config_map.get(config)
    if not config_url:
        raise HTTPException(status_code=404, detail=f"未找到配置名：{config}")

    # 4) sources
    source_urls = SETTINGS.source_map.get(config)
    if not source_urls:
        raise HTTPException(status_code=400, detail=f"配置 {config} 未设置订阅源")

    # 5) 基础参数
    params = {
        "target": base_target,
        "url": source_urls,
        "config": config_url,
    }

    # 6) extra 参数合并
    merged_extra = {}
    merged_extra.update(parse_kvstring(SETTINGS.global_extra))
    merged_extra.update(parse_kvstring(SETTINGS.per_config_extra.get(config, "")))
    merged_extra.update(target_inline)

    query_parts = {**params, **merged_extra}
    encoded_qs = urllib.parse.urlencode(query_parts, safe="|:/")
    final_url = SETTINGS.base_url + encoded_qs

    try:
        r = requests.get(final_url, timeout=SETTINGS.timeout)
    except requests.RequestException as e:
        raise HTTPException(status_code=502, detail=f"请求 subconverter 失败：{e}")

    if r.status_code != 200:
        raise HTTPException(status_code=r.status_code, detail=f"subconverter 返回错误：{r.text[:200]}")

    return PlainTextResponse(content=r.text, status_code=200)
