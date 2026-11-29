"""Tests for box_agent.llm.error_messages.humanize_llm_error."""

from types import SimpleNamespace

import httpx
import pytest

from box_agent.llm.error_messages import (
    classify_llm_error,
    client_error_details,
    extract_llm_error_code,
    humanize_llm_error,
    is_gateway_chat_url,
    is_retryable_llm_error,
    structured_llm_error,
)
from box_agent.retry import RetryExhaustedError, StreamInterrupted


class _FakeAPIError(Exception):
    """Mimic an openai/anthropic style exception with structured attrs."""

    def __init__(self, message, *, code=None, status_code=None, body=None):
        super().__init__(message)
        self.code = code
        self.status_code = status_code
        self.body = body


def test_content_filter_from_raw_string():
    exc = Exception(
        "Error code: 400 - {'error': {'code': 'content_filter', "
        "'message': 'Inappropriate input/output rejected for security reasons', "
        "'param': None, 'type': 'invalid_request_error'}}"
    )
    fe = classify_llm_error(exc)
    assert fe.category == "content_filter"
    assert "换个问题" in fe.message


def test_content_filter_is_soft():
    exc = Exception("content_filter triggered")
    assert classify_llm_error(exc).is_soft is True


def test_non_soft_errors_are_hard():
    for raw, _cat in (
        ("Rate limit reached", "rate_limit"),
        ("Incorrect API key", "auth"),
        ("Internal server error", "server_error"),
        ("totally novel boom", "unknown"),
    ):
        assert classify_llm_error(Exception(raw)).is_soft is False


def test_content_filter_from_attrs():
    exc = _FakeAPIError("bad request", code="content_filter", status_code=400)
    assert classify_llm_error(exc).category == "content_filter"


def test_auth_error():
    exc = _FakeAPIError("Incorrect API key provided", status_code=401)
    assert classify_llm_error(exc).category == "auth"


def test_rate_limit_error():
    exc = _FakeAPIError("Rate limit reached for requests", status_code=429)
    assert classify_llm_error(exc).category == "rate_limit"


_CHAT_URL = "https://xiaohuanxiong.com/api/web/llm/v2/chat/completions"


def _chat_error(body, *, url=_CHAT_URL, status=429):
    exc = _FakeAPIError("provider error", status_code=status, body=body)
    exc.response = httpx.Response(status, request=httpx.Request("POST", url), headers={"x-request-id": "req-1"})
    return exc


@pytest.mark.parametrize("code,shape", [
    (200103, "gateway"), (200108, "openai"), (200109, "openai"), (200110, "sdk"),
])
def test_main_chat_reports_gateway_display_text_verbatim(code, shape):
    # Include a classifier token and whitespace to prove that the message is
    # displayed as data and that the structured code controls classification.
    message = f"  服务端原文：content_filter [{code}] "
    body = {"code": str(code), "message": message}
    if shape == "gateway":
        body.update(message="limiter_request_error", details=message)
    elif shape == "openai":
        body = {"error": body}
    else:
        body["type"] = "rate_limit_error"
    exc = RetryExhaustedError(_chat_error(body), attempts=1)
    details = client_error_details(exc, SimpleNamespace(provider="openai", model="model"), chat=True)
    assert details["message"] == message
    assert details["category"] == details["reason"] == "rate_limit"
    assert details["code"] == code
    assert details["retryable"] is (code != 200109)
    assert details["requestId"] == "req-1"
    assert is_retryable_llm_error(exc, main_chat=True) is (code != 200109)


@pytest.mark.parametrize("body", [
    {"code": 200109, "message": "limiter_request_error"},
    {"code": 200109, "details": [], "message": "internal identifier"},
    {"code": 200109, "biz_code": "ban", "message": "internal identifier"},
    {"details": "unrelated outer detail", "error": {"code": 200109, "message": " "}},
])
def test_main_chat_ban_without_display_text_keeps_friendly_429_and_stops_retry(body):
    exc = _chat_error(body)
    details = client_error_details(exc, object(), chat=True)
    assert details["message"] == humanize_llm_error(_chat_error({}))
    assert details["code"] == 200109
    assert details["retryable"] is False
    assert not is_retryable_llm_error(exc, main_chat=True)


