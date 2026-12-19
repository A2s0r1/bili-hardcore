#!/usr/bin/env python3
"""Agent-facing Bilibili hardcore quiz CLI.

This script deliberately does not call any LLM API. The hosting agent is the
answerer. Each subcommand prints one JSON object so an agent can drive the quiz
one question at a time:

  login-start -> login-poll -> begin -> captcha-submit -> next -> answer -> ...

The CLI handles Bilibili request signing, the login QR, captcha image download,
question state, answer submission, score tracking, and a local answer cache.
"""

from __future__ import annotations

import argparse
import hashlib
import hmac
import io
import json
import os
import re
import struct
import sys
import tempfile
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
import zlib
from pathlib import Path
from typing import Any, Iterable, Sequence

try:
    import qrcode  # type: ignore
except Exception:  # pragma: no cover - exercised only when qrcode is absent
    qrcode = None

__version__ = "0.2.0"

# ---------------------------------------------------------------------------
# Constants and state paths
# ---------------------------------------------------------------------------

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
TICKET_PATH = CONFIG_DIR / "ticket.json"
LOGIN_STATE_PATH = CONFIG_DIR / "login_state.json"
CHALLENGE_PATH = CONFIG_DIR / "challenge.json"
PENDING_PATH = CONFIG_DIR / "pending_question.json"
QUIZ_STATE_PATH = CONFIG_DIR / "quiz_state.json"
CACHE_PATH = CONFIG_DIR / "cache.json"
LOGIN_QR_PATH = CONFIG_DIR / "login_qr.png"
CAPTCHA_PATH = CONFIG_DIR / "captcha.jpg"

DEFAULT_CATEGORIES = "知识,文史"
DEFAULT_MIN_DELAY = 5.0
TOTAL_QUESTIONS = 100
QUIZ_DURATION_SECONDS = 7200
CHOICE_LETTERS = "ABCDEFG"

CODE_OK = 0
CODE_NOT_LOGIN = -101
CODE_DAILY_LIMIT = 41099
CODE_CAPTCHA_EXPIRED = 41100
CODE_ALREADY_ANSWERED = 41103
CODE_TOO_FAST = 41104
CODE_FINISHED = 41105

LOGIN_WAIT_SCAN = 86101
LOGIN_WAIT_CONFIRM = 86090
LOGIN_NOT_CONFIRMED = 86039
LOGIN_EXPIRED = 86038
LOGIN_PENDING_CODES = {LOGIN_WAIT_SCAN, LOGIN_WAIT_CONFIRM, LOGIN_NOT_CONFIRMED}

CHALLENGE_TTL_SECONDS = 240


class CliError(RuntimeError):
    """Expected domain or transport error."""

    def __init__(self, code: str, message: str, **extra: Any):
        super().__init__(message)
        self.code = code
        self.message = message
        self.extra = extra

    def payload(self) -> dict[str, Any]:
        return {"ok": False, "error": self.code, "message": self.message, **self.extra}


# ---------------------------------------------------------------------------
# Small utilities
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
    text = unicodedata.normalize("NFKC", str(text or ""))
    return re.sub(r"\s+", " ", text).strip().lower()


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


def load_json(path: Path, default: Any = None) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return default


def delete_state(path: Path) -> None:
    try:
        path.unlink()
    except FileNotFoundError:
        pass
    except OSError:
        pass


def print_json(data: Any) -> None:
    print(json.dumps(data, ensure_ascii=False))


# ---------------------------------------------------------------------------
# Request signing and Bilibili client
# ---------------------------------------------------------------------------


def quote_value(value: Any) -> str:
    return urllib.parse.quote(str(value), safe="")


def encode_pairs(params: Sequence[tuple[str, Any]]) -> str:
    return "&".join(f"{quote_value(k)}={quote_value(v)}" for k, v in params)


def app_sign(
    params: Sequence[tuple[str, Any]], ts: int | None = None
) -> list[tuple[str, str]]:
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
    if body is not None:
        data: bytes | None = body
    elif form is not None:
        data = form.encode("utf-8")
    else:
        data = None
    req = urllib.request.Request(url, data=data, headers=headers or {}, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="replace")[:500]
        raise CliError("http_error", f"HTTP {exc.code}: {detail}") from exc
    except urllib.error.URLError as exc:
        raise CliError("network_error", f"网络请求失败: {exc}") from exc
    try:
        return json.loads(raw)
    except json.JSONDecodeError as exc:
        raise CliError("invalid_json", f"接口返回不是 JSON: {raw[:300]}") from exc


