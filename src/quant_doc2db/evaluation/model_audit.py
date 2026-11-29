"""Content-addressed model response cache and explicit token pricing for experiments."""

from __future__ import annotations

import hashlib
import json
import os
import tempfile
from dataclasses import asdict
from decimal import Decimal, localcontext
from pathlib import Path
from typing import Any

from quant_doc2db.extraction.extractor import ModelResponsePayload, OpenAICompatibleJSONBackend
from quant_doc2db.extraction.visual_judge import (
    OpenAICompatibleVisionBackend,
    SignResolutionVerdict,
    VisionAuditRecord,
    VisualCropInput,
)
from quant_doc2db.validation.compiler import ARITHMETIC_CONTEXT


def digest(value: Any) -> str:
    return hashlib.sha256(
        json.dumps(value, sort_keys=True, ensure_ascii=False).encode()
    ).hexdigest()


def _store_once(path: Path, payload: bytes) -> None:
    """Publish a complete immutable cache file even if two workers finish together."""
    with tempfile.NamedTemporaryFile(dir=path.parent) as tmp:
        tmp.write(payload)
        tmp.flush()
        try:
            os.link(tmp.name, path)
        except FileExistsError:
            pass


def token_cost(
    audits: list[dict[str, Any]],
    input_rate: Decimal | None,
    output_rate: Decimal | None,
) -> Decimal | None:
    if not audits:
        return Decimal("0")
    if input_rate is None or output_rate is None or any(not a["usage_reported"] for a in audits):
        return None
    with localcontext(ARITHMETIC_CONTEXT):
        return sum(
            (
                (
                    Decimal(a["prompt_tokens"]) * input_rate
                    + Decimal(a["completion_tokens"]) * output_rate
                )
                / Decimal(1_000_000)
                for a in audits
            ),
            Decimal("0"),
        )


class CachedJSONBackend:
    def __init__(
        self,
        backend: OpenAICompatibleJSONBackend,
        cache_dir: Path,
        *,
        replay_only: bool = False,
    ) -> None:
        self.backend = backend
        self.model_name = backend.model_name
        self.model_revision = backend.model_revision
        self.cache_dir = cache_dir
        self.audits: list[dict[str, Any]] = []
        self.replay_only = replay_only

    def generate_json(self, *, prompt: str, pass_index: int) -> ModelResponsePayload:
        key = digest(
            {
                "protocol": "benchmark-json-v2",
                "endpoint": self.backend.endpoint_url,
                "model": self.model_name,
                "prompt": prompt,
                "pass": pass_index,
                "max_tokens": self.backend._max_tokens,
                "enable_thinking": self.backend._enable_thinking,
            }
        )
        path = self.cache_dir / f"{key}.json"
        cached = path.is_file()
        if not cached:
            if self.replay_only:
                raise ValueError("MODEL_REPLAY_CACHE_MISSING")
            response = self.backend.generate_json(prompt=prompt, pass_index=pass_index)
            data = {
                "request_sha256": key,
                "response": asdict(response),
                "response_sha256": digest(asdict(response)),
            }
            path.parent.mkdir(parents=True, exist_ok=True)
            _store_once(path, (json.dumps(data, ensure_ascii=False, indent=2) + "\n").encode())
        data = json.loads(path.read_text())
        if data["request_sha256"] != key or digest(data["response"]) != data["response_sha256"]:
            raise ValueError("MODEL_CACHE_INTEGRITY_FAILURE")
        response = ModelResponsePayload(**data["response"])
        self.audits.append(
            {
                "request_sha256": key,
                "response_sha256": data["response_sha256"],
                "prompt_sha256": hashlib.sha256(prompt.encode()).hexdigest(),
                "model": response.response_model or self.model_name,
                "prompt_tokens": response.prompt_tokens,
                "completion_tokens": response.completion_tokens,
                "usage_reported": response.usage_reported,
                "cached": cached,
                "used_image_crop": False,
            }
        )
        return response


