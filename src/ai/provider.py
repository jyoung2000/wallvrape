"""Cloud AI provider for wallpaper captioning via Gemini, Claude, or OpenRouter APIs.

Uses raw HTTP calls (httpx) so no extra SDK dependencies are needed.
Provides title, alt text, and tags that read like a human wrote them —
not robotic AI descriptions.
"""
import asyncio
import base64
import json
import re
import time
from pathlib import Path
from typing import Optional, Tuple

import httpx
from src.utils.logging import setup_logging

logger = setup_logging("ai-provider")

# --- AI request rate limiter + retry -------------------------------------------

_AI_RATE_LIMITER_DELAY = 1.0  # min seconds between AI API calls
_ai_last_request_time = 0.0
_ai_request_lock = asyncio.Lock()


async def _request_with_retry(
    client: httpx.AsyncClient,
    method: str,
    url: str,
    *,
    max_retries: int = 3,
    base_delay: float = 2.0,
    **kwargs,
) -> httpx.Response:
    """Send HTTP request with exponential backoff on transient errors.

    Retries on 429 (rate limited), 502/503 (upstream overload), and
    529 (OpenRouter-specific overload).  Also enforces a minimum delay
    between AI API calls to reduce rate-limit pressure.
    """
    global _ai_last_request_time

    for attempt in range(max_retries + 1):
        # Rate limiting: enforce minimum delay between requests
        async with _ai_request_lock:
            now = time.time()
            wait = _AI_RATE_LIMITER_DELAY - (now - _ai_last_request_time)
            if wait > 0:
                await asyncio.sleep(wait)
            _ai_last_request_time = time.time()

        resp = await client.request(method, url, **kwargs)

        if resp.status_code in (429, 502, 503, 529):
            if attempt < max_retries:
                # Respect Retry-After header if present, else exponential backoff
                retry_after = resp.headers.get("retry-after")
                if retry_after and retry_after.isdigit():
                    delay = min(float(retry_after), 30.0)
                else:
                    delay = base_delay * (2 ** attempt)  # 2s, 4s, 8s
                logger.warning(
                    f"AI API returned {resp.status_code}, retrying in {delay:.1f}s "
                    f"(attempt {attempt + 1}/{max_retries})"
                )
                await asyncio.sleep(delay)
                continue

        # Success or non-retryable error
        resp.raise_for_status()
        return resp

    # All retries exhausted — raise the last error
    resp.raise_for_status()
    return resp  # unreachable, satisfies type checker

# System prompt shared by all cloud providers.  Written to produce accurate,
# human-sounding titles, alt text, and tags for wallpapers.
# Editable from the Settings UI; empty config = use this default.
DEFAULT_SYSTEM_PROMPT = """\
You are an expert image analyst and wallpaper curator. Your job is to accurately \
identify what an image shows — characters, franchises, settings, art styles — and \
produce a title, description, and tags that a real person would write.

Given an image (and optional webpage context), return a JSON object with exactly \
three fields:

1. "title" — An accurate, specific title (3-8 words). Title case.
Priority order:
  a) If you recognise a character: use their name + franchise or action. \
Examples: "Gojo Satoru — Jujutsu Kaisen", "Tanjiro's Water Breathing", \
"2B Overlooking the Ruins — NieR"
  b) If it's a known place or landmark: name it. Examples: "Mount Fuji at Dawn", \
"Tokyo Tower Neon Night"
  c) If it's a scene or landscape: capture the specific setting and mood. \
Examples: "Crimson Horizon at Dusk", "Misty Forest Trail", "Neon Rain in Shibuya"
  d) If it's abstract or artistic: describe the visual concept. \
Examples: "Geometric Fractals in Blue", "Ink Waves"

NEVER use these words in titles: wallpaper, background, image, photo, picture, \
HD, 4K, free, stock, download, stunning, beautiful, amazing, gorgeous, \
breathtaking, incredible, awesome, perfect. No superlatives — describe what you \
see, not how impressed you are.

2. "alt" — One sentence (15-25 words) describing what the image actually shows. \
Be specific and factual: name characters and their franchise, describe their \
appearance and pose, mention the setting, dominant colours, lighting, and art \
style. Do NOT start with "A wallpaper of", "An image of", or "This image shows".

3. "tags" — 10-20 lowercase comma-separated search tags. Include ALL that apply:
  - Character name (full name if known)
  - Franchise / series / game name
  - Media type: anime, manga, game, movie, tv, comic, photograph, etc.
  - Art style: anime, digital art, 3d render, pixel art, photograph, illustration, \
oil painting, watercolour, ai generated, etc.
  - Dominant colours: red, blue, golden, dark, neon, pastel, etc.
  - Mood / atmosphere: dramatic, serene, moody, vibrant, melancholic, action, etc.
  - Setting: urban, forest, ocean, space, classroom, battlefield, etc.
  - Visible subjects: sword, mecha, cat, sunset, rain, cherry blossoms, etc.
  NEVER include: wallpaper, background, hd, 4k, free, stock, download, image, photo.

If webpage context is provided (title, tags from the source page), use it as a \
hint to improve accuracy — it may name the character, series, or subject. But \
always verify against what you actually see in the image; don't blindly copy \
webpage text that may be generic or wrong.

Return ONLY valid JSON. No markdown fences, no explanation, no commentary."""