def download_file(url: str, path: Path, timeout: int = 20) -> None:
    req = urllib.request.Request(
        url,
        headers={"User-Agent": BROWSER_UA, "Referer": "https://www.bilibili.com/"},
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            data = resp.read()
    except urllib.error.HTTPError as exc:
        raise CliError("download_failed", f"下载图片失败 HTTP {exc.code}") from exc
    except urllib.error.URLError as exc:
        raise CliError("download_failed", f"下载图片失败: {exc}") from exc
    ensure_config_dir()
    path.write_bytes(data)


def load_auth() -> dict[str, Any] | None:
    data = load_json(AUTH_PATH, None)
    if isinstance(data, dict) and data.get("access_token"):
        return data
    return None


def save_auth(auth: dict[str, Any]) -> None:
    clean = {k: v for k, v in auth.items() if k not in {"_ticket", "ticket"}}
    clean["saved_at"] = int(time.time())
    write_private_json(AUTH_PATH, clean)


def auth_headers(
    auth: dict[str, Any] | None, ticket: str | None, *, browser_ua: bool = False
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
    if ticket:
        headers["x-bili-ticket"] = ticket
    if auth:
        if auth.get("mid"):
            headers["x-bili-mid"] = str(auth["mid"])
        if auth.get("cookie"):
            headers["cookie"] = str(auth["cookie"])
    return headers


class BiliClient:
    def __init__(self, auth: dict[str, Any] | None = None, timeout: int = 30):
        self.auth: dict[str, Any] = dict(auth or {})
        self.timeout = timeout
        self._ticket: str | None = None

    # -- ticket -----------------------------------------------------------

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
        data = (resp or {}).get("data") or {}
        ticket = data.get("ticket")
        if not ticket:
            raise CliError("ticket_failed", f"获取 x-bili-ticket 失败: {resp}")
        ttl = as_int(data.get("ttl"), 259200)
        now = int(time.time())
        write_private_json(
            TICKET_PATH,
            {
                "ticket": str(ticket),
                "issued_at": now,
                "expires_at": now + ttl,
            },
        )
        return str(ticket)

    def get_ticket(self) -> str:
        if self._ticket:
            return self._ticket
        saved = load_json(TICKET_PATH, {})
        if isinstance(saved, dict):
            ticket = str(saved.get("ticket") or "")
            expires_at = as_int(saved.get("expires_at"), 0)
            if ticket and expires_at > time.time() + 300:
                self._ticket = ticket
                return ticket
        self._ticket = self.fetch_ticket()
        return self._ticket

    def invalidate_ticket(self) -> None:
        self._ticket = None
        delete_state(TICKET_PATH)

    # -- signed requests --------------------------------------------------

    def _signed(
        self,
        method: str,
        url: str,
        params: Sequence[tuple[str, Any]],
        *,
        auth: dict[str, Any] | None = None,
    ) -> Any:
        use_auth = self.auth if auth is None else auth
        use_ticket = self.get_ticket()
        signed = app_sign(params)
        headers = auth_headers(use_auth, use_ticket)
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
        self,
        url: str,
        params: Sequence[tuple[str, Any]],
        *,
        auth: dict[str, Any] | None = None,
    ) -> Any:
        return self._signed("GET", url, params, auth=auth)

    def signed_post(
        self,
        url: str,
        params: Sequence[tuple[str, Any]],
        *,
        auth: dict[str, Any] | None = None,
    ) -> Any:
        return self._signed("POST", url, params, auth=auth)

    # -- login ------------------------------------------------------------

    def qr_auth_code(self) -> Any:
        return self.signed_post(
            f"{PASSPORT_API}/x/passport-tv-login/qrcode/auth_code",
            [("local_id", "0")],
        )

    def qr_poll(self, auth_code: str) -> Any:
        return self.signed_post(
            f"{PASSPORT_API}/x/passport-tv-login/qrcode/poll",
            [("auth_code", auth_code), ("local_id", "0")],
        )

    # -- quiz API ---------------------------------------------------------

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
        return self.signed_get(f"{BASE_API}/x/senior/v1/entry", self.common_params())

    def category(self) -> Any:
        return self.signed_get(f"{BASE_API}/x/senior/v1/category", self.common_params())

    def captcha(self) -> Any:
        return self.signed_get(f"{BASE_API}/x/senior/v1/captcha", self.common_params())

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
        return self.signed_post(f"{BASE_API}/x/senior/v1/captcha/submit", params)

    def question(self) -> Any:
        return self.signed_get(f"{BASE_API}/x/senior/v1/question", self.common_params())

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
# Local configuration, cache, and state
# ---------------------------------------------------------------------------


def local_settings() -> tuple[list[str], float]:
    raw = load_json(CONFIG_PATH, {})
    categories = DEFAULT_CATEGORIES
    min_delay = DEFAULT_MIN_DELAY
    if isinstance(raw, dict):
        quiz = raw.get("quiz")
        if isinstance(quiz, dict):
            value = quiz.get("categories")
            if isinstance(value, list):
                categories = ",".join(str(v) for v in value if str(v).strip())
            elif isinstance(value, str) and value.strip():
                categories = value.strip()
            min_delay = as_float(quiz.get("min_delay"), min_delay)
    env_delay = os.environ.get("BILI_HARDCORE_MIN_DELAY", "").strip()
    if env_delay:
        min_delay = as_float(env_delay, min_delay)
    wanted = [item.strip() for item in categories.split(",") if item.strip()]
    return wanted or DEFAULT_CATEGORIES.split(","), max(0.0, min_delay)


def cache_key(question: str, options: Sequence[str]) -> str:
    normalized = normalize_text(question) + "\n" + "\n".join(
        sorted(normalize_text(option) for option in options)
    )
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()


class AnswerCache:
    def __init__(self, path: Path | None = None):
        self.path = Path(path) if path is not None else CACHE_PATH
        loaded = load_json(self.path, {})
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
            entry = {"question": question[:200], "wrong": []}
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
        write_private_json(self.path, self.data)

    def stats(self) -> tuple[int, int]:
        total = len(self.data)
        known = sum(1 for entry in self.data.values() if entry.get("correct"))
        return total, known


# ---------------------------------------------------------------------------
# QR rendering
# ---------------------------------------------------------------------------


def _png_chunk(tag: bytes, data: bytes) -> bytes:
    return (
        struct.pack(">I", len(data))
        + tag
        + data
        + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF)
    )