@pytest.mark.parametrize("chat,url,status,code", [
    (False, _CHAT_URL, 429, 200109),
    (True, _CHAT_URL, 503, 200109),
    (True, _CHAT_URL, 429, 200111),
    (True, _CHAT_URL.replace("xiaohuanxiong.com", "example.com"), 429, 200109),
    (True, _CHAT_URL.replace("chat/completions", "images/gen"), 429, 200109),
])
def test_unrelated_calls_keep_existing_provider_error_behavior(chat, url, status, code):
    exc = _chat_error({"error": {"code": code, "message": "来自服务端的文案"}}, url=url, status=status)
    details = client_error_details(exc, object(), chat=chat)
    assert details == structured_llm_error(exc)
    assert details["message"] != "来自服务端的文案"
    assert is_retryable_llm_error(exc, main_chat=chat)


def test_private_gateway_scopes_rate_limits_to_configured_service_path(monkeypatch):
    monkeypatch.setenv("RACCOON_PRIVATE_DEPLOYMENT", "true")
    monkeypatch.setenv("RACCOON_PRIVATE_OFFICE_URL", "https://tenant.example/office")
    assert is_gateway_chat_url("https://tenant.example/office/api/web/llm/v2/chat/completions")
    assert not is_gateway_chat_url("https://tenant.example/other/api/web/llm/v2/chat/completions")
    assert not is_gateway_chat_url(_CHAT_URL)


def test_bad_request_with_status_digits_in_request_id_is_not_rate_limited():
    exc = _FakeAPIError(
        "Error code: 400 - A parameter specified in the request is not valid "
        "Request id: 0217932929879831cb6d3ad1bdd7a7436196dd041d7fa42685429",
        status_code=400,
        body={"error": {"code": "400", "message": "A parameter specified in the request is not valid"}},
    )
    assert classify_llm_error(exc).category == "unknown"


def test_quota_error():
    exc = Exception("You exceeded your current quota, please check your billing")
    assert classify_llm_error(exc).category == "quota"


def test_points_insufficient_error_preserves_structured_business_code():
    exc = _FakeAPIError(
        "Bad request",
        status_code=400,
        body={"error": {"code": "1000007", "message": "insufficient_points"}},
    )

    assert classify_llm_error(exc).category == "quota"
    assert extract_llm_error_code(exc) == 1000007


@pytest.mark.parametrize("body", [
    {"code": "Arrearage", "message": "Access denied"},
    {"error": {"code": "Arrearage", "type": "Arrearage", "message": "Access denied"}},
    '{"error": {"code": "Arrearage", "message": "Access denied"}}',
])
def test_arrearage_code_reports_quota_despite_access_denied_message(body):
    exc = _FakeAPIError("Access denied, please make sure your account is in good standing.",
                        status_code=400, body=body)
    details = structured_llm_error(exc, provider="openai", model="qwen-plus")

    assert details["category"] == "quota"
    assert details["reason"] == "quota"
    assert details["code"] == "Arrearage"
    assert details["httpStatus"] == 400
    assert details["retryable"] is False
    assert "欠费" in details["message"]
    assert "403" not in details["message"]


@pytest.mark.parametrize("code", ["Arrearage", " arrearage ", "insufficient_quota", 1000007])
def test_structured_quota_code_overrides_generic_permission_text(code):
    exc = _FakeAPIError("Access denied", code=code, status_code=400)
    assert classify_llm_error(exc).category == "quota"


def test_wrapped_arrearage_preserves_quota_and_request_id():
    inner = _FakeAPIError("Access denied", status_code=400, body={
        "error": {"code": "Arrearage", "type": "Arrearage"},
        "request_id": "arrearage-request-1",
    })
    details = structured_llm_error(RetryExhaustedError(inner, attempts=3))

    assert details["category"] == "quota"
    assert details["code"] == "Arrearage"
    assert details["type"] == "Arrearage"
    assert details["httpStatus"] == 400
    assert details["requestId"] == "arrearage-request-1"
    assert details["retryable"] is False


@pytest.mark.parametrize("code", ["permission_denied", "PermissionDenied", 403])
def test_structured_permission_code_overrides_generic_billing_text(code):
    exc = _FakeAPIError("Access denied; check billing permissions", code=code, status_code=403)
    assert classify_llm_error(exc).category == "permission"


