import json
from types import SimpleNamespace
from dataclasses import dataclass

import pytest
import threading

from yaic.config import Config
from yaic.mqtt_client import MqttClient
from yaic.processor import ProcessingResult


class DummyProcessor:
    def __init__(self) -> None:
        self.calls = []

    def process_message(self, payload: bytes, source_id: str) -> ProcessingResult:
        self.calls.append((payload, source_id))
        return ProcessingResult(
            payload={
                "label": "ok",
                "confidence": 0.5,
                "person": {},
                "source": source_id,
            },
            image_bytes=f"img-{source_id}".encode("utf-8"),
            people=(),
        )


class FakeMqttClient:
    def __init__(self) -> None:
        self.published = []
        self.subscriptions = []

    def publish(self, topic, payload=None, qos=0, retain=False):
        self.published.append(
            {"topic": topic, "payload": payload, "qos": qos, "retain": retain}
        )
        return SimpleNamespace(rc=0)

    def subscribe(self, topic, qos=0, options=None):
        self.subscriptions.append((topic, options.QoS if options is not None else qos))

    def connect_async(self, host, port, keepalive=60):
        return None

    def loop_start(self):
        return None

    def disconnect(self):
        return None

    def loop_stop(self):
        return None

    def reconnect_delay_set(self, min_delay, max_delay):
        return None


@dataclass
class FakeMessage:
    topic: str
    payload: bytes


def build_config() -> Config:
    return Config(
        mqtt_host="host",
        mqtt_port=1883,
        mqtt_topic_in="yaic/input/+/image",
        mqtt_topic_out="yaic/output",
        mqtt_topic_status="yaic/status",
        mqtt_topic_log="yaic/log",
        vlm_api_key="key",
        vlm_endpoint="http://example",
        vlm_model="model",
        log_level="INFO",
        yaic_language="en",
        inference_timeout=60.0,
        inference_temperature=0.1,
    )


def test_subscribes_to_input_mask(monkeypatch, make_client):
    fake_client = FakeMqttClient()
    monkeypatch.setattr("paho.mqtt.client.Client", lambda: fake_client)

    mqtt_client = make_client(build_config(), DummyProcessor())
    mqtt_client._on_connect(fake_client, None, {}, 0)

    assert ("yaic/input/+/image", 1) in fake_client.subscriptions
    assert ("yaic/status/+", 1) in fake_client.subscriptions


def test_handles_multiple_sources(monkeypatch, make_client):
    fake_client = FakeMqttClient()
    monkeypatch.setattr("paho.mqtt.client.Client", lambda: fake_client)

    processor = DummyProcessor()
    mqtt_client = make_client(build_config(), processor)
    mqtt_client._on_connect(fake_client, None, {}, 0)

    mqtt_client._on_message(
        fake_client, None, FakeMessage(topic="yaic/input/cam1/image", payload=b"img1")
    )
    mqtt_client._jobs.join()
    mqtt_client._on_message(
        fake_client,
        None,
        FakeMessage(topic="yaic/input/front_door/image", payload=b"img2"),
    )
    mqtt_client._jobs.join()

    topics = {item["topic"] for item in fake_client.published}
    assert "yaic/output" in topics
    assert topics == {
        "yaic/output", "yaic/status/cam1", "yaic/status/front_door",
        "yaic/status/cam1/operation", "yaic/status/front_door/operation",
    }

    payloads = [
        json.loads(item["payload"])
        for item in fake_client.published
        if item["topic"] == "yaic/output"
    ]
    assert {payload["source"] for payload in payloads} == {"cam1", "front_door"}

def test_custom_input_template_publishes_only_configured_topics(monkeypatch, make_client):
    from dataclasses import replace
    fake=FakeMqttClient()
    monkeypatch.setattr('paho.mqtt.client.Client',lambda:fake)
    processor=DummyProcessor()
    config=replace(build_config(),mqtt_topic_in='isolated/probe/+/photo',
                   mqtt_topic_out='isolated/result',mqtt_topic_status='isolated/status')
    client=make_client(config,processor)
    client._on_message(fake,None,FakeMessage('yaic/input/door/image',b'wrong'))
    client._jobs.join()
    assert processor.calls==[]
    client._on_message(fake,None,FakeMessage('isolated/probe/door/photo',b'image'))
    client._jobs.join()
    assert processor.calls==[(b'image','door')]
    assert any(row['topic']=='isolated/result' for row in fake.published)
    assert {row['topic'] for row in fake.published} == {
        'isolated/result', 'isolated/status/door', 'isolated/status/door/operation',
    }