def write_qr_png(matrix: Sequence[Sequence[bool]], path: Path, scale: int = 8) -> None:
    """Write a black/white grayscale PNG without Pillow."""
    size = len(matrix) * scale
    raw = bytearray()
    for row in matrix:
        line = bytearray([0])  # PNG filter type 0
        for dark in row:
            line.extend(b"\x00" * scale if dark else b"\xff" * scale)
        raw.extend(line * scale)
    png = (
        b"\x89PNG\r\n\x1a\n"
        + _png_chunk(b"IHDR", struct.pack(">IIBBBBB", size, size, 8, 0, 0, 0, 0))
        + _png_chunk(b"IDAT", zlib.compress(bytes(raw), 9))
        + _png_chunk(b"IEND", b"")
    )
    ensure_config_dir()
    path.write_bytes(png)


def make_qr_matrix(text: str) -> list[list[bool]]:
    if qrcode is None:
        raise CliError(
            "qrcode_missing",
            "缺少 qrcode 依赖。请执行: python3 -m pip install 'qrcode>=7.4'",
        )
    qr = qrcode.QRCode(
        error_correction=qrcode.constants.ERROR_CORRECT_M,
        border=4,
        box_size=1,
    )
    qr.add_data(text)
    qr.make(fit=True)
    return [[bool(cell) for cell in row] for row in qr.get_matrix()]


def make_qr_ascii(text: str, *, invert: bool) -> str:
    if qrcode is None:
        raise CliError(
            "qrcode_missing",
            "缺少 qrcode 依赖。请执行: python3 -m pip install 'qrcode>=7.4'",
        )
    qr = qrcode.QRCode(border=2, box_size=1)
    qr.add_data(text)
    qr.make(fit=True)
    buf = io.StringIO()
    qr.print_ascii(out=buf, tty=False, invert=invert)
    return buf.getvalue()


def build_qr_assets(text: str) -> dict[str, Any]:
    matrix = make_qr_matrix(text)
    write_qr_png(matrix, LOGIN_QR_PATH)
    return {
        "qr_png": str(LOGIN_QR_PATH),
        "qr_ascii_dark_bg": make_qr_ascii(text, invert=True),
        "qr_ascii_light_bg": make_qr_ascii(text, invert=False),
    }


# ---------------------------------------------------------------------------
# Shared response helpers
# ---------------------------------------------------------------------------


def auth_required() -> dict[str, Any]:
    return {
        "ok": False,
        "status": "auth_required",
        "message": "尚未登录或登录态失效。先调用 login-start 并让用户扫码。",
        "next": "login-start",
    }


def check_auth_response(resp: Any, action: str) -> None:
    if isinstance(resp, dict) and as_int(resp.get("code"), 0) == CODE_NOT_LOGIN:
        raise CliError("auth_expired", f"{action}: 账号未登录或登录态已失效")


def finish_payload(client: BiliClient) -> dict[str, Any]:
    resp = client.result()
    if as_int(resp.get("code"), -1) != 0:
        return {
            "ok": False,
            "status": "result_error",
            "error_code": as_int(resp.get("code"), -1),
            "message": resp.get("message"),
            "raw": resp,
        }
    data = resp.get("data") or {}
    score = as_int(data.get("score"), 0)
    passed = bool(data.get("pass", data.get("passed", score >= 60)))
    return {
        "ok": True,
        "status": "finished",
        "score": score,
        "total": TOTAL_QUESTIONS,
        "passed": passed,
        "result": data,
    }


def select_categories(
    categories: Sequence[dict[str, Any]], wanted: Sequence[str]
) -> list[dict[str, Any]]:
    selected: list[dict[str, Any]] = []
    used: set[str] = set()
    for name in wanted:
        target = str(name).strip()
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
            raise CliError(
                "unknown_category",
                f"没有找到分区 {target!r}，可选: {available}",
            )
        cat_id = str(match.get("id", ""))
        if cat_id not in used:
            used.add(cat_id)
            selected.append(match)
    if not selected:
        raise CliError("no_category", "至少需要选择一个分区")
    if len(selected) > 3:
        raise CliError("too_many_categories", "最多只能选择三个分区")
    return selected


def question_payload(
    pending: dict[str, Any], *, from_state: bool = False
) -> dict[str, Any]:
    raw_answers = pending.get("answers") or []
    options = [
        {
            "label": CHOICE_LETTERS[idx],
            "text": str(item.get("text") or ""),
        }
        for idx, item in enumerate(raw_answers)
        if isinstance(item, dict)
    ]
    option_texts = [opt["text"] for opt in options]
    cached_idx, wrong_indices = AnswerCache().lookup(
        str(pending.get("question") or ""), option_texts
    )
    remaining_seconds: int | None = None
    start_time = as_int(pending.get("start_time"), 0)
    if start_time > 0:
        remaining_seconds = max(
            0, start_time + QUIZ_DURATION_SECONDS - int(time.time())
        )
    payload: dict[str, Any] = {
        "ok": True,
        "status": "question",
        "question_num": as_int(pending.get("question_num"), 0),
        "total": TOTAL_QUESTIONS,
        "question": pending.get("question", ""),
        "options": options,
        "cached_choice": CHOICE_LETTERS[cached_idx] if cached_idx is not None else None,
        "known_wrong_choices": [CHOICE_LETTERS[idx] for idx in wrong_indices],
        "score": as_int(pending.get("score_before"), 0),
        "remaining_seconds": remaining_seconds,
        "from_state": from_state,
        "next": "自己选择答案后调用 answer --choice <A-G>",
    }
    return payload


# ---------------------------------------------------------------------------
# State helpers for quiz and challenge
# ---------------------------------------------------------------------------


