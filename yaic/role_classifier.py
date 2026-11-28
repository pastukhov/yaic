from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .vlm_client import VlmClient

logger = logging.getLogger(__name__)

DEFAULT_ROLES: dict[str, str] = {
    "courier": (
        "Thermal delivery bag, logos of delivery services "
        "(Yandex, CDEK, Ozon, Wildberries, DHL, etc.), or visible parcel-delivery activity. "
        "An ordinary shopping bag or a single box alone is insufficient"
    ),
    "postman": "Postal service uniform, letter bag or envelope bundle",
    "cleaner": (
        "Visible cleaning equipment or activity: mop, broom, dustpan, cleaning bucket, "
        "cleaning cart, cleaning products, sweeping, mopping or wiping surfaces. "
        "Protective gloves together with a cleaning apron or work vest and surface-cleaning "
        "activity also support this role; gloves or a vest alone are insufficient. "
        "Cleaning staff may wear ordinary clothing; a uniform is not required"
    ),
    "technician": (
        "Repair or maintenance activity, diagnostic equipment, repair tools or utility belt. "
        "Includes electricians, plumbers and appliance or intercom technicians. "
        "A hard hat or high-visibility vest alone is insufficient"
    ),
    "mover": (
        "Moving furniture, large appliances or multiple bulky household items, "
        "using moving straps or a furniture dolly. Prefer courier for parcel delivery"
    ),
    "builder": (
        "Construction or renovation activity, building materials such as cement bags, "
        "plasterboard or tiles, masonry or plastering tools. "
        "Prefer technician for equipment repair; a hard hat alone is insufficient"
    ),
    "security": (
        "Clearly marked private security uniform or badge (e.g. SECURITY, ОХРАНА, ЧОП), "
        "supported by security-duty equipment. Do not confuse with police; "
        "dark clothes or a radio alone are insufficient"
    ),
    "gardener": (
        "Visible plant-care or landscaping activity with pruning shears, hedge trimmer, "
        "lawn equipment or other gardening tools. Carrying a plant alone is insufficient"
    ),
    "pest_control": (
        "Visible pest-treatment equipment such as a treatment sprayer or fogger together "
        "with protective coveralls, respirator or pest-control service markings. "
        "A mask, protective suit or generic cleaning bottle alone is insufficient"
    ),
    "doctor": (
        "Medical professional, including doctor, nurse or paramedic: medical uniform "
        "with medical insignia, stethoscope or professional medical kit. "
        "A face mask or plain white coat alone is insufficient"
    ),
    "police": (
        "Police uniform, badge, cap with police insignia, holster or duty belt"
    ),
    "firefighter": (
        "Firefighter turnout gear, helmet, reflective stripes, fire department insignia"
    ),
    "rescuer": (
        "Clearly marked rescue-service uniform (e.g. RESCUE, СПАСАТЕЛЬ, МЧС) "
        "with rescue equipment. Prefer firefighter for firefighting turnout gear, "
        "and doctor for ambulance medical personnel. A reflective vest alone is insufficient"
    ),
    "military": (
        "Military uniform or camouflage, rank insignia, military cap or beret, combat boots"
    ),
    "neighbor": (
        "Positive visible evidence of being a resident or neighbor. "
        "Casual everyday clothing alone is insufficient; if uncertain use stranger"
    ),
    "stranger": "Does not clearly fit any of the above categories",
}


_RU_ROLE_NAMES = {
    "courier": "курьер", "postman": "почтальон", "technician": "мастер",
    "cleaner": "сотрудник уборки",
    "mover": "грузчик", "builder": "строитель", "security": "охранник",
    "gardener": "садовник", "pest_control": "специалист по дезинсекции",
    "rescuer": "спасатель",
    "doctor": "медработник", "police": "сотрудник полиции", "firefighter": "пожарный",
    "military": "военнослужащий", "neighbor": "сосед", "stranger": "незнакомец",
}


@dataclass
class RoleResult:
    role: str
    role_confidence: float
    role_reason: str
    role_name: str = ""


class RoleClassifier:
    """Classify the role of an unrecognised visitor using a single VLM call."""

    def __init__(
        self,
        vlm_client: VlmClient,
        language: str,
        roles: dict[str, str] | None = None,
    ) -> None:
        self._vlm = vlm_client
        self._language = language
        self._roles = roles if roles is not None else DEFAULT_ROLES

    def classify(self, image_bytes: bytes) -> RoleResult:
        prompt = self._build_prompt()
        try:
            raw = self._vlm.classify_role(image_bytes, prompt)
        except Exception:
            logger.warning("Role classification VLM call failed", exc_info=True)
            return RoleResult(role="stranger", role_confidence=0.0, role_reason="",
                              role_name=self._role_name("stranger", {}))

        role = str(raw.get("role", "stranger")).strip() or "stranger"
        if role not in self._roles:
            role = "stranger"

        try:
            confidence = float(raw.get("confidence", 0.0))
        except (TypeError, ValueError):
            confidence = 0.0

        reason = str(raw.get("reason", "")).strip()
        logger.debug("Role classified: role=%s confidence=%.3f", role, confidence)
        return RoleResult(role=role, role_confidence=round(confidence, 4), role_reason=reason,
                          role_name=self._role_name(role, raw))

    def _role_name(self, role: str, raw: dict) -> str:
        if self._language.lower().split("-")[0] == "ru" and role in _RU_ROLE_NAMES:
            return _RU_ROLE_NAMES[role]
        value = raw.get("role_name")
        return value.strip() if isinstance(value, str) and value.strip() else role

    def _build_prompt(self) -> str:
        roles_block = "\n".join(
            f'  "{role}" — {desc}' for role, desc in self._roles.items()
        )
        valid_roles = ", ".join(f'"{r}"' for r in self._roles)
        example_role = next(iter(self._roles))
        return (
            "You are analysing a frame from a video intercom camera.\n"
            "Classify the visitor's role based on their clothing, accessories, and visible attributes.\n\n"
            "Use visible equipment and activity as stronger evidence than ordinary clothing. "
            "Do not infer a role from gender or age. If evidence is insufficient, use stranger.\n\n"
            f"Available roles:\n{roles_block}\n\n"
            "Return ONLY valid JSON. No markdown, no extra text.\n"
            f'role must be exactly one of: {valid_roles}.\n'
            "confidence is a number from 0.0 to 1.0.\n"
            f'role_name and reason MUST use language \'{self._language}\'.\n'
            'role is a machine code; role_name is the human-readable localized role.\n'
            f'JSON shape: {{"role": "{example_role}", "role_name": "{self._role_name(example_role, {})}", "confidence": 0.9, "reason": "short reason"}}'
        )