def test_default_mqtt_publishes_only_configured_topics(monkeypatch, make_client):
    fake = FakeMqttClient()
    monkeypatch.setattr('paho.mqtt.client.Client', lambda: fake)
    client = make_client(build_config(), DummyProcessor())
    client._on_message(fake, None, FakeMessage('yaic/input/door/image', b'image'))
    client._jobs.join()
    client._on_connect(fake, None, {}, 0)
    client.stop()
    assert {row['topic'] for row in fake.published} == {
        'yaic/output', 'yaic/status/door', 'yaic/status/door/operation',
    }
    assert [row['payload'] for row in fake.published
            if row['topic'] == 'yaic/status/door'] == ['online', 'online', 'offline']


def test_result_contains_original_image(monkeypatch, caplog, make_client):
    import base64
    import logging
    from types import SimpleNamespace

    fake = FakeMqttClient()
    monkeypatch.setattr('paho.mqtt.client.Client', lambda: fake)
    payload = {'source': 'door', 'label': 'unknown', 'confidence': 0.5,
               'person': {'count': 0}, 'device': 'camera', 'event_id': 'event-1'}
    original = dict(payload)
    result = ProcessingResult(payload, b'original-photo-secret', ())
    processor = SimpleNamespace(process_message=lambda *args: result)
    client = make_client(build_config(), processor)
    caplog.set_level(logging.DEBUG)
    client._attach_log_handler()
    try:
        client._on_message(fake, None, FakeMessage('yaic/input/door/image', b'input'))
        client._jobs.join()
    finally:
        client._detach_log_handler()
    outputs = [row for row in fake.published if row['topic'] == 'yaic/output']
    assert len(outputs) == 1
    output = json.loads(outputs[0]['payload'])
    assert base64.b64decode(output.pop('image_b64'), validate=True) == result.image_bytes
    assert output == original == payload
    assert outputs[0]['qos'] == 1 and outputs[0]['retain'] is False
    encoded = base64.b64encode(result.image_bytes).decode()
    assert encoded not in caplog.text
    assert 'original-photo-secret' not in caplog.text
    logs = [row['payload'] for row in fake.published if row['topic'] == 'yaic/log']
    assert logs and all(encoded not in row and 'original-photo-secret' not in row for row in logs)


def test_real_processor_inputs_keep_images_and_metadata(monkeypatch, make_client):
    import base64
    from types import SimpleNamespace
    from unittest.mock import Mock
    import httpx
    from yaic.processor import Processor
    from yaic.vlm_client import ClassificationResult, PersonSummary

    fake = FakeMqttClient()
    monkeypatch.setattr('paho.mqtt.client.Client', lambda: fake)
    images = [b'\xffbinary-camera', b'base64-camera', b'url-camera']
    vlm = Mock()
    vlm.classify_image.side_effect = [
        ClassificationResult(label, 0.7, PersonSummary(count, None, (), None, None, None))
        for label, count in [('person', 1), ('unknown', 0), ('person', 1)]
    ]
    get = Mock(return_value=httpx.Response(200, content=images[2],
                                         request=httpx.Request('GET', 'https://example.test/frame')))
    # Context manager special methods are looked up on the class.
    class HttpClient:
        def __enter__(self):
            return SimpleNamespace(get=get)
        def __exit__(self, *args):
            pass
    monkeypatch.setattr('yaic.processor.httpx.Client', HttpClient)
    client = make_client(build_config(), Processor(vlm))
    inputs = [images[0], json.dumps({'image_b64': base64.b64encode(images[1]).decode(),
                                   'device': 'second', 'event_id': 'event-2'}).encode(),
              json.dumps({'image_url': 'https://example.test/frame', 'device': 'third'}).encode()]
    for source, incoming in zip(['first', 'second', 'third'], inputs):
        client._on_message(fake, None, FakeMessage(f'yaic/input/{source}/image', incoming))
        client._jobs.join()
    outputs = [json.loads(row['payload']) for row in fake.published if row['topic'] == 'yaic/output']
    assert len(outputs) == 3
    for output, image, call in zip(outputs, images, vlm.classify_image.call_args_list):
        assert base64.b64decode(output['image_b64'], validate=True) == image == call.args[0]
    assert [row['source'] for row in outputs] == ['first', 'second', 'third']
    assert outputs[1]['device'] == 'second' and outputs[1]['event_id'] == 'event-2'
    assert outputs[1]['person']['count'] == 0
    assert 'event_id' not in outputs[0] and 'event_id' not in outputs[2]
    assert outputs[2]['device'] == 'third'
    get.assert_called_once()


