import json

from yaic.vlm_client import (
    VlmClient,
    _detect_image_mime,
    _extract_json_object,
    _strip_json_fence,
    _strip_think_block,
)


def test_extract_content_json_from_list():
    client = VlmClient(api_key="key", endpoint="http://example", language="en")
    data = {
        "choices": [
            {
                "message": {
                    "content": [
                        {"type": "text", "text": "{\"label\":\"cat\"}"}
                    ]
                }
            }
        ]
    }

    assert client._extract_content_json(data) == {"label": "cat"}


def test_extract_content_json_from_string_fence():
    client = VlmClient(api_key="key", endpoint="http://example", language="en")
    data = {
        "choices": [
            {
                "message": {
                    "content": "```json\n{\"label\":\"person\",\"confidence\":0.9}\n```"
                }
            }
        ]
    }

    assert client._extract_content_json(data) == {"label": "person", "confidence": 0.9}


def test_strip_json_fence():
    fenced = "```json\n{\"ok\":true}\n```"
    assert _strip_json_fence(fenced) == "{\"ok\":true}"


def test_strip_think_block_removes_thinking():
    text = "<think>some reasoning</think>\n{\"label\":\"person\"}"
    assert _strip_think_block(text) == "{\"label\":\"person\"}"


def test_strip_think_block_multiline():
    text = "<think>multi\nline\nthinking</think>{\"ok\":true}"
    assert _strip_think_block(text) == "{\"ok\":true}"


def test_strip_think_block_no_think():
    text = "{\"label\":\"cat\"}"
    assert _strip_think_block(text) == "{\"label\":\"cat\"}"


def test_extract_json_object_from_text():
    text = "prefix {\"ok\": true} suffix"
    assert json.loads(_extract_json_object(text)) == {"ok": True}


def test_extract_content_json_with_think_block():
    client = VlmClient(api_key="key", endpoint="http://example", language="en")
    data = {
        "choices": [
            {
                "message": {
                    "content": "<think>reasoning</think>\n{\"label\":\"person\",\"confidence\":0.9}"
                }
            }
        ]
    }

    assert client._extract_content_json(data) == {
        "label": "person",
        "confidence": 0.9,
    }


def test_extract_content_json_recovers_malformed_json():
    client = VlmClient(api_key="key", endpoint="http://example", language="en")
    data = {
        "choices": [
            {
                "message": {
                    "content": '{"label":"person","confidence":0.82,"person":{"count":1,"description":"courier"'
                }
            }
        ]
    }

    assert client._extract_content_json(data) == {
        "label": "person",
        "confidence": 0.82,
        "person": {"count": 1, "description": "courier"},
    }


def test_post_image_includes_temperature(monkeypatch):
    captured = {}

    class FakeResponse:
        status_code = 200
        text = '{"choices":[{"message":{"content":"{\\"label\\":\\"cat\\"}"}}]}'

        def raise_for_status(self):
            return None

        def json(self):
            return {"choices": [{"message": {"content": "{\"label\":\"cat\"}"}}]}

    def fake_post(url, json=None, headers=None, timeout=None):
        captured["url"] = url
        captured["json"] = json
        captured["headers"] = headers
        captured["timeout"] = timeout
        return FakeResponse()

    monkeypatch.setattr("yaic.vlm_client.requests.post", fake_post)

    client = VlmClient(
        api_key="key",
        endpoint="http://example",
        language="en",
        temperature=0.25,
    )

    assert client._post_image(b"image-bytes", prompt="prompt") == {"label": "cat"}
    assert captured["json"]["temperature"] == 0.25
    image_url = captured["json"]["messages"][0]["content"][0]["image_url"]["url"]
    assert isinstance(image_url, str)
    assert image_url.startswith("data:image/")


def test_post_image_sends_x_title_header(monkeypatch):
    captured = {}

    class FakeResponse:
        status_code = 200
        text = ""

        def raise_for_status(self):
            return None

        def json(self):
            return {"choices": [{"message": {"content": "{\"label\":\"cat\"}"}}]}

    def fake_post(url, json=None, headers=None, timeout=None):
        captured["headers"] = headers
        return FakeResponse()

    monkeypatch.setattr("yaic.vlm_client.requests.post", fake_post)

    client = VlmClient(api_key="key", endpoint="http://example", language="en")
    client._post_image(b"image-bytes", prompt="prompt")

    assert captured["headers"].get("X-Title") == "YAIC"


def test_default_prompt_no_think_prefix():
    client = VlmClient(api_key="key", endpoint="http://example", language="en")
    assert not client._default_prompt().startswith("/no_think")