def auth_client() -> BiliClient:
    auth = load_auth()
    if not auth:
        raise CliError("auth_required", "尚未登录。先调用 login-start。")
    return BiliClient(auth=auth)


def current_score(client: BiliClient, start_time: int | None = None) -> int:
    state = load_json(QUIZ_STATE_PATH, {})
    if (
        isinstance(state, dict)
        and isinstance(state.get("score"), int)
        and (start_time is None or state.get("start_time") == start_time)
    ):
        return int(state["score"])
    resp = client.result()
    score = 0
    if as_int(resp.get("code"), -1) == 0:
        score = as_int((resp.get("data") or {}).get("score"), 0)
    elif as_int(resp.get("code"), 0) == CODE_NOT_LOGIN:
        raise CliError("auth_expired", "账号未登录或登录态已失效")
    save_quiz_state(
        score=score,
        last_submit_at=0,
        keep_last=False,
        start_time=start_time,
    )
    return score


def save_quiz_state(
    *,
    score: int,
    last_submit_at: Any = None,
    keep_last: bool = True,
    start_time: int | None = None,
) -> None:
    state = load_json(QUIZ_STATE_PATH, {})
    if not isinstance(state, dict):
        state = {}
    state["score"] = score
    if start_time is not None:
        state["start_time"] = start_time
    if not keep_last:
        state["last_submit_at"] = last_submit_at if last_submit_at is not None else 0
    elif last_submit_at is not None:
        state["last_submit_at"] = last_submit_at
    state["updated_at"] = int(time.time())
    write_private_json(QUIZ_STATE_PATH, state)


def challenge_payload(
    state: dict[str, Any], *, resumed: bool = False
) -> dict[str, Any]:
    image = str(state.get("captcha_image") or "")
    return {
        "ok": True,
        "status": "captcha",
        "captcha_type": "bilibili",
        "captcha_image": image,
        "categories": state.get("categories") or [],
        "attempts": as_int(state.get("attempts"), 0),
        "resumed": resumed,
        "next": "先尝试识别 captcha_image；识别不了再让用户看图片。拿到字符后调用 captcha-submit --code <code>。",
    }


def refresh_challenge_captcha(
    client: BiliClient, state: dict[str, Any]
) -> bool:
    resp = client.captcha()
    if as_int(resp.get("code"), -1) != 0:
        return False
    data = resp.get("data") or {}
    if str(data.get("type") or "") != "bilibili":
        return False
    url = str(data.get("url") or "")
    token = str(data.get("token") or "")
    if not url or not token:
        return False
    try:
        download_file(url, CAPTCHA_PATH)
    except CliError:
        return False
    state["captcha_token"] = token
    state["captcha_image"] = str(CAPTCHA_PATH)
    state["created_at"] = int(time.time())
    write_private_json(CHALLENGE_PATH, state)
    return True


def fetch_question_into_state(
    client: BiliClient, *, refresh: bool = False
) -> dict[str, Any]:
    pending = load_json(PENDING_PATH, None)
    if isinstance(pending, dict) and not refresh:
        payload = question_payload(pending, from_state=True)
        return payload

    delete_state(PENDING_PATH)
    resp = client.question()
    code = as_int(resp.get("code"), -1)
    if code == CODE_FINISHED:
        return finish_payload(client)
    if code == CODE_NOT_LOGIN:
        return auth_required()
    if code == CODE_DAILY_LIMIT:
        return {
            "ok": False,
            "status": "daily_limit",
            "error_code": code,
            "message": resp.get("message"),
            "raw": resp,
        }
    if code == CODE_ALREADY_ANSWERED:
        return {
            "ok": False,
            "status": "already_answered",
            "error_code": code,
            "message": resp.get("message"),
            "next": "调用 next --refresh 对齐服务器状态。",
        }
    if code != 0:
        return {
            "ok": False,
            "status": "question_error",
            "error_code": code,
            "message": resp.get("message"),
            "raw": resp,
        }

    data = resp.get("data") or {}
    if as_int(data.get("stage"), 0) == 3:
        return finish_payload(client)
    question = str(data.get("question") or "")
    raw_answers = data.get("answers") or []
    if not question or not raw_answers:
        if as_int(data.get("question_num"), 0) >= TOTAL_QUESTIONS:
            return finish_payload(client)
        return {
            "ok": False,
            "status": "empty_question",
            "message": "题目数据为空",
            "raw": resp,
        }

    start_time = as_int(data.get("start_time"), 0)
    score = current_score(client, start_time or None)
    pending = {
        "id": data.get("id"),
        "question_num": as_int(data.get("question_num"), 0),
        "question": question,
        "answers": [
            {
                "text": str(item.get("ans_text") or ""),
                "hash": str(item.get("ans_hash") or ""),
            }
            for item in raw_answers
            if isinstance(item, dict)
        ],
        "start_time": start_time,
        "score_before": score,
        "fetched_at": int(time.time()),
    }
    write_private_json(PENDING_PATH, pending)
    return question_payload(pending, from_state=False)


# ---------------------------------------------------------------------------
# Commands
# ---------------------------------------------------------------------------