@pytest.mark.parametrize("code", [None, "unknown_error", "not_arrearage"])
def test_unrecognized_code_keeps_permission_before_quota_text(code):
    exc = _FakeAPIError("Access denied; check billing", code=code, status_code=403)
    assert classify_llm_error(exc).category == "permission"


@pytest.mark.parametrize("code, status", [(403, 403), ("403", 403), (500, 500), ("500", 500)])
def test_http_style_code_keeps_content_filter_as_soft_refusal(code, status):
    exc = _FakeAPIError("data_inspection_failed: inappropriate content",
                        code=code, status_code=status)
    friendly = classify_llm_error(exc)
    details = structured_llm_error(exc)

    assert friendly.category == "content_filter"
    assert friendly.is_soft is True
    assert details["httpStatus"] == status
    assert details["code"] == int(code)


@pytest.mark.parametrize("code, status, message, category", [
    ("403", 403, "model qwen3.7-plus1 is not supported", "model_configuration"),
    ("500", 500, "maximum context length exceeded", "context_length"),
])
def test_http_style_code_keeps_specific_text_classification(code, status, message, category):
    exc = _FakeAPIError(message, code=code, status_code=status)
    assert classify_llm_error(exc).category == category


@pytest.mark.parametrize("code", ["billing", "balance"])
def test_generic_billing_words_are_not_prioritized_as_business_codes(code):
    exc = _FakeAPIError("Access denied", code=code, status_code=400)
    assert classify_llm_error(exc).category == "permission"


@pytest.mark.parametrize("code, category", [
    ("data_inspection_failed", "content_filter"),
    ("insufficient_points", "quota"),
    ("model_not_found", "model_not_found"),
    ("unsupported_parameter", "unsupported_parameter"),
])
def test_recognized_business_code_overrides_generic_access_denied(code, category):
    exc = _FakeAPIError("Access denied", code=code, status_code=400)
    friendly = classify_llm_error(exc)
    assert friendly.category == category
    assert friendly.is_soft is (category == "content_filter")


def test_error_code_extraction_does_not_parse_unstructured_message_text():
    assert extract_llm_error_code(Exception("request failed with code 1000007")) is None


def test_context_length_error():
    exc = Exception("This model's maximum context length is 128000 tokens")
    assert classify_llm_error(exc).category == "context_length"


def test_unsupported_token_parameter_is_not_context_length_error():
    message = (
        "Unsupported parameter: 'max_tokens' is not supported with this model. "
        "Use 'max_completion_tokens' instead."
    )
    for exc in (
        Exception(message),
        _FakeAPIError("bad request", status_code=400, body={"error": {
            "message": message, "code": "unsupported_parameter",
            "param": "max_tokens", "type": "invalid_request_error",
        }}),
    ):
        details = structured_llm_error(exc, provider="openai", model="gpt-6-sol/azure_L/qwb")
        assert details["category"] == "unsupported_parameter"
        assert details["retryable"] is False
        assert "参数" in details["message"]
        assert "对话内容过长" not in details["message"]


def test_token_parameter_name_alone_does_not_imply_context_overflow():
    exc = Exception("max_tokens must be a positive integer")
    assert classify_llm_error(exc).category != "context_length"


def test_actual_context_overflow_with_max_tokens_keeps_context_category():
    exc = Exception("messages + max_tokens exceed the maximum context length")
    assert classify_llm_error(exc).category == "context_length"


def test_sensenova_prompt_token_limit_error_is_concise_and_actionable():
    exc = _FakeAPIError(
        (
            "Error code: 400 - {'error': {'code': '400', 'message': \""
            "litellm.BadRequestError: Custom_raccoonException - the input prompt "
            "token len 319439 + max_new_tokens 63999 > 262144No fallback model "
            "group found for original model_group=sn-sensenova-6-8-flash-lite.\"}}"
        ),
        status_code=400,
        body={
            "error": {
                "code": "400",
                "message": (
                    "litellm.BadRequestError: Custom_raccoonException - the input "
                    "prompt token len 319439 + max_new_tokens 63999 > 262144No "
                    "fallback model group found for original "
                    "model_group=sn-sensenova-6-8-flash-lite."
                ),
            }
        },
    )

    details = structured_llm_error(
        exc,
        provider="openai",
        model="sn-sensenova-6-8-flash-lite",
    )

    assert details["category"] == "context_length"
    assert details["reason"] == "context_length"
    assert details["code"] == 400
    assert details["httpStatus"] == 400
    assert details["retryable"] is False
    assert details["actualInputTokens"] == 319_439
    assert details["contextWindowTokens"] == 262_144
    assert details["message"] == (
        "当前对话内容过长，超出所选模型可处理的上限。"
        "请新建会话，或精简历史消息、附件和本次输入后重试。"
    )
    assert "Error code" not in str(details["message"])
    assert "fallback model group" not in str(details["message"])


