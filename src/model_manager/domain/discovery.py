"""OpenRouter, NVIDIA, Ollama, Gemini, and HuggingFace model discovery logic."""
from __future__ import annotations

import json
import os
import re
import time
import urllib.request
import urllib.error
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, NamedTuple
from dataclasses import dataclass

from model_manager.config import AppConfig

# --- Constants ---
OPENROUTER_API_URL = "https://openrouter.ai/api/v1/models"
OPENROUTER_CHAT_URL = "https://openrouter.ai/api/v1/chat/completions"
NVIDIA_API_URL = "https://integrate.api.nvidia.com/v1/models"
NVIDIA_NVCF_API_URL = "https://api.nvcf.nvidia.com/v2/nvcf/functions"
NVIDIA_CHAT_URL = "https://integrate.api.nvidia.com/v1/chat/completions"
OLLAMA_API_URL = "https://ollama.com/api/tags"
OLLAMA_CHAT_URL = "https://ollama.com/api/chat"
GEMINI_API_URL = "https://generativelanguage.googleapis.com/v1beta/models"
GEMINI_CHAT_URL_TEMPLATE = "https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
HF_HUB_MODELS_URL = "https://huggingface.co/api/models?filter=text-generation&inference=warm&sort=likes&direction=-1&limit=1000"
HF_ROUTER_CHAT_URL = "https://router.huggingface.co/v1/chat/completions"

STATUS_MAP = {
    "200": "up",
    "401": "unauthorized",
    "402": "unauthorized",
    "403": "forbidden",
    "404": "not_found",
    "408": "timeout",
    "429": "ratelimit",
    "000": "timeout",
    "500": "down",
    "502": "down",
    "503": "unavailable",
    "504": "down",
}

@dataclass
class PingResult:
    """The result of a single model health probe."""
    status: str
    latency_ms: float
    code: str
    error: Optional[str] = None
    debug_info: Optional[Dict[str, Any]] = None


@dataclass
class ChatResult:
    """The result of a single chat completion request."""
    text: str
    latency_ms: float
    code: str
    raw: Dict[str, Any]
    prompt_tokens: Optional[int] = None
    completion_tokens: Optional[int] = None
    total_tokens: Optional[int] = None
    tokens_per_sec: Optional[float] = None
    finish_reason: Optional[str] = None

def fetch_openrouter_free_models() -> List[Dict[str, Any]]:
    """Fetch all models from OpenRouter and filter for free ones."""
    try:
        req = urllib.request.Request(OPENROUTER_API_URL)
        with urllib.request.urlopen(req) as response:
            data = json.loads(response.read().decode())
            all_models = data.get("data", [])

            free_models = []
            for m in all_models:
                pricing = m.get("pricing", {})
                if (float(pricing.get("prompt", -1)) == 0 and
                    float(pricing.get("completion", -1)) == 0):

                    free_models.append({
                        "id": m.get("id"),
                        "name": m.get("name"),
                        "context_length": m.get("context_length"),
                        "architecture": m.get("architecture"),
                        "description": m.get("description"),
                        "tags": m.get("tags", []),
                    })
            return free_models
    except Exception as e:
        raise RuntimeError(f"Failed to fetch models from OpenRouter: {e}")

def _parse_model_id(model_id: str) -> dict:
    """Extract owner, short name, and param count from a model ID.

    NVIDIA v1 model IDs follow the pattern {owner}/{model-family}-{size}b-{suffix}.
    Example: meta/llama-3.1-8b-instruct -> owner=meta, name=llama-3.1-8b-instruct, size=8
    """
    parts = model_id.split("/")
    owner = parts[0] if len(parts) > 1 else "unknown"
    short_name = parts[-1]
    match = re.search(r'(\d+)b', short_name)
    param_count = int(match.group(1)) if match else None
    return {
        "owner": owner,
        "short_name": short_name,
        "param_count_b": param_count,
    }


def _normalize_v1_to_nvcf(model_id: str) -> str:
    """Normalize a v1 model ID to match the NVCF function naming convention.

    v1: meta/llama-3.1-8b-instruct -> NVCF: ai-llama-3_1-8b-instruct
    The owner prefix is stripped and dots are replaced with underscores.
    """
    short = model_id.split("/")[-1].lower()
    return short.replace(".", "_")