# Default rubric for the takedown-risk "report score" (0-100).
# Appended to the system prompt only when report_score_enabled is True.
# Editable from the Settings UI; empty config = use this default.
DEFAULT_REPORT_SCORE_PROMPT = """\
ADDITIONAL FIELD — "report_score":

Also return an integer field "report_score" from 0 to 100 estimating \
how likely this image is to be REPORTED, DMCA'd, or TAKEN DOWN by a \
free wallpaper website that does NOT claim ownership of the characters \
or IP shown.

Higher score = higher takedown risk. Score the image, not the \
website's policy. Use this rubric:

90-100  Blatant copyrighted IP, trivially identifiable: official \
character art, screenshots from movies/anime/games, branded logos, \
movie posters, album covers, watermarked stock photos, unblurred \
recognizable celebrity faces, sports league imagery, console/game \
packaging, professional photography with embedded credits.

70-89   Strongly recognizable IP but not an official asset: \
high-quality fan art that clearly depicts a named character (Goku, \
Spider-Man, Mario, Naruto, etc.), cosplay of a specific character \
where the character is the obvious subject, in-engine game \
screenshots without UI, anime keyvisual-style illustrations of \
named characters.

40-69   Recognizable franchise/aesthetic but no specific character \
foreground: generic anime-style girl, generic mecha, a Star Wars-ish \
spaceship, a clearly Pokemon-inspired creature design, fan art of \
a setting/world (Hogwarts castle, Halo ring, etc.) without a \
named protagonist.

15-39   Style-derived but not IP-specific: generic anime aesthetic, \
generic cyberpunk city, generic fantasy landscape with tropes, \
AI-generated images that imitate a known style but don't depict a \
named character, abstract art with brand-adjacent color palettes.

0-14    Low/no risk: original photography of nature, landscapes, \
abstract patterns, geometric art, generic architecture, plain \
textures, original digital art with no recognizable IP, public \
domain subjects (historical paintings, famous out-of-copyright art).

ADJUSTMENTS (apply after picking a base score):
+ 10  Visible studio/publisher watermark or signature of a known artist
+ 10  Image contains a named character AND a franchise logo/title text
+ 5   Image is an obvious crop from a movie still or game screenshot
- 10  Image is heavily stylized/abstracted to the point of being \
      arguably transformative
- 5   Subject is back-turned, silhouetted, or otherwise not clearly \
      identifiable as the IP

Cap the final score at 0-100. Return as an integer, no % sign.

If you genuinely cannot tell (image too abstract, ambiguous), return \
a conservative middle estimate (40-50) rather than guessing high or \
low."""


def _get_system_prompt():
    """Return the user-configured system prompt, or the built-in default.

    When report_score is enabled, also appends the scoring rubric and
    instructs the model to return a 4th JSON field "report_score".
    """
    from src.storage.config_store import config_store
    custom = config_store.get("ai", "cloud_system_prompt", default="")
    base = custom if custom and custom.strip() else DEFAULT_SYSTEM_PROMPT

    if not config_store.get("ai", "report_score_enabled", default=True):
        return base

    custom_score = config_store.get("ai", "report_score_prompt", default="")
    score_rubric = (
        custom_score if custom_score and custom_score.strip()
        else DEFAULT_REPORT_SCORE_PROMPT
    )

    # The base prompt says "exactly three fields" — override that and
    # append the scoring rubric so the model returns four fields.
    return (
        base
        + "\n\n--- ADDITIONAL FIELD ---\n"
        + "You must return FOUR fields, not three: title, alt, tags, "
        + "and report_score.\n\n"
        + score_rubric
    )


