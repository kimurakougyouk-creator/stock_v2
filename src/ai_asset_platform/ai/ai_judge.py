from __future__ import annotations

import urllib.error
from dataclasses import dataclass
from json import JSONDecodeError
from typing import Any, Mapping, Protocol


VALID_SIGNALS = {"BUY", "SELL", "HOLD"}

# AIが利用できなかった場合の大分類。例外の原文やAPIキーなどの機微情報は
# 保持せず、この4区分だけをdecision_log.csvへ残す(ユーザー2026-12-03指示)。
FAILURE_CATEGORY_TIMEOUT = "TIMEOUT"
FAILURE_CATEGORY_RATE_LIMIT = "RATE_LIMIT"
FAILURE_CATEGORY_MALFORMED_RESPONSE = "MALFORMED_RESPONSE"
FAILURE_CATEGORY_OTHER = "OTHER"

_MALFORMED_RESPONSE_CAUSES = (
    ValueError,
    TypeError,
    KeyError,
    IndexError,
    JSONDecodeError,
)

# gemini_client.py/openai_client.py が応答本文が空のときに自ら送出する、
# 固定・既知の文言そのもの(原因となる例外を持たない素のRuntimeErrorの
# ため、_MALFORMED_RESPONSE_CAUSESの型チェックに掛からない)。
# Codexレビュー(PR #383)指摘: これらはOTHERへ誤分類されていた。
# 他の安全な固定文判定と同様、完全一致でのみ扱う(メッセージ内容を
# 一般には読まない)。
_EMPTY_RESPONSE_MESSAGES = frozenset(
    {
        "Geminiから空の応答が返されました。",
        "OpenAIから空の応答が返されました。",
    }
)

# openaiパッケージはai_judge.pyの必須依存ではない(プロバイダー非依存の
# 分類ロジックのため)。未インストール環境でも壊れないよう任意importにする。
try:
    import openai as _openai
except ImportError:  # pragma: no cover - openai未インストール環境向け
    _openai = None

# 各AIProvider実装(claude_provider.py/gemini_provider.py/openai_provider.py)が
# request_function未設定時に自らraiseする、固定・既知の案内文そのもの。
#
# Codexレビュー(PR #383)指摘: 以前は部分一致(「通信機能が未設定です」を
# 含むか)で判定し、一致すれば例外文"全体"をそのまま返していた。これだと、
# 同じ例外メッセージに他の(機微情報を含む)文字列が連結・付加されていても
# marker部分一致だけで素通りしてしまう。
# 完全一致だけを許可することで、この3つの固定文以外は絶対に素通りさせない。
_NOT_CONFIGURED_MESSAGES = frozenset(
    {
        f"{_name}通信機能が未設定です。"
        "API接続を設定するまでは安全なHOLDを使用します。"
        for _name in ("Gemini", "Claude", "OpenAI")
    }
)


def _iter_related_exceptions(exc: BaseException):
    """
    exc自身と、そこから辿れる関連例外をすべて列挙する。

    Codexレビュー(PR #383)指摘: 以前は`exc.__cause__`しか見ておらず、
    Geminiの接続タイムアウトを拾えなかった。urllibは接続時のタイムアウト
    (socket.timeout/TimeoutError)を`raise URLError(err)`という素のraiseで
    包む(`__cause__`は設定されず、暗黙の`__context__`だけが設定される)。
    さらにGeminiClient側がそのURLErrorを`raise RuntimeError(...) from exc`
    で包み直すため、最終的に捕まえる例外から見ると、本当のTimeoutErrorは
    `__cause__`ではなく、その先の`__context__`や`URLError.reason`に
    入っている。そこで`__cause__`・`__context__`・(URLErrorなどが持つ)
    `reason`属性のすべてを辿る。
    """

    seen: set[int] = set()
    stack: list[BaseException] = [exc]

    while stack:
        current = stack.pop()

        if current is None or id(current) in seen:
            continue

        seen.add(id(current))
        yield current

        cause = getattr(current, "__cause__", None)
        if isinstance(cause, BaseException):
            stack.append(cause)

        context = getattr(current, "__context__", None)
        if isinstance(context, BaseException):
            stack.append(context)

        reason = getattr(current, "reason", None)
        if isinstance(reason, BaseException):
            stack.append(reason)