def fetch_nvidia_models(api_key: str, enrich_nvcf: bool = True) -> List[Dict[str, Any]]:
    """Fetch models from NVIDIA API.

    Fetches the base model list from /v1/models, parses model IDs for owner
    and param count, and optionally enriches with NVCF deployment status.

    Args:
        api_key: NVIDIA API key.
        enrich_nvcf: If True, also fetch from the NVCF functions API to get
            deployment status (ACTIVE/INACTIVE/DEGRADING) and health endpoint
            info for each model.

    Returns:
        List of model dicts with id, name, owner, param_count_b, and (when
        enriched) nvcf_status and health_uri.
    """
    try:
        headers = {
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json"
        }
        req = urllib.request.Request(NVIDIA_API_URL, headers=headers)
        with urllib.request.urlopen(req) as response:
            data = json.loads(response.read().decode())
            all_models = data.get("data", [])

        # Optionally fetch NVCF enrichment
        nvcf_lookup: dict[str, dict] = {}
        if enrich_nvcf:
            nvcf_lookup = _fetch_nvcf_enrichment(api_key)

        free_models = []
        for m in all_models:
            model_id = m.get("id", "")
            parsed = _parse_model_id(model_id)
            normalized = _normalize_v1_to_nvcf(model_id)
            nvcf = nvcf_lookup.get(normalized, {})

            free_models.append({
                "id": model_id,
                "name": model_id,
                "owner": parsed["owner"],
                "short_name": parsed["short_name"],
                "param_count_b": parsed["param_count_b"],
                "context_length": None,
                "architecture": None,
                "description": nvcf.get("description", ""),
                "tags": [],
                "nvcf_status": nvcf.get("status", "unknown"),
            })
        return free_models
    except Exception as e:
        raise RuntimeError(f"Failed to fetch models from NVIDIA: {e}")