def operation_states(fake):
    return [json.loads(row['payload'])['status'] for row in fake.published
            if row['topic'].endswith('/operation')]


def test_output_limit_uses_final_serialized_bytes(monkeypatch, make_client):
    import base64
    from dataclasses import replace
    from types import SimpleNamespace
    payload = {'source': 'door', 'label': 'unknown', 'confidence': 0.5,
               'person': {'count': 0}, 'device': 'камера'}
    result = ProcessingResult(payload, b'photo', ())
    serialized = json.dumps({**payload, 'image_b64': base64.b64encode(b'photo').decode()},
                            separators=(',', ':'))
    size = len(serialized.encode('utf-8'))
    for limit, allowed in [(size, True), (size - 1, False)]:
        fake = FakeMqttClient()
        monkeypatch.setattr('paho.mqtt.client.Client', lambda: fake)
        client = make_client(replace(build_config(), mqtt_max_output_bytes=limit),
                            SimpleNamespace(process_message=lambda *args: result))
        client._on_message(fake, None, FakeMessage('yaic/input/door/image', b'input'))
        client._jobs.join()
        outputs = [row for row in fake.published if row['topic'] == 'yaic/output']
        assert bool(outputs) == allowed
        assert operation_states(fake) == ['processing', 'idle' if allowed else 'error']
        if allowed:
            assert len(outputs[0]['payload'].encode('utf-8')) == limit


def test_publish_failure_reports_error_without_fallback(monkeypatch, caplog, make_client):
    from types import SimpleNamespace
    for failure in [4, RuntimeError('private-photo-data')]:
        fake = FakeMqttClient()
        original_publish = fake.publish
        attempts = []
        def publish(topic, **kwargs):
            if topic == 'yaic/output':
                attempts.append(kwargs)
                if isinstance(failure, Exception):
                    raise failure
                return SimpleNamespace(rc=failure)
            return original_publish(topic, **kwargs)
        fake.publish = publish
        monkeypatch.setattr('paho.mqtt.client.Client', lambda: fake)
        client = make_client(build_config(), DummyProcessor())
        client._on_message(fake, None, FakeMessage('yaic/input/door/image', b'input'))
        client._jobs.join()
        assert len(attempts) == 1
        assert 'image_b64' in json.loads(attempts[0]['payload'])
        assert operation_states(fake) == ['processing', 'error']
    assert 'private-photo-data' not in caplog.text


@pytest.fixture
def make_client():
    clients = []

    def create(config, processor):
        client = MqttClient(config, processor)
        client.start()
        client._detach_log_handler()
        clients.append(client)
        return client

    yield create
    for client in clients:
        client.stop()


def test_analysis_does_not_block_network_callback(monkeypatch, make_client):
    fake = FakeMqttClient()
    monkeypatch.setattr("paho.mqtt.client.Client", lambda: fake)
    entered, release, returned = threading.Event(), threading.Event(), threading.Event()

    class SlowProcessor(DummyProcessor):
        def process_message(self, payload, source_id):
            entered.set()
            assert release.wait(3)
            return super().process_message(payload, source_id)

    client = make_client(build_config(), SlowProcessor())
    def receive():
        client._on_message(fake, None, FakeMessage("yaic/input/door/image", b"photo"))
        returned.set()
    callback = threading.Thread(target=receive)
    callback.start()
    try:
        assert entered.wait(1)
        assert returned.wait(0.3), "VLM processing blocks the MQTT network callback"
        client._on_message(fake, None, FakeMessage("yaic/status/second", b"online"))
        assert "second" in client._known_sources
    finally:
        release.set()
        callback.join(3)
        client._jobs.join()
    assert any(row["topic"] == "yaic/output" for row in fake.published)


def test_worker_bounds_backlog_and_preserves_order(monkeypatch, make_client, caplog):
    fake = FakeMqttClient()
    monkeypatch.setattr("paho.mqtt.client.Client", lambda: fake)
    entered, release = threading.Event(), threading.Event()

    class SlowProcessor(DummyProcessor):
        def process_message(self, payload, source_id):
            if payload == b"first":
                entered.set()
                assert release.wait(3)
            return super().process_message(payload, source_id)

    processor = SlowProcessor()
    client = make_client(build_config(), processor)
    try:
        client._on_message(fake, None, FakeMessage("yaic/input/door/image", b"first"))
        assert entered.wait(1)
        for i in range(8):
            client._on_message(fake, None, FakeMessage("yaic/input/door/image", str(i).encode()))
        client._on_message(fake, None, FakeMessage("yaic/input/door/image", b"overflow"))
        assert client._jobs.qsize() == 8
        assert "queue full" in caplog.text.lower()
    finally:
        release.set()
        client._jobs.join()
    assert [payload for payload, _ in processor.calls] == [b"first"] + [str(i).encode() for i in range(8)]