def test_server_error():
    exc = _FakeAPIError("Internal server error", status_code=500)
    assert classify_llm_error(exc).category == "server_error"


def test_model_not_found_beats_endpoint_404():
    exc = _FakeAPIError(
        "Error code: 404 - {'error': {'code': 'model_not_found'}}",
        code="model_not_found",
        status_code=404,
    )
    fe = classify_llm_error(exc)
    assert fe.category == "model_not_found"
    assert "model" in fe.message


def test_unsupported_model_returns_structured_configuration_error():
    exc = _FakeAPIError(
        "Error code: 400 - {'error': {'code': 'invalid_parameter_error', "
        "'message': 'model `qwen3.7-plus1` is not supported.', "
        "'param': None, 'type': 'invalid_request_error'}, "
        "'request_id': '959710cc-09b9-995b-adee-dddb692b43cc'}",
        status_code=400,
        body={
            "error": {
                "code": "invalid_parameter_error",
                "message": "model `qwen3.7-plus1` is not supported.",
                "param": None,
                "type": "invalid_request_error",
            },
            "request_id": "959710cc-09b9-995b-adee-dddb692b43cc",
        },
    )

    details = structured_llm_error(
        exc,
        provider="anthropic",
        model="qwen3.7-plus1",
    )

    assert details == {
        "source": "llm_provider",
        "category": "model_configuration",
        "reason": "model_not_supported",
        "code": "invalid_parameter_error",
        "type": "invalid_request_error",
        "httpStatus": 400,
        "provider": "anthropic",
        "model": "qwen3.7-plus1",
        "message": (
            "当前配置的模型 `qwen3.7-plus1` 不受支持。"
            "请检查 model 名称及其与当前 `anthropic` provider 的兼容性。"
        ),
        "retryable": False,
        "requestId": "959710cc-09b9-995b-adee-dddb692b43cc",
    }
    assert "Error code" not in str(details["message"])


def test_structured_error_extracts_request_id_from_response_headers():
    exc = _FakeAPIError("Bad request", status_code=400)
    exc.response = SimpleNamespace(headers={"x-request-id": "provider-request-1"})

    details = structured_llm_error(exc)

    assert details["requestId"] == "provider-request-1"


def test_supported_model_names_mismatch_is_model_configuration_error():
    exc = _FakeAPIError(
        "Error code: 400",
        status_code=400,
        body={
            "error": {
                "message": (
                    "The supported API model names are deepseek-v4-pro, "
                    "deepseek-v4-flash, and deepseek-v4-flash-vision-exp, "
                    "but you passed deepseek-v4-pro1."
                ),
                "type": "invalid_request_error",
                "param": None,
                "code": "invalid_request_error",
            }
        },
    )

    details = structured_llm_error(
        exc,
        provider="openai",
        model="deepseek-v4-pro1",
    )

    assert details["category"] == "model_configuration"
    assert details["reason"] == "model_not_supported"
    assert details["code"] == "invalid_request_error"
    assert details["type"] == "invalid_request_error"
    assert details["retryable"] is False
    assert details["message"] == (
        "当前配置的模型 `deepseek-v4-pro1` 不受支持。"
        "请检查 model 名称及其与当前 `openai` provider 的兼容性。"
    )


def test_endpoint_404_suggests_provider_protocol_mismatch():
    exc = _FakeAPIError("404 page not found", status_code=404)
    fe = classify_llm_error(exc)
    assert fe.category == "endpoint_not_found"
    assert "api_base" in fe.message
    assert "provider" in fe.message
    assert "xiaohuanxiong.com/api/web/llm/v2" in fe.message
    assert "provider: openai" in fe.message


def test_unwraps_retry_exhausted():
    inner = _FakeAPIError("content_filter triggered", code="content_filter")
    wrapped = RetryExhaustedError(inner, attempts=3)
    assert classify_llm_error(wrapped).category == "content_filter"