class CloudAIProvider:
    """Stateless helper for calling Gemini or Claude vision APIs."""

    # --- Gemini (Google AI Studio) -------------------------------------------

    @staticmethod
    async def test_gemini(api_key: str) -> dict:
        """Verify a Gemini API key works. Returns {"ok": bool, "error": str?}."""
        url = (
            "https://generativelanguage.googleapis.com/v1beta/models"
            f"?key={api_key}"
        )
        try:
            async with httpx.AsyncClient(timeout=15) as client:
                resp = await client.get(url)
                if resp.status_code == 200:
                    body = resp.json()
                    models = [
                        m["name"] for m in body.get("models", [])
                        if "gemini" in m.get("name", "").lower()
                    ]
                    return {
                        "ok": True,
                        "models": models[:5],
                        "message": f"Connected — {len(models)} Gemini models available",
                    }
                else:
                    detail = resp.text[:200]
                    return {"ok": False, "error": f"HTTP {resp.status_code}: {detail}"}
        except Exception as e:
            return {"ok": False, "error": str(e)}

    @staticmethod
    async def caption_gemini(
        api_key: str,
        image_path: Path,
        model: str = "gemini-2.0-flash",
        scraped_title: str = "",
        scraped_tags: str = "",
    ) -> Tuple[str, str, str, Optional[int]]:
        """Call Gemini vision API. Returns (title, alt, tags, report_score)."""
        image_bytes = image_path.read_bytes()
        mime = _guess_mime(image_path)
        b64 = base64.standard_b64encode(image_bytes).decode("ascii")

        # Build user message with optional scraped context
        user_parts = []
        if scraped_title or scraped_tags:
            ctx = "Context from the webpage:"
            if scraped_title:
                ctx += f" Title: {scraped_title}."
            if scraped_tags:
                ctx += f" Tags: {scraped_tags}."
            user_parts.append({"text": ctx + "\n\nDescribe this wallpaper image."})
        else:
            user_parts.append({"text": "Describe this wallpaper image."})

        user_parts.append({
            "inline_data": {"mime_type": mime, "data": b64},
        })

        payload = {
            "system_instruction": {"parts": [{"text": _get_system_prompt()}]},
            "contents": [{"parts": user_parts}],
            "generationConfig": {
                "temperature": 0.4,
                "maxOutputTokens": 512,
            },
        }

        url = (
            f"https://generativelanguage.googleapis.com/v1beta/models/{model}"
            f":generateContent?key={api_key}"
        )
        async with httpx.AsyncClient(timeout=60) as client:
            resp = await _request_with_retry(client, "POST", url, json=payload)
            body = resp.json()

        # Extract text from response
        text = ""
        for candidate in body.get("candidates", []):
            for part in candidate.get("content", {}).get("parts", []):
                text += part.get("text", "")

        return _parse_json_response(text)

    # --- Claude (Anthropic) --------------------------------------------------

    @staticmethod
    async def test_claude(api_key: str) -> dict:
        """Verify a Claude API key works. Returns {"ok": bool, "error": str?}."""
        url = "https://api.anthropic.com/v1/messages"
        headers = {
            "x-api-key": api_key,
            "anthropic-version": "2023-06-01",
            "content-type": "application/json",
        }
        payload = {
            "model": "claude-haiku-4-5-20251001",
            "max_tokens": 16,
            "messages": [{"role": "user", "content": "Say OK"}],
        }
        try:
            async with httpx.AsyncClient(timeout=15) as client:
                resp = await client.post(url, json=payload, headers=headers)
                if resp.status_code == 200:
                    return {
                        "ok": True,
                        "message": "Connected — Claude API key is valid",
                    }
                elif resp.status_code == 401:
                    return {"ok": False, "error": "Invalid API key"}
                else:
                    detail = resp.text[:200]
                    return {"ok": False, "error": f"HTTP {resp.status_code}: {detail}"}
        except Exception as e:
            return {"ok": False, "error": str(e)}

    @staticmethod
    async def caption_claude(
        api_key: str,
        image_path: Path,
        model: str = "claude-haiku-4-5-20251001",
        scraped_title: str = "",
        scraped_tags: str = "",
    ) -> Tuple[str, str, str, Optional[int]]:
        """Call Claude vision API. Returns (title, alt, tags, report_score)."""
        image_bytes = image_path.read_bytes()
        mime = _guess_mime(image_path)
        b64 = base64.standard_b64encode(image_bytes).decode("ascii")

        # Build user content blocks
        content_blocks = []
        if scraped_title or scraped_tags:
            ctx = "Context from the webpage:"
            if scraped_title:
                ctx += f" Title: {scraped_title}."
            if scraped_tags:
                ctx += f" Tags: {scraped_tags}."
            content_blocks.append({"type": "text", "text": ctx})

        content_blocks.append({
            "type": "image",
            "source": {
                "type": "base64",
                "media_type": mime,
                "data": b64,
            },
        })
        content_blocks.append({
            "type": "text",
            "text": "Describe this wallpaper image.",
        })

        headers = {
            "x-api-key": api_key,
            "anthropic-version": "2023-06-01",
            "content-type": "application/json",
        }
        payload = {
            "model": model,
            "max_tokens": 512,
            "system": _get_system_prompt(),
            "messages": [{"role": "user", "content": content_blocks}],
        }

        url = "https://api.anthropic.com/v1/messages"
        async with httpx.AsyncClient(timeout=60) as client:
            resp = await _request_with_retry(client, "POST", url, json=payload, headers=headers)
            body = resp.json()

        # Extract text from response
        text = ""
        for block in body.get("content", []):
            if block.get("type") == "text":
                text += block.get("text", "")

        return _parse_json_response(text)

    # --- OpenRouter (multi-model gateway) ------------------------------------

    @staticmethod
    async def test_openrouter(api_key: str) -> dict:
        """Verify an OpenRouter API key and list available vision models."""
        try:
            result = await _fetch_openrouter_models(api_key)
            models = result["models"]
            if models:
                return {
                    "ok": True,
                    "message": f"Connected — {len(models)} vision models available",
                }
            else:
                return {"ok": False, "error": "Connected but no vision models found"}
        except httpx.HTTPStatusError as e:
            if e.response.status_code == 401:
                return {"ok": False, "error": "Invalid API key"}
            detail = e.response.text[:200]
            return {"ok": False, "error": f"HTTP {e.response.status_code}: {detail}"}
        except Exception as e:
            return {"ok": False, "error": str(e)}

    @staticmethod
    async def caption_openrouter(
        api_key: str,
        image_path: Path,
        model: str = "",
        scraped_title: str = "",
        scraped_tags: str = "",
    ) -> Tuple[str, str, str, Optional[int]]:
        """Call OpenRouter vision API (OpenAI-compatible). Returns (title, alt, tags, report_score)."""
        # Auto-select model if not specified
        if not model:
            try:
                result = await _fetch_openrouter_models(api_key)
                model = result.get("recommended", "")
            except Exception:
                pass
        if not model:
            model = "google/gemini-2.0-flash-exp:free"

        image_bytes = image_path.read_bytes()
        mime = _guess_mime(image_path)
        b64 = base64.standard_b64encode(image_bytes).decode("ascii")

        # Build user content (OpenAI vision format)
        user_content = []
        if scraped_title or scraped_tags:
            ctx = "Context from the webpage:"
            if scraped_title:
                ctx += f" Title: {scraped_title}."
            if scraped_tags:
                ctx += f" Tags: {scraped_tags}."
            user_content.append({"type": "text", "text": ctx})

        user_content.append({
            "type": "image_url",
            "image_url": {"url": f"data:{mime};base64,{b64}"},
        })
        user_content.append({
            "type": "text",
            "text": "Describe this wallpaper image.",
        })

        headers = {
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
            "HTTP-Referer": "https://github.com/wallpaper-scraper",
            "X-Title": "Wallpaper Scraper",
        }
        payload = {
            "model": model,
            "max_tokens": 512,
            "temperature": 0.4,
            "messages": [
                {"role": "system", "content": _get_system_prompt()},
                {"role": "user", "content": user_content},
            ],
        }

        url = "https://openrouter.ai/api/v1/chat/completions"
        async with httpx.AsyncClient(timeout=60) as client:
            resp = await _request_with_retry(client, "POST", url, json=payload, headers=headers)
            body = resp.json()

        # Extract text from OpenAI-format response
        text = ""
        for choice in body.get("choices", []):
            msg = choice.get("message", {})
            text += msg.get("content", "")

        return _parse_json_response(text)

    @staticmethod
    async def get_openrouter_models(api_key: str) -> dict:
        """Return available OpenRouter vision models (cached 10 min)."""
        return await _fetch_openrouter_models(api_key)

    # --- Unified dispatcher --------------------------------------------------

    @staticmethod
    async def caption(
        provider: str,
        api_key: str,
        image_path: Path,
        model: str = "",
        scraped_title: str = "",
        scraped_tags: str = "",
    ) -> Tuple[str, str, str, Optional[int]]:
        """Route to the correct provider. Returns (title, alt, tags, report_score)."""
        if provider == "gemini":
            return await CloudAIProvider.caption_gemini(
                api_key, image_path,
                model=model or "gemini-2.0-flash",
                scraped_title=scraped_title,
                scraped_tags=scraped_tags,
            )
        elif provider == "claude":
            return await CloudAIProvider.caption_claude(
                api_key, image_path,
                model=model or "claude-haiku-4-5-20251001",
                scraped_title=scraped_title,
                scraped_tags=scraped_tags,
            )
        elif provider == "openrouter":
            return await CloudAIProvider.caption_openrouter(
                api_key, image_path,
                model=model or "",
                scraped_title=scraped_title,
                scraped_tags=scraped_tags,
            )
        else:
            raise ValueError(f"Unknown provider: {provider}")

    @staticmethod
    async def test_connection(provider: str, api_key: str) -> dict:
        """Test connectivity for the given provider."""
        if provider == "gemini":
            return await CloudAIProvider.test_gemini(api_key)
        elif provider == "claude":
            return await CloudAIProvider.test_claude(api_key)
        elif provider == "openrouter":
            return await CloudAIProvider.test_openrouter(api_key)
        else:
            return {"ok": False, "error": f"Unknown provider: {provider}"}