def test_worker_recovers_after_processing_error(monkeypatch, make_client, caplog):
    fake = FakeMqttClient()
    monkeypatch.setattr("paho.mqtt.client.Client", lambda: fake)

    class FailingProcessor(DummyProcessor):
        def process_message(self, payload, source_id):
            if payload == b"fail":
                raise RuntimeError("private-provider-url-and-key")
            return super().process_message(payload, source_id)

    client = make_client(build_config(), FailingProcessor())
    for payload in (b"fail", b"ok"):
        client._on_message(fake, None, FakeMessage("yaic/input/door/image", payload))
    client._jobs.join()
    assert operation_states(fake) == ["processing", "error", "processing", "idle"]
    assert "private-provider-url-and-key" not in caplog.text


def test_shutdown_cancels_pending_and_prevents_late_output(monkeypatch, make_client):
    fake = FakeMqttClient()
    monkeypatch.setattr("paho.mqtt.client.Client", lambda: fake)
    entered, release = threading.Event(), threading.Event()

    class SlowProcessor(DummyProcessor):
        def process_message(self, payload, source_id):
            entered.set()
            assert release.wait(3)
            return super().process_message(payload, source_id)

    processor = SlowProcessor()
    client = make_client(build_config(), processor)
    monkeypatch.setattr(client, "_SHUTDOWN_TIMEOUT", 0.01)
    try:
        client._on_message(fake, None, FakeMessage("yaic/input/door/image", b"active"))
        assert entered.wait(1)
        client._on_message(fake, None, FakeMessage("yaic/input/door/image", b"pending"))
        client.stop()
        with pytest.raises(RuntimeError):
            client.start()
        client._on_message(fake, None, FakeMessage("yaic/input/door/image", b"after-stop"))
    finally:
        release.set()
        client._worker.join(3)
    client._jobs.join()
    assert processor.calls == [(b"active", "door")]
    assert not any(row["topic"] == "yaic/output" for row in fake.published)


def test_stop_allows_network_callback_to_finish(monkeypatch, make_client):
    fake = FakeMqttClient()
    monkeypatch.setattr("paho.mqtt.client.Client", lambda: fake)
    client = make_client(build_config(), DummyProcessor())
    returned = threading.Event()
    callbacks = []
    def loop_stop():
        def callback():
            client._on_message(fake, None, FakeMessage("yaic/input/door/image", b"late"))
            returned.set()
        thread = threading.Thread(target=callback, daemon=True)
        callbacks.append(thread)
        thread.start()
        assert returned.wait(0.3), "Shutdown holds a lock needed by the network thread"
    fake.loop_stop = loop_stop
    try:
        client.stop()
    finally:
        for thread in callbacks:
            thread.join(1)


def test_shutdown_blocks_publication_after_serialization_race(monkeypatch, make_client):
    fake = FakeMqttClient()
    monkeypatch.setattr("paho.mqtt.client.Client", lambda: fake)
    entered, release = threading.Event(), threading.Event()

    class GatedPayload(dict):
        def get(self, key, default=None):
            if key == "label":
                entered.set()
                assert release.wait(3)
            return super().get(key, default)

    result = ProcessingResult(GatedPayload(label="person", person={"count": 1}), b"photo", ())
    processor = SimpleNamespace(process_message=lambda *args: result)
    client = make_client(build_config(), processor)
    monkeypatch.setattr(client, "_SHUTDOWN_TIMEOUT", 0.01)
    try:
        client._on_message(fake, None, FakeMessage("yaic/input/door/image", b"photo"))
        assert entered.wait(1)
        client.stop()
        before = len(fake.published)
    finally:
        release.set()
        client._worker.join(3)
    assert len(fake.published) == before