class CachedVisionBackend:
    def __init__(
        self,
        backend: OpenAICompatibleVisionBackend,
        cache_dir: Path,
        *,
        replay_only: bool = False,
    ) -> None:
        self.backend = backend
        self.model_name = backend.model_name
        self.model_revision = backend.model_revision
        self.cache_dir = cache_dir
        self.audits: list[dict[str, Any]] = []
        self.replay_only = replay_only

    def inspect_repair(self, prompt: str, image: bytes | None) -> dict[str, Any]:
        image_sha = hashlib.sha256(image).hexdigest() if image else None
        request = {
            "protocol": "bounded-source-repair-v1",
            "endpoint": self.backend.endpoint_url,
            "model": self.model_name,
            "prompt": prompt,
            "image_sha256": image_sha,
        }
        key = digest(request)
        path = self.cache_dir / f"{key}.json"
        cached = path.is_file()
        if not cached:
            if self.replay_only:
                raise ValueError("VISION_REPLAY_CACHE_MISSING")
            verdict = self.backend.inspect_repair(prompt, image)
            response = {"verdict": verdict, "usage": asdict(self.backend.audit_history[-1])}
            data = {
                "request": request,
                "request_sha256": key,
                "response": response,
                "response_sha256": digest(response),
            }
            path.parent.mkdir(parents=True, exist_ok=True)
            # Store private PDF crops beside the cache for byte-for-byte replay.
            if image and image_sha:
                _store_once(path.parent / f"{image_sha}.png", image)
            _store_once(path, (json.dumps(data, ensure_ascii=False, indent=2) + "\n").encode())
        data = json.loads(path.read_bytes())
        if (
            data["request_sha256"] != key
            or data["request"] != request
            or digest(data["response"]) != data["response_sha256"]
        ):
            raise ValueError("VISION_CACHE_INTEGRITY_FAILURE")
        if (
            image_sha
            and hashlib.sha256((path.parent / f"{image_sha}.png").read_bytes()).hexdigest()
            != image_sha
        ):
            raise ValueError("VISION_CROP_INTEGRITY_FAILURE")
        record = data["response"]
        usage = VisionAuditRecord(**record["usage"])
        self.audits.append(
            {
                "request_sha256": key,
                "response_sha256": data["response_sha256"],
                "image_sha256": image_sha,
                "model": self.model_name,
                "prompt_tokens": usage.prompt_tokens,
                "completion_tokens": usage.completion_tokens,
                "usage_reported": usage.usage_reported,
                "cached": cached,
                "used_image_crop": image is not None,
            }
        )
        result: dict[str, Any] = record["verdict"]
        return result

    def inspect_sign_conflict(self, crop: VisualCropInput) -> SignResolutionVerdict:
        payload = asdict(crop)
        payload["crop_png_bytes"] = hashlib.sha256(crop.crop_png_bytes or b"").hexdigest()
        key = digest(
            {
                "protocol": "benchmark-vision-v2",
                "endpoint": self.backend.endpoint_url,
                "model": self.model_name,
                "crop": payload,
            }
        )
        path = self.cache_dir / f"{key}.json"
        cached = path.is_file()
        if not cached:
            if self.replay_only:
                raise ValueError("VISION_REPLAY_CACHE_MISSING")
            verdict = self.backend.inspect_sign_conflict(crop)
            audit = self.backend.audit_history[-1]
            data = {
                "request_sha256": key,
                "verdict": asdict(verdict),
                "response_sha256": digest(asdict(verdict)),
                "audit": asdict(audit),
            }
            path.parent.mkdir(parents=True, exist_ok=True)
            _store_once(path, (json.dumps(data, ensure_ascii=False, indent=2) + "\n").encode())
        data = json.loads(path.read_text())
        if data["request_sha256"] != key or digest(data["verdict"]) != data["response_sha256"]:
            raise ValueError("VISION_CACHE_INTEGRITY_FAILURE")
        verdict = SignResolutionVerdict(**data["verdict"])
        audit = VisionAuditRecord(**data["audit"])
        self.audits.append(
            {
                "request_sha256": key,
                "response_sha256": data["response_sha256"],
                "model": self.model_name,
                "prompt_tokens": audit.prompt_tokens,
                "completion_tokens": audit.completion_tokens,
                "usage_reported": audit.usage_reported,
                "cached": cached,
                "used_image_crop": audit.used_image_crop,
            }
        )
        return verdict