def test_unwraps_stream_interrupted():
    inner = Exception("rate limit exceeded (429)")
    wrapped = StreamInterrupted(inner, partial_text="hi")
    assert classify_llm_error(wrapped).category == "rate_limit"


def test_unknown_falls_back_to_trimmed_raw():
    exc = Exception("some totally novel boom")
    fe = classify_llm_error(exc)
    assert fe.category == "unknown"
    assert "some totally novel boom" in fe.message


def test_unknown_long_message_is_truncated():
    exc = Exception("x" * 5000)
    msg = humanize_llm_error(exc)
    assert msg.endswith("…")
    assert len(msg) < 400


def test_no_raw_json_blob_in_content_filter_message():
    exc = Exception(
        "Error code: 400 - {'error': {'code': 'content_filter', 'message': 'x'}}"
    )
    msg = humanize_llm_error(exc)
    assert "{" not in msg and "error code" not in msg.lower()


# ── Bulletproofing: error-handling code must never raise ──────────────────


class _ExplodingStr(Exception):
    """An exception whose __str__ itself raises — must not crash classification."""

    def __str__(self):
        raise RuntimeError("boom in __str__")


class _ExplodingAttr(Exception):
    """An exception whose attributes raise on access."""

    @property
    def code(self):
        raise RuntimeError("boom in code")

    @property
    def status_code(self):
        raise RuntimeError("boom in status_code")

    @property
    def body(self):
        raise RuntimeError("boom in body")


class _ExplodingBodyRepr:
    """An object that raises on str()/repr() — used as a .body value."""

    def __str__(self):
        raise RuntimeError("boom")

    __repr__ = __str__


class _BodyAttrError(Exception):
    def __init__(self):
        super().__init__("wrapper")
        self.body = _ExplodingBodyRepr()


def test_exploding_str_does_not_raise():
    fe = classify_llm_error(_ExplodingStr())
    assert isinstance(fe.message, str) and fe.message
    assert fe.category == "unknown"


def test_exploding_attrs_do_not_raise():
    fe = classify_llm_error(_ExplodingAttr("rate limit reached"))
    # str() still works here, so the rate_limit token is found.
    assert fe.category == "rate_limit"


def test_exploding_body_value_does_not_raise():
    fe = classify_llm_error(_BodyAttrError())
    assert isinstance(fe.message, str) and fe.message


def test_humanize_never_raises_on_weird_input():
    for weird in (_ExplodingStr(), _ExplodingAttr("x"), _BodyAttrError(),
                  Exception(""), RuntimeError()):
        msg = humanize_llm_error(weird)
        assert isinstance(msg, str) and msg  # always non-empty string


def test_structured_error_never_raises_on_weird_input():
    details = structured_llm_error(_ExplodingAttr("x"))
    assert details["source"] == "llm_provider"
    assert isinstance(details["message"], str) and details["message"]


def test_self_referential_last_exception_does_not_loop():
    exc = Exception("rate limit")
    exc.last_exception = exc  # pathological self-reference
    fe = classify_llm_error(exc)
    assert fe.category == "rate_limit"


def test_empty_exception_falls_back_to_generic():
    msg = humanize_llm_error(Exception(""))
    assert "模型调用失败" in msg or "请稍后重试" in msg


def test_hosted_auth_errors_keep_canonical_message():
    from box_agent.auth import HostedAuthRequiredError, HostedAuthRefreshError
    from box_agent.llm.error_messages import classify_llm_error, humanize_llm_error

    for exc in (
        HostedAuthRequiredError("登录态已过期，请重新登录"),
        HostedAuthRefreshError("登录态已过期，请重新登录"),
        HostedAuthRequiredError("未登录，请通过客户端登录后再试"),
    ):
        assert classify_llm_error(exc).message == str(exc)
        assert humanize_llm_error(exc) == str(exc)
        assert "API 密钥" not in humanize_llm_error(exc)


