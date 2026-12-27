import json
import socket
import urllib.error

import httpx2
import openai

from ai_asset_platform.ai import create_safe_fallback, judge_with_ai
from ai_asset_platform.ai.ai_judge import classify_ai_failure


def test_create_safe_fallback_returns_hold():
    result = create_safe_fallback()

    assert result.signal == "HOLD"
    assert result.score == 50.0
    assert result.confidence == 0.0
    assert result.provider == "none"
    assert result.available is False


def test_judge_with_ai_returns_fallback_without_provider():
    result = judge_with_ai({"ticker": "7203.T"})

    assert result.signal == "HOLD"
    assert result.available is False
    assert "AI" in result.reason


def test_judge_with_ai_uses_provider_result():
    class FakeProvider:
        name = "fake-ai"

        def evaluate(self, market_data):
            assert market_data["ticker"] == "7203.T"
            return {
                "signal": "BUY",
                "score": 82,
                "confidence": 75,
                "reason": "上昇傾向が確認できます。",
            }

    result = judge_with_ai(
        {"ticker": "7203.T"},
        provider=FakeProvider(),
    )

    assert result.signal == "BUY"
    assert result.score == 82.0
    assert result.confidence == 75.0
    assert result.provider == "fake-ai"
    assert result.available is True


def test_judge_with_ai_normalizes_invalid_values():
    class InvalidProvider:
        name = "invalid-ai"

        def evaluate(self, market_data):
            return {
                "signal": "UNKNOWN",
                "score": 200,
                "confidence": -10,
                "reason": "",
            }

    result = judge_with_ai({}, provider=InvalidProvider())

    assert result.signal == "HOLD"
    assert result.score == 100.0
    assert result.confidence == 0.0
    assert result.available is True


def test_judge_with_ai_returns_fallback_when_provider_fails():
    class FailingProvider:
        name = "failing-ai"

        def evaluate(self, market_data):
            raise RuntimeError("接続失敗(ここにAPIキー等の機微情報が入りうる)")

    result = judge_with_ai({}, provider=FailingProvider())

    assert result.signal == "HOLD"
    assert result.available is False
    # 例外の原文(機微情報を含みうる)はreasonへ残さない。分類だけ残す。
    assert "接続失敗" not in result.reason
    assert result.failure_category == "OTHER"


def test_judge_with_ai_returns_fallback_for_invalid_response():
    class InvalidResponseProvider:
        name = "invalid-response"

        def evaluate(self, market_data):
            return "BUY"

    result = judge_with_ai({}, provider=InvalidResponseProvider())

    assert result.signal == "HOLD"
    assert result.available is False
    assert "形式" in result.reason
    assert result.failure_category == "MALFORMED_RESPONSE"


def test_classify_ai_failure_detects_timeout():
    assert classify_ai_failure(TimeoutError("timed out")) == "TIMEOUT"


def test_classify_ai_failure_detects_timeout_via_cause():
    try:
        raise RuntimeError("wrapped") from TimeoutError("timed out")
    except RuntimeError as exc:
        assert classify_ai_failure(exc) == "TIMEOUT"


def test_classify_ai_failure_detects_rate_limit_via_http_429():
    http_error = urllib.error.HTTPError(
        "https://example.invalid", 429, "Too Many Requests", {}, None
    )
    try:
        raise RuntimeError("wrapped") from http_error
    except RuntimeError as exc:
        assert classify_ai_failure(exc) == "RATE_LIMIT"


def test_classify_ai_failure_does_not_treat_other_http_codes_as_rate_limit():
    http_error = urllib.error.HTTPError(
        "https://example.invalid", 500, "Server Error", {}, None
    )
    try:
        raise RuntimeError("wrapped") from http_error
    except RuntimeError as exc:
        assert classify_ai_failure(exc) == "OTHER"


def test_classify_ai_failure_detects_malformed_response_via_cause():
    try:
        raise RuntimeError("wrapped") from json.JSONDecodeError("bad", "{}", 0)
    except RuntimeError as exc:
        assert classify_ai_failure(exc) == "MALFORMED_RESPONSE"


def test_classify_ai_failure_falls_back_to_other():
    assert classify_ai_failure(RuntimeError("何か分からないエラー")) == "OTHER"


def test_classify_ai_failure_detects_gemini_connect_timeout_wrapped_in_urlerror():
    """Codexレビュー(PR #383)指摘の回帰テスト。

    urllibは接続時のタイムアウト(socket.timeout)を、素の
    `raise URLError(err)`で包む(`__cause__`は設定されず、暗黙の
    `__context__`だけが設定される。TimeoutError自体はURLErrorの
    `reason`属性にも入る)。さらにGeminiClient.request()がそのURLErrorを
    `raise RuntimeError(...) from exc`で包み直す。judge_with_ai()が
    最終的に捕まえるのはこのRuntimeErrorであり、`__cause__`を1段しか
    見ないと、間に挟まったURLError止まりでTimeoutErrorへ辿り着けない。
    """

    try:
        raise socket.timeout("timed out")
    except OSError as timeout_err:
        url_error = urllib.error.URLError(timeout_err)

    try:
        raise RuntimeError(
            f"Gemini API通信に失敗しました: {url_error.reason}"
        ) from url_error
    except RuntimeError as exc:
        assert classify_ai_failure(exc) == "TIMEOUT"