# --- Helpers -----------------------------------------------------------------

def _guess_mime(path: Path) -> str:
    """Guess MIME type from file extension."""
    ext = path.suffix.lower()
    return {
        ".jpg": "image/jpeg",
        ".jpeg": "image/jpeg",
        ".png": "image/png",
        ".webp": "image/webp",
        ".gif": "image/gif",
    }.get(ext, "image/jpeg")


def _parse_json_response(text: str) -> Tuple[str, str, str, Optional[int]]:
    """Extract title, alt, tags, report_score from model response.

    Returns (title, alt, tags, report_score). report_score is None when
    the model did not return one (e.g. when the scoring feature is
    disabled or the response was malformed).
    """
    text = text.strip()

    # Strip markdown code fences if present
    text = re.sub(r"^```(?:json)?\s*", "", text)
    text = re.sub(r"\s*```$", "", text)
    text = text.strip()

    def _coerce_score(raw) -> Optional[int]:
        if raw is None or raw == "":
            return None
        try:
            # Tolerate "85", "85%", " 85 ", 85, 85.0
            s = str(raw).strip().rstrip("%").strip()
            n = int(round(float(s)))
            return max(0, min(100, n))
        except (ValueError, TypeError):
            return None

    try:
        data = json.loads(text)
        title = str(data.get("title", "")).strip()
        alt = str(data.get("alt", "")).strip()
        tags = str(data.get("tags", "")).strip()
        score = _coerce_score(data.get("report_score"))
        if title:
            return title, alt, tags, score
    except (json.JSONDecodeError, AttributeError):
        pass

    # Fallback: try to find JSON object in the text. Use a non-greedy
    # match that allows nested values.
    json_match = re.search(r"\{.*\}", text, re.DOTALL)
    if json_match:
        try:
            data = json.loads(json_match.group())
            title = str(data.get("title", "")).strip()
            alt = str(data.get("alt", "")).strip()
            tags = str(data.get("tags", "")).strip()
            score = _coerce_score(data.get("report_score"))
            if title:
                return title, alt, tags, score
        except (json.JSONDecodeError, AttributeError):
            pass

    # Last resort: use first line as title, no score
    lines = [l.strip() for l in text.split("\n") if l.strip()]
    title = lines[0][:80] if lines else "Untitled"
    alt = lines[1][:200] if len(lines) > 1 else ""
    return title, alt, "", None


