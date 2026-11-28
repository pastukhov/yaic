from __future__ import annotations

import base64
import json
import logging
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Optional

import httpx
from pydantic import BaseModel, Field, model_validator

from .vlm_client import VlmClient, PersonDetail

if TYPE_CHECKING:
    from .face_recognition import FaceRecognizer
    from .role_classifier import RoleClassifier

logger = logging.getLogger(__name__)


class ImageMessage(BaseModel):
    device: Optional[str] = None
    event_id: Optional[str] = Field(default=None, max_length=128, pattern=r"^[A-Za-z0-9._:-]+$")
    image_b64: Optional[str] = None
    image_url: Optional[str] = None

    @model_validator(mode="after")
    def check_image_source(self) -> "ImageMessage":
        if not self.image_b64 and not self.image_url:
            raise ValueError("Payload must contain 'image_b64' or 'image_url'")
        return self


def fetch_image_bytes(msg: ImageMessage, timeout: float = 5.0) -> bytes:
    if msg.image_b64:
        return base64.b64decode(msg.image_b64)

    try:
        with httpx.Client() as client:
            response = client.get(
                msg.image_url,
                timeout=timeout,
                follow_redirects=True,
            )
            response.raise_for_status()
            return response.content
    except Exception as exc:
        raise RuntimeError(f"Failed to fetch image from {msg.image_url!r}: {exc}") from exc


@dataclass(frozen=True)
class ProcessingResult:
    payload: dict[str, Any]
    image_bytes: bytes
    people: tuple[PersonDetail, ...]


class ProcessingFailure(Exception):
    """A failed analysis with the exact input image retained for diagnostics."""

    def __init__(self, image_bytes: bytes, event_id: str | None, original_error: Exception) -> None:
        super().__init__("Image processing failed")
        self.image_bytes = image_bytes
        self.event_id = event_id
        self.original_error = original_error


class Processor:
    def __init__(
        self,
        vlm_client: VlmClient,
        face_recognizer: FaceRecognizer | None = None,
        role_classifier: RoleClassifier | None = None,
        metrics=None,
    ) -> None:
        from .metrics import metrics as default_metrics
        self._metrics = metrics if metrics is not None else default_metrics
        self._qwen = vlm_client
        self._face_recognizer = face_recognizer
        self._role_classifier = role_classifier

    def process_message(self, payload: bytes, source_id: str) -> ProcessingResult:
        with self._metrics.stage("pipeline"):
            return self._process_message(payload, source_id)

    def _process_message(self, payload: bytes, source_id: str) -> ProcessingResult:
        with self._metrics.stage("extract_image"):
            image_bytes, device, event_id = self._extract_image(payload)
        try:
            return self._analyze_image(image_bytes, device, event_id, source_id)
        except Exception as exc:
            raise ProcessingFailure(image_bytes, event_id, exc) from None

    def _analyze_image(self, image_bytes: bytes, device: str | None,
                       event_id: str | None, source_id: str) -> ProcessingResult:
        with self._metrics.stage("classification"):
            result = self._qwen.classify_image(image_bytes)

        output = result.to_payload()
        output["source"] = source_id
        if device:
            output["device"] = device
        if event_id is not None:
            output["event_id"] = event_id

        if result.label == "person" and self._face_recognizer is not None:
            with self._metrics.stage("face_recognition"):
                face_result = self._face_recognizer.recognize(image_bytes)
            person: dict[str, Any] = output.setdefault("person", {})
            person["identity"] = face_result.identity
            person["identity_confidence"] = face_result.identity_confidence
            person["identity_stage"] = face_result.identity_stage
            person["role"] = None
            person["role_code"] = None
            person["role_confidence"] = None
            person["role_reason"] = None

            if face_result.identity is None and self._role_classifier is not None:
                try:
                    with self._metrics.stage("role_classification"):
                        role_result = self._role_classifier.classify(image_bytes)
                    person["role"] = role_result.role_name or role_result.role
                    person["role_code"] = role_result.role
                    person["role_confidence"] = role_result.role_confidence
                    person["role_reason"] = role_result.role_reason
                except Exception:
                    logger.warning("Role classification failed", exc_info=True)

        return ProcessingResult(payload=output, image_bytes=image_bytes, people=result.person.details)

    def _extract_image(self, payload: bytes) -> tuple[bytes, str | None, str | None]:
        if not payload:
            raise ValueError("Empty payload")

        try:
            decoded = payload.decode("utf-8")
            data = json.loads(decoded)
        except (UnicodeDecodeError, json.JSONDecodeError):
            return payload, None, None

        if not isinstance(data, dict):
            raise ValueError("JSON payload must be an object")

        msg = ImageMessage(**data)
        image_bytes = fetch_image_bytes(msg)
        return image_bytes, msg.device, msg.event_id