def test_classify_ai_failure_detects_openai_sdk_timeout():
    """Codexレビュー(PR #383)指摘の回帰テスト。

    openai SDKのAPITimeoutErrorは組み込みのTimeoutErrorを継承しない
    (APIConnectionError -> APIError -> OpenAIError -> Exception)ため、
    openai_client.pyの`except Exception as exc: raise RuntimeError(...)
    from exc`で包まれたあと、以前の実装ではTIMEOUTへ分類できなかった。
    """

    request = httpx2.Request("POST", "https://example.invalid/v1/responses")
    timeout_error = openai.APITimeoutError(request=request)

    try:
        raise RuntimeError(f"OpenAI API通信に失敗しました: {timeout_error}") from timeout_error
    except RuntimeError as exc:
        assert classify_ai_failure(exc) == "TIMEOUT"


def test_classify_ai_failure_detects_openai_sdk_rate_limit():
    """Codexレビュー(PR #383)指摘の回帰テスト。

    openai SDKのRateLimitError(status_code=429)はurllib.error.HTTPErrorでは
    ないため、以前の実装ではRATE_LIMITへ分類できなかった。
    """

    request = httpx2.Request("POST", "https://example.invalid/v1/responses")
    response = httpx2.Response(429, request=request)
    rate_limit_error = openai.RateLimitError(
        "rate limited", response=response, body=None
    )

    try:
        raise RuntimeError(
            f"OpenAI API通信に失敗しました: {rate_limit_error}"
        ) from rate_limit_error
    except RuntimeError as exc:
        assert classify_ai_failure(exc) == "RATE_LIMIT"


def test_classify_ai_failure_detects_gemini_empty_response():
    """Codexレビュー(PR #383)指摘の回帰テスト。

    gemini_client.pyは応答本文が空のとき、原因例外を持たない素の
    `raise RuntimeError("Geminiから空の応答が返されました。")`を送出する。
    `__cause__`が無いため、以前の実装ではMALFORMED_RESPONSEへ分類できず
    OTHERになっていた。
    """

    exc = RuntimeError("Geminiから空の応答が返されました。")
    assert classify_ai_failure(exc) == "MALFORMED_RESPONSE"


def test_classify_ai_failure_detects_openai_empty_response():
    """openai_client.py版の空応答(原因例外なし)も同様にMALFORMED_RESPONSEへ
    分類する回帰テスト。"""

    exc = RuntimeError("OpenAIから空の応答が返されました。")
    assert classify_ai_failure(exc) == "MALFORMED_RESPONSE"


def test_judge_with_ai_classifies_gemini_connect_timeout_end_to_end():
    """Codexレビュー(PR #383)指摘#1の、実際の`GeminiProvider`/`GeminiClient`
    経路を通した再現確認(これまでの`test_classify_ai_failure_detects_
    gemini_connect_timeout_wrapped_in_urlerror`は手作りの例外チェーンのみ
    での確認だった)。

    Codexが指摘した通り「`URLError(TimeoutError('connection timed out'))`
    を送出するopener」を`GeminiProvider(opener=...)`経由で渡し、
    `judge_with_ai()`の最終結果までTIMEOUTに分類されることを確認する。
    """

    from ai_asset_platform.ai.providers.gemini_provider import GeminiProvider

    def _timeout_opener(request, timeout=None):
        raise urllib.error.URLError(TimeoutError("connection timed out"))

    provider = GeminiProvider(
        model="gemini-3-flash",
        api_key="dummy-key-for-test",
        opener=_timeout_opener,
    )

    result = judge_with_ai({"ticker": "7203.T"}, provider=provider)

    assert result.signal == "HOLD"
    assert result.available is False
    assert result.failure_category == "TIMEOUT"
    assert "connection timed out" not in result.reason


def test_judge_with_ai_reason_never_contains_credential_like_text():
    """信頼情報(APIキーなど)が万一例外メッセージに含まれていても、
    reasonへは一切転記しない(分類のみ記録する設計の回帰テスト)。"""

    class LeakyProvider:
        name = "leaky-ai"

        def evaluate(self, market_data):
            raise RuntimeError("Authorization: Bearer sk-SECRET-TOKEN-12345")

    result = judge_with_ai({}, provider=LeakyProvider())

    assert "SECRET" not in result.reason
    assert "sk-" not in result.reason


def test_judge_with_ai_does_not_leak_text_appended_to_not_configured_marker():
    """Codexレビュー(PR #383)指摘の回帰テスト: 「通信機能が未設定です」を
    含む例外文に、ダミーの機密情報らしき文字列を連結しても、その原文は
    reasonへ一切転記されない(部分一致ではなく完全一致でのみ、こちら側の
    固定文を安全に通す設計になっていることの確認)。"""

    class LeakyNotConfiguredProvider:
        name = "leaky-not-configured"

        def evaluate(self, market_data):
            raise RuntimeError(
                "Gemini通信機能が未設定です。"
                "API接続を設定するまでは安全なHOLDを使用します。"
                "api_key=sk-SECRET-TOKEN-12345"
            )

    result = judge_with_ai({}, provider=LeakyNotConfiguredProvider())

    assert result.signal == "HOLD"
    assert result.available is False
    assert "SECRET" not in result.reason
    assert "api_key" not in result.reason


def test_judge_with_ai_passes_through_exact_known_not_configured_message():
    """3プロバイダーの固定・既知の案内文そのものだけは、完全一致なので
    そのまま使われる(回帰: 正規のメッセージまで誤ってOTHER扱いしない)。"""

    class NotConfiguredProvider:
        name = "not-configured"

        def evaluate(self, market_data):
            raise RuntimeError(
                "Gemini通信機能が未設定です。"
                "API接続を設定するまでは安全なHOLDを使用します。"
            )

    result = judge_with_ai({}, provider=NotConfiguredProvider())

    assert result.reason == (
        "Gemini通信機能が未設定です。"
        "API接続を設定するまでは安全なHOLDを使用します。"
    )
