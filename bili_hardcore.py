#!/usr/bin/env python3
"""Bilibili 硬核会员自动答题 CLI（Python 3 标准库，二维码登录可选依赖 qrcode）。

核心思路：
1. 不点 H5 页面，直接走 Android 客户端接口（appsign + access_key + x-bili-ticket）。
2. 选“知识 + 文史”，题面交给 LLM，按置信度决定是否让第二个模型复核。
3. 本地缓存题目和已验证答案，下一轮遇到同题直接命中。

只读写 ~/.bili-hardcore/ 下的登录态、缓存和结果文件。
"""

from __future__ import annotations

import argparse
import base64
import copy
import getpass
import hashlib
import hmac
import json
import mimetypes
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable, Sequence

# ---------------------------------------------------------------------------
# 常量与文件路径
# ---------------------------------------------------------------------------

__version__ = "0.2.0"

BASE_API = "https://api.bilibili.com"
PASSPORT_API = "https://passport.bilibili.com"
APPKEY = "783bbb7264451d82"
APPSEC = "2653583c8873dea268ab9386918b1d65"
TICKET_HMAC_KEY = "XgwSnGZ1p"

APP_UA = "Mozilla/5.0 BiliDroid/1.12.0 (bbcallen@gmail.com)"
BROWSER_UA = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)

CONFIG_DIR = Path(
    os.environ.get("BILI_HARDCORE_HOME", Path.home() / ".bili-hardcore")
).expanduser()
AUTH_PATH = CONFIG_DIR / "auth.json"
CONFIG_PATH = CONFIG_DIR / "config.json"
CACHE_PATH = CONFIG_DIR / "cache.json"
RESULT_PATH = CONFIG_DIR / "result.json"
CAPTCHA_PATH = CONFIG_DIR / "captcha.jpg"
LOGIN_QR_PATH = CONFIG_DIR / "login_qr.png"

DEFAULT_CATEGORIES = "知识,文史"
DEFAULT_LLM_BASE_URL = "https://api.deepseek.com/v1"
DEFAULT_LLM_MODEL = "deepseek-chat"
DEFAULT_CONFIDENCE_THRESHOLD = 0.72
DEFAULT_MIN_DELAY = 5.0
CHOICE_LETTERS = "ABCDEFG"

# B 站错误码
CODE_OK = 0
CODE_NOT_LOGIN = -101
CODE_DAILY_LIMIT = 41099
CODE_CAPTCHA_EXPIRED = 41100
CODE_ALREADY_ANSWERED = 41103
CODE_TOO_FAST = 41104
CODE_FINISHED = 41105

# 扫码登录轮询状态码
LOGIN_WAIT_SCAN = 86101
LOGIN_WAIT_CONFIRM = 86090
LOGIN_NOT_CONFIRMED = 86039
LOGIN_EXPIRED = 86038
LOGIN_PENDING_CODES = {LOGIN_WAIT_SCAN, LOGIN_WAIT_CONFIRM, LOGIN_NOT_CONFIRMED}


class BiliError(RuntimeError):
    """B 站接口或本地登录态错误。"""


class LLMError(RuntimeError):
    """LLM 请求或解析错误。"""


# ---------------------------------------------------------------------------
# 通用小工具
# ---------------------------------------------------------------------------


def eprint(*args: Any, **kwargs: Any) -> None:
    print(*args, file=sys.stderr, **kwargs)


def as_int(value: Any, default: int = 0) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def as_float(value: Any, default: float = 0.0) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def normalize_text(text: str) -> str:
    """用于缓存键和选项比对的归一化：全角转半角、去多余空白、小写。"""
    text = unicodedata.normalize("NFKC", str(text or ""))
    text = re.sub(r"\s+", " ", text).strip().lower()
    return text


def ensure_config_dir() -> None:
    CONFIG_DIR.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(CONFIG_DIR, 0o700)
    except OSError:
        pass


def write_private_json(path: Path, data: Any) -> None:
    ensure_config_dir()
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    try:
        os.chmod(tmp, 0o600)
    except OSError:
        pass
    os.replace(tmp, path)


def load_json(path: Path, default: Any) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return default


# ---------------------------------------------------------------------------
# 本地配置
# ---------------------------------------------------------------------------


def default_config() -> dict[str, Any]:
    return {
        "llm": {
            "base_url": DEFAULT_LLM_BASE_URL,
            "api_key": "",
            "model": DEFAULT_LLM_MODEL,
            "fallback_model": "",
            "fallback_base_url": "",
            "fallback_api_key": "",
            "timeout": 90,
        },
        "captcha": {
            "vision_model": "",
            "vision_base_url": "",
            "vision_api_key": "",
        },
        "quiz": {
            "categories": DEFAULT_CATEGORIES,
            "min_delay": DEFAULT_MIN_DELAY,
            "confidence_threshold": DEFAULT_CONFIDENCE_THRESHOLD,
        },
    }


def deep_merge(base: Any, override: Any) -> Any:
    if isinstance(base, dict) and isinstance(override, dict):
        merged = copy.deepcopy(base)
        for key, value in override.items():
            if key in merged:
                merged[key] = deep_merge(merged[key], value)
            else:
                merged[key] = copy.deepcopy(value)
        return merged
    if override is None:
        return copy.deepcopy(base)
    return copy.deepcopy(override)


def load_config() -> dict[str, Any]:
    raw = load_json(CONFIG_PATH, {})
    if not isinstance(raw, dict):
        raw = {}
    return deep_merge(default_config(), raw)


def save_config(config: dict[str, Any]) -> None:
    write_private_json(CONFIG_PATH, config)


def mask_secret(secret: str) -> str:
    secret = str(secret or "")
    if not secret:
        return "未配置"
    if len(secret) <= 8:
        return "*" * len(secret)
    return f"{secret[:3]}***{secret[-3:]}"


def is_placeholder(value: Any) -> bool:
    text = str(value or "").strip()
    if not text:
        return True
    if "..." in text or "…" in text:
        return True
    return text.lower() in {
        "your-api-key",
        "your_api_key",
        "changeme",
        "replace-me",
        "sk-xxx",
        "sk-xxxx",
    }


def _env_or_config(env_name: str, fallback: Any) -> str:
    env_value = os.environ.get(env_name, "").strip()
    if env_value and not is_placeholder(env_value):
        return env_value
    return str(fallback or "")


def _timeout_from(value: Any, env_name: str, default: int = 90) -> int:
    env_value = os.environ.get(env_name, "").strip()
    if env_value and not is_placeholder(env_value):
        return as_int(env_value, default)
    return as_int(value, default)


def effective_llm_settings(config: dict[str, Any] | None = None) -> dict[str, dict[str, Any]]:
    """合并 环境变量 > config.json > 默认值，返回 primary/fallback/vision 三组配置。"""
    cfg = config if config is not None else load_config()
    llm = cfg.get("llm") or {}
    captcha = cfg.get("captcha") or {}

    primary = {
        "base_url": _env_or_config("LLM_BASE_URL", llm.get("base_url")),
        "api_key": _env_or_config("LLM_API_KEY", llm.get("api_key")),
        "model": _env_or_config("LLM_MODEL", llm.get("model")),
        "timeout": _timeout_from(llm.get("timeout"), "LLM_TIMEOUT"),
    }

    fallback_model = _env_or_config(
        "LLM_FALLBACK_MODEL", llm.get("fallback_model")
    )
    fallback_base = _env_or_config(
        "LLM_FALLBACK_BASE_URL", llm.get("fallback_base_url")
    )
    if not fallback_base:
        fallback_base = primary["base_url"]
    fallback_key = _env_or_config(
        "LLM_FALLBACK_API_KEY", llm.get("fallback_api_key")
    )
    if not fallback_key and fallback_base == primary["base_url"]:
        fallback_key = primary["api_key"]
    fallback = {
        "base_url": fallback_base,
        "api_key": fallback_key,
        "model": fallback_model,
        "timeout": _timeout_from(
            llm.get("fallback_timeout"), "LLM_FALLBACK_TIMEOUT", primary["timeout"]
        ),
    }

    vision_model = _env_or_config(
        "CAPTCHA_LLM_MODEL", captcha.get("vision_model")
    )
    vision_base = _env_or_config(
        "CAPTCHA_LLM_BASE_URL", captcha.get("vision_base_url")
    )
    if not vision_base:
        vision_base = primary["base_url"]
    vision_key = _env_or_config(
        "CAPTCHA_LLM_API_KEY", captcha.get("vision_api_key")
    )
    if not vision_key and vision_base == primary["base_url"]:
        vision_key = primary["api_key"]
    vision = {
        "base_url": vision_base,
        "api_key": vision_key,
        "model": vision_model,
        "timeout": _timeout_from(
            captcha.get("vision_timeout"), "CAPTCHA_LLM_TIMEOUT", primary["timeout"]
        ),
    }
    return {"primary": primary, "fallback": fallback, "vision": vision}