def cmd_login_start(args: argparse.Namespace) -> dict[str, Any]:
    client = BiliClient(auth=None)
    resp = client.qr_auth_code()
    if as_int(resp.get("code"), -1) != 0:
        return {
            "ok": False,
            "status": "qrcode_failed",
            "error_code": as_int(resp.get("code"), -1),
            "message": resp.get("message"),
            "raw": resp,
        }
    data = resp.get("data") or {}
    auth_code = str(data.get("auth_code") or "")
    qr_url = str(data.get("url") or "")
    if not auth_code or not qr_url:
        return {
            "ok": False,
            "status": "qrcode_failed",
            "message": "登录二维码数据不完整",
            "raw": resp,
        }
    now = int(time.time())
    write_private_json(
        LOGIN_STATE_PATH,
        {
            "auth_code": auth_code,
            "qr_url": qr_url,
            "created_at": now,
            "expires_at": now + 170,
        },
    )
    try:
        assets = build_qr_assets(qr_url)
    except CliError as exc:
        return {
            "ok": False,
            "status": "qrcode_failed",
            "error": exc.code,
            "message": exc.message,
            "qr_url": qr_url,
            "next": "安装 qrcode 后重新调用 login-start。",
        }
    return {
        "ok": True,
        "status": "scan_qr",
        **assets,
        "expires_in": 170,
        "next": (
            "把二维码展示给用户并结束当前回合。"
            "用户回复已扫码后调用 login-poll --wait 20。"
        ),
    }


def _auth_from_login_payload(payload: dict[str, Any]) -> dict[str, Any]:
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
    return {
        "access_token": str(payload.get("access_token") or ""),
        "refresh_token": str(payload.get("refresh_token") or ""),
        "csrf": csrf,
        "mid": str(payload.get("mid") or ""),
        "cookie": "; ".join(parts),
    }


def cmd_login_poll(args: argparse.Namespace) -> dict[str, Any]:
    state = load_json(LOGIN_STATE_PATH, None)
    if not isinstance(state, dict) or not state.get("auth_code"):
        return {
            "ok": False,
            "status": "no_login_session",
            "message": "当前没有等待中的登录二维码。",
            "next": "需要登录时调用 login-start。",
        }
    client = BiliClient(auth=None)
    auth_code = str(state["auth_code"])
    deadline = time.time() + max(0.0, float(args.wait))
    last: dict[str, Any] = {"status": "pending"}
    while True:
        resp = client.qr_poll(auth_code)
        code = as_int(resp.get("code"), -1)
        if code == 0:
            auth = _auth_from_login_payload(resp.get("data") or {})
            if not auth["access_token"]:
                return {
                    "ok": False,
                    "status": "login_failed",
                    "message": "登录成功但未返回 access_token",
                    "raw": resp,
                }
            save_auth(auth)
            delete_state(LOGIN_STATE_PATH)
            return {
                "ok": True,
                "status": "logged_in",
                "mid": auth["mid"],
                "next": "调用 status 判断当前阶段；stage=2 时直接 next，stage=0/1 时 begin。",
            }
        if code == LOGIN_EXPIRED:
            delete_state(LOGIN_STATE_PATH)
            return {
                "ok": False,
                "status": "expired",
                "message": "二维码已过期，重新调用 login-start。",
            }
        if code in LOGIN_PENDING_CODES:
            last = {
                "ok": True,
                "status": "pending",
                "error_code": code,
                "message": resp.get("message") or "等待扫码确认",
                "next": (
                    "若用户尚未回复已扫码，先把二维码发给用户并结束回合；"
                    "用户确认后再次调用 login-poll --wait 20。"
                ),
            }
            if time.time() >= deadline:
                return last
            time.sleep(2)
            continue
        return {
            "ok": False,
            "status": "login_error",
            "error_code": code,
            "message": resp.get("message"),
            "raw": resp,
        }


def cmd_status(args: argparse.Namespace) -> dict[str, Any]:
    categories, min_delay = local_settings()
    total, known = AnswerCache().stats()
    out: dict[str, Any] = {
        "ok": True,
        "logged_in": False,
        "auth_file": str(AUTH_PATH),
        "cache": {"total": total, "known_correct": known},
        "config": {"categories": categories, "min_delay": min_delay},
        "has_login_qr": LOGIN_STATE_PATH.exists(),
        "has_captcha_challenge": CHALLENGE_PATH.exists(),
    }
    pending = load_json(PENDING_PATH, None)
    if isinstance(pending, dict):
        out["pending_question_num"] = as_int(pending.get("question_num"), 0)
    auth = load_auth()
    if not auth:
        out["next"] = "调用 login-start"
        return out
    client = BiliClient(auth=auth)
    try:
        info = client.account_info()
    except CliError as exc:
        out["network_error"] = exc.message
        return out
    code = as_int(info.get("code"), -1)
    if code == CODE_NOT_LOGIN:
        out["auth_expired"] = True
        out["next"] = "调用 login-start 重新扫码"
        return out
    if code == 0:
        data = info.get("data") or {}
        out["logged_in"] = True
        out["mid"] = str(data.get("mid") or auth.get("mid") or "")
        out["name"] = data.get("name")
        out["level"] = data.get("level")
    else:
        out["account_error"] = info.get("message")
        return out

    try:
        entry = client.entry()
    except CliError as exc:
        out["network_error"] = exc.message
        return out
    ecode = as_int(entry.get("code"), -1)
    if ecode == 0:
        edata = entry.get("data") or {}
        out["eligible"] = bool(edata.get("eligible"))
        out["stage"] = as_int(edata.get("stage"), 0)
        out["remaining"] = edata.get("chance", edata.get("remaining", "?"))
        if edata.get("text"):
            out["entry_text"] = edata.get("text")
    elif ecode == CODE_NOT_LOGIN:
        out["logged_in"] = False
        out["auth_expired"] = True
        out["next"] = "调用 login-start 重新扫码"
        return out
    else:
        out["entry_error"] = entry.get("message")

    try:
        member = client.member_info()
        if as_int(member.get("code"), -1) == 0:
            mdata = member.get("data") or {}
            out["senior_member"] = bool(as_int(mdata.get("senior_member"), 0))
    except CliError:
        pass

    stage = as_int(out.get("stage"), 0)
    if stage >= 3:
        out["next"] = "调用 result 获取并展示最终成绩"
    elif stage == 2:
        out["next"] = "当前有进行中的答题，调用 next 继续（不要重新 begin）"
    elif stage in (0, 1):
        out["next"] = "调用 begin --categories 知识,文史（或用户指定分区）"
    return out


