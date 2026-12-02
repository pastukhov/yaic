from __future__ import annotations

import base64
import json
import logging
import queue
import re
import secrets
import sqlite3
import threading
import time
import uuid
from datetime import datetime, timezone
from typing import Any

import paho.mqtt.client as mqtt
from paho.mqtt.packettypes import PacketTypes

from .config import Config
from .identity_review import IdentityReview, review_source, review_topic
from .mqtt_topics import (
    build_operation_status_topic,
    build_output_topic,
    build_status_topic,
)
from .vlm_client import safe_error_details
from .processor import Processor, ProcessingFailure

logger = logging.getLogger(__name__)


class MqttClient:
    _QUEUE_SIZE = 8
    _SHUTDOWN_TIMEOUT = 5.0

    def __init__(self, config: Config, processor: Processor, metrics=None) -> None:
        from .metrics import metrics as default_metrics
        self._metrics = metrics if metrics is not None else default_metrics
        self._config = config
        self._processor = processor
        self._identity_review = IdentityReview(config) if config.identity_review_dir else None
        if config.mqtt_protocol not in {"3.1.1", "5"}:
            raise ValueError("MQTT_PROTOCOL must be 3.1.1 or 5")
        self._mqtt5 = config.mqtt_protocol == "5"
        self._client = mqtt.Client(protocol=mqtt.MQTTv5) if self._mqtt5 else mqtt.Client()
        self._client.on_connect = self._on_connect
        self._client.on_message = self._on_message
        self._client.on_disconnect = self._on_disconnect
        self._client.reconnect_delay_set(min_delay=1, max_delay=30)
        self._known_sources: set[str] = set()
        self._log_handler: logging.Handler | None = None
        self._jobs: queue.Queue[tuple[str, bytes]] = queue.Queue(self._QUEUE_SIZE)
        self._stopping = threading.Event()
        self._lifecycle = threading.RLock()
        self._control = threading.RLock()
        self._worker: threading.Thread | None = None
        self._accepting = False

    def start(self) -> None:
        with self._control:
            self._start()

    def _start(self) -> None:
        with self._lifecycle:
            if self._accepting:
                return
            if self._worker is not None and self._worker.is_alive():
                raise RuntimeError("Previous image worker is still stopping")
            self._stopping.clear()
            self._worker = threading.Thread(target=self._run_worker, name="yaic-images", daemon=True)
            self._accepting = True
            self._worker.start()
            logger.info("Connecting to MQTT broker %s:%s", self._config.mqtt_host, self._config.mqtt_port)
            self._attach_log_handler()
        try:
            self._client.connect_async(self._config.mqtt_host, self._config.mqtt_port, keepalive=60)
            self._client.loop_start()
        except Exception:
            self.stop()
            raise

    def stop(self) -> None:
        with self._control:
            self._stop()

    def _stop(self) -> None:
        with self._lifecycle:
            if not self._accepting:
                return
            self._accepting = False
            self._stopping.set()
            cancelled = 0
            while True:
                try:
                    self._jobs.get_nowait()
                except queue.Empty:
                    break
                self._jobs.task_done()
                cancelled += 1
        if cancelled:
            logger.warning("Cancelled queued images on shutdown count=%d", cancelled)
        if self._worker is not None:
            self._worker.join(self._SHUTDOWN_TIMEOUT)
            if self._worker.is_alive():
                logger.warning("Image worker still stopping; its result will be discarded")
        with self._lifecycle:
            for source_id in sorted(self._known_sources):
                self._publish_status(source_id, "offline")
            self._detach_log_handler()
        # Joining the network thread while holding its callback lock deadlocks.
        self._client.disconnect()
        self._client.loop_stop()

    def _run_worker(self) -> None:
        next_prune = time.monotonic() + 60
        while not self._stopping.is_set():
            if self._identity_review is not None and time.monotonic() >= next_prune:
                try:
                    self._identity_review.prune()
                except (OSError, sqlite3.Error) as exc:
                    logger.warning("Identity archive maintenance failed error_type=%s", type(exc).__name__)
                next_prune = time.monotonic() + 60
            try:
                source_id, payload = self._jobs.get(timeout=0.1)
            except queue.Empty:
                continue
            try:
                if not self._stopping.is_set():
                    self._process_image(source_id, payload)
            except Exception as exc:
                # A publication failure must not terminate the worker.
                logger.error("Image worker failed error_type=%s", type(exc).__name__)
            finally:
                self._jobs.task_done()

    def _on_connect(self, client: mqtt.Client, userdata: Any, flags: dict[str, Any], rc: int, properties=None) -> None:
        self._metrics.mqtt_connected.set(int(rc == 0))
        if rc != 0:
            logger.error("MQTT connection failed with rc=%s", rc)
            return
        logger.info("MQTT connected; subscribing to %s", self._config.mqtt_topic_in)
        with self._lifecycle:
            for source_id in sorted(self._known_sources):
                self._publish_status(source_id, "online")
        client.subscribe(self._config.mqtt_topic_in, qos=1)
        if self._identity_review is not None:
            for topic in self._identity_review.subscriptions:
                if self._mqtt5:
                    client.subscribe(topic, options=mqtt.SubscribeOptions(qos=1, retainAsPublished=True))
                else:
                    client.subscribe(topic, qos=1)
        status_prefix = self._config.mqtt_topic_status.rstrip("/")
        client.subscribe(f"{status_prefix}/+", qos=1)

    def _on_disconnect(self, client: mqtt.Client, userdata: Any, rc: int, properties=None) -> None:
        self._metrics.mqtt_connected.set(0)
        if rc != 0:
            logger.warning("MQTT disconnected unexpectedly (rc=%s)", rc)
        else:
            logger.info("MQTT disconnected")

    def _on_message(self, client: mqtt.Client, userdata: Any, msg: mqtt.MQTTMessage) -> None:
        review = review_source(msg.topic) if self._identity_review is not None else None
        if review is not None:
            if self._accepting and not msg.retain:
                self._on_identity_review(review, msg.payload, msg.properties if self._mqtt5 else None)
            return
        with self._lifecycle:
            if not self._accepting:
                return
            source_id = self._extract_source_id(msg.topic)
            if source_id is None:
                status_source = self._extract_status_source_id(msg.topic)
                if status_source:
                    self._register_source(status_source)
                else:
                    logger.warning("Ignoring MQTT message on unexpected topic %s", msg.topic)
                return
            self._register_source(source_id)
            try:
                self._jobs.put_nowait((source_id, bytes(msg.payload)))
            except queue.Full:
                logger.error("Image queue full; rejected source=%s", source_id)
                self._publish_operation_status(source_id, "error")

    def _on_identity_review(self, source: str, payload: bytes, properties=None) -> None:
        store = self._identity_review
        try:
            ack = store.apply(source, payload,
                              response_topic=getattr(properties, "ResponseTopic", None),
                              correlation_data=getattr(properties, "CorrelationData", None))
            if ack is not None:
                native = self._review_properties(ack["feedback_id"])
                info = self._publish("identity_review", store.ack_topic,
                                     payload=json.dumps(ack, separators=(",", ":")),
                                     qos=1, retain=False, **native)
                if info.rc != mqtt.MQTT_ERR_SUCCESS:
                    logger.warning("Identity review acknowledgment publish failed rc=%s", info.rc)
        except Exception as exc:
            logger.warning("Identity review failed error_type=%s", type(exc).__name__)

    def _review_properties(self, correlation_id: str, response_topic: str | None = None) -> dict:
        if not self._mqtt5:
            return {}
        properties = mqtt.Properties(PacketTypes.PUBLISH)
        properties.CorrelationData = correlation_id.encode("utf-8")
        if response_topic is not None:
            properties.ResponseTopic = response_topic
        return {"properties": properties}

    def _process_image(self, source_id: str, image_payload: bytes) -> None:
        logger.info("Processing image from source=%s bytes=%d", source_id, len(image_payload))
        try:
            self._publish_operation_status(source_id, "processing")
            result = self._processor.process_message(image_payload, source_id)
        except Exception as exc:
            logger.error("Failed to process MQTT message from source=%s error_type=%s", source_id, type(exc).__name__)
            if not self._stopping.is_set():
                self._publish_operation_status(source_id, "error")
                if self._config.notify_errors:
                    self._publish_recognition_error(source_id, image_payload, exc)
            return

        if self._stopping.is_set():
            return
        try:
            output = {
                **result.payload,
                "image_b64": base64.b64encode(result.image_bytes).decode("ascii"),
            }
            payload = json.dumps(output, separators=(",", ":"))
        except (TypeError, ValueError):
            logger.exception("Failed to serialize output JSON for source=%s", source_id)
            self._publish_operation_status(source_id, "error")
            return

        output_bytes = len(payload.encode("utf-8"))
        if output_bytes > self._config.mqtt_max_output_bytes:
            logger.error(
                "Output too large for source=%s bytes=%d limit=%d",
                source_id, output_bytes, self._config.mqtt_max_output_bytes,
            )
            self._publish_operation_status(source_id, "error")
            return

        native = {}
        if self._identity_review is not None and self._identity_review.supports_source(source_id):
            sample_id = secrets.token_hex(32)
            response_topic = review_topic(source_id)
            output["sample_id"] = sample_id
            output["feedback"] = {
                "type": "identity_review", "reply_to": response_topic,
            }
            review_payload = json.dumps(output, separators=(",", ":"))
            if len(review_payload.encode("utf-8")) <= self._config.mqtt_max_output_bytes:
                try:
                    saved = self._identity_review.archive(sample_id, source_id, result.image_bytes, result.payload)
                except (OSError, sqlite3.Error) as exc:
                    logger.warning("Identity review archive failed error_type=%s", type(exc).__name__)
                else:
                    if saved:
                        payload = review_payload
                        native = self._review_properties(sample_id, response_topic)

        label = result.payload.get("label", "unknown")
        confidence = result.payload.get("confidence", 0.0)
        person_count = result.payload.get("person", {}).get("count", 0)
        output_topic = build_output_topic(self._config, source_id)
        logger.info(
            "Classified source=%s label=%s confidence=%.2f people=%d -> %s",
            source_id, label, confidence, person_count, output_topic,
        )

        with self._lifecycle:
            if self._stopping.is_set():
                return
            try:
                info = self._publish("output", output_topic, payload=payload, qos=1, retain=False, **native)
            except Exception as exc:
                # Exception messages can contain payload data; log only their type.
                logger.error(
                    "Output publish raised for source=%s error_type=%s",
                    source_id, type(exc).__name__,
                )
                self._publish_operation_status(source_id, "error")
                return
            if info.rc != mqtt.MQTT_ERR_SUCCESS:
                logger.error("Output publish failed for source=%s rc=%s", source_id, info.rc)
                self._publish_operation_status(source_id, "error")
                return
            self._publish_operation_status(source_id, "idle")

    def _publish_recognition_error(self, source_id: str, payload: bytes, exc: Exception) -> None:
        event_id = exc.event_id if isinstance(exc, ProcessingFailure) else None
        image_bytes = exc.image_bytes if isinstance(exc, ProcessingFailure) else None
        original_error = exc.original_error if isinstance(exc, ProcessingFailure) else exc
        try:
            data = json.loads(payload)
            candidate = data.get("event_id") if isinstance(data, dict) else None
            if isinstance(candidate, str) and re.fullmatch(r"[A-Za-z0-9._:-]{1,128}", candidate):
                event_id = candidate
        except (ValueError, UnicodeError, RecursionError):
            pass
        output = {
            "event_type": "recognition_failed", "source": source_id,
            "event_id": event_id or uuid.uuid4().hex,
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "error": safe_error_details(original_error),
        }
        if image_bytes is not None:
            output["image_b64"] = base64.b64encode(image_bytes).decode("ascii")
        serialized = json.dumps(output, separators=(",", ":"))
        if len(serialized.encode("utf-8")) > self._config.mqtt_max_output_bytes:
            output.pop("image_b64", None)
            output["image_unavailable"] = "output_too_large"
            serialized = json.dumps(output, separators=(",", ":"))
        if len(serialized.encode("utf-8")) > self._config.mqtt_max_output_bytes:
            logger.error("Recognition error notification exceeds output limit")
            return
        with self._lifecycle:
            if not self._stopping.is_set():
                info = self._publish("error", build_output_topic(self._config, source_id),
                                     payload=serialized, qos=1, retain=False)
                if info.rc != mqtt.MQTT_ERR_SUCCESS:
                    logger.error("Recognition error notification publish failed rc=%s", info.rc)

    def _extract_source_id(self, topic: str) -> str | None:
        template = self._config.mqtt_topic_in.split("/")
        parts = topic.split("/")
        if template.count("+") != 1 or "#" in template or len(parts) != len(template):
            return None
        source_id = None
        for expected, actual in zip(template, parts):
            if expected == "+":
                if not actual or actual.strip() != actual or any(c in actual for c in "+#\x00"):
                    return None
                source_id = actual
            elif expected != actual:
                return None
        return source_id

    def _extract_status_source_id(self, topic: str) -> str | None:
        base = self._config.mqtt_topic_status.rstrip("/")
        if not topic.startswith(f"{base}/"):
            return None
        remainder = topic[len(base) + 1 :]
        parts = remainder.split("/")
        if len(parts) < 1 or not parts[0]:
            return None
        source_id = parts[0].strip()
        if not source_id or source_id == "+":
            return None
        return source_id

    def _register_source(self, source_id: str) -> None:
        if source_id in self._known_sources:
            return
        self._known_sources.add(source_id)
        self._publish_status(source_id, "online")

    def _publish_status(self, source_id: str, status: str) -> None:
        self._publish("status", build_status_topic(self._config, source_id), payload=status, qos=1, retain=True)

    def _publish_operation_status(self, source_id: str, status: str) -> None:
        with self._lifecycle:
            if self._stopping.is_set():
                return
            payload = json.dumps(
                {"source": source_id, "status": status, "timestamp": datetime.now(timezone.utc).isoformat()},
                separators=(",", ":"),
            )
            self._publish("operation", build_operation_status_topic(self._config, source_id), payload=payload, qos=1)

    def _publish(self, kind, *args, **kwargs):
        try:
            info = self._client.publish(*args, **kwargs)
        except Exception:
            self._metrics.publishes.labels(kind, 'error').inc()
            raise
        outcome = 'success' if info.rc == mqtt.MQTT_ERR_SUCCESS else 'error'
        self._metrics.publishes.labels(kind, outcome).inc()
        return info

    def _attach_log_handler(self) -> None:
        if self._log_handler is not None:
            return
        self._log_handler = _MqttLogHandler(self._client, self._config.mqtt_topic_log, self._metrics)
        self._log_handler.setLevel(logging.DEBUG)
        logging.getLogger().addHandler(self._log_handler)

    def _detach_log_handler(self) -> None:
        if self._log_handler is None:
            return
        logging.getLogger().removeHandler(self._log_handler)
        self._log_handler = None


class _MqttLogHandler(logging.Handler):
    def __init__(self, client: mqtt.Client, topic: str, metrics=None) -> None:
        super().__init__()
        self._client = client
        from .metrics import metrics as default_metrics
        self._metrics = metrics if metrics is not None else default_metrics
        self._topic = topic.rstrip("/")

    def emit(self, record: logging.LogRecord) -> None:
        try:
            payload = {
                "timestamp": datetime.fromtimestamp(record.created, timezone.utc).isoformat(),
                "level": record.levelname,
                "logger": record.name,
                "message": record.getMessage(),
            }
            if record.exc_info:
                payload["exception"] = self.formatException(record.exc_info)
            info = self._client.publish(
                self._topic,
                payload=json.dumps(payload, separators=(",", ":")),
                qos=1,
            )
            outcome = "success" if info.rc == mqtt.MQTT_ERR_SUCCESS else "error"
            self._metrics.publishes.labels("log", outcome).inc()
        except Exception:
            self._metrics.publishes.labels("log", "error").inc()
