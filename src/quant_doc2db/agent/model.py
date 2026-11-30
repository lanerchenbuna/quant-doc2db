"""Budgeted OpenAI-compatible model calls with content-addressed offline replay."""

import base64
import json
import os
import urllib.error
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal, Protocol
from urllib.parse import urlparse

from quant_doc2db.agent.source import digest
from quant_doc2db.contracts.agent import AgentTask
from quant_doc2db.extraction.extractor import (
    enforce_egress_policy,
    normalize_chat_completions_url,
    strip_json_fence,
)


def canonical(value: object) -> bytes:
    return json.dumps(
        value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False
    ).encode()


def object_hash(value: object) -> str:
    return digest(canonical(value))


class AgentStop(RuntimeError):
    pass


def reject_nonfinite_json(value: str) -> None:
    raise ValueError("NON_FINITE_MODEL_JSON")


@dataclass(frozen=True)
class Reply:
    content: str
    input_tokens: int = 0
    output_tokens: int = 0
    usage_reported: bool = False


class Transport(Protocol):
    def complete(self, request: dict[str, Any], image: bytes | None = None) -> Reply: ...


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(
        self, req: Any, fp: Any, code: int, msg: str, headers: Any, newurl: str
    ) -> None:
        raise AgentStop("MODEL_REDIRECT_REFUSED")


class OpenAITransport:
    def __init__(
        self,
        base_url: str,
        api_key_env: str | None = None,
        *,
        egress_policy: Literal["external_allowed", "local_only"] = "external_allowed",
    ) -> None:
        self.url = normalize_chat_completions_url(base_url)
        enforce_egress_policy(self.url, policy=egress_policy)
        parsed = urlparse(self.url)
        if parsed.username or parsed.password or parsed.query or parsed.fragment:
            raise ValueError("CREDENTIALS_OR_QUERY_IN_ENDPOINT_NOT_ALLOWED")
        self.api_key_env = api_key_env

    def complete(self, request: dict[str, Any], image: bytes | None = None) -> Reply:
        headers = {"Content-Type": "application/json"}
        if self.api_key_env:
            key = os.environ.get(self.api_key_env, "").strip()
            if not key:
                raise AgentStop("MISSING_MODEL_API_KEY_ENV")
            headers["Authorization"] = "Bearer " + key
        user: Any = json.dumps(request["input"], ensure_ascii=False)
        if image is not None:
            user = [
                {"type": "text", "text": user},
                {
                    "type": "image_url",
                    "image_url": {
                        "url": "data:image/png;base64," + base64.b64encode(image).decode()
                    },
                },
            ]
        body = {
            "model": request["model"],
            "messages": [
                {"role": "system", "content": request["system"]},
                {"role": "user", "content": user},
            ],
            "temperature": 0,
            "response_format": {"type": "json_object"},
            "max_tokens": request["max_tokens"],
        }
        if str(request["model"]).startswith("qwen"):
            body["enable_thinking"] = False
        req = urllib.request.Request(self.url, data=canonical(body), headers=headers, method="POST")
        try:
            with urllib.request.build_opener(NoRedirect()).open(req, timeout=90) as response:
                raw = response.read(8_000_001)
                if len(raw) > 8_000_000:
                    raise AgentStop("MODEL_RESPONSE_TOO_LARGE")
                result = json.loads(raw)
        except urllib.error.HTTPError as exc:
            raise AgentStop(f"MODEL_HTTP_{exc.code}") from None
        except (urllib.error.URLError, TimeoutError):
            raise AgentStop("MODEL_CONNECTION_FAILED") from None
        try:
            text = result["choices"][0]["message"]["content"]
            if not isinstance(text, str):
                raise ValueError("No textual response")
            usage = result.get("usage") or {}
            input_tokens, output_tokens = usage.get("prompt_tokens"), usage.get("completion_tokens")
            known = all(type(v) is int and v >= 0 for v in (input_tokens, output_tokens))
            return Reply(text, int(input_tokens or 0), int(output_tokens or 0), known)
        except (KeyError, IndexError, TypeError, ValueError):
            raise AgentStop("INVALID_MODEL_ENVELOPE") from None