def test_restart_waits_for_network_teardown(monkeypatch, make_client):
    fake = FakeMqttClient()
    monkeypatch.setattr("paho.mqtt.client.Client", lambda: fake)
    client = make_client(build_config(), DummyProcessor())
    entered, release, restarted = threading.Event(), threading.Event(), threading.Event()
    def disconnect():
        entered.set()
        assert release.wait(3)
    fake.disconnect = disconnect
    stopping = threading.Thread(target=client.stop, daemon=True)
    def restart():
        client.start()
        restarted.set()
    starting = threading.Thread(target=restart, daemon=True)
    stopping.start()
    try:
        assert entered.wait(1)
        starting.start()
        assert not restarted.wait(0.2), "Restart overlaps previous network teardown"
    finally:
        release.set()
        stopping.join(3)
        if starting.ident:
            starting.join(3)
    assert restarted.is_set()


def test_stop_waits_for_network_startup(monkeypatch):
    fake = FakeMqttClient()
    monkeypatch.setattr("paho.mqtt.client.Client", lambda: fake)
    client = MqttClient(build_config(), DummyProcessor())
    entered, release, stopped = threading.Event(), threading.Event(), threading.Event()
    def connect_async(*args, **kwargs):
        entered.set()
        assert release.wait(3)
    fake.connect_async = connect_async
    starting = threading.Thread(target=client.start, daemon=True)
    def stop():
        client.stop()
        stopped.set()
    stopping = threading.Thread(target=stop, daemon=True)
    starting.start()
    try:
        assert entered.wait(1)
        stopping.start()
        assert not stopped.wait(0.3), "Stop returns before network startup completes"
    finally:
        release.set()
        starting.join(3)
        if stopping.ident:
            stopping.join(3)
        client.stop()
    assert stopped.is_set()


def test_final_recognition_failure_publishes_safe_text_event(monkeypatch, make_client):
    from dataclasses import replace
    from yaic.vlm_client import VlmHttpError
    fake = FakeMqttClient()
    monkeypatch.setattr('paho.mqtt.client.Client', lambda: fake)
    def fail(*args):
        raise VlmHttpError(503, 3, 'classify')
    client = make_client(replace(build_config(), notify_errors=True), SimpleNamespace(process_message=fail))
    raw = json.dumps({'image_b64': 'private-image', 'event_id': 'camera-event-1'}).encode()
    client._on_message(fake, None, FakeMessage('yaic/input/door/image', raw))
    client._jobs.join()
    outputs = [row for row in fake.published if row['topic'] == 'yaic/output']
    assert len(outputs) == 1
    data = json.loads(outputs[0]['payload'])
    assert data['event_type'] == 'recognition_failed'
    assert data['source'] == 'door' and data['event_id'] == 'camera-event-1'
    assert data['error'] == {'code': 'http_error', 'http_status': 503, 'attempts': 3, 'operation': 'classify'}
    assert 'image_b64' not in data and 'private-image' not in outputs[0]['payload']
    assert outputs[0]['qos'] == 1 and not outputs[0]['retain']


def test_recognition_failure_never_forwards_raw_exception(monkeypatch, make_client):
    from dataclasses import replace
    fake = FakeMqttClient()
    monkeypatch.setattr('paho.mqtt.client.Client', lambda: fake)
    def fail(*args):
        raise RuntimeError('https://provider/private-api-key private-photo')
    client = make_client(replace(build_config(), notify_errors=True), SimpleNamespace(process_message=fail))
    client._on_message(fake, None, FakeMessage('yaic/input/door/image', b'photo'))
    client._jobs.join()
    outputs = [json.loads(row['payload']) for row in fake.published if row['topic'] == 'yaic/output']
    assert len(outputs) == 1 and outputs[0]['event_id']
    assert outputs[0]['error'] == {'code': 'processing_error'}
    assert 'private-api-key' not in json.dumps(outputs)


def test_failure_notifications_default_off(monkeypatch, make_client):
    fake = FakeMqttClient()
    monkeypatch.setattr('paho.mqtt.client.Client', lambda: fake)
    def fail(*args):
        raise ValueError('private')
    client = make_client(build_config(), SimpleNamespace(process_message=fail))
    client._on_message(fake, None, FakeMessage('yaic/input/door/image', b'photo'))
    client._jobs.join()
    assert not any(row['topic'] == 'yaic/output' for row in fake.published)