def llm_is_configured(config: dict[str, Any] | None = None) -> bool:
    primary = effective_llm_settings(config)["primary"]
    return all(
        not is_placeholder(primary.get(field))
        for field in ("base_url", "api_key", "model")
    )


def categories_to_string(value: Any) -> str:
    if isinstance(value, (list, tuple)):
        return ",".join(str(item).strip() for item in value if str(item).strip())
    return str(value or "").strip()


def configured_categories(config: dict[str, Any]) -> list[str]:
    quiz = config.get("quiz") or {}
    raw = categories_to_string(quiz.get("categories")) or DEFAULT_CATEGORIES
    return [item.strip() for item in raw.split(",") if item.strip()]


def quote_value(value: Any) -> str:
    return urllib.parse.quote(str(value), safe="")


def encode_pairs(params: Sequence[tuple[str, Any]]) -> str:
    return "&".join(f"{quote_value(k)}={quote_value(v)}" for k, v in params)


def app_sign(params: Sequence[tuple[str, Any]], ts: int | None = None) -> list[tuple[str, str]]:
    """B 站客户端签名：追加 ts/appkey -> 排序 -> urlencode -> MD5(query+appsec)。"""
    signed: list[tuple[str, str]] = [(str(k), str(v)) for k, v in params]
    signed.append(("ts", str(int(time.time()) if ts is None else ts)))
    signed.append(("appkey", APPKEY))
    signed.sort(key=lambda item: item[0])
    query = encode_pairs(signed)
    digest = hashlib.md5((query + APPSEC).encode("utf-8")).hexdigest()
    signed.append(("sign", digest))
    return signed


def ticket_params(ts: int | None = None) -> list[tuple[str, str]]:
    ts = int(time.time()) if ts is None else ts
    hexsign = hmac.new(
        TICKET_HMAC_KEY.encode("utf-8"), f"ts{ts}".encode("utf-8"), hashlib.sha256
    ).hexdigest()
    return [
        ("key_id", "ec02"),
        ("hexsign", hexsign),
        ("context[ts]", str(ts)),
        ("csrf", ""),
    ]


def request_json(
    method: str,
    url: str,
    *,
    query: str | None = None,
    form: str | None = None,
    body: bytes | None = None,
    headers: dict[str, str] | None = None,
    timeout: int = 30,
) -> Any:
    if query:
        url = f"{url}{'&' if '?' in url else '?'}{query}"
    data: bytes | None
    if body is not None:
        data = body
    elif form is not None:
        data = form.encode("utf-8")
    else:
        data = None
    req = urllib.request.Request(
        url, data=data, headers=headers or {}, method=method
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="replace")[:500]
        raise BiliError(f"HTTP {exc.code}: {detail}") from exc
    except urllib.error.URLError as exc:
        raise BiliError(f"网络请求失败: {exc}") from exc
    try:
        return json.loads(raw)
    except json.JSONDecodeError as exc:
        raise BiliError(f"接口返回不是 JSON: {raw[:300]}") from exc


def app_headers(
    auth: dict[str, Any] | None = None, *, browser_ua: bool = False
) -> dict[str, str]:
    headers = {
        "User-Agent": BROWSER_UA if browser_ua else APP_UA,
        "Content-Type": "application/x-www-form-urlencoded",
        "Accept": "application/json",
        "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
        "x-bili-metadata-legal-region": "CN",
        "x-bili-aurora-eid": "",
        "x-bili-aurora-zone": "",
    }
    if auth:
        if auth.get("mid"):
            headers["x-bili-mid"] = str(auth["mid"])
        if auth.get("cookie"):
            headers["cookie"] = str(auth["cookie"])
        if auth.get("_ticket"):
            headers["x-bili-ticket"] = str(auth["_ticket"])
    return headers