class ModelSession:
    def __init__(
        self,
        transport: Transport | None,
        directory: Path,
        task: AgentTask,
        *,
        model: str,
        vision_model: str | None = None,
        replay: Path | None = None,
    ) -> None:
        self.transport, self.directory, self.task = transport, directory, task
        self.model, self.vision_model, self.replay = model, vision_model, replay
        self.calls: list[dict[str, Any]] = []
        self.tokens = 0
        self.live_calls = 0
        (directory / "calls").mkdir()

    def ask(
        self, purpose: str, system: str, payload: dict[str, Any], *, image: bytes | None = None
    ) -> dict[str, Any]:
        if len(self.calls) >= self.task.max_model_calls:
            raise AgentStop("MODEL_CALL_BUDGET_EXHAUSTED")
        if image is not None and not self.vision_model:
            raise ValueError("VISION_MODEL_NOT_CONFIGURED")
        request = {
            "call_index": len(self.calls),
            "purpose": purpose,
            "system": system,
            "input": payload,
            "model": self.vision_model if image is not None else self.model,
            "image_sha256": digest(image) if image is not None else None,
            "max_tokens": 4096,
        }
        # UTF-8 bytes conservatively reserve text tokens; pixels have a separate reserve.
        reservation = len(canonical(request)) + 4096 + (8192 if image is not None else 0)
        if self.tokens + reservation > self.task.max_total_tokens:
            raise AgentStop("TOKEN_BUDGET_EXHAUSTED")
        key = object_hash(request)
        if self.replay:
            path = self.replay / "calls" / (key + ".json")
            if not path.is_file():
                raise AgentStop("REPLAY_CACHE_MISS")
            entry = json.loads(path.read_bytes())
            if "error" in entry:
                if entry.get("request") != request or entry.get("error_sha256") != object_hash(
                    entry["error"]
                ):
                    raise AgentStop("REPLAY_HASH_MISMATCH")
                self.tokens += reservation
                self.calls.append(entry["usage"])
                (self.directory / "calls" / (key + ".json")).write_bytes(canonical(entry))
                raise AgentStop(str(entry["error"]))
            if entry["request"] != request or entry["response_sha256"] != object_hash(
                entry["response"]
            ):
                raise AgentStop("REPLAY_HASH_MISMATCH")
            response = entry["response"]
        else:
            if self.transport is None:
                raise AgentStop("MODEL_TRANSPORT_REQUIRED")
            # Persist attempted request before the network call, including unbilled failures.
            (self.directory / "calls" / (key + ".pending.json")).write_bytes(canonical(request))
            self.live_calls += 1
            try:
                reply = self.transport.complete(request, image)
            except (AgentStop, ValueError, KeyError, OSError) as exc:
                error = str(exc) if isinstance(exc, AgentStop) else "INVALID_MODEL_RESPONSE"
                usage = {
                    "purpose": purpose,
                    "request_sha256": key,
                    "model": request["model"],
                    "input_tokens": 0,
                    "output_tokens": 0,
                    "usage_reported": False,
                    "budget_tokens": reservation,
                    "error": error,
                }
                entry = {
                    "request": request,
                    "error": error,
                    "error_sha256": object_hash(error),
                    "usage": usage,
                }
                self.tokens += reservation
                self.calls.append(usage)
                (self.directory / "calls" / (key + ".json")).write_bytes(canonical(entry))
                (self.directory / "calls" / (key + ".pending.json")).unlink(missing_ok=True)
                raise AgentStop(error) from None
            response = {
                "content": reply.content,
                "input_tokens": reply.input_tokens,
                "output_tokens": reply.output_tokens,
                "usage_reported": reply.usage_reported,
            }
        charged = (
            response["input_tokens"] + response["output_tokens"]
            if response["usage_reported"]
            else reservation
        )
        if type(charged) is not int or charged < 0:
            raise AgentStop("INVALID_TOKEN_USAGE")
        self.tokens += charged
        entry = {"request": request, "response": response, "response_sha256": object_hash(response)}
        (self.directory / "calls" / (key + ".json")).write_bytes(canonical(entry))
        (self.directory / "calls" / (key + ".pending.json")).unlink(missing_ok=True)
        if image is not None:
            (self.directory / "calls" / (digest(image) + ".png")).write_bytes(image)
        self.calls.append(
            {
                "purpose": purpose,
                "request_sha256": key,
                "model": request["model"],
                "input_tokens": response["input_tokens"],
                "output_tokens": response["output_tokens"],
                "usage_reported": response["usage_reported"],
                "budget_tokens": charged,
            }
        )
        parsed = json.loads(
            strip_json_fence(response["content"]), parse_constant=reject_nonfinite_json
        )
        if not isinstance(parsed, dict):
            raise ValueError("MODEL_RESPONSE_MUST_BE_OBJECT")
        return parsed