def test_recovered_http_error_does_not_notify(monkeypatch, make_client):
    from dataclasses import replace
    from yaic.processor import Processor
    from yaic.vlm_client import VlmClient
    import requests
    fake = FakeMqttClient()
    monkeypatch.setattr('paho.mqtt.client.Client', lambda: fake)
    calls = []
    def post(*args, **kwargs):
        calls.append(1)
        response = requests.Response()
        response.status_code = 503 if len(calls) == 1 else 200
        response._content = b'{"choices":[{"message":{"content":"{\\"label\\":\\"empty\\",\\"person\\":{\\"count\\":0}}"}}]}'
        return response
    monkeypatch.setattr('yaic.vlm_client.requests.post', post)
    monkeypatch.setattr('yaic.vlm_client.time.sleep', lambda _: None)
    client = make_client(replace(build_config(), notify_errors=True), Processor(VlmClient('key')))
    client._on_message(fake, None, FakeMessage('yaic/input/door/image', b'photo'))
    client._jobs.join()
    outputs = [json.loads(row['payload']) for row in fake.published if row['topic'] == 'yaic/output']
    assert len(calls) == 2 and len(outputs) == 1
    assert outputs[0]['label'] == 'empty' and 'error' not in outputs[0]


@pytest.mark.parametrize('kind', ['binary', 'base64', 'url'])
def test_error_preserves_exact_image_used_for_analysis(monkeypatch, make_client, kind):
    import base64
    from dataclasses import replace
    from yaic.processor import Processor
    from yaic.vlm_client import VlmHttpError
    image = b'\xff\xd8original-camera-bytes\xff\xd9'
    fake = FakeMqttClient()
    monkeypatch.setattr('paho.mqtt.client.Client', lambda: fake)
    class Model:
        def classify_image(self, incoming):
            assert incoming == image
            raise VlmHttpError(503, 3, 'classify')
    fetches = []
    if kind == 'binary':
        raw = image
    else:
        data = {'event_id': 'failed-frame'}
        if kind == 'base64':
            data['image_b64'] = base64.b64encode(image).decode()
        else:
            data['image_url'] = 'https://camera/frame'
            def fetch(msg):
                fetches.append(1)
                return image if len(fetches) == 1 else b'newer-frame'
            monkeypatch.setattr('yaic.processor.fetch_image_bytes', fetch)
        raw = json.dumps(data).encode()
    client = make_client(replace(build_config(), notify_errors=True), Processor(Model()))
    client._on_message(fake, None, FakeMessage('yaic/input/door/image', raw))
    client._jobs.join()
    result = next(json.loads(row['payload']) for row in fake.published if row['topic'] == 'yaic/output')
    assert base64.b64decode(result['image_b64'], validate=True) == image
    assert result['error']['http_status'] == 503
    if kind == 'url':
        assert len(fetches) == 1


def test_identity_review_correction_survives_restart_and_feeds_learning(monkeypatch, make_client, tmp_path):
    import base64
    from dataclasses import replace
    from zoneinfo import ZoneInfo
    from yaic.face_learning import _read_samples, _registry_names

    fake = FakeMqttClient()
    monkeypatch.setattr("paho.mqtt.client.Client", lambda: fake)
    image = base64.b64decode(
        "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8"
        "/x8AAwMCAO+jRzUAAAAASUVORK5CYII="
    )
    result = ProcessingResult({"source": "door", "person": {}}, image, ())
    processor = SimpleNamespace(process_message=lambda *args: result)
    config = replace(build_config(), identity_review_dir=str(tmp_path))
    client = make_client(config, processor)
    client._on_connect(fake, None, {}, 0)
    assert ("yaic/+/identity/review", 1) in fake.subscriptions
    client._on_message(fake, None, FakeMessage("yaic/input/door/image", b"raw"))
    client._jobs.join()
    notice = next(json.loads(p["payload"]) for p in fake.published if p["topic"] == "yaic/output")
    assert notice["feedback"] == {"type": "identity_review", "reply_to": "yaic/door/identity/review"}
    assert base64.b64decode(notice["image_b64"]) == image
    client.stop()
    client = make_client(config, processor)

    def send(feedback_id, revision, label, *, retain=False, source="door", ack_to="mqtt2t/feedback/ack"):
        message = SimpleNamespace(topic=f"yaic/{source}/identity/review", retain=retain, payload=json.dumps(
            {"feedback_id": feedback_id, "sample_id": notice["sample_id"],
             "revision": revision, "label": label, "ack_to": ack_to}).encode())
        client._on_message(fake, None, message)

    send("retained", 5, {"kind": "unknown"}, retain=True)
    send("redirect", 5, {"kind": "unknown"}, ack_to="other/ack")
    assert not [p for p in fake.published if p["topic"].endswith("/ack")]
    send("wrong-source", 4, {"kind": "known", "name": "Мария"}, source="other")
    send("correction", 2, {"kind": "known", "name": "Мария"})
    send("late", 1, {"kind": "unknown"})
    send("correction", 2, {"kind": "known", "name": "Мария"})
    acks = [p for p in fake.published if p["topic"] == "mqtt2t/feedback/ack"]
    assert all(p["qos"] == 1 and p["retain"] is False for p in acks)
    assert [json.loads(p["payload"])["status"] for p in acks] == [
        "invalid", "applied", "stale", "applied",
    ]
    assert acks[1] == acks[3]

    database = tmp_path / "feedback.sqlite3"
    assert _registry_names(database) == {"Мария"}
    class Embedder:
        def get(self, data, *, quality):
            assert data == image and quality
            return [1.0]
    samples, _, _ = _read_samples(database, tmp_path / "samples", Embedder(), 10, 1024, ZoneInfo("UTC"))
    assert [(s.key, s.kind, s.identity) for s in samples] == [(notice["sample_id"], "known", "Мария")]