def _fetch_nvcf_enrichment(api_key: str) -> dict[str, dict]:
    """Fetch NVCF function statuses and build a lookup keyed by normalized name.

    Returns:
        Dict mapping normalized model names (e.g. 'llama-3_1-8b-instruct')
        to their NVCF data (status, health_uri, description, etc.).
    """
    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
    }
    req = urllib.request.Request(NVIDIA_NVCF_API_URL, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            body = json.loads(resp.read().decode())
    except Exception:
        return {}

    functions = body.get("functions", [])
    lookup: dict[str, dict] = {}
    for fn in functions:
        name = fn.get("name", "")
        # Strip "ai-" prefix to match normalized v1 names
        normalized = name.lower()
        if normalized.startswith("ai-"):
            normalized = normalized[3:]
        lookup[normalized] = {
            "status": fn.get("status", "unknown"),
            "health_uri": fn.get("healthUri", ""),
            "health_port": fn.get("health", {}).get("port"),
            "created_at": fn.get("createdAt", ""),
            "description": fn.get("description", ""),
        }

    return lookup

def fetch_ollama_models(api_key: str) -> List[Dict[str, Any]]:
    """Fetch models from Ollama Cloud and map to internal representation."""
    try:
        headers = {
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json"
        }
        req = urllib.request.Request(OLLAMA_API_URL, headers=headers)
        with urllib.request.urlopen(req) as response:
            data = json.loads(response.read().decode())
            all_models = data.get("models", [])

            models = []
            for m in all_models:
                model_id = m.get("name", "")
                models.append({
                    "id": model_id,
                    "name": model_id,
                    "context_length": None,
                    "architecture": None,
                    "description": None,
                    "tags": [],
                })
            return models
    except Exception as e:
        raise RuntimeError(f"Failed to fetch models from Ollama: {e}")

def fetch_gemini_models(api_key: str) -> List[Dict[str, Any]]:
    """Fetch models from Gemini (Google AI Studio)."""
    try:
        url = f"{GEMINI_API_URL}?key={api_key}"
        req = urllib.request.Request(url)
        with urllib.request.urlopen(req) as response:
            data = json.loads(response.read().decode())
            all_models = data.get("models", [])

            models = []
            for m in all_models:
                # Only include models that support content generation
                if "generateContent" in m.get("supportedGenerationMethods", []):
                    model_id = m.get("name", "").replace("models/", "")
                    models.append({
                        "id": model_id,
                        "name": m.get("displayName"),
                        "context_length": m.get("inputTokenLimit"),
                        "architecture": None,
                        "description": m.get("description"),
                        "tags": [],
                    })
            return models
    except Exception as e:
        raise RuntimeError(f"Failed to fetch models from Gemini: {e}")

def fetch_huggingface_models(api_key: str) -> List[Dict[str, Any]]:
    """Fetch warm (free, serverless) text-generation models from the HF Hub.

    Equivalent to ``InferenceClient(token).list_deployed_models()``
    filtered to the ``"text-generation"`` key, but implemented with stdlib
    ``urllib`` to avoid a ``huggingface_hub`` dependency.
    """
    try:
        headers = {
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
        }
        req = urllib.request.Request(HF_HUB_MODELS_URL, headers=headers)
        with urllib.request.urlopen(req) as response:
            all_models = json.loads(response.read().decode())

            models = []
            for m in all_models:
                model_id = m.get("id", "")
                if not model_id:
                    continue
                models.append({
                    "id": model_id,
                    "name": model_id,
                    "context_length": None,
                    "architecture": None,
                    "description": None,
                    "tags": m.get("tags", []),
                })
            return models
    except Exception as e:
        raise RuntimeError(f"Failed to fetch models from HuggingFace: {e}")

def _build_chat_request(
    provider: str,
    model_id: str,
    api_key: str,
    prompt: str,
    max_tokens: int | None = None,
) -> tuple[str, Dict[str, str], Dict[str, Any]]:
    """Build (url, headers, payload) for a provider's chat/generation endpoint."""
    if provider == "ollama":
        chat_url = OLLAMA_CHAT_URL
    elif provider == "nvidia":
        chat_url = NVIDIA_CHAT_URL
    elif provider == "gemini":
        chat_url = f"{GEMINI_CHAT_URL_TEMPLATE.format(model=model_id)}?key={api_key}"
    elif provider == "huggingface":
        chat_url = HF_ROUTER_CHAT_URL
    else:
        chat_url = OPENROUTER_CHAT_URL

    headers: Dict[str, str] = {
        "Content-Type": "application/json",
    }
    if provider != "gemini":
        # Gemini uses API key in URL, not Bearer token
        headers["Authorization"] = f"Bearer {api_key}"

    if provider == "openrouter":
        headers["HTTP-Referer"] = "https://github.com/castor-claw/model-manager"
        headers["X-Title"] = "Model Manager Discovery"

    if provider == "gemini":
        data: Dict[str, Any] = {
            "contents": [{"parts": [{"text": prompt}]}]
        }
    else:
        data = {
            "model": model_id,
            "messages": [{"role": "user", "content": prompt}],
        }
        if max_tokens is not None:
            data["max_tokens"] = max_tokens

    if provider == "ollama":
        data["stream"] = False

    return chat_url, headers, data


def _extract_chat_text(provider: str, data: Dict[str, Any]) -> str:
    """Extract assistant text from a provider-specific chat response payload."""
    if provider == "gemini":
        candidates = data.get("candidates") or []
        if candidates and isinstance(candidates[0], dict):
            parts = candidates[0].get("content", {}).get("parts") or []
            texts = [p.get("text", "") for p in parts if isinstance(p, dict) and p.get("text")]
            return "".join(texts)
        return ""

    if provider == "ollama":
        msg = data.get("message")
        if isinstance(msg, dict) and msg.get("content") is not None:
            return str(msg["content"])

    choices = data.get("choices") or []
    if choices and isinstance(choices[0], dict):
        msg = choices[0].get("message") or {}
        if isinstance(msg, dict):
            content = msg.get("content")
            if content:
                return str(content)
            reasoning = msg.get("reasoning_content")
            if reasoning:
                return str(reasoning)
    return ""


def _extract_chat_stats(provider: str, data: Dict[str, Any], latency_ms: float) -> Dict[str, Any]:
    """Extract normalized token usage, throughput, and finish reason from a chat response."""
    prompt_tokens: Optional[int] = None
    completion_tokens: Optional[int] = None
    total_tokens: Optional[int] = None
    tokens_per_sec: Optional[float] = None
    finish_reason: Optional[str] = None

    if provider == "gemini":
        usage = data.get("usageMetadata") or {}
        if isinstance(usage, dict):
            prompt_tokens = usage.get("promptTokenCount")
            completion_tokens = usage.get("candidatesTokenCount")
            total_tokens = usage.get("totalTokenCount")
        candidates = data.get("candidates") or []
        if candidates and isinstance(candidates[0], dict):
            finish_reason = candidates[0].get("finishReason")
    elif provider == "ollama":
        prompt_tokens = data.get("prompt_eval_count")
        completion_tokens = data.get("eval_count")
        if prompt_tokens is not None and completion_tokens is not None:
            total_tokens = prompt_tokens + completion_tokens
        eval_duration_ns = data.get("eval_duration")
        if completion_tokens and isinstance(eval_duration_ns, (int, float)) and eval_duration_ns > 0:
            tokens_per_sec = completion_tokens / (eval_duration_ns / 1_000_000_000)
        finish_reason = data.get("done_reason") or ("stop" if data.get("done") is True else None)
    else:
        usage = data.get("usage") or {}
        if isinstance(usage, dict):
            prompt_tokens = usage.get("prompt_tokens")
            completion_tokens = usage.get("completion_tokens")
            total_tokens = usage.get("total_tokens")
        choices = data.get("choices") or []
        if choices and isinstance(choices[0], dict):
            finish_reason = choices[0].get("finish_reason")

    if tokens_per_sec is None and completion_tokens and latency_ms > 0:
        tokens_per_sec = completion_tokens / (latency_ms / 1000.0)

    return {
        "prompt_tokens": prompt_tokens,
        "completion_tokens": completion_tokens,
        "total_tokens": total_tokens,
        "tokens_per_sec": round(tokens_per_sec, 1) if tokens_per_sec is not None else None,
        "finish_reason": finish_reason,
    }


def chat_model(
    model_id: str,
    api_key: Optional[str],
    prompt: str,
    provider: str = "openrouter",
    timeout: float | None = None,
) -> ChatResult:
    """Send a standard non-streaming chat request to a provider model."""
    if not api_key:
        raise RuntimeError("API key missing from keychain.")

    chat_url, headers, data = _build_chat_request(provider, model_id, api_key, prompt)
    payload = json.dumps(data).encode()
    req = urllib.request.Request(chat_url, data=payload, headers=headers, method="POST")

    t0 = time.perf_counter()
    open_kwargs: Dict[str, Any] = {"timeout": timeout} if timeout is not None else {}
    try:
        with urllib.request.urlopen(req, **open_kwargs) as response:
            latency = (time.perf_counter() - t0) * 1000
            code = str(response.getcode())
            raw_text = response.read().decode(errors="replace")
    except urllib.error.HTTPError as e:
        body = e.read().decode(errors="replace").strip()
        detail = body[:500] if body else str(e.reason)
        raise RuntimeError(f"HTTP {e.code} from {provider}: {detail}") from e
    except TimeoutError as e:
        raise RuntimeError(f"Request timed out after {timeout}s") from e
    except urllib.error.URLError as e:
        if isinstance(e.reason, TimeoutError):
            raise RuntimeError(f"Request timed out after {timeout}s") from e
        raise RuntimeError(f"Connection error for {provider}: {e.reason}") from e

    try:
        parsed = json.loads(raw_text)
    except json.JSONDecodeError as e:
        raise RuntimeError(f"Invalid JSON response from {provider}: {e}") from e

    stats = _extract_chat_stats(provider, parsed, latency)
    return ChatResult(
        text=_extract_chat_text(provider, parsed),
        latency_ms=latency,
        code=code,
        raw=parsed,
        **stats,
    )


PROBE_TIMEOUT_SEC = 180


def probe_model(
    model_id: str,
    api_key: Optional[str],
    provider: str = "openrouter",
    debug: bool = False,
    timeout: float = PROBE_TIMEOUT_SEC,
) -> PingResult:
    """Check if a model is responsive and measure latency."""
    if not api_key:
        return PingResult(status="unauthorized", latency_ms=0, code="401", error="API key missing")

    chat_url, headers, data = _build_chat_request(provider, model_id, api_key, prompt="hi", max_tokens=1)

    t0 = time.perf_counter()
    debug_info = None
    try:
        payload = json.dumps(data).encode()
        req = urllib.request.Request(
            chat_url,
            data=payload,
            headers=headers,
            method="POST"
        )
        # Match litellm_scan's 180s timeout so non-streaming thinking models
        # (e.g. Gemini Flash reasoning) don't time out falsely at 10s.
        with urllib.request.urlopen(req, timeout=timeout) as response:
            latency = (time.perf_counter() - t0) * 1000
            code = str(response.getcode())
            status = STATUS_MAP.get(code, "down")

            if debug:
                response_body = response.read().decode(errors="replace")
                debug_info = {
                    "request": {"url": chat_url, "headers": headers, "payload": data},
                    "response": {"code": code, "body": response_body}
                }

            return PingResult(status=status, latency_ms=latency, code=code, debug_info=debug_info)
    except urllib.error.HTTPError as e:
        latency = (time.perf_counter() - t0) * 1000
        code = str(e.code)
        status = STATUS_MAP.get(code, "down")

        if debug:
            response_body = e.read().decode(errors="replace")
            debug_info = {
                "request": {"url": chat_url, "headers": headers, "payload": data},
                "response": {"code": code, "body": response_body}
            }
        else:
            response_body = e.read().decode(errors="replace")

        # Detect models that can't be probed via generateContent
        if code in ("400", "404"):
            body_lower = response_body.lower()
            if "only supports interactions api" in body_lower or "interactions api" in body_lower:
                status = "unsupported"
            elif "accepts the following combination of response modalities" in body_lower:
                status = "unsupported"
            elif "no longer available" in body_lower or "is no longer available" in body_lower:
                status = "unsupported"

        return PingResult(status=status, latency_ms=latency, code=code, error=e.reason, debug_info=debug_info if debug else None)
    except urllib.error.URLError as e:
        latency = (time.perf_counter() - t0) * 1000
        if debug:
            debug_info = {
                "request": {"url": chat_url, "headers": headers, "payload": data},
                "response": {"error": str(e.reason)}
            }
        return PingResult(status="down", latency_ms=latency, code="000", error=str(e.reason), debug_info=debug_info)
    except Exception as e:
        latency = (time.perf_counter() - t0) * 1000
        if debug:
            debug_info = {
                "request": {"url": chat_url, "headers": headers, "payload": data},
                "response": {"error": str(e)}
            }
        return PingResult(status="down", latency_ms=latency, code="ERR", error=str(e), debug_info=debug_info)

def scan_models(provider_id: str, api_key: str, model_ids: List[str], concurrency: int = 10, delay_between_models_ms: int = 0, debug: bool = False) -> Dict[str, PingResult]:
    """Ping a list of models in parallel and return results.

    When delay_between_models_ms > 0, probes are staggered by that delay
    to avoid overwhelming provider rate limits.
    """
    results = {}
    if delay_between_models_ms > 0:
        # Serial with delay — concurrency is effectively 1 when staggering
        for i, mid in enumerate(model_ids):
            if i > 0:
                time.sleep(delay_between_models_ms / 1000.0)
            try:
                results[mid] = probe_model(mid, api_key, provider_id, debug)
            except Exception as e:
                results[mid] = PingResult(status="down", latency_ms=0, code="ERR", error=str(e))
    else:
        with ThreadPoolExecutor(max_workers=concurrency) as executor:
            future_to_model = {
                executor.submit(probe_model, mid, api_key, provider_id, debug): mid
                for mid in model_ids
            }
            for future in as_completed(future_to_model):
                mid = future_to_model[future]
                try:
                    results[mid] = future.result()
                except Exception as e:
                    results[mid] = PingResult(status="down", latency_ms=0, code="ERR", error=str(e))
    return results

def save_free_models(config: AppConfig, models: List[Dict[str, Any]], path: Path) -> None:
    """Save the list of free models to a JSON file."""
    from datetime import datetime
    with open(path, "w") as f:
        json.dump({
            "count": len(models),
            "fetched_at": datetime.utcnow().strftime("%Y-%m-%dT%H:%M:%SZ"),
            "models": models
        }, f, indent=2)

def save_scan_results(config: AppConfig, provider: str, results: Dict[str, Any]) -> None:
    """Save the scan history and summaries to a JSON file."""
    path = config.data_dir / f"{provider.lower()}_scan.json"
    with open(path, "w") as f:
        json.dump(results, f, indent=2)