def cmd_begin(args: argparse.Namespace) -> dict[str, Any]:
    client = auth_client()
    try:
        entry = client.entry()
    except CliError as exc:
        return {"ok": False, "status": "network_error", "message": exc.message}
    ecode = as_int(entry.get("code"), -1)
    if ecode == CODE_NOT_LOGIN:
        return auth_required()
    if ecode != 0:
        return {
            "ok": False,
            "status": "entry_error",
            "error_code": ecode,
            "message": entry.get("message"),
            "raw": entry,
        }
    edata = entry.get("data") or {}
    stage = as_int(edata.get("stage"), 0)
    if stage >= 3:
        return finish_payload(client)
    if not edata.get("eligible"):
        return {
            "ok": False,
            "status": "not_eligible",
            "message": edata.get("text") or "当前账号不满足试炼条件",
            "entry": edata,
        }
    if stage == 2:
        delete_state(CHALLENGE_PATH)
        return {
            "ok": True,
            "status": "in_progress",
            "stage": 2,
            "message": "当前已有进行中的答题，调用 next 继续，不需要验证码。",
        }

    existing = load_json(CHALLENGE_PATH, None)
    if (
        isinstance(existing, dict)
        and not getattr(args, "refresh", False)
        and time.time() - as_int(existing.get("created_at"), 0) < CHALLENGE_TTL_SECONDS
        and existing.get("captcha_image")
        and Path(str(existing["captcha_image"])).exists()
    ):
        return challenge_payload(existing, resumed=True)

    if args.categories:
        wanted = [x.strip() for x in args.categories.split(",") if x.strip()]
    else:
        wanted = local_settings()[0]

    try:
        cat_resp = client.category()
    except CliError as exc:
        return {"ok": False, "status": "network_error", "message": exc.message}
    ccode = as_int(cat_resp.get("code"), -1)
    if ccode == CODE_NOT_LOGIN:
        return auth_required()
    if ccode != 0:
        return {
            "ok": False,
            "status": "category_error",
            "error_code": ccode,
            "message": cat_resp.get("message"),
            "raw": cat_resp,
        }
    cats = (cat_resp.get("data") or {}).get("categories") or []
    try:
        selected = select_categories(cats, wanted)
    except CliError as exc:
        return exc.payload()
    ids = ",".join(str(cat.get("id")) for cat in selected)

    try:
        cap_resp = client.captcha()
    except CliError as exc:
        return {"ok": False, "status": "network_error", "message": exc.message}
    ccode = as_int(cap_resp.get("code"), -1)
    if ccode == CODE_NOT_LOGIN:
        return auth_required()
    if ccode != 0:
        return {
            "ok": False,
            "status": "captcha_error",
            "error_code": ccode,
            "message": cap_resp.get("message"),
            "raw": cap_resp,
        }
    cdata = cap_resp.get("data") or {}
    kind = str(cdata.get("type") or "")
    if kind != "bilibili":
        delete_state(CHALLENGE_PATH)
        return {
            "ok": False,
            "status": "geetest_required",
            "captcha_type": kind,
            "message": (
                "当前验证码不是图片验证码。让用户到 B 站 App 的硬核会员页面完成验证，"
                "完成后回复你，再调用 next 继续。"
            ),
        }
    url = str(cdata.get("url") or "")
    token = str(cdata.get("token") or "")
    if not url or not token:
        return {"ok": False, "status": "captcha_error", "message": "验证码数据不完整"}
    try:
        download_file(url, CAPTCHA_PATH)
    except CliError as exc:
        return {"ok": False, "status": "captcha_error", "message": exc.message}

    state = {
        "captcha_token": token,
        "captcha_image": str(CAPTCHA_PATH),
        "categories": [str(cat.get("name")) for cat in selected],
        "ids": ids,
        "attempts": 0,
        "created_at": int(time.time()),
    }
    write_private_json(CHALLENGE_PATH, state)
    return challenge_payload(state)


def cmd_captcha_submit(args: argparse.Namespace) -> dict[str, Any]:
    state = load_json(CHALLENGE_PATH, None)
    if not isinstance(state, dict):
        return {
            "ok": False,
            "status": "no_challenge",
            "message": "当前没有等待验证码的挑战。先调用 begin。",
        }
    code = str(args.code or "").strip()
    if not code:
        return {"ok": False, "status": "empty_code", "message": "验证码为空"}
    client = auth_client()
    try:
        resp = client.submit_captcha(
            code, str(state.get("captcha_token") or ""), str(state.get("ids") or "")
        )
    except CliError as exc:
        return {"ok": False, "status": "network_error", "message": exc.message}
    rcode = as_int(resp.get("code"), -1)
    if rcode == 0:
        delete_state(CHALLENGE_PATH)
        save_quiz_state(score=0, last_submit_at=0, keep_last=False)
        delete_state(PENDING_PATH)
        try:
            payload = fetch_question_into_state(client, refresh=True)
        except CliError as exc:
            payload = {
                "ok": True,
                "status": "started",
                "message": "验证码通过，但取第一题失败；调用 next 重试。",
                "error": exc.message,
            }
        payload["captcha_passed"] = True
        return payload
    if rcode == CODE_NOT_LOGIN:
        return auth_required()

    state["attempts"] = as_int(state.get("attempts"), 0) + 1
    refreshed = False
    if rcode not in (CODE_DAILY_LIMIT,):
        refreshed = refresh_challenge_captcha(client, state)
    return {
        "ok": False,
        "status": "captcha_failed",
        "error_code": rcode,
        "message": resp.get("message"),
        "attempts": state["attempts"],
        "captcha_refreshed": refreshed,
        "captcha_image": state.get("captcha_image") if refreshed else None,
        "next": (
            "新验证码已生成。重新识别或让用户看图片，然后再次 captcha-submit。"
            if refreshed
            else "验证码失败且没有拿到新图片。重新调用 begin --refresh。"
        ),
    }