def test_detail_prompt_no_think_prefix():
    client = VlmClient(api_key="key", endpoint="http://example", language="en")
    assert not client._detail_prompt().startswith("/no_think")


def test_detect_image_mime():
    png = b"\x89PNG\r\n\x1a\n" + b"data"
    jpeg = b"\xff\xd8" + b"data"
    assert _detect_image_mime(png) == "image/png"
    assert _detect_image_mime(jpeg) == "image/jpeg"


def test_transport_retry_logs_safe_reason_and_uses_separate_timeouts(monkeypatch, caplog):
    import logging
    import requests
    from yaic.metrics import Metrics

    response = requests.Response()
    response.status_code = 200
    response._content = json.dumps({"choices": [{"message": {"content": '{"label":"empty","person":{"count":0}}'}}]}).encode()
    attempts, sleeps = [], []
    def post(*args, **kwargs):
        attempts.append(kwargs)
        if len(attempts) == 1:
            raise requests.ReadTimeout("private-url?token=private-api-key")
        return response
    monkeypatch.setattr("yaic.vlm_client.requests.post", post)
    monkeypatch.setattr("yaic.vlm_client.time.sleep", sleeps.append)
    caplog.set_level(logging.INFO)
    metrics = Metrics()
    client = VlmClient("private-api-key", timeout=60, metrics=metrics)
    assert client._post_image(b"private-image", None)["label"] == "empty"
    assert len(attempts) == 2 and sleeps == [1.0]
    assert all(attempt["timeout"] == (10.0, 60) for attempt in attempts)
    assert "error_type=ReadTimeout" in caplog.text
    assert "elapsed_seconds=" in caplog.text
    assert "operation=classify" in caplog.text
    assert "private-api-key" not in caplog.text
    assert "private-image" not in caplog.text
    assert metrics.registry.get_sample_value("yaic_vlm_requests_total", {"operation": "classify", "outcome": "transport_error"}) == 1


def test_transport_exhaustion_is_bounded_and_safe_for_all_operations(monkeypatch, caplog):
    import logging
    import traceback
    import pytest
    import requests

    caplog.set_level(logging.INFO)
    for operation in ("classify", "role", "verify_identity"):
        attempts, sleeps = [], []
        def post(*args, **kwargs):
            attempts.append(kwargs)
            raise requests.ReadTimeout("private-url?token=private-api-key")
        monkeypatch.setattr("yaic.vlm_client.requests.post", post)
        monkeypatch.setattr("yaic.vlm_client.time.sleep", sleeps.append)
        client = VlmClient("private-api-key", max_retries=2, timeout=2)
        with pytest.raises(requests.RequestException) as caught:
            if operation == "verify_identity":
                client.verify_same_person(b"ref", b"query", "private-name")
            else:
                client._post_image(b"private-image", "prompt", operation=operation)
        assert len(attempts) == 2 and sleeps == [1.0]
        assert all(attempt["timeout"] == (2, 2) for attempt in attempts)
        assert "private-api-key" not in "".join(traceback.format_exception(caught.value))
        assert "operation=" + operation in caplog.text
    assert "private-api-key" not in caplog.text
    assert "private-name" not in caplog.text


def test_http_auth_failure_is_not_retried_or_leaked(monkeypatch, caplog):
    import traceback
    import pytest
    import requests

    for operation in ("classify", "verify_identity"):
        response = requests.Response()
        response.status_code = 401
        response.url = "https://example.test/private-api-key"
        response._content = b'{}'
        attempts = []
        def post(*args, **kwargs):
            attempts.append(kwargs)
            return response
        monkeypatch.setattr("yaic.vlm_client.requests.post", post)
        client = VlmClient("private-api-key")
        with pytest.raises(requests.HTTPError) as caught:
            if operation == "verify_identity":
                client.verify_same_person(b"ref", b"query", "private-name")
            else:
                client._post_image(b"image", None)
        assert len(attempts) == 1
        assert "401" in str(caught.value)
        assert "private-api-key" not in "".join(traceback.format_exception(caught.value))
    assert "private-api-key" not in caplog.text


import pytest


@pytest.mark.parametrize('operation', ['classify', 'role', 'verify_identity'])
@pytest.mark.parametrize('status', [429, 500, 502, 503, 504, 599])
def test_retryable_http_status_honors_retry_after(monkeypatch, operation, status):
    import requests
    responses = []
    for code in (status, 200):
        response = requests.Response()
        response.status_code = code
        response.headers['Retry-After'] = '7'
        response._content = json.dumps({'choices': [{'message': {'content': '{"label":"empty"}'}}]}).encode()
        responses.append(response)
    attempts, sleeps = [], []
    def post(*args, **kwargs):
        attempts.append(kwargs)
        return responses.pop(0)
    monkeypatch.setattr('yaic.vlm_client.requests.post', post)
    monkeypatch.setattr('yaic.vlm_client.time.sleep', sleeps.append)
    client = VlmClient('secret')
    if operation == 'verify_identity':
        client.verify_same_person(b'ref', b'query', 'name')
    else:
        client._post_image(b'image', None, operation=operation)
    assert len(attempts) == 2
    assert sleeps == [7]


