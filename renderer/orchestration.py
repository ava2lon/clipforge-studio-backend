"""Model orchestration layer (Phase 6, Step 8).

Provider-independent task routing with:
- a deterministic local provider (always available, no external calls),
- an optional OpenAI-compatible HTTP provider (enabled only when
  ``CLIPFORGE_AI_API_KEY`` is set; per-task model via env),
- bounded retries with backoff on transient HTTP failures,
- structured-output validation with fallback to the local provider,
- content+config-hash caching (memory, plus optional disk directory) so
  unchanged clips are never re-analysed,
- a per-call ledger: latency always; token counts when the provider
  returns them; cost only when pricing env is configured (else ``None`` —
  costs are never invented).

Credentials live only in server environment variables.
"""
from __future__ import annotations

import hashlib
import json
import os
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Mapping

from renderer.metadata_gen import generate_local_metadata, validate_generated_metadata

TASK_METADATA = "metadata"
TASK_SUMMARY = "summarize"
TASK_IMAGE = "image_generation"
TASK_TRANSLATION = "translation"
MAX_IMAGE_BYTES = 10 * 1024 * 1024


class TranslationUnavailable(RuntimeError):
    """Raised when LLM translation is not configured or returns invalid output."""


@dataclass
class ModelCallRecord:
    task: str
    provider: str
    model: str | None
    latency_ms: float
    cache_hit: bool = False
    fallback_used: bool = False
    success: bool = True
    tokens_in: int | None = None
    tokens_out: int | None = None
    cost_usd: float | None = None
    error: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "task": self.task,
            "provider": self.provider,
            "model": self.model,
            "latency_ms": round(self.latency_ms, 2),
            "cache_hit": self.cache_hit,
            "fallback_used": self.fallback_used,
            "success": self.success,
            "tokens_in": self.tokens_in,
            "tokens_out": self.tokens_out,
            "cost_usd": self.cost_usd,
            "error": self.error,
        }