def test_identity_review_archive_full_preserves_legacy_result_and_expired_receipt(monkeypatch, make_client, tmp_path):
    from dataclasses import replace
    import sqlite3

    fake = FakeMqttClient()
    monkeypatch.setattr("paho.mqtt.client.Client", lambda: fake)
    now = 100.0
    monkeypatch.setattr("yaic.identity_review.time.time", lambda: now)
    image = bytes.fromhex("ffd8ffe0ffd9")
    result = ProcessingResult({"source": "door", "person": {}}, image, ())
    processor = SimpleNamespace(process_message=lambda *args: result)
    config = replace(build_config(), identity_review_dir=str(tmp_path), identity_review_max_samples=1,
                     identity_review_min_free_bytes=0, identity_review_ttl_seconds=10)
    client = make_client(config, processor)

    def publish_frame():
        client._on_message(fake, None, FakeMessage("yaic/input/door/image", b"frame"))
        client._jobs.join()
        return [json.loads(p["payload"]) for p in fake.published if p["topic"] == "yaic/output"][-1]

    first = publish_frame()
    second = publish_frame()
    assert "sample_id" in first
    assert second == {"source": "door", "person": {}, "image_b64": "/9j/4P/Z"}
    now = 111.0
    command = {"feedback_id": "expired", "sample_id": first["sample_id"], "revision": 1,
               "ack_to": "mqtt2t/feedback/ack", "label": {"kind": "unknown"}}
    client._on_message(fake, None, SimpleNamespace(
        topic="yaic/door/identity/review", retain=False, payload=json.dumps(command).encode(),
    ))
    assert json.loads(fake.published[-1]["payload"])["status"] == "sample_expired"
    assert publish_frame()["sample_id"] != first["sample_id"]
    assert not (tmp_path / "samples" / first["sample_id"]).exists()
    with sqlite3.connect(tmp_path / "feedback.sqlite3") as db:
        assert db.execute("SELECT count(*) FROM labels").fetchone()[0] == 0


def test_expired_review_preserves_active_gallery_provenance(tmp_path, monkeypatch):
    from dataclasses import replace
    from yaic.face_learning import _active_label_conflicts, _read_samples, snapshot_sha256
    from yaic.identity_review import IdentityReview
    from zoneinfo import ZoneInfo

    now = 100.0
    monkeypatch.setattr("yaic.identity_review.time.time", lambda: now)
    faces = tmp_path / "faces"
    (faces / "Мария").mkdir(parents=True)
    config = replace(build_config(), faces_dir=str(faces), identity_review_dir=str(tmp_path / "reviews"),
                     identity_review_min_free_bytes=0, identity_review_ttl_seconds=10)
    store = IdentityReview(config)
    key = "a" * 64
    image = bytes.fromhex("ffd8ffe0ffd9")
    assert store.archive(key, "door", image, {})
    ack = store.apply("door", json.dumps({
        "feedback_id": "label", "sample_id": key, "revision": 1, "label": {"kind": "known", "name": "Мария"},
        "ack_to": "mqtt2t/feedback/ack",
    }).encode())
    assert ack["status"] == "applied"
    learned = faces / "Мария" / f"learned-{key}.jpg"
    learned.write_bytes(image)

    now += 11
    store.prune()
    assert not (store.samples / key).exists()
    assert _active_label_conflicts(store.database, faces) == 0
    samples, counts, _ = _read_samples(store.database, store.samples, object(), 10, 1024, ZoneInfo("UTC"))
    assert samples == [] and counts["labels"] == 0
    digest = snapshot_sha256(store.database, store.samples, faces, faces)
    now += 48 * 3600
    store.prune()
    assert _active_label_conflicts(store.database, faces) == 0
    assert snapshot_sha256(store.database, store.samples, faces, faces) == digest
    learned.write_bytes(b"tampered")
    assert _active_label_conflicts(store.database, faces) == 1
    learned.unlink()
    now += 48 * 3600
    store.prune()
    learned.write_bytes(image)
    assert _active_label_conflicts(store.database, faces) == 1