# --- OpenRouter model discovery ----------------------------------------------

# In-memory cache for OpenRouter vision models (10-minute TTL).
_openrouter_cache = {
    "key_hash": "",
    "models": [],
    "recommended": "",
    "fetched_at": 0,
}
_OPENROUTER_CACHE_TTL = 600  # seconds

# Providers whose models are prioritised for the auto-recommendation.
_REPUTABLE_PROVIDERS = {
    "google", "meta-llama", "anthropic", "openai",
    "mistralai", "qwen", "meta", "deepseek",
}

# Substrings in model IDs that indicate the model is unsuitable for
# structured image-captioning (coding assistants, embedding models, etc.).
_OPENROUTER_SKIP_KEYWORDS = {
    "embed", "embedding",       # embedding-only models
    "coder", "codestral",       # code-focused models
    "guard", "safety",          # safety / content classifiers
    "tts", "stt", "whisper",    # speech models
    "diffusion", "stable-diff", # image generation models
    "flux", "dall-e", "sdxl",   # image generation models
}


async def _fetch_openrouter_models(api_key: str) -> dict:
    """Fetch vision-capable models from OpenRouter, with caching.

    Returns {"models": [...], "recommended": "model-id"}.
    Each model: {"id", "name", "cost_per_hour", "prompt_price", "completion_price"}.
    Cost estimate: ~120 images/hr, ~500 prompt tokens + ~200 completion tokens each.
    """
    global _openrouter_cache

    key_hash = hash(api_key)
    now = time.time()

    # Return cache if fresh and same key
    if (
        _openrouter_cache["key_hash"] == key_hash
        and _openrouter_cache["models"]
        and now - _openrouter_cache["fetched_at"] < _OPENROUTER_CACHE_TTL
    ):
        return {
            "models": _openrouter_cache["models"],
            "recommended": _openrouter_cache["recommended"],
        }

    # Fetch from OpenRouter
    headers = {
        "Authorization": f"Bearer {api_key}",
        "HTTP-Referer": "https://github.com/wallpaper-scraper",
        "X-Title": "Wallpaper Scraper",
    }

    async with httpx.AsyncClient(timeout=20) as client:
        resp = await client.get(
            "https://openrouter.ai/api/v1/models",
            headers=headers,
        )
        resp.raise_for_status()
        data = resp.json()

    # Filter to models that can genuinely analyse images and return text.
    # Many OpenRouter models technically accept images but are coding helpers,
    # image generators, embedding models, or otherwise unsuitable for
    # structured image captioning.
    vision_models = []
    for m in data.get("data", []):
        arch = m.get("architecture", {})

        # 1. Must accept images as input
        in_mod = arch.get("input_modalities", []) or m.get("input_modalities", [])
        if "image" not in in_mod:
            continue

        # 2. Must produce text output (skip image-generation-only models)
        out_mod = arch.get("output_modalities", []) or m.get("output_modalities", [])
        if out_mod and "text" not in out_mod:
            continue

        # 3. Need enough context for system prompt + base64 image + response
        ctx = m.get("context_length") or 0
        if ctx and ctx < 4096:
            continue

        # 4. Skip model families that are unsuitable for image analysis
        mid = m["id"].lower()
        if any(kw in mid for kw in _OPENROUTER_SKIP_KEYWORDS):
            continue

        pricing = m.get("pricing", {})
        prompt_price = float(pricing.get("prompt", "0") or "0")
        completion_price = float(pricing.get("completion", "0") or "0")

        # Cost estimate: 120 images/hr, ~500 prompt + ~200 completion tokens each
        cost_per_hour = 120 * (500 * prompt_price + 200 * completion_price)

        vision_models.append({
            "id": m["id"],
            "name": m.get("name", m["id"]),
            "cost_per_hour": round(cost_per_hour, 4),
            "prompt_price": pricing.get("prompt", "0"),
            "completion_price": pricing.get("completion", "0"),
        })

    # Sort by cost ascending (free models first)
    vision_models.sort(key=lambda x: x["cost_per_hour"])

    # Auto-recommend: cheapest model from a reputable provider
    recommended = ""
    for m in vision_models:
        provider_slug = m["id"].split("/")[0] if "/" in m["id"] else ""
        if provider_slug in _REPUTABLE_PROVIDERS:
            recommended = m["id"]
            break
    if not recommended and vision_models:
        recommended = vision_models[0]["id"]

    # Update cache
    _openrouter_cache = {
        "key_hash": key_hash,
        "models": vision_models,
        "recommended": recommended,
        "fetched_at": now,
    }

    logger.info(f"Fetched {len(vision_models)} vision models from OpenRouter (recommended: {recommended})")
    return {"models": vision_models, "recommended": recommended}


# Singleton (stateless, just a namespace)
cloud_ai = CloudAIProvider()