def cmd_next(args: argparse.Namespace) -> dict[str, Any]:
    client = auth_client()
    try:
        return fetch_question_into_state(client, refresh=bool(args.refresh))
    except CliError as exc:
        return {
            "ok": False,
            "status": "network_error",
            "error": exc.code,
            "message": exc.message,
        }


def parse_choice(value: Any) -> str | None:
    text = str(value or "").strip().upper()
    match = re.fullmatch(r"([A-G])(?:[\.、:：)）])?", text)
    return match.group(1) if match else None


def cmd_answer(args: argparse.Namespace) -> dict[str, Any]:
    pending = load_json(PENDING_PATH, None)
    if not isinstance(pending, dict):
        return {
            "ok": False,
            "status": "no_pending_question",
            "message": "当前没有待提交的题目。先调用 next。",
        }
    choice = parse_choice(args.choice)
    answers = pending.get("answers") or []
    if choice is None:
        return {
            "ok": False,
            "status": "invalid_choice",
            "message": "choice 必须是 A-G 中的单个字母",
        }
    idx = CHOICE_LETTERS.index(choice)
    if idx >= len(answers):
        return {
            "ok": False,
            "status": "invalid_choice",
            "message": f"这题只有 {len(answers)} 个选项",
        }
    client = auth_client()
    quiz_state = load_json(QUIZ_STATE_PATH, {})
    if not isinstance(quiz_state, dict):
        quiz_state = {}
    _, min_delay = local_settings()
    last_submit = as_float(quiz_state.get("last_submit_at"), 0)
    wait = min_delay - (time.time() - last_submit)
    if min_delay > 0 and wait > 0:
        time.sleep(wait)

    chosen = answers[idx]
    try:
        resp = client.submit_answer(
            pending.get("id"), str(chosen.get("hash") or ""), str(chosen.get("text") or "")
        )
    except CliError as exc:
        return {
            "ok": False,
            "status": "network_error",
            "message": exc.message,
            "next": "等待 2 秒后调用 next --refresh 对齐进度，不要直接重复 answer。",
        }
    code = as_int(resp.get("code"), -1)
    now = int(time.time())

    if code == 0:
        save_quiz_state(
            score=as_int(pending.get("score_before"), 0),
            last_submit_at=now,
            keep_last=True,
        )
        result_data: dict[str, Any] | None = None
        new_score: int | None = None
        try:
            rresp = client.result()
            if as_int(rresp.get("code"), -1) == 0:
                result_data = rresp.get("data") or {}
                new_score = as_int(result_data.get("score"), 0)
        except CliError:
            result_data = None

        before = as_int(pending.get("score_before"), 0)
        correct: bool | None = None
        if new_score is not None:
            correct = new_score > before
            options = [str(item.get("text") or "") for item in answers]
            AnswerCache().record(
                str(pending.get("question") or ""),
                options,
                idx,
                correct=correct,
            )
            save_quiz_state(score=new_score, last_submit_at=now, keep_last=True)
        else:
            state = load_json(QUIZ_STATE_PATH, {})
            if not isinstance(state, dict):
                state = {}
            state["score"] = None
            state["last_submit_at"] = now
            state["updated_at"] = int(time.time())
            write_private_json(QUIZ_STATE_PATH, state)
        delete_state(PENDING_PATH)
        qnum = as_int(pending.get("question_num"), 0)
        finished = qnum >= TOTAL_QUESTIONS
        previous_answer = {
            "question_num": qnum,
            "total": TOTAL_QUESTIONS,
            "choice": choice,
            "correct": correct,
            "score_before": before,
            "score": new_score if new_score is not None else before,
        }
        if finished:
            completed: dict[str, Any] = {
                "ok": True,
                "status": "finished",
                **previous_answer,
                "finished": True,
            }
            if result_data is not None:
                completed["result"] = result_data
                score = as_int(result_data.get("score"), completed["score"])
                completed["score"] = score
                completed["passed"] = bool(
                    result_data.get("pass", result_data.get("passed", score >= 60))
                )
            completed["next"] = "展示结果给用户并结束。"
            return completed

        # 提交成功后直接把下一题带回来，agent 不需要再单独调用 next。
        next_payload = fetch_question_into_state(client, refresh=True)
        if as_int(next_payload.get("ok"), 0) and next_payload.get("status") in {
            "question",
            "finished",
        }:
            next_payload["previous_answer"] = previous_answer
            return next_payload
        return {
            "ok": True,
            "status": "answered",
            "previous_answer": previous_answer,
            "question_error": next_payload,
            "next": "调用 next 重试获取下一题。",
        }

    if code == CODE_TOO_FAST:
        save_quiz_state(
            score=as_int(pending.get("score_before"), 0),
            last_submit_at=now,
            keep_last=True,
        )
        return {
            "ok": False,
            "status": "too_fast",
            "error_code": code,
            "message": resp.get("message") or "答题过快",
            "retry_after": 6,
            "next": "等待 6 秒后用同一个 choice 再次调用 answer。",
        }
    if code == CODE_ALREADY_ANSWERED:
        delete_state(PENDING_PATH)
        return {
            "ok": False,
            "status": "already_answered",
            "error_code": code,
            "message": resp.get("message"),
            "next": "调用 next --refresh 对齐服务器状态。",
        }
    if code == CODE_FINISHED:
        delete_state(PENDING_PATH)
        return finish_payload(client)
    if code == CODE_NOT_LOGIN:
        return auth_required()
    if code == CODE_DAILY_LIMIT:
        return {
            "ok": False,
            "status": "daily_limit",
            "error_code": code,
            "message": resp.get("message"),
        }
    return {
        "ok": False,
        "status": "submit_failed",
        "error_code": code,
        "message": resp.get("message"),
        "raw": resp,
        "next": "等待几秒后调用 next --refresh 对齐服务器状态，不要直接重复 answer。",
    }


