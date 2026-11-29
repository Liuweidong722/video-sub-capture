# -*- coding: utf-8 -*-
"""配置管理：默认值 <- 本机 models.json 自动导入 <- 用户保存的 config.json"""
import json
import os
from pathlib import Path

APP_NAME = "VideoSubCapture"
APP_TITLE = "网页视频字幕采集器"
APP_VERSION = "1.3.0"
APP_COPYRIGHT = "© 2026 BMB-LiuWD 版权所有"

DEFAULTS = {
    "base_url": "https://token-plan-cn.xiaomimimo.com/v1",
    "api_key": "",
    "model": "mimo-v2.5-asr",
    "language": "zh",           # zh / en / auto
    "sensitivity": 1.0,         # VAD 灵敏度倍率，越大越灵敏
    "max_segment_sec": 8.0,     # 单段最大长度（秒）
    "tail_silence_sec": 0.6,    # 判定一句话结束的尾部静音（秒）
    "output_dir": "",           # 上次导出目录
    "polish_on_export": True,   # 导出前 AI 精校
    "polish_mode": "fast",      # fast 快速（秒级）/ deep 深度（整段重转，更准更慢）
    "polish_model": "mimo-v2.6-pro",  # 精校用的对话模型
    "ui_theme": "dark",         # dark / light 昼夜模式
    "ui_font_size": 17,         # 字幕正文字号（px）
}


def config_dir() -> Path:
    base = os.environ.get("LOCALAPPDATA") or str(Path.home())
    d = Path(base) / APP_NAME
    try:
        d.mkdir(parents=True, exist_ok=True)
    except Exception:
        d = Path.home() / ("." + APP_NAME)
        d.mkdir(parents=True, exist_ok=True)
    return d


def _import_from_models_json():
    """从 WorkBuddy 自定义模型清单中读取 MiMo 网关地址与密钥。"""
    p = Path.home() / ".workbuddy" / "models.json"
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
        if isinstance(data, list):
            for m in data:
                u = str(m.get("url", "") or "")
                k = str(m.get("apiKey", "") or "")
                if "xiaomimimo" in u and k:
                    return {"base_url": u.rstrip("/"), "api_key": k}
    except Exception:
        pass
    return {}


def load() -> dict:
    cfg = dict(DEFAULTS)
    cfg.update(_import_from_models_json())
    f = config_dir() / "config.json"
    try:
        saved = json.loads(f.read_text(encoding="utf-8"))
        if isinstance(saved, dict):
            cfg.update(saved)
    except Exception:
        pass
    return cfg


def save(cfg: dict) -> None:
    f = config_dir() / "config.json"
    f.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8")


def session_path() -> Path:
    return config_dir() / "session.json"


def save_session(subs: list, meta: dict) -> None:
    try:
        session_path().write_text(
            json.dumps({"subs": subs, "meta": meta}, ensure_ascii=False),
            encoding="utf-8",
        )
    except Exception:
        pass


def load_session():
    try:
        data = json.loads(session_path().read_text(encoding="utf-8"))
        return data.get("subs") or [], data.get("meta") or {}
    except Exception:
        return [], {}