@pytest.mark.parametrize('header,expected', [(None, 1), ('invalid', 1), ('-9', 1), ('0', 1),
    ('Thu, 01 Jan 1970 00:16:50 GMT', 10), ('Thu, 01 Jan 1970 00:16:00 GMT', 1)])
def test_retry_after_date_and_invalid_values(monkeypatch, header, expected):
    import requests
    monkeypatch.setattr('yaic.vlm_client.time.time', lambda: 1000)
    response = requests.Response()
    response.status_code = 503
    response._content = b'{}'
    if header is not None:
        response.headers['Retry-After'] = header
    attempts, sleeps = [], []
    def post(*args, **kwargs):
        attempts.append(1)
        return response
    monkeypatch.setattr('yaic.vlm_client.requests.post', post)
    monkeypatch.setattr('yaic.vlm_client.time.sleep', sleeps.append)
    client = VlmClient('secret', max_retries=2)
    with pytest.raises(requests.HTTPError) as caught:
        client._post_image(b'image', None)
    assert len(attempts) == 2 and sleeps == [expected]
    assert caught.value.attempts == 2
    assert caught.value.status_code == 503


def test_http_and_transport_failures_share_attempt_budget(monkeypatch):
    import requests
    response = requests.Response()
    response.status_code = 429
    response.headers['Retry-After'] = '3'
    response._content = b'{}'
    attempts, sleeps = [], []
    def post(*args, **kwargs):
        attempts.append(1)
        if len(attempts) == 2:
            raise requests.ReadTimeout('secret')
        return response
    monkeypatch.setattr('yaic.vlm_client.requests.post', post)
    monkeypatch.setattr('yaic.vlm_client.time.sleep', sleeps.append)
    with pytest.raises(requests.HTTPError) as caught:
        VlmClient('secret')._post_image(b'image', None)
    assert len(attempts) == 3 and sleeps == [3, 2]
    assert caught.value.attempts == 3


@pytest.mark.parametrize('operation', ['classify', 'verify_identity'])
def test_format_fallback_counts_against_http_budget(monkeypatch, operation):
    import requests
    attempts, sleeps = [], []
    def post(*args, **kwargs):
        attempts.append(kwargs['json'])
        response = requests.Response()
        response.status_code = 400 if 'response_format' in kwargs['json'] else 503
        response._content = b'{}'
        return response
    monkeypatch.setattr('yaic.vlm_client.requests.post', post)
    monkeypatch.setattr('yaic.vlm_client.time.sleep', sleeps.append)
    with pytest.raises(requests.HTTPError):
        client = VlmClient('secret')
        if operation == 'verify_identity':
            client.verify_same_person(b'ref', b'query', 'name')
        else:
            client._post_image(b'image', None)
    assert len(attempts) == 3
    assert 'response_format' in attempts[0]
    assert all('response_format' not in payload for payload in attempts[1:])


def test_classify_image_preserves_direction_per_person(monkeypatch):
    client = VlmClient(api_key="key", endpoint="http://example", language="ru")

    def post_image(image_bytes, prompt, operation="classify"):
        if operation == "classify":
            return {"label": "person", "person": {"count": 4}}
        return {
            "label": "person",
            "person": {
                "count": 4,
                "details": [
                    {"direction": "departing"},
                    {"direction": "approaching"},
                    {"direction": "sideways"},
                    {},
                ],
            },
        }

    monkeypatch.setattr(client, "_post_image", post_image)
    details = client.classify_image(b"frame").to_payload()["person"]["details"]
    assert [person["direction"] for person in details] == [
        "departing", "approaching", "unknown", "unknown",
    ]


def test_classify_image_checks_single_person_orientation(monkeypatch):
    client = VlmClient(api_key="key", endpoint="http://example", language="ru")

    def post_image(image_bytes, prompt, operation="classify"):
        if operation == "direction":
            return {"orientations": ["back"]}
        return {"label": "person", "person": {"count": 1, "description": "Человек"}}

    monkeypatch.setattr(client, "_post_image", post_image)
    person = client.classify_image(b"frame").to_payload()["person"]
    assert person["details"][0]["direction"] == "departing"
    assert "Отходит от двери." in person["description"]
