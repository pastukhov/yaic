from __future__ import annotations

import os
from dataclasses import dataclass

from .vlm_client import OPENROUTER_ENDPOINT, DEFAULT_MODEL


@dataclass(frozen=True)
class Config:
    mqtt_host: str
    mqtt_port: int
    mqtt_topic_in: str
    mqtt_topic_out: str
    mqtt_topic_status: str
    mqtt_topic_log: str
    vlm_api_key: str
    vlm_endpoint: str
    vlm_model: str
    log_level: str
    yaic_language: str
    mqtt_max_output_bytes: int = 16777216
    inference_timeout: float = 60.0
    inference_temperature: float = 0.1
    notify_errors: bool = False
    # Face recognition (optional; disabled when chroma_host is empty)
    chroma_host: str = ""
    chroma_port: int = 8000
    faces_dir: str = "/app/faces"
    face_similarity_high: float = 0.85
    face_similarity_low: float = 0.60
    classify_stranger_role: bool = True
    face_index_on_startup: bool = True
    # HTTP API
    api_host: str = "0.0.0.0"
    api_port: int = 8080
    # Optional MQTT identity review archive
    mqtt_protocol: str = "3.1.1"
    identity_review_dir: str = ""
    identity_review_sources: tuple[str, ...] = ()
    identity_review_ack_topic: str = "mqtt2t/feedback/ack"
    identity_review_max_bytes: int = 128 * 1024 * 1024
    identity_review_max_frame_bytes: int = 16 * 1024 * 1024
    identity_review_max_samples: int = 1000
    identity_review_min_free_bytes: int = 512 * 1024 * 1024
    identity_review_ttl_seconds: int = 30 * 24 * 60 * 60


def load_config(*, require_mqtt: bool = True) -> Config:
    mqtt_host = os.getenv("MQTT_HOST")
    mqtt_port = int(os.getenv("MQTT_PORT", "1883"))
    mqtt_topic_in = os.getenv("MQTT_TOPIC_IN")
    mqtt_topic_out = os.getenv("MQTT_TOPIC_OUT")
    mqtt_topic_status = os.getenv("MQTT_TOPIC_STATUS")
    mqtt_topic_log = os.getenv("MQTT_TOPIC_LOG")
    vlm_api_key = os.getenv("VLM_API_KEY", "none")
    vlm_endpoint = os.getenv("VLM_ENDPOINT", OPENROUTER_ENDPOINT)
    vlm_model = os.getenv("VLM_MODEL", DEFAULT_MODEL)
    log_level = os.getenv("LOG_LEVEL", "INFO")
    yaic_language = os.getenv("YAIC_LANGUAGE")
    inference_timeout = float(os.getenv("YAIC_INFERENCE_TIMEOUT", "60"))
    inference_temperature = float(os.getenv("YAIC_INFERENCE_TEMPERATURE", "0.1"))

    try:
        mqtt_max_output_bytes = int(os.getenv("MQTT_MAX_OUTPUT_BYTES", "16777216"))
        if mqtt_max_output_bytes <= 0:
            raise ValueError
    except ValueError as exc:
        raise ValueError("MQTT_MAX_OUTPUT_BYTES must be a positive integer") from exc

    missing = []
    if require_mqtt and not mqtt_host:
        missing.append("MQTT_HOST")
    if require_mqtt and not mqtt_topic_in:
        missing.append("MQTT_TOPIC_IN")
    if require_mqtt and not mqtt_topic_out:
        missing.append("MQTT_TOPIC_OUT")
    if require_mqtt and not mqtt_topic_status:
        missing.append("MQTT_TOPIC_STATUS")
    if require_mqtt and not mqtt_topic_log:
        missing.append("MQTT_TOPIC_LOG")
    if not yaic_language:
        missing.append("YAIC_LANGUAGE")

    if missing:
        missing_str = ", ".join(missing)
        raise ValueError(f"Missing required env vars: {missing_str}")

    chroma_host = os.getenv("CHROMA_HOST", "")
    chroma_port = int(os.getenv("CHROMA_PORT", "8000"))
    faces_dir = os.getenv("FACES_DIR", "/app/faces")
    face_similarity_high = float(os.getenv("FACE_SIMILARITY_HIGH", "0.85"))
    face_similarity_low = float(os.getenv("FACE_SIMILARITY_LOW", "0.60"))
    classify_stranger_role = os.getenv("CLASSIFY_STRANGER_ROLE", "true").lower() == "true"
    face_index_on_startup = os.getenv("FACE_INDEX_ON_STARTUP", "true").lower() == "true"
    api_host = os.getenv("API_HOST", "0.0.0.0")
    api_port = int(os.getenv("API_PORT", "8080"))

    return Config(
        notify_errors=os.getenv("YAIC_NOTIFY_ERRORS", "false").lower() == "true",
        mqtt_host=mqtt_host or "",
        mqtt_port=mqtt_port,
        mqtt_max_output_bytes=mqtt_max_output_bytes,
        mqtt_topic_in=mqtt_topic_in or "",
        mqtt_topic_out=mqtt_topic_out or "",
        mqtt_topic_status=mqtt_topic_status or "",
        mqtt_topic_log=mqtt_topic_log or "",
        vlm_api_key=vlm_api_key,
        vlm_endpoint=vlm_endpoint,
        vlm_model=vlm_model,
        log_level=log_level,
        yaic_language=yaic_language,
        inference_timeout=inference_timeout,
        inference_temperature=inference_temperature,
        chroma_host=chroma_host,
        chroma_port=chroma_port,
        faces_dir=faces_dir,
        face_similarity_high=face_similarity_high,
        face_similarity_low=face_similarity_low,
        classify_stranger_role=classify_stranger_role,
        face_index_on_startup=face_index_on_startup,
        api_host=api_host,
        api_port=api_port,
        mqtt_protocol=os.getenv("MQTT_PROTOCOL", "3.1.1"),
        identity_review_sources=tuple(filter(None, (source.strip() for source in
            os.getenv("YAIC_IDENTITY_REVIEW_SOURCES", "").split(",")))),
        identity_review_dir=os.getenv("YAIC_IDENTITY_REVIEW_DIR", ""),
        identity_review_ack_topic=os.getenv("YAIC_IDENTITY_REVIEW_ACK_TOPIC", "mqtt2t/feedback/ack"),
        identity_review_max_bytes=int(os.getenv("YAIC_IDENTITY_REVIEW_MAX_BYTES", "134217728")),
        identity_review_max_frame_bytes=int(os.getenv("YAIC_IDENTITY_REVIEW_MAX_FRAME_BYTES", "16777216")),
        identity_review_max_samples=int(os.getenv("YAIC_IDENTITY_REVIEW_MAX_SAMPLES", "1000")),
        identity_review_min_free_bytes=int(os.getenv("YAIC_IDENTITY_REVIEW_MIN_FREE_BYTES", "536870912")),
        identity_review_ttl_seconds=int(os.getenv("YAIC_IDENTITY_REVIEW_TTL_SECONDS", "2592000")),
    )