def test_identity_review_source_filters_prevent_unowned_acks(monkeypatch, make_client, tmp_path):
    from dataclasses import replace

    fake = FakeMqttClient()
    monkeypatch.setattr("paho.mqtt.client.Client", lambda: fake)
    config = replace(build_config(), identity_review_dir=str(tmp_path), identity_review_sources=("door", "gate"))
    processor = SimpleNamespace(process_message=lambda _, source: ProcessingResult(
        {"source": source, "person": {}}, bytes.fromhex("ffd8ffe0ffd9"), (),
    ))
    client = make_client(config, processor)
    client._on_connect(fake, None, {}, 0)
    assert ("yaic/+/identity/review", 1) not in fake.subscriptions
    assert ("yaic/door/identity/review", 1) in fake.subscriptions
    assert ("yaic/gate/identity/review", 1) in fake.subscriptions
    command = {"feedback_id": "label", "sample_id": "a" * 64, "revision": 1,
               "ack_to": "mqtt2t/feedback/ack", "label": {"kind": "unknown"}}
    client._on_message(fake, None, SimpleNamespace(
        topic="yaic/other/identity/review", retain=False, payload=json.dumps(command).encode(),
    ))
    assert not [p for p in fake.published if p["topic"].endswith("/ack")]
    for source in ("other", "door"):
        client._on_message(fake, None, FakeMessage(f"yaic/input/{source}/image", b"frame"))
    client._jobs.join()
    results = [json.loads(p["payload"]) for p in fake.published if p["topic"] == "yaic/output"]
    assert [(result["source"], "feedback" in result) for result in results] == [
        ("other", False), ("door", True),
    ]


def test_mqtt5_identity_review_supports_native_properties_and_rejects_conflicts(monkeypatch, make_client, tmp_path):
    from dataclasses import replace
    import paho.mqtt.client as mqtt
    from paho.mqtt.packettypes import PacketTypes

    class V5(FakeMqttClient):
        def publish(self, *args, properties=None, **kwargs):
            result = super().publish(*args, **kwargs)
            self.published[-1]["properties"] = properties
            return result

    fake = V5()
    def factory(*, protocol):
        assert protocol == mqtt.MQTTv5
        return fake

    monkeypatch.setattr("paho.mqtt.client.Client", factory)
    config = replace(build_config(), mqtt_protocol="5", identity_review_dir=str(tmp_path),
                     identity_review_min_free_bytes=0)
    result = ProcessingResult({"source": "door", "person": {}}, bytes.fromhex("ffd8ffe0ffd9"), ())
    client = make_client(config, SimpleNamespace(process_message=lambda *args: result))
    client._on_connect(fake, None, {}, 0, None)
    client._on_message(fake, None, FakeMessage("yaic/input/door/image", b"frame"))
    client._jobs.join()
    frame = next(p for p in fake.published if p["topic"] == "yaic/output")
    key = json.loads(frame["payload"])["sample_id"]
    assert frame["properties"].ResponseTopic == "yaic/door/identity/review"
    assert frame["properties"].CorrelationData == key.encode()

    properties = mqtt.Properties(PacketTypes.PUBLISH)
    properties.ResponseTopic = "mqtt2t/feedback/ack"
    properties.CorrelationData = b"feedback"
    payload = {"sample_id": key, "revision": 1, "label": {"kind": "unknown"}}
    def send(command):
        client._on_message(fake, None, SimpleNamespace(
            topic="yaic/door/identity/review", retain=False, properties=properties,
            payload=json.dumps(command).encode(),
        ))
    send({**payload, "ack_to": "different/ack"})
    send({**payload, "feedback_id": "different-id"})
    assert not [p for p in fake.published if p["topic"].endswith("/ack")]
    send(payload)
    ack = fake.published[-1]
    assert ack["topic"] == "mqtt2t/feedback/ack"
    assert ack["properties"].CorrelationData == b"feedback"
    assert json.loads(ack["payload"]) == {
        "feedback_id": "feedback", "sample_id": key, "revision": 1, "status": "applied",
    }