def cmd_result(args: argparse.Namespace) -> dict[str, Any]:
    client = auth_client()
    try:
        return finish_payload(client)
    except CliError as exc:
        return {
            "ok": False,
            "status": "network_error",
            "error": exc.code,
            "message": exc.message,
        }


def cmd_selftest(args: argparse.Namespace) -> dict[str, Any]:
    categories, min_delay = local_settings()
    total, known = AnswerCache().stats()
    out: dict[str, Any] = {
        "ok": True,
        "version": __version__,
        "python": sys.version.split()[0],
        "config_dir": str(CONFIG_DIR),
        "auth_exists": AUTH_PATH.exists(),
        "config": {"categories": categories, "min_delay": min_delay},
        "cache": {"total": total, "known_correct": known},
        "qrcode_available": qrcode is not None,
    }
    if qrcode is None:
        out.update(
            {
                "ok": False,
                "error": "qrcode_missing",
                "message": "请执行: python3 -m pip install 'qrcode>=7.4'",
            }
        )
        return out
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "selftest.png"
        assets = {
            "png": str(path),
        }
        matrix = make_qr_matrix("https://example.com/bili-hardcore-selftest")
        write_qr_png(matrix, path)
        data = path.read_bytes()
        assets["png_bytes"] = len(data)
        assets["png_valid"] = data.startswith(b"\x89PNG\r\n\x1a\n") and len(data) > 100
        dark = make_qr_ascii("https://example.com/bili-hardcore-selftest", invert=True)
        light = make_qr_ascii("https://example.com/bili-hardcore-selftest", invert=False)
        assets["ascii_lines"] = len(dark.splitlines())
        assets["ascii_invert_differs"] = dark != light
        out["qr_selftest"] = assets
    out["message"] = "离线自检通过；未访问 B 站账号。"
    return out


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="bili-cli",
        description="B 站硬核会员 agent CLI（不调用 LLM，输出 JSON）",
    )
    parser.add_argument(
        "--version", action="version", version=f"%(prog)s {__version__}"
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser("login-start", help="生成登录二维码并返回二维码图片/文本")
    p.set_defaults(func=cmd_login_start)

    p = sub.add_parser("login-poll", help="轮询扫码登录状态")
    p.add_argument("--wait", type=float, default=15.0, help="等待秒数，默认 15")
    p.set_defaults(func=cmd_login_poll)

    p = sub.add_parser("status", help="只读查看登录、试炼阶段和本地状态")
    p.set_defaults(func=cmd_status)

    p = sub.add_parser("begin", help="检查阶段；必要时获取分区和验证码")
    p.add_argument(
        "--categories",
        default=None,
        help=f"逗号分隔，最多 3 个（默认读取配置或 {DEFAULT_CATEGORIES}）",
    )
    p.add_argument("--refresh", action="store_true", help="强制刷新验证码")
    p.set_defaults(func=cmd_begin)

    p = sub.add_parser("captcha-submit", help="提交图片验证码；成功后直接返回第一题")
    p.add_argument("--code", required=True, help="图片验证码字符")
    p.set_defaults(func=cmd_captcha_submit)

    p = sub.add_parser("next", help="取当前题；没有待答题时向服务器取下一题")
    p.add_argument(
        "--refresh",
        action="store_true",
        help="忽略本地待答题，强制向服务器重新取题（用于对齐状态）",
    )
    p.set_defaults(func=cmd_next)

    p = sub.add_parser("answer", help="提交当前待答题的选项")
    p.add_argument("--choice", required=True, help="A-G 中的单个字母")
    p.set_defaults(func=cmd_answer)

    p = sub.add_parser("result", help="查询当前/最终成绩")
    p.set_defaults(func=cmd_result)

    p = sub.add_parser("selftest", help="离线自检：二维码、配置和缓存，不访问账号")
    p.set_defaults(func=cmd_selftest)

    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        payload = args.func(args)
    except CliError as exc:
        payload = exc.payload()
    except KeyboardInterrupt:
        payload = {"ok": False, "status": "interrupted", "message": "已中断"}
    except Exception as exc:  # keep machine-readable output for agent runners
        payload = {
            "ok": False,
            "status": "internal_error",
            "error": type(exc).__name__,
            "message": str(exc),
        }
    print_json(payload)
    return 1 if payload.get("status") == "internal_error" else 0


if __name__ == "__main__":
    raise SystemExit(main())