@dataclass
class Orchestrator:
    cache_dir: Path | None = None
    sleep: Callable[[float], None] = time.sleep
    _cache: dict[str, Any] = field(default_factory=dict)
    ledger: list[ModelCallRecord] = field(default_factory=list)

    # -- configuration -----------------------------------------------------
    @property
    def http_configured(self) -> bool:
        return bool(os.getenv("CLIPFORGE_AI_API_KEY", "").strip())

    def _model_for_task(self, task: str) -> str:
        env_key = f"CLIPFORGE_AI_MODEL_{task.upper()}"
        return os.getenv(env_key) or os.getenv("CLIPFORGE_AI_MODEL", "gpt-4o-mini")

    def _base_url(self) -> str:
        return (os.getenv("CLIPFORGE_AI_BASE_URL", "https://api.openai.com/v1") or "https://api.openai.com/v1").rstrip("/")

    def _timeout(self) -> float:
        try:
            return max(1.0, float(os.getenv("CLIPFORGE_AI_TIMEOUT_SECONDS", "30")))
        except ValueError:
            return 30.0

    def _price_per_1k(self) -> tuple[float, float] | None:
        raw_in = os.getenv("CLIPFORGE_AI_PRICE_IN_PER_1K")
        raw_out = os.getenv("CLIPFORGE_AI_PRICE_OUT_PER_1K")
        if raw_in is None or raw_out is None:
            return None
        try:
            return float(raw_in), float(raw_out)
        except ValueError:
            return None

    def providers_status(self) -> dict[str, Any]:
        return {
            "http_configured": self.http_configured,
            "local_provider": "local-extractive (deterministic, no external calls)",
            "tasks": {
                TASK_METADATA: self._model_for_task(TASK_METADATA) if self.http_configured else "local-extractive",
                TASK_SUMMARY: self._model_for_task(TASK_SUMMARY) if self.http_configured else "local-extractive",
                TASK_IMAGE: self._image_model() if self.image_configured else "unavailable (no image provider configured)",
                TASK_TRANSLATION: self._model_for_task(TASK_TRANSLATION) if self.http_configured else "unavailable (no LLM provider configured)",
            },
            "image_configured": self.image_configured,
            "cache_dir_configured": self.cache_dir is not None,
        }

    # -- image provider (Phase 7, optional + cost-controlled) -------------
    @property
    def image_configured(self) -> bool:
        return bool(os.getenv("CLIPFORGE_IMAGE_API_KEY", "").strip()
                    or os.getenv("CLIPFORGE_AI_API_KEY", "").strip())

    def _image_key(self) -> str:
        return os.getenv("CLIPFORGE_IMAGE_API_KEY", "").strip() or os.getenv("CLIPFORGE_AI_API_KEY", "").strip()

    def _image_base_url(self) -> str:
        raw = (os.getenv("CLIPFORGE_IMAGE_BASE_URL") or os.getenv("CLIPFORGE_AI_BASE_URL")
               or "https://api.openai.com/v1")
        return raw.rstrip("/")

    def _image_model(self) -> str:
        return os.getenv("CLIPFORGE_IMAGE_MODEL", "gpt-image-1")

    def _image_price(self) -> float | None:
        raw = os.getenv("CLIPFORGE_IMAGE_PRICE_USD")
        if raw is None:
            return None
        try:
            value = float(raw)
        except ValueError:
            return None
        return value if value >= 0 else None

    def generate_image(self, prompt: str, *, size: str = "1024x1024") -> tuple[bytes, dict[str, Any]]:
        """Generate one image via the configured provider; bounded retries.

        Returns (image_bytes, metadata). Raises RuntimeError when no image
        provider is configured or the provider fails after bounded retries.
        Callers must validate/decode the bytes before persisting.
        """
        if not self.image_configured:
            raise RuntimeError("AI image generation is not configured on this deployment")
        if not prompt or not prompt.strip() or len(prompt) > 1000:
            raise ValueError("Image prompt must be 1-1000 characters")
        if size not in ("1024x1024", "1024x1792", "1792x1024"):
            raise ValueError("Unsupported image size")
        started = time.perf_counter()
        body = {"model": self._image_model(), "prompt": prompt.strip(), "n": 1,
                "size": size, "response_format": "b64_json"}
        request = urllib.request.Request(
            f"{self._image_base_url()}/images/generations",
            data=json.dumps(body).encode("utf-8"),
            headers={"Authorization": f"Bearer {self._image_key()}",
                     "Content-Type": "application/json"},
            method="POST",
        )
        last_error: Exception | None = None
        for attempt in range(3):
            try:
                with urllib.request.urlopen(request, timeout=self._timeout()) as response:
                    raw = json.loads(response.read().decode("utf-8"))
                item = (raw.get("data") or [{}])[0]
                image_bytes: bytes | None = None
                if item.get("b64_json"):
                    import base64
                    image_bytes = base64.b64decode(item["b64_json"])
                elif item.get("url"):
                    url = str(item["url"])
                    if not url.startswith("https://"):
                        raise RuntimeError("Image provider returned a non-HTTPS URL")
                    fetch = urllib.request.Request(url, headers={"User-Agent": "ClipForge-Studio/0.2"})
                    with urllib.request.urlopen(fetch, timeout=self._timeout()) as fetched:
                        image_bytes = fetched.read(MAX_IMAGE_BYTES + 1)
                if not image_bytes or len(image_bytes) > MAX_IMAGE_BYTES:
                    raise RuntimeError("Image provider returned empty or oversized image data")
                price = self._image_price()
                self.ledger.append(ModelCallRecord(
                    task=TASK_IMAGE, provider="http", model=self._image_model(),
                    latency_ms=(time.perf_counter() - started) * 1000,
                    cost_usd=price,
                ))
                return image_bytes, {
                    "provider": "http", "model": self._image_model(), "size": size,
                    "bytes": len(image_bytes), "cost_usd": price,
                }
            except urllib.error.HTTPError as exc:
                last_error = exc
                if exc.code not in (429, 500, 502, 503, 504) or attempt == 2:
                    break
            except (TimeoutError, urllib.error.URLError, RuntimeError, ValueError) as exc:
                last_error = exc
                if attempt == 2:
                    break
            self.sleep(min(4.0, 0.5 * (2 ** attempt)))
        self.ledger.append(ModelCallRecord(
            task=TASK_IMAGE, provider="http", model=self._image_model(),
            latency_ms=(time.perf_counter() - started) * 1000,
            success=False, error=str(last_error)[:300] if last_error else "unknown error",
        ))
        raise RuntimeError(f"AI image generation failed: {last_error}")

    # -- caching -----------------------------------------------------------
    @staticmethod
    def cache_key(material: Mapping[str, Any]) -> str:
        canonical = json.dumps(material, sort_keys=True, separators=(",", ":"), default=str)
        return hashlib.sha256(canonical.encode("utf-8")).hexdigest()

    def _cache_get(self, key: str) -> Any | None:
        if key in self._cache:
            return self._cache[key]
        if self.cache_dir is not None:
            path = self.cache_dir / f"{key}.json"
            try:
                value = json.loads(path.read_text(encoding="utf-8"))
                self._cache[key] = value
                return value
            except (OSError, ValueError):
                return None
        return None

    def _cache_put(self, key: str, value: Any) -> None:
        self._cache[key] = value
        if self.cache_dir is not None:
            try:
                self.cache_dir.mkdir(parents=True, exist_ok=True)
                (self.cache_dir / f"{key}.json").write_text(json.dumps(value), encoding="utf-8")
            except OSError:
                pass

    # -- HTTP provider -----------------------------------------------------
    def _http_complete_json(self, task: str, prompt_payload: Mapping[str, Any], system: str | None = None) -> tuple[dict[str, Any], dict[str, Any]]:
        if system is None:
            system = (
                "You generate short-form clip metadata as strict JSON with keys: "
                "title, hook, description, hashtags, topics. Titles and hooks must reuse "
                "words from the transcript; never invent quotations."
            )
        body = {
            "model": self._model_for_task(task),
            "messages": [
                {"role": "system", "content": system},
                {"role": "user", "content": json.dumps(prompt_payload)},
            ],
            "response_format": {"type": "json_object"},
            "temperature": 0.2,
        }
        request = urllib.request.Request(
            f"{self._base_url()}/chat/completions",
            data=json.dumps(body).encode("utf-8"),
            headers={
                "Authorization": f"Bearer {os.getenv('CLIPFORGE_AI_API_KEY', '')}",
                "Content-Type": "application/json",
            },
            method="POST",
        )
        last_error: Exception | None = None
        for attempt in range(3):  # bounded: initial + 2 retries
            try:
                with urllib.request.urlopen(request, timeout=self._timeout()) as response:
                    raw = json.loads(response.read().decode("utf-8"))
                content = raw["choices"][0]["message"]["content"]
                parsed = json.loads(content)
                usage = raw.get("usage") or {}
                return parsed, usage
            except urllib.error.HTTPError as exc:
                last_error = exc
                if exc.code not in (429, 500, 502, 503, 504) or attempt == 2:
                    raise
            except (TimeoutError, urllib.error.URLError) as exc:
                last_error = exc
                if attempt == 2:
                    raise
            self.sleep(min(4.0, 0.5 * (2 ** attempt)))
        raise RuntimeError(f"AI provider call failed: {last_error}")

    # -- tasks -------------------------------------------------------------
    def generate_metadata(
        self,
        transcript: str,
        *,
        duration: float = 0.0,
        audience_scores: Mapping[str, float] | None = None,
        narrative_type: str | None = None,
        tone: str | None = None,
        aspect_ratio: str | None = None,
        content_id: str = "",
    ) -> dict[str, Any]:
        """Generate validated clip metadata via HTTP (if configured) with local fallback."""
        started = time.perf_counter()
        key_material = {
            "task": TASK_METADATA,
            "content_id": content_id,
            "transcript_sha256": hashlib.sha256((transcript or "").encode("utf-8")).hexdigest(),
            "tone": tone or "neutral",
            "aspect_ratio": aspect_ratio or "",
            "model": self._model_for_task(TASK_METADATA) if self.http_configured else "local",
        }
        key = self.cache_key(key_material)
        cached = self._cache_get(key)
        if cached is not None:
            self.ledger.append(ModelCallRecord(
                task=TASK_METADATA, provider="cache", model=None,
                latency_ms=(time.perf_counter() - started) * 1000, cache_hit=True,
            ))
            return cached

        fallback_used = False
        if self.http_configured:
            call_started = time.perf_counter()
            try:
                parsed, usage = self._http_complete_json(TASK_METADATA, {
                    "transcript": transcript[:6000],
                    "tone": tone or "neutral",
                    "duration_seconds": duration,
                })
                candidate = dict(generate_local_metadata(
                    transcript, duration=duration, audience_scores=audience_scores,
                    narrative_type=narrative_type, tone=tone, aspect_ratio=aspect_ratio,
                ))
                for field_name in ("title", "hook", "description", "hashtags", "topics"):
                    if isinstance(parsed.get(field_name), (str, list)):
                        candidate[field_name] = parsed[field_name]
                candidate["generation"] = {
                    "provider": "http",
                    "model": self._model_for_task(TASK_METADATA),
                    "duration_seconds": round(float(duration), 3) if duration else None,
                }
                validation = validate_generated_metadata(candidate, transcript)
                if validation["valid"]:
                    tokens_in = usage.get("prompt_tokens")
                    tokens_out = usage.get("completion_tokens")
                    pricing = self._price_per_1k()
                    cost = None
                    if pricing is not None and isinstance(tokens_in, int) and isinstance(tokens_out, int):
                        cost = round(tokens_in / 1000 * pricing[0] + tokens_out / 1000 * pricing[1], 6)
                    self.ledger.append(ModelCallRecord(
                        task=TASK_METADATA, provider="http", model=self._model_for_task(TASK_METADATA),
                        latency_ms=(time.perf_counter() - call_started) * 1000,
                        tokens_in=tokens_in if isinstance(tokens_in, int) else None,
                        tokens_out=tokens_out if isinstance(tokens_out, int) else None,
                        cost_usd=cost,
                    ))
                    self._cache_put(key, candidate)
                    return candidate
                fallback_used = True
                self.ledger.append(ModelCallRecord(
                    task=TASK_METADATA, provider="http", model=self._model_for_task(TASK_METADATA),
                    latency_ms=(time.perf_counter() - call_started) * 1000,
                    success=False, fallback_used=True,
                    error="structured output failed fidelity validation: " + "; ".join(validation["errors"][:2]),
                ))
            except Exception as exc:  # provider failure -> deterministic local fallback
                fallback_used = True
                self.ledger.append(ModelCallRecord(
                    task=TASK_METADATA, provider="http", model=self._model_for_task(TASK_METADATA),
                    latency_ms=(time.perf_counter() - call_started) * 1000,
                    success=False, fallback_used=True, error=str(exc)[:300],
                ))

        result = generate_local_metadata(
            transcript, duration=duration, audience_scores=audience_scores,
            narrative_type=narrative_type, tone=tone, aspect_ratio=aspect_ratio,
        )
        validation = validate_generated_metadata(result, transcript)
        result["generation"]["validation"] = validation
        if not self.http_configured or fallback_used:
            self.ledger.append(ModelCallRecord(
                task=TASK_METADATA, provider="local-extractive", model=None,
                latency_ms=(time.perf_counter() - started) * 1000,
                fallback_used=fallback_used,
            ))
        self._cache_put(key, result)
        return result

    def translate_texts(
        self,
        texts: list[str],
        *,
        source_language: str,
        target_language: str,
        glossary: Mapping[str, str] | None = None,
    ) -> dict[str, Any]:
        """Context-aware batched translation via the LLM provider.

        The local extractive provider cannot translate, so when no HTTP
        provider is configured this raises TranslationUnavailable instead of
        fabricating word-for-word output. Output length must match input.
        """
        started = time.perf_counter()
        clean_texts = [str(item) for item in texts]
        key = self.cache_key({
            "task": TASK_TRANSLATION,
            "texts_sha256": hashlib.sha256(json.dumps(clean_texts, ensure_ascii=False).encode("utf-8")).hexdigest(),
            "source_language": source_language,
            "target_language": target_language,
            "glossary": dict(glossary or {}),
            "model": self._model_for_task(TASK_TRANSLATION) if self.http_configured else "unavailable",
        })
        cached = self._cache_get(key)
        if cached is not None:
            self.ledger.append(ModelCallRecord(
                task=TASK_TRANSLATION, provider="cache", model=None,
                latency_ms=(time.perf_counter() - started) * 1000, cache_hit=True,
            ))
            return dict(cached)
        if not self.http_configured:
            self.ledger.append(ModelCallRecord(
                task=TASK_TRANSLATION, provider="unavailable", model=None,
                latency_ms=(time.perf_counter() - started) * 1000,
                success=False, error="CLIPFORGE_AI_API_KEY is not configured",
            ))
            raise TranslationUnavailable("Translation requires a configured LLM provider (CLIPFORGE_AI_API_KEY)")
        system = (
            "You are a professional translator for video subtitles. Translate each input "
            "text from the source language to the target language preserving meaning, tone, "
            "idioms, humor and speaker intent — never word-for-word when that distorts meaning. "
            "Apply any glossary terminology exactly. Return strict JSON with a single key "
            "\"translations\" holding a list of strings in the same order and length as the input."
        )
        payload: dict[str, Any] = {
            "source_language": source_language,
            "target_language": target_language,
            "texts": clean_texts,
        }
        if glossary:
            payload["glossary"] = dict(glossary)
        call_started = time.perf_counter()
        try:
            parsed, usage = self._http_complete_json(TASK_TRANSLATION, payload, system=system)
        except Exception as exc:
            self.ledger.append(ModelCallRecord(
                task=TASK_TRANSLATION, provider="http", model=self._model_for_task(TASK_TRANSLATION),
                latency_ms=(time.perf_counter() - call_started) * 1000,
                success=False, error=str(exc)[:300],
            ))
            raise TranslationUnavailable(f"Translation provider call failed: {exc}") from exc
        translations = parsed.get("translations") if isinstance(parsed, dict) else None
        if (not isinstance(translations, list) or len(translations) != len(clean_texts)
                or any(not isinstance(item, str) or not item.strip() for item in translations)):
            self.ledger.append(ModelCallRecord(
                task=TASK_TRANSLATION, provider="http", model=self._model_for_task(TASK_TRANSLATION),
                latency_ms=(time.perf_counter() - call_started) * 1000,
                success=False, error="structured output failed length/non-empty validation",
            ))
            raise TranslationUnavailable("Translation provider returned malformed output")
        tokens_in = usage.get("prompt_tokens") if isinstance(usage, dict) else None
        tokens_out = usage.get("completion_tokens") if isinstance(usage, dict) else None
        pricing = self._price_per_1k()
        cost = None
        if pricing is not None and isinstance(tokens_in, int) and isinstance(tokens_out, int):
            cost = round(tokens_in / 1000 * pricing[0] + tokens_out / 1000 * pricing[1], 6)
        self.ledger.append(ModelCallRecord(
            task=TASK_TRANSLATION, provider="http", model=self._model_for_task(TASK_TRANSLATION),
            latency_ms=(time.perf_counter() - call_started) * 1000,
            tokens_in=tokens_in if isinstance(tokens_in, int) else None,
            tokens_out=tokens_out if isinstance(tokens_out, int) else None,
            cost_usd=cost,
        ))
        result = {
            "translations": list(translations),
            "provider": "http",
            "model": self._model_for_task(TASK_TRANSLATION),
            "cached": False,
        }
        self._cache_put(key, result)
        return result

    def ledger_summary(self) -> dict[str, Any]:
        costs = [r.cost_usd for r in self.ledger if r.cost_usd is not None]
        return {
            "calls": len(self.ledger),
            "fallbacks": sum(1 for r in self.ledger if r.fallback_used),
            "failures": sum(1 for r in self.ledger if not r.success),
            "cache_hits": sum(1 for r in self.ledger if r.cache_hit),
            "total_latency_ms": round(sum(r.latency_ms for r in self.ledger), 2),
            "tokens_in": sum(r.tokens_in or 0 for r in self.ledger) or None,
            "tokens_out": sum(r.tokens_out or 0 for r in self.ledger) or None,
            "cost_usd_total": round(sum(costs), 6) if costs else None,
            "cost_note": "null when provider pricing is not configured; costs are never estimated silently",
            "records": [r.to_dict() for r in self.ledger],
        }