def classify_ai_failure(exc: BaseException) -> str:
    """
    AI評価時の例外を4分類のどれかへ振り分ける。

    例外の原文やAPIキーなどの機微情報は見ない。例外・原因の「型」と
    (あれば)HTTPステータスコードだけを使って分類する。
    """

    related = list(_iter_related_exceptions(exc))

    if any(isinstance(item, TimeoutError) for item in related):
        return FAILURE_CATEGORY_TIMEOUT

    if _openai is not None and any(
        isinstance(item, _openai.APITimeoutError) for item in related
    ):
        return FAILURE_CATEGORY_TIMEOUT

    http_errors = [
        item for item in related if isinstance(item, urllib.error.HTTPError)
    ]

    if any(item.code == 429 for item in http_errors):
        return FAILURE_CATEGORY_RATE_LIMIT

    if _openai is not None and any(
        isinstance(item, _openai.APIStatusError)
        and getattr(item, "status_code", None) == 429
        for item in related
    ):
        return FAILURE_CATEGORY_RATE_LIMIT

    if any(isinstance(item, _MALFORMED_RESPONSE_CAUSES) for item in related):
        return FAILURE_CATEGORY_MALFORMED_RESPONSE

    if any(str(item) in _EMPTY_RESPONSE_MESSAGES for item in related):
        return FAILURE_CATEGORY_MALFORMED_RESPONSE

    return FAILURE_CATEGORY_OTHER


@dataclass(frozen=True)
class AIJudgeResult:
    """AIによる売買評価結果。"""

    signal: str
    score: float
    confidence: float
    reason: str
    provider: str
    available: bool
    # 利用不可だった場合の大分類。利用可能だった場合は空文字。
    failure_category: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "signal": self.signal,
            "score": self.score,
            "confidence": self.confidence,
            "reason": self.reason,
            "provider": self.provider,
            "available": self.available,
            "failure_category": self.failure_category,
        }


class AIProvider(Protocol):
    """GPTやGeminiなどのAI接続先が実装する共通形式。"""

    name: str

    def evaluate(self, market_data: Mapping[str, Any]) -> Mapping[str, Any]:
        ...


def _normalize_signal(value: Any) -> str:
    signal = str(value or "HOLD").strip().upper()
    return signal if signal in VALID_SIGNALS else "HOLD"


def _normalize_score(value: Any, default: float = 50.0) -> float:
    try:
        score = float(value)
    except (TypeError, ValueError):
        score = default

    return max(0.0, min(100.0, score))


def _normalize_confidence(value: Any, default: float = 0.0) -> float:
    try:
        confidence = float(value)
    except (TypeError, ValueError):
        confidence = default

    return max(0.0, min(100.0, confidence))


def create_safe_fallback(
    reason: str = "AIが未設定のため、安全側でHOLDとします。",
    *,
    failure_category: str = "",
) -> AIJudgeResult:
    """AIが使えない場合の安全な初期結果を返す。"""

    return AIJudgeResult(
        signal="HOLD",
        score=50.0,
        confidence=0.0,
        reason=reason,
        provider="none",
        available=False,
        failure_category=failure_category,
    )


def judge_with_ai(
    market_data: Mapping[str, Any],
    provider: AIProvider | None = None,
) -> AIJudgeResult:
    """
    AIプロバイダーを使って市場データを評価する。

    AIが未設定またはエラーの場合は、安全なHOLDを返す。
    """
    if provider is None:
        return create_safe_fallback()

    try:
        raw_result = provider.evaluate(market_data)
    except Exception as exc:
        if str(exc) in _NOT_CONFIGURED_MESSAGES:
            # 例外メッセージが、各プロバイダーのevaluate()が未設定時に
            # 自ら返す固定文と"完全一致"した場合のみ、その固定文自体を
            # 返す(str(exc)をそのまま返しても、ここでは一致した固定文
            # と同一であり、他の文字列が連結されていれば一致しない)。
            return create_safe_fallback(str(exc))

        # ここに来るのは、ネットワーク呼び出し等で生じた予測できない例外。
        # 原文(APIキーや応答本文など機微情報を含みうる)は保持せず、
        # 4区分の分類だけをfailure_categoryへ残す。
        return create_safe_fallback(
            "AI評価中にエラーが発生したため、安全側でHOLDとします。",
            failure_category=classify_ai_failure(exc),
        )

    if not isinstance(raw_result, Mapping):
        return create_safe_fallback(
            "AI評価結果の形式が不正なため、安全側でHOLDとします。",
            failure_category=FAILURE_CATEGORY_MALFORMED_RESPONSE,
        )

    signal = _normalize_signal(raw_result.get("signal"))
    score = _normalize_score(raw_result.get("score"))
    confidence = _normalize_confidence(raw_result.get("confidence"))
    reason = str(
        raw_result.get("reason")
        or "AIから判定理由が返されませんでした。"
    )

    return AIJudgeResult(
        signal=signal,
        score=score,
        confidence=confidence,
        reason=reason,
        provider=str(getattr(provider, "name", "unknown")),
        available=True,
    )