@pytest.mark.parametrize(("message", "status", "expected"), [
    ("prompt is too long: 210,000 tokens > 200,000 maximum", 413, (210_000, 200_000)),
    ("This model's maximum context length is 128000 tokens. However, your messages resulted in 130500 tokens.", 400,
     (130_500, 128_000)),
    ("This model's maximum context length is 128000 tokens. However, you requested 130500 tokens "
     "(125000 in the messages, 5500 in the completion).", 400, (125_000, 128_000)),
    ("This model's maximum context length is 32768 tokens. However, you requested 40000 tokens "
     "(36000 in the messages, 4000 in the completion).", 400, (36_000, 32_768)),
    ("This model's maximum context length is 2048 tokens. However, you requested 2074 tokens in the messages, "
     "Please reduce the length of the messages.", 400, (2_074, 2_048)),
    ("`inputs` tokens + `max_new_tokens` must be <= 32768. Given: 36000 `inputs` tokens and 4000 `max_new_tokens`",
     422, (36_000, 32_768)),
    ("`inputs` must have less than 32768 tokens. Given: 36000", 422, (36_000, 32_768, "inputLimitTokens")),
    ("the input prompt token len 243000 + max_new_tokens 63999 > 262144No fallback model", 400, (243_000, 262_144)),
])
def test_context_error_reports_actual_input_and_window_without_counting_requested_output(message, status, expected):
    error = _FakeAPIError("bad request", status_code=status, body={"error": {"message": message}})
    details = structured_llm_error(RetryExhaustedError(error, attempts=1))
    actual, limit, key = (*expected, "contextWindowTokens")[:3]
    other = "inputLimitTokens" if key == "contextWindowTokens" else "contextWindowTokens"
    assert details["category"] == "context_length"
    assert (details["actualInputTokens"], details[key]) == (actual, limit)
    assert other not in details


@pytest.mark.parametrize(("message", "key", "limit"), [
    ("Range of input length should be [1, 129024]", "inputLimitTokens", 129_024),
    ("`inputs` tokens + `max_new_tokens` must be <= 32768", "contextWindowTokens", 32_768),
    ("exceeded model token limit: 262144", "contextWindowTokens", 262_144),
    ("Invalid request: Your request exceeded model token limit: 262144 (requested: 269030)",
     "contextWindowTokens", 262_144),
    ("Your request exceeded model token limit", None, None),
    ("Prompt exceeds max length", None, None),
    ("input length exceeds", None, None),
    ("maximum input length", None, None),
    ("maximum input length is 16,384 tokens", "inputLimitTokens", 16_384),
])
def test_context_error_reports_only_known_token_counts(message, key, limit):
    details = structured_llm_error(_FakeAPIError(message, status_code=400))
    assert details["category"] == "context_length"
    assert details["retryable"] is False
    assert "actualInputTokens" not in details
    for name in ("contextWindowTokens", "inputLimitTokens"):
        assert details.get(name) == (limit if name == key else None)


def test_glm_prompt_limit_business_code_classifies_without_prose():
    error = _FakeAPIError("bad request", status_code=400, body={"error": {"code": "1261"}})
    assert structured_llm_error(error)["category"] == "context_length"


def test_deepseek_input_token_limit_prose_distinguishes_it_from_quota_errors():
    error = _FakeAPIError("bad request", status_code=400, body={"error": {
        "type": "api_error",
        "code": "quota_limit_reached",
        "message": "Input token exceed the limit (request id: abc123)",
    }})
    details = structured_llm_error(error)
    assert details["category"] == "context_length"
    assert "actualInputTokens" not in details
    assert "contextWindowTokens" not in details
    assert "inputLimitTokens" not in details


@pytest.mark.parametrize(("message", "status", "category"), [
    ("request body exceeds maximum size", 413, "request_body_too_large"),
    ("Request body too large: input length exceeds 10 MiB", 413, "request_body_too_large"),
    ("Payload too large: Range of input length should be [1, 129024]", 413, "request_body_too_large"),
    ("413 Request Too Large", 413, "request_body_too_large"),
    ("tool schema description too long", 400, "unknown"),
    ("Invalid 'tools[0].function.name': string too long", 400, "unknown"),
    ("Input tokens exceed the monthly usage limit", 400, "unknown"),
    ("`max_new_tokens` must be <= 4096. Given: 10000", 422, "unknown"),
])
def test_non_context_request_size_errors_do_not_imply_overflow(message, status, category):
    details = structured_llm_error(_FakeAPIError(message, status_code=status))
    assert details["category"] == category
    assert "actualInputTokens" not in details
    assert "contextWindowTokens" not in details
    assert "inputLimitTokens" not in details