def download_file(url: str, path: Path, timeout: int = 20) -> None:
    headers = {
        "User-Agent": BROWSER_UA,
        "Referer": "https://www.bilibili.com/",
    }
    req = urllib.request.Request(url, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            data = resp.read()
    except urllib.error.HTTPError as exc:
        raise BiliError(f"下载失败 HTTP {exc.code}") from exc
    except urllib.error.URLError as exc:
        raise BiliError(f"下载失败: {exc}") from exc
    ensure_config_dir()
    path.write_bytes(data)


def open_local_file(path: Path) -> None:
    try:
        if sys.platform == "darwin":
            subprocess.Popen(["open", str(path)])
        elif os.name == "nt":
            os.startfile(str(path))  # type: ignore[attr-defined]
        else:
            opener = shutil.which("xdg-open")
            if opener:
                subprocess.Popen([opener, str(path)])
    except OSError:
        pass


# ---------------------------------------------------------------------------
# B 站客户端
# ---------------------------------------------------------------------------


def load_auth() -> dict[str, Any] | None:
    data = load_json(AUTH_PATH, None)
    if isinstance(data, dict) and data.get("access_token"):
        return data
    return None


def save_auth(auth: dict[str, Any]) -> None:
    clean = {k: v for k, v in auth.items() if k != "_ticket"}
    clean["saved_at"] = int(time.time())
    write_private_json(AUTH_PATH, clean)


class BiliClient:
    def __init__(self, auth: dict[str, Any] | None = None, timeout: int = 30):
        self.auth: dict[str, Any] = dict(auth or {})
        self.timeout = timeout

    # -- 底层请求 ---------------------------------------------------------

    def fetch_ticket(self) -> str:
        resp = request_json(
            "POST",
            f"{BASE_API}/bapis/bilibili.api.ticket.v1.Ticket/GenWebTicket",
            query=encode_pairs(ticket_params()),
            body=b"",
            headers={
                "User-Agent": BROWSER_UA,
                "Referer": "https://www.bilibili.com/",
                "Origin": "https://www.bilibili.com",
            },
            timeout=self.timeout,
        )
        ticket = ((resp or {}).get("data") or {}).get("ticket")
        if not ticket:
            raise BiliError(f"获取 x-bili-ticket 失败: {resp}")
        return str(ticket)

    def ensure_ticket(self) -> None:
        if not self.auth.get("_ticket"):
            self.auth["_ticket"] = self.fetch_ticket()

    def _signed(
        self,
        method: str,
        url: str,
        params: Sequence[tuple[str, Any]],
        *,
        auth: dict[str, Any] | None = None,
    ) -> Any:
        use_auth = self.auth if auth is None else auth
        if use_auth is None:
            use_auth = {}
        if auth is None:
            if not use_auth.get("_ticket"):
                try:
                    use_auth = {**use_auth, "_ticket": self.fetch_ticket()}
                    self.auth["_ticket"] = use_auth["_ticket"]
                except BiliError:
                    # ticket 拉取失败时仍尝试请求；部分接口不强制。
                    use_auth = dict(self.auth)
        signed = app_sign(params)
        headers = app_headers(use_auth)
        if method.upper() == "GET":
            return request_json(
                "GET",
                url,
                query=encode_pairs(signed),
                headers=headers,
                timeout=self.timeout,
            )
        return request_json(
            "POST",
            url,
            form=encode_pairs(signed),
            headers=headers,
            timeout=self.timeout,
        )

    def signed_get(
        self, url: str, params: Sequence[tuple[str, Any]], auth: dict[str, Any] | None = None
    ) -> Any:
        return self._signed("GET", url, params, auth=auth)

    def signed_post(
        self, url: str, params: Sequence[tuple[str, Any]], auth: dict[str, Any] | None = None
    ) -> Any:
        return self._signed("POST", url, params, auth=auth)

    # -- 登录 -------------------------------------------------------------

    def qr_login(self, open_qr: bool = True) -> dict[str, Any]:
        pre = {"_ticket": self.fetch_ticket()}
        resp = self.signed_post(
            f"{PASSPORT_API}/x/passport-tv-login/qrcode/auth_code",
            [("local_id", "0")],
            auth=pre,
        )
        if resp.get("code") != 0:
            raise BiliError(f"获取登录二维码失败: {resp}")
        data = resp.get("data") or {}
        auth_code = str(data.get("auth_code") or "")
        qr_url = str(data.get("url") or "")
        if not auth_code or not qr_url:
            raise BiliError(f"登录二维码数据不完整: {resp}")

        ensure_config_dir()
        qr_ok = False
        try:
            import qrcode  # type: ignore

            qr = qrcode.QRCode(border=2, box_size=8)
            qr.add_data(qr_url)
            qr.make(fit=True)
            img = qr.make_image(fill_color="black", back_color="white")
            img.save(str(LOGIN_QR_PATH))
            qr_ok = True
            print(f"登录二维码已保存到: {LOGIN_QR_PATH}")
        except Exception:
            print("未安装 qrcode 库，无法生成二维码图片。")
            print("可先执行: python -m pip install 'qrcode[pil]'")
        if not qr_ok:
            print("二维码内容（复制后用任意二维码工具生成）:")
            print(qr_url)

        if qr_ok and open_qr:
            open_local_file(LOGIN_QR_PATH)

        print("请用 B 站手机客户端扫码，并在手机上确认登录...")
        last_message = ""
        while True:
            poll = self.signed_post(
                f"{PASSPORT_API}/x/passport-tv-login/qrcode/poll",
                [("auth_code", auth_code), ("local_id", "0")],
                auth=pre,
            )
            code = as_int(poll.get("code"), -1)
            if code == 0:
                payload = poll.get("data") or {}
                cookies = ((payload.get("cookie_info") or {}).get("cookies")) or []
                parts: list[str] = []
                csrf = ""
                for cookie in cookies:
                    name = str(cookie.get("name") or "")
                    value = str(cookie.get("value") or "")
                    if not name:
                        continue
                    parts.append(f"{name}={value}")
                    if name == "bili_jct":
                        csrf = value
                auth = {
                    "access_token": str(payload.get("access_token") or ""),
                    "refresh_token": str(payload.get("refresh_token") or ""),
                    "csrf": csrf,
                    "mid": str(payload.get("mid") or ""),
                    "cookie": "; ".join(parts),
                    "_ticket": pre["_ticket"],
                }
                if not auth["access_token"]:
                    raise BiliError(f"登录成功但未返回 access_token: {poll}")
                save_auth(auth)
                self.auth = auth
                print(f"登录成功，mid={auth['mid']}")
                return auth

            messages = {
                LOGIN_WAIT_SCAN: "等待扫码...",
                LOGIN_WAIT_CONFIRM: "已扫码，请在手机上点击确认...",
                LOGIN_NOT_CONFIRMED: "二维码尚未确认，请继续在手机上确认...",
                LOGIN_EXPIRED: "二维码已过期，请重新运行 login。",
            }
            message = messages.get(code, f"登录轮询返回异常: {poll}")
            if message != last_message:
                print(message)
                last_message = message
            if code == LOGIN_EXPIRED:
                raise BiliError(message)
            if code not in LOGIN_PENDING_CODES:
                raise BiliError(message)
            time.sleep(2)

    # -- 硬核会员接口 -----------------------------------------------------

    def common_params(
        self, extra: Iterable[tuple[str, Any]] = ()
    ) -> list[tuple[str, Any]]:
        params: list[tuple[str, Any]] = [
            ("access_key", self.auth.get("access_token", "")),
            ("csrf", self.auth.get("csrf", "")),
            ("disable_rcmd", "0"),
            ("mobi_app", "android"),
            ("platform", "android"),
            (
                "statistics",
                '{"appId":1,"platform":3,"version":"8.40.0","abtest":""}',
            ),
            ("web_location", "333.790"),
        ]
        params.extend(extra)
        return params

    def account_info(self) -> Any:
        return self.signed_get(
            "https://app.bilibili.com/x/v2/account/myinfo",
            [("access_key", self.auth.get("access_token", ""))],
        )

    def entry(self) -> Any:
        return self.signed_get(
            f"{BASE_API}/x/senior/v1/entry", self.common_params()
        )

    def category(self) -> Any:
        return self.signed_get(
            f"{BASE_API}/x/senior/v1/category", self.common_params()
        )

    def captcha(self) -> Any:
        return self.signed_get(
            f"{BASE_API}/x/senior/v1/captcha", self.common_params()
        )

    def submit_captcha(self, captcha_code: str, token: str, ids: str) -> Any:
        params: list[tuple[str, Any]] = [
            ("access_key", self.auth.get("access_token", "")),
            ("csrf", self.auth.get("csrf", "")),
            ("bili_code", captcha_code),
            ("bili_token", token),
            ("disable_rcmd", "0"),
            ("gt_challenge", ""),
            ("gt_seccode", ""),
            ("gt_validate", ""),
            ("ids", ids),
            ("mobi_app", "android"),
            ("platform", "android"),
            (
                "statistics",
                '{"appId":1,"platform":3,"version":"8.40.0","abtest":""}',
            ),
            ("type", "bilibili"),
        ]
        return self.signed_post(
            f"{BASE_API}/x/senior/v1/captcha/submit", params
        )

    def question(self) -> Any:
        return self.signed_get(
            f"{BASE_API}/x/senior/v1/question", self.common_params()
        )

    def submit_answer(self, qid: Any, ans_hash: str, ans_text: str) -> Any:
        extra = [
            ("id", str(qid)),
            ("ans_hash", ans_hash),
            ("ans_text", ans_text),
        ]
        return self.signed_post(
            f"{BASE_API}/x/senior/v1/answer/submit",
            self.common_params(extra),
        )

    def result(self) -> Any:
        return self.signed_get(
            f"{BASE_API}/x/senior/v1/answer/result", self.common_params()
        )

    def member_info(self) -> Any:
        return self.signed_get(
            f"{BASE_API}/x/senior/v1/member/info", self.common_params()
        )


# ---------------------------------------------------------------------------
# 答案缓存
# ---------------------------------------------------------------------------


def cache_key(question: str, options: Sequence[str]) -> str:
    normalized = normalize_text(question) + "\n" + "\n".join(
        sorted(normalize_text(option) for option in options)
    )
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()


class AnswerCache:
    """同题缓存：保存已确认正确选项，以及已确认错误的选项文本。"""

    def __init__(self, path: Path = CACHE_PATH):
        self.path = path
        loaded = load_json(path, {})
        self.data: dict[str, Any] = loaded if isinstance(loaded, dict) else {}

    def lookup(
        self, question: str, options: Sequence[str]
    ) -> tuple[int | None, list[int]]:
        entry = self.data.get(cache_key(question, options))
        if not isinstance(entry, dict):
            return None, []
        correct_text = entry.get("correct")
        wrong_texts = {
            normalize_text(text)
            for text in (entry.get("wrong") or [])
            if isinstance(text, str)
        }
        correct_idx: int | None = None
        wrong_indices: list[int] = []
        for idx, option in enumerate(options):
            norm = normalize_text(option)
            if correct_text and norm == normalize_text(correct_text):
                correct_idx = idx
            if norm in wrong_texts:
                wrong_indices.append(idx)
        return correct_idx, wrong_indices

    def record(
        self,
        question: str,
        options: Sequence[str],
        chosen_idx: int,
        *,
        correct: bool,
    ) -> None:
        key = cache_key(question, options)
        entry = self.data.get(key)
        if not isinstance(entry, dict):
            entry = {
                "question": question[:200],
                "wrong": [],
            }
            self.data[key] = entry
        chosen_text = options[chosen_idx]
        wrong = {
            normalize_text(text)
            for text in (entry.get("wrong") or [])
            if isinstance(text, str)
        }
        if correct:
            entry["correct"] = normalize_text(chosen_text)
            wrong.discard(normalize_text(chosen_text))
        else:
            wrong.add(normalize_text(chosen_text))
        entry["wrong"] = sorted(wrong)
        entry["updated_at"] = int(time.time())
        self.save()

    def save(self) -> None:
        try:
            write_private_json(self.path, self.data)
        except OSError as exc:
            eprint(f"[warn] 缓存写入失败: {exc}")

    def stats(self) -> tuple[int, int]:
        total = len(self.data)
        known = sum(1 for entry in self.data.values() if entry.get("correct"))
        return total, known


# ---------------------------------------------------------------------------
# LLM 客户端与答题策略
# ---------------------------------------------------------------------------


@dataclass
class LLMConfig:
    base_url: str
    api_key: str
    model: str
    timeout: int = 90

    @classmethod
    def from_env(cls, prefix: str = "LLM") -> "LLMConfig":
        base_url = os.environ.get(f"{prefix}_BASE_URL", "").strip()
        api_key = os.environ.get(f"{prefix}_API_KEY", "").strip()
        model = os.environ.get(f"{prefix}_MODEL", "").strip()
        timeout = as_int(os.environ.get(f"{prefix}_TIMEOUT"), 90)
        return cls(base_url=base_url, api_key=api_key, model=model, timeout=timeout)

    def validate(self) -> None:
        missing = []
        if not self.base_url:
            missing.append("BASE_URL")
        if not self.api_key:
            missing.append("API_KEY")
        if not self.model:
            missing.append("MODEL")
        if missing:
            raise LLMError(f"LLM 配置缺少: {', '.join(missing)}")


def chat_completions_url(base_url: str) -> str:
    base = base_url.rstrip("/")
    if base.endswith("/chat/completions"):
        return base
    if base.endswith("/v1"):
        return f"{base}/chat/completions"
    return f"{base}/v1/chat/completions"


class LLMClient:
    def __init__(self, config: LLMConfig):
        config.validate()
        self.config = config
        self.url = chat_completions_url(config.base_url)

    def chat(
        self,
        messages: Sequence[dict[str, Any]],
        *,
        temperature: float = 0.2,
        model: str | None = None,
    ) -> str:
        payload = {
            "model": model or self.config.model,
            "messages": list(messages),
            "temperature": temperature,
            "stream": False,
        }
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        req = urllib.request.Request(
            self.url,
            data=body,
            headers={
                "Authorization": f"Bearer {self.config.api_key}",
                "Content-Type": "application/json",
                "Accept": "application/json",
            },
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=self.config.timeout) as resp:
                raw = resp.read().decode("utf-8", errors="replace")
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", errors="replace")[:800]
            raise LLMError(f"LLM HTTP {exc.code}: {detail}") from exc
        except urllib.error.URLError as exc:
            raise LLMError(f"LLM 网络错误: {exc}") from exc
        try:
            data = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise LLMError(f"LLM 返回不是 JSON: {raw[:300]}") from exc
        try:
            content = data["choices"][0]["message"]["content"]
        except (KeyError, IndexError, TypeError) as exc:
            raise LLMError(f"LLM 返回结构异常: {raw[:500]}") from exc
        if isinstance(content, list):
            content = "\n".join(
                str(part.get("text", ""))
                for part in content
                if isinstance(part, dict)
            )
        if not content:
            raise LLMError(f"LLM 返回空内容: {raw[:500]}")
        return str(content)


SYSTEM_PROMPT = """你是 B 站硬核会员试炼的答题助手，正在作答知识、文史方向的选择题。
请在给出的选项中选择最可能正确的一项。

要求：
1. 只输出一个 JSON 对象，不要 markdown 代码块，不要输出思考过程。
2. 格式固定为：{"answer":"A","confidence":0.86,"reason":"不超过30字"}
3. answer 必须是单个大写选项字母；confidence 是 0 到 1 的小数。
4. 注意题干里的“不正确”“不包括”“最早”“最后”等限定词，以及人物、朝代、作品对应关系。
5. 即使不确定，也请给出最佳猜测，不要留空。"""


def build_messages(
    question: str,
    options: Sequence[str],
    *,
    forbidden_indices: Sequence[int] = (),
    extra_note: str = "",
) -> list[dict[str, str]]:
    lines = [f"题目：{question}", "", "选项："]
    for idx, option in enumerate(options):
        lines.append(f"{CHOICE_LETTERS[idx]}. {option}")
    if forbidden_indices:
        labels = "、".join(CHOICE_LETTERS[idx] for idx in forbidden_indices)
        lines.extend(["", f"注意：{labels} 已被确认是错误选项，不要选择。"])
    if extra_note:
        lines.extend(["", extra_note])
    lines.extend(["", "请只返回 JSON。"])
    return [
        {"role": "system", "content": SYSTEM_PROMPT},
        {"role": "user", "content": "\n".join(lines)},
    ]


def _json_candidates(text: str) -> Iterable[str]:
    stripped = text.strip()
    if stripped.startswith("```"):
        stripped = re.sub(r"^```(?:json)?\s*", "", stripped, flags=re.I)
        stripped = re.sub(r"\s*```$", "", stripped)
    yield stripped
    start, end = stripped.find("{"), stripped.rfind("}")
    if start >= 0 and end > start:
        yield stripped[start : end + 1]


def parse_model_answer(
    text: str, options: Sequence[str]
) -> tuple[int, float, str]:
    """从模型输出解析 (选项下标, 置信度, 理由)。解析不了则抛出 ValueError。"""
    if not options:
        raise ValueError("没有选项")
    obj: dict[str, Any] | None = None
    for candidate in _json_candidates(text):
        try:
            parsed = json.loads(candidate)
        except json.JSONDecodeError:
            continue
        if isinstance(parsed, dict):
            obj = parsed
            break

    raw_answer: Any = None
    confidence = 0.5
    reason = ""
    if obj is not None:
        raw_answer = obj.get("answer", obj.get("choice", obj.get("option")))
        confidence = as_float(obj.get("confidence"), 0.5)
        reason = str(obj.get("reason", ""))
    else:
        # JSON 解析失败时，尝试温和地提取 “answer”: “C” 或“答案：C”。
        match = re.search(r'"(?:answer|choice|option)"\s*:\s*"([^"]+)"', text, re.I)
        if match:
            raw_answer = match.group(1)
        if not raw_answer:
            match = re.search(r"(?:答案|answer|选)\s*[:：]?\s*([A-Ga-g])", text)
            if match:
                raw_answer = match.group(1)

    if raw_answer is None:
        raise ValueError("输出中没有找到 answer")

    idx: int | None = None
    if isinstance(raw_answer, int):
        if 0 <= raw_answer < len(options):
            idx = raw_answer
        elif 1 <= raw_answer <= len(options):
            idx = raw_answer - 1
    elif isinstance(raw_answer, str):
        answer_text = raw_answer.strip()
        if len(answer_text) == 1 and answer_text.upper() in CHOICE_LETTERS[: len(options)]:
            idx = CHOICE_LETTERS.index(answer_text.upper())
        else:
            # 先试 "C. xxx" / "C、xxx" 这种形式。
            match = re.match(r"^([A-Ga-g])(?:[\.、:：)）\s]|$)", answer_text)
            if match:
                candidate = match.group(1).upper()
                if candidate in CHOICE_LETTERS[: len(options)]:
                    idx = CHOICE_LETTERS.index(candidate)
            if idx is None:
                normalized = normalize_text(answer_text)
                for option_idx, option in enumerate(options):
                    if normalized == normalize_text(option):
                        idx = option_idx
                        break
    if idx is None or not (0 <= idx < len(options)):
        raise ValueError(f"无法将 answer={raw_answer!r} 对应到选项")

    confidence = max(0.0, min(1.0, confidence))
    return idx, confidence, reason


def choose_answer(
    llm: LLMClient,
    fallback_llm: LLMClient | None,
    question: str,
    options: Sequence[str],
    *,
    forbidden_indices: Sequence[int] = (),
    confidence_threshold: float = 0.72,
) -> tuple[int, float, str, str]:
    """返回 (选项下标, 置信度, 理由, 来源模型)。"""
    messages = build_messages(
        question, options, forbidden_indices=forbidden_indices
    )
    primary_text = ""
    primary_error: Exception | None = None
    for _attempt in range(2):
        try:
            primary_text = llm.chat(messages, temperature=0.2)
            primary_idx, primary_conf, primary_reason = parse_model_answer(
                primary_text, options
            )
            break
        except (LLMError, ValueError) as exc:
            primary_error = exc
            messages = messages + [
                {
                    "role": "user",
                    "content": "上次输出无法解析。请严格只输出 JSON："
                    '{"answer":"A","confidence":0.8,"reason":"..."}',
                }
            ]
    else:
        raise LLMError(f"主模型两次输出都无法解析: {primary_error}")

    if fallback_llm is None or primary_conf >= confidence_threshold:
        return primary_idx, primary_conf, primary_reason, llm.config.model

    try:
        fallback_text = fallback_llm.chat(
            build_messages(question, options, forbidden_indices=forbidden_indices),
            temperature=0.0,
        )
        fb_idx, fb_conf, fb_reason = parse_model_answer(fallback_text, options)
    except (LLMError, ValueError) as exc:
        eprint(f"[warn] 复核模型失败，采用主模型答案: {exc}")
        return primary_idx, primary_conf, primary_reason, llm.config.model

    if fb_idx == primary_idx:
        return (
            primary_idx,
            max(primary_conf, fb_conf, confidence_threshold),
            primary_reason or fb_reason,
            f"{llm.config.model}+{fallback_llm.config.model}",
        )
    if fb_conf > primary_conf:
        return fb_idx, fb_conf, fb_reason, fallback_llm.config.model
    return primary_idx, primary_conf, primary_reason, llm.config.model


# ---------------------------------------------------------------------------
# 验证码
# ---------------------------------------------------------------------------


def solve_image_captcha(
    client: BiliClient,
    *,
    vision_llm: LLMClient | None = None,
    auto_open: bool = True,
) -> tuple[str, str]:
    resp = client.captcha()
    if as_int(resp.get("code"), -1) != 0:
        raise BiliError(f"获取验证码失败: {resp}")
    data = resp.get("data") or {}
    kind = str(data.get("type") or "")
    url = str(data.get("url") or "")
    token = str(data.get("token") or "")
    if kind != "bilibili":
        raise BiliError(
            f"接口返回的验证码类型是 {kind!r}，当前脚本只处理图片验证码。"
            " 可改用浏览器方案完成极验后继续。"
        )
    if not url or not token:
        raise BiliError(f"验证码数据不完整: {resp}")

    download_file(url, CAPTCHA_PATH)
    print(f"验证码图片: {CAPTCHA_PATH}")
    if auto_open:
        open_local_file(CAPTCHA_PATH)

    if vision_llm is not None:
        try:
            mime = mimetypes.guess_type(CAPTCHA_PATH.name)[0] or "image/jpeg"
            encoded = base64.b64encode(CAPTCHA_PATH.read_bytes()).decode("ascii")
            text = vision_llm.chat(
                [
                    {
                        "role": "user",
                        "content": [
                            {
                                "type": "text",
                                "text": "识别图片中的验证码字符，只输出字符本身，不要解释。",
                            },
                            {
                                "type": "image_url",
                                "image_url": {"url": f"data:{mime};base64,{encoded}"},
                            },
                        ],
                    }
                ],
                temperature=0.0,
            )
            code = re.sub(r"\s+", "", text)
            if code:
                print(f"视觉模型识别结果: {code}")
                return code, token
        except Exception as exc:
            eprint(f"[warn] 视觉模型识别验证码失败，改为手动输入: {exc}")

    code = input("请输入图片验证码：").strip()
    if not code:
        raise BiliError("验证码为空")
    return code, token


# ---------------------------------------------------------------------------
# 业务动作
# ---------------------------------------------------------------------------


def print_json(data: Any) -> None:
    print(json.dumps(data, ensure_ascii=False, indent=2))


def require_ok(resp: Any, action: str) -> dict[str, Any]:
    if not isinstance(resp, dict):
        raise BiliError(f"{action} 返回异常: {resp!r}")
    code = as_int(resp.get("code"), -1)
    if code != 0:
        raise BiliError(
            f"{action} 失败: code={code} message={resp.get('message')!r}"
        )
    return resp


def show_entry(client: BiliClient) -> dict[str, Any]:
    resp = client.entry()
    if as_int(resp.get("code"), -1) == CODE_NOT_LOGIN:
        raise BiliError("登录态已失效，请重新运行 login。")
    data = require_ok(resp, "查询试炼状态").get("data") or {}
    return data


def select_categories(
    categories: Sequence[dict[str, Any]], wanted: Sequence[str]
) -> list[dict[str, Any]]:
    selected: list[dict[str, Any]] = []
    used: set[str] = set()
    for name in wanted:
        target = name.strip()
        if not target:
            continue
        match = next(
            (
                cat
                for cat in categories
                if str(cat.get("name", "")).strip() == target
            ),
            None,
        )
        if match is None:
            match = next(
                (
                    cat
                    for cat in categories
                    if target in str(cat.get("name", ""))
                    or str(cat.get("name", "")) in target
                ),
                None,
            )
        if match is None:
            available = "、".join(str(c.get("name", "")) for c in categories)
            raise BiliError(f"没有找到分区 {target!r}，可选: {available}")
        cat_id = str(match.get("id", ""))
        if cat_id not in used:
            used.add(cat_id)
            selected.append(match)
    if not selected:
        raise BiliError("至少需要选择一个分区")
    if len(selected) > 3:
        raise BiliError("最多只能选择三个分区")
    return selected


def start_challenge(
    client: BiliClient,
    wanted_categories: Sequence[str],
    *,
    vision_llm: LLMClient | None = None,
    auto_open: bool = True,
) -> None:
    resp = client.category()
    data = require_ok(resp, "获取分区列表").get("data") or {}
    categories = data.get("categories") or []
    if not categories:
        raise BiliError(f"分区列表为空: {resp}")
    print("可选分区：")
    for cat in categories:
        print(f"  {cat.get('id')}: {cat.get('name')}")
    selected = select_categories(categories, wanted_categories)
    ids = ",".join(str(cat.get("id")) for cat in selected)
    print("已选择：" + "、".join(str(cat.get("name")) for cat in selected))

    last_error = ""
    for attempt in range(1, 4):
        code, token = solve_image_captcha(
            client, vision_llm=vision_llm, auto_open=auto_open
        )
        resp = client.submit_captcha(code, token, ids)
        rcode = as_int(resp.get("code"), -1)
        if rcode == 0:
            print("验证码通过，开始答题。")
            return
        last_error = f"code={rcode} message={resp.get('message')!r}"
        if rcode == CODE_CAPTCHA_EXPIRED:
            print("验证码已过期，重新获取。")
        else:
            print(f"验证码未通过（{last_error}），重新获取。")
        if attempt == 3:
            break
        time.sleep(1)
    raise BiliError(f"验证码多次未通过: {last_error}")


def finish_and_print(client: BiliClient, resp: Any | None = None) -> dict[str, Any] | None:
    if resp is None:
        resp = client.result()
    if as_int(resp.get("code"), -1) != 0:
        print("获取最终成绩失败：")
        print_json(resp)
        return None
    data = resp.get("data") or {}
    write_private_json(RESULT_PATH, data)
    score = as_int(data.get("score"), 0)
    passed = bool(data.get("pass", data.get("passed", score >= 60)))
    print("\n========== 最终结果 ==========")
    print(f"分数: {score}/100")
    print(f"是否通过: {'通过' if passed else '未通过'}")
    scores = data.get("scores") or []
    if scores:
        print("分区得分：")
        for item in scores:
            if isinstance(item, dict):
                print(
                    f"  {item.get('category', '?')}: "
                    f"{item.get('score', 0)}/{item.get('total', 0)}"
                )
    print(f"结果已保存: {RESULT_PATH}")
    try:
        member = client.member_info()
        if as_int(member.get("code"), -1) == 0:
            info = member.get("data") or {}
            print(f"硬核会员状态: {bool(as_int(info.get('senior_member'), 0))}")
    except BiliError:
        pass
    return data


def answer_loop(
    client: BiliClient,
    cache: AnswerCache,
    llm: LLMClient,
    fallback_llm: LLMClient | None,
    *,
    min_delay: float = DEFAULT_MIN_DELAY,
    initial_score: int = 0,
    show_question: bool = False,
    confidence_threshold: float = DEFAULT_CONFIDENCE_THRESHOLD,
) -> dict[str, Any] | None:
    current_score = initial_score
    last_submit_at = 0.0
    question_errors = 0
    submit_errors = 0

    while True:
        qresp = client.question()
        qcode = as_int(qresp.get("code"), -1)

        if qcode == CODE_FINISHED:
            return finish_and_print(client)
        if qcode == CODE_ALREADY_ANSWERED:
            # 这题可能已经提交过，刷新一次通常就能拿到下一题。
            question_errors += 1
            if question_errors <= 3:
                time.sleep(1)
                continue
            raise BiliError(f"获取题目失败: {qresp}")
        if qcode == CODE_DAILY_LIMIT:
            raise BiliError(f"获取题目失败: {qresp}")

        if qcode != 0:
            data = qresp.get("data") or {}
            if as_int(data.get("stage"), 0) == 3:
                return finish_and_print(client)
            question_errors += 1
            if question_errors >= 3:
                raise BiliError(f"获取题目失败: {qresp}")
            if qcode == CODE_NOT_LOGIN:
                raise BiliError("登录态已失效，请重新运行 login。")
            print(f"获取题目异常（第 {question_errors} 次）：{qresp}")
            time.sleep(2)
            continue

        data = qresp.get("data") or {}
        question_errors = 0
        qid = data.get("id")
        qnum = as_int(data.get("question_num"), 0)
        question = str(data.get("question") or "")
        raw_answers = data.get("answers") or []
        options = [
            {
                "text": str(item.get("ans_text") or ""),
                "hash": str(item.get("ans_hash") or ""),
            }
            for item in raw_answers
            if isinstance(item, dict)
        ]
        if as_int(data.get("stage"), 0) == 3 or not question or not options:
            # 有些返回会在最后一题后直接给出 stage=3。
            if qnum >= 100 or as_int(data.get("stage"), 0) == 3:
                return finish_and_print(client)
            raise BiliError(f"题目数据异常: {qresp}")

        option_texts = [opt["text"] for opt in options]
        print(
            f"\n[{qnum:>3}/100] 当前分数 {current_score} | "
            f"{question if show_question else question[:42] + ('...' if len(question) > 42 else '')}"
        )

        cached_idx, wrong_indices = cache.lookup(question, option_texts)
        remaining = [
            idx for idx in range(len(options)) if idx not in set(wrong_indices)
        ]
        if cached_idx is not None:
            chosen_idx, confidence, reason, source = (
                cached_idx,
                1.0,
                "cache",
                "cache",
            )
        elif len(remaining) == 1:
            chosen_idx, confidence, reason, source = (
                remaining[0],
                0.8,
                "其余选项均已验证错误",
                "cache",
            )
        else:
            chosen_idx, confidence, reason, source = choose_answer(
                llm,
                fallback_llm,
                question,
                option_texts,
                forbidden_indices=wrong_indices,
                confidence_threshold=confidence_threshold,
            )

        letter = CHOICE_LETTERS[chosen_idx]
        print(
            f"  -> {letter}. {option_texts[chosen_idx][:60]} "
            f"(置信度 {confidence:.2f}, {source})"
        )
        if reason and source != "cache":
            print(f"     理由: {reason[:80]}")

        elapsed = time.monotonic() - last_submit_at
        if min_delay > 0 and elapsed < min_delay:
            time.sleep(min_delay - elapsed)

        try:
            sresp = client.submit_answer(
                qid,
                options[chosen_idx]["hash"],
                options[chosen_idx]["text"],
            )
        except BiliError as exc:
            # 提交请求可能已到服务端；重新取题后再决定，避免重复消费。
            eprint(f"[warn] 提交网络异常，刷新题目状态: {exc}")
            time.sleep(2)
            last_submit_at = time.monotonic()
            submit_errors += 1
            if submit_errors >= 3:
                raise
            continue

        last_submit_at = time.monotonic()
        scode = as_int(sresp.get("code"), -1)

        if scode == 0:
            submit_errors = 0
            new_score: int | None = None
            rresp: Any | None = None
            try:
                rresp = client.result()
                if as_int(rresp.get("code"), -1) == 0:
                    new_score = as_int((rresp.get("data") or {}).get("score"), current_score)
            except BiliError as exc:
                eprint(f"[warn] 查询当前分数失败: {exc}")

            if new_score is not None:
                correct = new_score > current_score
                cache.record(question, option_texts, chosen_idx, correct=correct)
                print(
                    f"  {'✓ 正确' if correct else '✗ 错误'} | "
                    f"分数 {current_score} -> {new_score}"
                )
                current_score = new_score
            else:
                print("  ? 已提交，但暂时无法确认对错（未写入缓存）")

            if qnum >= 100:
                if rresp is not None and as_int(rresp.get("code"), -1) == 0:
                    return finish_and_print(client, rresp)
                return finish_and_print(client)
            continue

        if scode == CODE_FINISHED:
            return finish_and_print(client)
        if scode == CODE_TOO_FAST:
            print("  答题过快，等待 6 秒后重新提交。")
            time.sleep(6)
            continue
        if scode == CODE_ALREADY_ANSWERED:
            print("  该题已提交过，刷新到下一题。")
            continue
        if scode == CODE_NOT_LOGIN:
            raise BiliError("登录态已失效，请重新运行 login。")
        if scode == CODE_DAILY_LIMIT:
            raise BiliError(f"今日挑战次数已用完: {sresp}")

        submit_errors += 1
        eprint(f"[warn] 提交失败: {sresp}")
        if submit_errors >= 3:
            raise BiliError(f"连续提交失败: {sresp}")
        time.sleep(2)


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def make_client(require_auth: bool = True) -> BiliClient:
    auth = load_auth()
    if require_auth and auth is None:
        raise BiliError("尚未登录，请先执行: python bili_hardcore.py login")
    return BiliClient(auth=auth)


def llm_client_from_settings(settings: dict[str, Any]) -> LLMClient:
    return LLMClient(
        LLMConfig(
            base_url=str(settings.get("base_url") or ""),
            api_key=str(settings.get("api_key") or ""),
            model=str(settings.get("model") or ""),
            timeout=as_int(settings.get("timeout"), 90),
        )
    )


def load_llm_clients(
    config: dict[str, Any] | None = None,
) -> tuple[LLMClient, LLMClient | None, LLMClient | None]:
    settings = effective_llm_settings(config)
    primary = llm_client_from_settings(settings["primary"])

    fallback: LLMClient | None = None
    if settings["fallback"].get("model"):
        fallback = llm_client_from_settings(settings["fallback"])

    vision: LLMClient | None = None
    if settings["vision"].get("model"):
        try:
            vision = llm_client_from_settings(settings["vision"])
        except LLMError as exc:
            eprint(f"[warn] 验证码视觉模型配置不完整，改为手动输入: {exc}")

    return primary, fallback, vision


def prompt_value(
    label: str,
    default: str = "",
    *,
    secret: bool = False,
    allow_clear: bool = False,
) -> str:
    if secret:
        hint = "（已保存，回车沿用）" if default else ""
        prompt = f"{label}{hint}: "
        value = getpass.getpass(prompt)
    else:
        prompt = f"{label} [{default}]: " if default else f"{label}: "
        value = input(prompt)
    value = value.strip()
    if allow_clear and value == "-":
        return ""
    if not value:
        return default
    return value


def yes_no(label: str, default: bool = True) -> bool:
    prompt = "[Y/n]" if default else "[y/N]"
    answer = input(f"{label} {prompt}: ").strip().lower()
    if not answer:
        return default
    return answer in {"y", "yes", "是", "1", "true"}


def test_llm_connection(client: LLMClient) -> str:
    reply = client.chat(
        [{"role": "user", "content": "请只回复 OK，不要输出其他内容。"}],
        temperature=0.0,
    )
    return reply.strip()[:80]


def run_setup_wizard(
    current: dict[str, Any] | None = None,
    *,
    test_connection: bool = True,
) -> dict[str, Any]:
    cfg = deep_merge(default_config(), current or {})
    llm = dict(cfg.get("llm") or {})
    captcha = dict(cfg.get("captcha") or {})
    quiz = dict(cfg.get("quiz") or {})

    print("\n========== B 站硬核会员答题工具：初始化 ==========")
    print("配置保存在本机；API Key 只会发送给你配置的 LLM 服务商地址。")
    print("常见 Base URL：DeepSeek https://api.deepseek.com/v1")
    print("              OpenAI   https://api.openai.com/v1")
    print("              硅基流动 https://api.siliconflow.cn/v1\n")

    base_url = prompt_value(
        "LLM API Base URL", str(llm.get("base_url") or DEFAULT_LLM_BASE_URL)
    )
    while is_placeholder(base_url) or not base_url.startswith(("http://", "https://")):
        print("Base URL 需要以 http:// 或 https:// 开头，且不能是占位符。")
        base_url = prompt_value(
            "LLM API Base URL", str(DEFAULT_LLM_BASE_URL)
        )
    model = prompt_value(
        "LLM 模型", str(llm.get("model") or DEFAULT_LLM_MODEL)
    )
    while is_placeholder(model):
        print("模型名不能为空或占位符。")
        model = prompt_value("LLM 模型", str(DEFAULT_LLM_MODEL))
    api_key = prompt_value(
        "LLM API Key（输入时不显示）", str(llm.get("api_key") or ""), secret=True
    )
    while is_placeholder(api_key):
        print("API Key 不能为空，也不能是 sk-... 之类的占位符。")
        api_key = prompt_value("LLM API Key（输入时不显示）", "", secret=True)

    fallback_model = prompt_value(
        "复核模型（可选，回车跳过，输入 - 清空）",
        str(llm.get("fallback_model") or ""),
        allow_clear=True,
    )
    fallback_base = str(llm.get("fallback_base_url") or "")
    fallback_key = str(llm.get("fallback_api_key") or "")
    if fallback_model:
        fallback_base = prompt_value(
            "复核模型 Base URL（回车沿用主模型）", fallback_base or base_url
        )
        if fallback_base.rstrip("/") == base_url.rstrip("/"):
            fallback_base = ""
            fallback_key = ""
        else:
            fallback_key = prompt_value(
                "复核模型 API Key（输入时不显示）",
                fallback_key,
                secret=True,
            )
            while not fallback_key:
                print("使用独立服务商时需要复核模型 API Key。")
                fallback_key = prompt_value(
                    "复核模型 API Key（输入时不显示）", "", secret=True
                )
    else:
        fallback_base = ""
        fallback_key = ""

    vision_model = prompt_value(
        "图片验证码视觉模型（可选，回车跳过，输入 - 清空）",
        str(captcha.get("vision_model") or ""),
        allow_clear=True,
    )
    vision_base = str(captcha.get("vision_base_url") or "")
    vision_key = str(captcha.get("vision_api_key") or "")
    if vision_model:
        vision_base = prompt_value(
            "视觉模型 Base URL（回车沿用主模型）", vision_base or base_url
        )
        if vision_base.rstrip("/") == base_url.rstrip("/"):
            vision_base = ""
            vision_key = ""
        else:
            vision_key = prompt_value(
                "视觉模型 API Key（输入时不显示）",
                vision_key,
                secret=True,
            )
            while not vision_key:
                print("使用独立服务商时需要视觉模型 API Key。")
                vision_key = prompt_value(
                    "视觉模型 API Key（输入时不显示）", "", secret=True
                )
    else:
        vision_base = ""
        vision_key = ""

    while True:
        categories = prompt_value(
            "答题分区（1-3 个，逗号分隔）",
            categories_to_string(quiz.get("categories")) or DEFAULT_CATEGORIES,
        )
        chosen_categories = [x.strip() for x in categories.split(",") if x.strip()]
        if 1 <= len(chosen_categories) <= 3:
            break
        print("请选择 1-3 个分区。")

    llm.update(
        {
            "base_url": base_url,
            "api_key": api_key,
            "model": model,
            "fallback_model": fallback_model,
            "fallback_base_url": fallback_base,
            "fallback_api_key": fallback_key,
        }
    )
    if "timeout" not in llm:
        llm["timeout"] = 90
    captcha.update(
        {
            "vision_model": vision_model,
            "vision_base_url": vision_base,
            "vision_api_key": vision_key,
        }
    )
    quiz.update(
        {
            "categories": categories,
            "min_delay": float(quiz.get("min_delay") or DEFAULT_MIN_DELAY),
            "confidence_threshold": float(
                quiz.get("confidence_threshold") or DEFAULT_CONFIDENCE_THRESHOLD
            ),
        }
    )
    cfg["llm"] = llm
    cfg["captcha"] = captcha
    cfg["quiz"] = quiz
    save_config(cfg)
    print(f"\n配置已保存: {CONFIG_PATH}")

    if test_connection:
        try:
            if yes_no("现在发送一条测试消息验证 LLM 连接？", True):
                client = LLMClient(
                    LLMConfig(
                        base_url=base_url,
                        api_key=api_key,
                        model=model,
                        timeout=as_int(llm.get("timeout"), 90),
                    )
                )
                reply = test_llm_connection(client)
                print(f"连接成功，模型返回: {reply}")
        except LLMError as exc:
            print(f"连接测试失败: {exc}")
            print("配置已保存；修正后重新运行 setup 即可。")
    return cfg


def ensure_llm_config(
    config: dict[str, Any] | None = None, *, interactive: bool = True
) -> dict[str, Any]:
    cfg = config if config is not None else load_config()
    if llm_is_configured(cfg):
        return cfg
    if not interactive or not sys.stdin.isatty():
        raise LLMError(
            "尚未配置 LLM。请运行 `bili-hardcore setup`，"
            "或设置 LLM_BASE_URL / LLM_API_KEY / LLM_MODEL。"
        )
    print("尚未配置 LLM，进入初始化向导。")
    return run_setup_wizard(cfg, test_connection=False)


def cmd_login(args: argparse.Namespace) -> int:
    client = BiliClient(auth=None)
    client.qr_login(open_qr=not args.no_open)
    return 0


def cmd_setup(args: argparse.Namespace) -> int:
    run_setup_wizard(load_config(), test_connection=not args.no_test)
    return 0


def print_config_summary(config: dict[str, Any]) -> None:
    settings = effective_llm_settings(config)
    primary = settings["primary"]
    fallback = settings["fallback"]
    vision = settings["vision"]
    print(
        "LLM: "
        f"model={primary.get('model') or '未配置'} | "
        f"base_url={primary.get('base_url') or '未配置'} | "
        f"key={mask_secret(str(primary.get('api_key') or ''))}"
    )
    if fallback.get("model"):
        print(
            "复核模型: "
            f"model={fallback.get('model')} | "
            f"base_url={fallback.get('base_url') or '未配置'} | "
            f"key={mask_secret(str(fallback.get('api_key') or ''))}"
        )
    if vision.get("model"):
        print(
            "验证码视觉模型: "
            f"model={vision.get('model')} | "
            f"base_url={vision.get('base_url') or '未配置'} | "
            f"key={mask_secret(str(vision.get('api_key') or ''))}"
        )
    print(f"默认答题分区: {','.join(configured_categories(config))}")
    print(f"配置文件: {CONFIG_PATH}")


def cmd_status(args: argparse.Namespace) -> int:
    client = make_client(require_auth=True)
    info = client.account_info()
    if as_int(info.get("code"), -1) == 0:
        d = info.get("data") or {}
        print(
            f"账号: {d.get('name', '?')} "
            f"(mid={d.get('mid', '?')}, level={d.get('level', '?')})"
        )
    else:
        print(f"账号信息: {info.get('message')}")

    entry = client.entry()
    if as_int(entry.get("code"), -1) == 0:
        d = entry.get("data") or {}
        print(
            f"试炼: eligible={d.get('eligible')} stage={d.get('stage')} "
            f"剩余次数={d.get('chance', d.get('remaining', '?'))}"
        )
        if d.get("text"):
            print(f"提示: {d.get('text')}")
    else:
        print(f"试炼状态: {entry}")

    member = client.member_info()
    if as_int(member.get("code"), -1) == 0:
        d = member.get("data") or {}
        print(f"硬核会员: {bool(as_int(d.get('senior_member'), 0))}")
    else:
        print(f"硬核会员状态: {member}")

    total, known = AnswerCache().stats()
    print(f"本地缓存: {known}/{total} 题已确认正确答案")
    print()
    print_config_summary(load_config())
    return 0


def cmd_check(args: argparse.Namespace) -> int:
    """只做只读检查：登录、阶段、分区、LLM 配置，不开始答题。"""
    client = make_client(require_auth=False)
    no_open = bool(getattr(args, "no_open", False))
    if load_auth() is None:
        print("未找到登录态，先完成扫码登录。")
        client.qr_login(open_qr=not no_open)

    entry = entry_with_relogin(client, auto_open=not no_open)
    print("试炼状态：")
    print_json(entry)

    config = load_config()
    print()
    print_config_summary(config)

    if getattr(args, "test_llm", False):
        if not llm_is_configured(config):
            print("LLM 尚未配置，跳过连接测试。")
        else:
            try:
                primary = load_llm_clients(config)[0]
                reply = test_llm_connection(primary)
                print(f"LLM 连接成功，返回: {reply}")
            except LLMError as exc:
                print(f"LLM 连接测试失败: {exc}")

    if not entry.get("eligible"):
        print("当前账号不满足试炼条件，check 到此结束。")
        return 0

    stage = as_int(entry.get("stage"), 0)
    if stage >= 3:
        print("当前已经通过/已有结果。")
        finish_and_print(client)
        return 0

    if stage in (0, 1):
        categories_resp = client.category()
        if as_int(categories_resp.get("code"), -1) != 0:
            raise BiliError(f"获取分区失败: {categories_resp}")
        categories = (categories_resp.get("data") or {}).get("categories") or []
        print("\n可选分区：")
        for cat in categories:
            print(f"  {cat.get('id')}: {cat.get('name')}")
        selected = select_categories(categories, configured_categories(config))
        print(
            "按当前配置将自动选择："
            + "、".join(str(cat.get("name")) for cat in selected)
        )
    else:
        rresp = client.result()
        if as_int(rresp.get("code"), -1) == 0:
            print(f"\n进行中的当前分数: {(rresp.get('data') or {}).get('score', '?')}")

    print("\n检查完成：没有调用 captcha/submit 或 answer/submit，未开始新的答题。")
    return 0


def cmd_result(args: argparse.Namespace) -> int:
    client = make_client(require_auth=True)
    finish_and_print(client)
    return 0


def entry_with_relogin(
    client: BiliClient, *, auto_open: bool = True
) -> dict[str, Any]:
    try:
        return show_entry(client)
    except BiliError as exc:
        if "登录态已失效" not in str(exc):
            raise
        print("登录态已失效，重新扫码。")
        client.qr_login(open_qr=auto_open)
        return show_entry(client)


def cmd_run(args: argparse.Namespace) -> int:
    client = make_client(require_auth=False)
    no_open = bool(getattr(args, "no_open", False))
    if load_auth() is None:
        print("未找到登录态，先完成扫码登录。")
        client.qr_login(open_qr=not no_open)

    entry = entry_with_relogin(client, auto_open=not no_open)
    if not entry.get("eligible"):
        print("当前账号不能参加试炼：")
        print_json(entry)
        return 2
    stage = as_int(entry.get("stage"), 0)
    print(
        f"当前阶段 stage={stage}, "
        f"剩余次数={entry.get('chance', entry.get('remaining', '?'))}"
    )
    if stage >= 3:
        print("当前已经是通关/结果状态。")
        finish_and_print(client)
        return 0

    config = ensure_llm_config(load_config(), interactive=True)
    primary, fallback, vision = load_llm_clients(config)

    requested = getattr(args, "categories", None)
    if requested:
        wanted = [x.strip() for x in str(requested).split(",") if x.strip()]
    else:
        wanted = configured_categories(config)

    use_vision = vision
    if getattr(args, "manual_captcha", False):
        use_vision = None

    if stage in (0, 1) and not getattr(args, "yes", False):
        remaining = entry.get("chance", entry.get("remaining", "?"))
        print("\n注意：继续会开始/恢复一轮答题。")
        print(
            f"当前页面显示剩余次数: {remaining}；每日通常 3 次机会，"
            "完成整轮或手动结束会占用次数；单次限时 120 分钟，答对 60 题通过。"
        )
        if not yes_no("确认开始答题？", False):
            print("已取消，未开始答题。")
            return 0

    if stage in (0, 1):
        start_challenge(
            client,
            wanted or DEFAULT_CATEGORIES.split(","),
            vision_llm=use_vision,
            auto_open=not no_open,
        )
        initial_score = 0
    else:
        print("检测到进行中的挑战，继续作答。")
        rresp = client.result()
        initial_score = (
            as_int((rresp.get("data") or {}).get("score"), 0)
            if as_int(rresp.get("code"), -1) == 0
            else 0
        )
        print(f"已恢复当前分数: {initial_score}")

    cache = AnswerCache()
    total, known = cache.stats()
    print(f"本地缓存: {known}/{total} 题已确认正确答案")

    quiz_cfg = config.get("quiz") or {}
    cli_delay = getattr(args, "min_delay", None)
    env_delay = os.environ.get("BILI_HARDCORE_MIN_DELAY", "").strip()
    if cli_delay is not None:
        min_delay = float(cli_delay)
    elif env_delay:
        min_delay = as_float(env_delay, DEFAULT_MIN_DELAY)
    else:
        min_delay = as_float(quiz_cfg.get("min_delay"), DEFAULT_MIN_DELAY)

    env_threshold = os.environ.get("BILI_HARDCORE_CONFIDENCE_THRESHOLD", "").strip()
    if env_threshold:
        confidence_threshold = as_float(
            env_threshold, DEFAULT_CONFIDENCE_THRESHOLD
        )
    else:
        confidence_threshold = as_float(
            quiz_cfg.get("confidence_threshold"), DEFAULT_CONFIDENCE_THRESHOLD
        )

    final = answer_loop(
        client,
        cache,
        primary,
        fallback,
        min_delay=max(0.0, min_delay),
        initial_score=initial_score,
        show_question=bool(getattr(args, "show_question", False)),
        confidence_threshold=confidence_threshold,
    )
    return 0 if final is not None else 3


def cmd_cache(args: argparse.Namespace) -> int:
    cache = AnswerCache()
    total, known = cache.stats()
    print(f"缓存文件: {cache.path}")
    print(f"题目总数: {total}, 已确认正确答案: {known}")
    return 0


def cmd_selftest(args: argparse.Namespace) -> int:
    """离线自检：依赖、二维码生成、配置读取。"""
    print(f"bili-hardcore {__version__}")
    print(f"Python {sys.version.split()[0]}")
    print(f"配置目录: {CONFIG_DIR}")
    config = load_config()
    print_config_summary(config)
    try:
        import qrcode  # type: ignore
        from PIL import Image  # type: ignore  # noqa: F401
    except Exception as exc:
        raise BiliError(
            "qrcode / Pillow 依赖不可用，请执行 pip install -r requirements.txt"
        ) from exc

    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "selftest.png"
        qr = qrcode.QRCode(border=2, box_size=4)
        qr.add_data("https://example.com/bili-hardcore-selftest")
        qr.make(fit=True)
        qr.make_image(fill_color="black", back_color="white").save(str(path))
        if not path.exists() or path.stat().st_size < 100:
            raise BiliError("二维码生成自检失败")

    total, known = AnswerCache().stats()
    print(f"qrcode: {getattr(qrcode, '__version__', 'ok')}, Pillow: ok")
    print(f"缓存: {known}/{total} 题已有正确答案")
    print("离线自检通过；未访问 B 站账号，也未调用 LLM。")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="bili-hardcore",
        description="B 站硬核会员自动答题工具（客户端接口 + LLM + 同题缓存）",
    )
    parser.add_argument(
        "--version", action="version", version=f"%(prog)s {__version__}"
    )
    sub = parser.add_subparsers(dest="command")

    p_setup = sub.add_parser("setup", help="交互式配置 LLM、分区和验证码模型")
    p_setup.add_argument("--no-test", action="store_true", help="保存后不测试 LLM 连接")
    p_setup.set_defaults(func=cmd_setup)

    p_login = sub.add_parser("login", help="扫码登录并保存 access_token")
    p_login.add_argument("--no-open", action="store_true", help="不要自动打开二维码图片")
    p_login.set_defaults(func=cmd_login)

    p_run = sub.add_parser("run", help="开始/继续答题")
    p_run.add_argument(
        "--categories",
        default=None,
        help=f"用逗号分隔，最多 3 个分区（默认读取配置: {DEFAULT_CATEGORIES}）",
    )
    p_run.add_argument(
        "--min-delay",
        type=float,
        default=None,
        help=f"两次提交之间的最小间隔秒数（默认读取配置: {DEFAULT_MIN_DELAY}）",
    )
    p_run.add_argument(
        "--auto-captcha",
        action="store_true",
        help="兼容旧参数；配置了视觉模型时会自动识别图片验证码",
    )
    p_run.add_argument(
        "--manual-captcha",
        action="store_true",
        help="即使配置了视觉模型也手动输入验证码",
    )
    p_run.add_argument(
        "--show-question",
        action="store_true",
        help="完整打印题目（默认只打印前 42 个字）",
    )
    p_run.add_argument(
        "--yes",
        action="store_true",
        help="跳过开始前的确认（确认会消耗 1 次当日机会）",
    )
    p_run.add_argument("--no-open", action="store_true", help="不要自动打开图片")
    p_run.set_defaults(func=cmd_run)

    p_check = sub.add_parser(
        "check", help="只读检查：登录、阶段、分区、LLM 配置；不开始答题"
    )
    p_check.add_argument(
        "--test-llm", action="store_true", help="额外发一条测试消息验证 LLM 连接"
    )
    p_check.add_argument("--no-open", action="store_true", help="不要自动打开二维码图片")
    p_check.set_defaults(func=cmd_check)

    p_selftest = sub.add_parser("selftest", help="离线自检：依赖、二维码、配置读取")
    p_selftest.set_defaults(func=cmd_selftest)

    p_status = sub.add_parser("status", help="查看账号、试炼状态、配置和缓存")
    p_status.set_defaults(func=cmd_status)

    p_result = sub.add_parser("result", help="打印最近一次最终成绩")
    p_result.set_defaults(func=cmd_result)

    p_cache = sub.add_parser("cache", help="查看本地答案缓存")
    p_cache.set_defaults(func=cmd_cache)

    return parser


def default_run_args() -> argparse.Namespace:
    return argparse.Namespace(
        command="run",
        categories=None,
        min_delay=None,
        auto_captcha=False,
        manual_captcha=False,
        show_question=False,
        yes=False,
        no_open=False,
        func=cmd_run,
    )


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if getattr(args, "command", None) is None:
        args = default_run_args()
    try:
        return int(args.func(args))
    except BiliError as exc:
        eprint(f"[BiliError] {exc}")
        return 2
    except LLMError as exc:
        eprint(f"[LLMError] {exc}")
        return 2
    except EOFError:
        eprint("\n输入结束，已取消。")
        return 130
    except KeyboardInterrupt:
        eprint(
            "\n已中断。挑战进度保存在 B 站侧，可重新运行 bili-hardcore 继续。"
        )
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
