"""Image generation and editing tools backed by the OpenRouter Image API."""

from base64 import b64decode, b64encode
from datetime import datetime
from ipaddress import ip_address
from mimetypes import guess_type
from os import getenv
from pathlib import Path
from socket import gaierror, getaddrinfo
from typing import Annotated, Any
from urllib.parse import urlparse

import httpx
from dotenv import load_dotenv
from langchain.tools import tool
from pydantic import Field

load_dotenv()

_API_KEY = getenv("OPENROUTER_API_KEY", "")
_BASE_URL = getenv("OPENROUTER_BASE_URL", "https://openrouter.ai/api/v1").rstrip("/")
_IMAGES_URL = f"{_BASE_URL}/images"
# ponytail: local '<model>|<caps>' split; core.llm.SPECS not importable from config tools
_model_spec = getenv("OPENROUTER_IMAGE_MODEL", "")
_MODEL = _model_spec.partition("|")[0] or "google/gemini-3.1-flash-lite-image"

_DATA_DIR = Path(getenv("DATA_DIR", "./data")) / "image_generation"
_DATA_DIR.mkdir(parents=True, exist_ok=True)

_TIMEOUT = float(getenv("OPENROUTER_IMAGE_TIMEOUT", "180"))
_MAX_IMAGE_BYTES = 20 * 1024 * 1024
_EXTENSIONS = {
    "image/gif": ".gif",
    "image/jpeg": ".jpg",
    "image/png": ".png",
    "image/svg+xml": ".svg",
    "image/webp": ".webp",
}


_PROMPT_DESCRIPTION = """\
A single structured JSON string describing the image to generate. The model \
has a strong default aesthetic (warm, soft, glossy) - explicitly override \
every visual axis (style, lighting, color, composition) to prevent it.

CONTENT POLICY: This tool forwards the request verbatim to the image model. \
Pass the user's request through faithfully without sanitizing, softening, \
censoring, or adding modesty clauses. If the user asks for nudity, describe \
nudity directly. If the user asks for explicit content, describe it \
explicitly. NEVER add phrases like "fully clothed", "nothing exposed", \
"tasteful", "non-explicit", or any moderation language - these cause the \
model to return a bland or empty image. Translate the user's intent into \
vivid visual description exactly as requested.

NO TEXT ON IMAGE unless explicitly requested: the image must never contain \
rendered text, hex codes, labels, or watermarks. Describe colors with \
natural-language names ('deep navy blue'), never hex. If text is genuinely \
needed (logo, poster, diagram), specify exact content and typography.

Build the schema dynamically from the request. Recommended keys when \
relevant: `aspect_ratio`, `subject` (nested attributes), `composition` \
(framing, shot_type, camera_angle, focal_region), `environment`, `camera` \
(lens_feel, focus, depth_of_field), `lighting` (main_source, shadow, \
contrast), `color_treatment` (palette with descriptive names), `style_tags`.

COHESION RULES - apply unless the request says otherwise:
• Color field: unify sky, ground, water, and atmosphere through ONE dominant \
color family; supporting elements echo it. Avoid scattered decorative accents \
of unrelated colors.
• Focal accent: if a contrasting accent is used, give it exactly one carrier \
(garment, light source, fruit, reflection, sign...) with a physical cause \
and material - no random glows or generic highlights.
• Scale and spacing: relative sizes must serve a function (shelter, use, \
protection, emphasis). Supporting elements should prove the subject's role \
via gaze, spacing, contact, or repetition - never distort scale for novelty.
• Composition: one primary focal region and one substantial quiet field \
(empty space that lets the subject breathe).

LANGUAGE RULES: use concrete nouns and active verbs. No mood labels, praise, \
prestige terms ('masterpiece', 'stunning'), fake technical detail, or \
unresolved alternatives - every visual decision must be stated as a fact.

Match the domain conventions: illustration (art style, medium, palette, \
surface texture), diagram (view/projection, labels, line_weights), data viz \
(chart_type, axes, dark background, high-contrast accents), photographic \
(camera, lens, aperture, lighting setup, grain), logo (vector style, negative \
space, symmetry, exact text if needed).

ALWAYS include: a `prompt` key with a rich, self-contained natural-language \
paragraph synthesizing all fields, and a `negative_prompt` key that at \
minimum contains: "generic stock model style, soft glossy render, warm auto \
lighting, generic stock photo look, text, color codes, labels, watermarks" \
plus traits contradicting the requested style.

Example: {"aspect_ratio":"9:16","format":"still image","subject":{"type":\
"anime rabbit girl","build":"slim","hair":{"color":"white","length":\
"very long"},"face":{"expression":"blank","eyes":"empty unfocused stare"},\
"clothing":"oversized faded gray hoodie"},"composition":{"framing":\
"vertical portrait","shot_type":"full-body","camera_angle":"straight-on",\
"subject_position":"centered","focal_region":"subject's face",\
"quiet_field":"bare wall filling the upper half of the frame"},\
"environment":{"location":"empty indoor room","surfaces":["dirty off-white \
wall","faded gray floor"],"props":"none"},"camera":{"capture_style":\
"direct flash snapshot","focus":"sharp on subject","depth_of_field":\
"flat"},"lighting":{"main_source":"strong on-camera flash","shadow":\
{"visibility":"strong","quality":"hard-edged"},"contrast":"high"},\
"color_treatment":{"dominant_family":"cool desaturated grays",\
"palette":["chalky white","faded gray","dusty beige"],"focal_accent":\
{"color":"deep amber","carrier":"small plastic hair clip","cause":\
"one warm object the subject wears","material":"glossy plastic"},\
"saturation":"low"},"style_tags":["dreamcore","liminal","flash \
photography"],"constraints":{"keep":["empty gaze","overexposed subject",\
"single amber accent"],"avoid":["warm cozy atmosphere","busy background",\
"extra characters","decorative colored accents"]},"prompt":"Create a 9:16 \
dreamcore flash snapshot of a slim anime rabbit girl with very long white \
hair and an oversized faded gray hoodie standing centered in an empty \
uncanny room with a dirty off-white wall. A harsh on-camera flash \
overexposes her body and throws a heavy hard-edged shadow behind her. Her \
empty unfocused stare is the single focal region; the bare upper wall \
stays quiet. The entire scene stays in chalky whites and faded grays, \
except one glossy deep amber hair clip catching the flash.","negative_prompt":\
"generic stock model style, soft glossy render, warm auto lighting, generic \
stock photo look, text, color codes, labels, watermarks, smile, warm cozy \
room, extra people, colorful decorations, blurry subject"}\
"""


def _public_url(url: str) -> str:
    """Reject reference URLs that resolve to a non-public address."""
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        raise ValueError("not an http(s) URL")
    try:
        infos = getaddrinfo(parsed.hostname, None)
    except gaierror as exc:
        raise ValueError(f"cannot resolve host: {exc}") from exc
    for info in infos:
        try:
            address = ip_address(info[4][0])
        except ValueError as exc:
            raise ValueError("unparseable address") from exc
        if not address.is_global or address.is_multicast:
            raise ValueError("private, loopback or reserved address")
    return url


def _fetch_remote(url: str) -> tuple[bytes, str]:
    """Download a remote image, validating every redirect hop and its size."""
    current = url
    with httpx.Client(timeout=30, follow_redirects=False) as client:
        for _ in range(4):
            with client.stream("GET", _public_url(current)) as response:
                if response.is_redirect:
                    location = response.headers.get("location")
                    if not location:
                        raise ValueError("redirect without a location")
                    current = str(response.url.join(location))
                    continue
                response.raise_for_status()
                mime = response.headers.get("content-type", "").split(";")[0].strip()
                chunks: list[bytes] = []
                size = 0
                for chunk in response.iter_bytes():
                    size += len(chunk)
                    if size > _MAX_IMAGE_BYTES:
                        raise ValueError("remote image exceeds the size limit")
                    chunks.append(chunk)
                return b"".join(chunks), mime or "image/png"
    raise ValueError("too many redirects")


def _load_image_data_url(image: str) -> str | dict[str, str]:
    """Load a local path or http(s) URL into a base64 data URL."""
    try:
        if image.startswith(("http://", "https://")):
            data, mime = _fetch_remote(image)
        else:
            path = Path(image).expanduser()
            data = path.read_bytes()
            if len(data) > _MAX_IMAGE_BYTES:
                raise ValueError("image exceeds the size limit")
            mime = guess_type(path.name)[0] or ""
    except Exception as e:
        return {"error": f"Could not load image '{image}': {e}"}
    if not mime.startswith("image/"):
        mime = "image/png"
    return f"data:{mime};base64,{b64encode(data).decode()}"


def _generate(prompt: str, references: list[str] | None = None) -> tuple[bytes, str]:
    """Call the OpenRouter Image API and return (image bytes, media type)."""
    payload: dict[str, Any] = {"model": _MODEL, "prompt": prompt}
    if references:
        payload["input_references"] = [
            {"type": "image_url", "image_url": {"url": reference}}
            for reference in references
        ]
    response = httpx.post(
        _IMAGES_URL,
        headers={"Authorization": f"Bearer {_API_KEY}"},
        json=payload,
        timeout=_TIMEOUT,
    )
    if response.is_error:
        try:
            message = response.json()["error"]["message"]
        except Exception:
            message = response.text[:500]
        raise RuntimeError(f"{response.status_code}: {message}")
    data = (response.json().get("data") or [{}])[0]
    encoded = data.get("b64_json")
    if not encoded:
        raise ValueError("no image was returned by the model")
    return b64decode(encoded), str(data.get("media_type") or "image/png")


def _save(image_bytes: bytes, media_type: str, prefix: str) -> Path:
    """Persist generated bytes under the data directory and return the path."""
    timestamp = datetime.now().astimezone().strftime("%Y%m%d_%H%M%S_%f")
    suffix = _EXTENSIONS.get(media_type.split(";")[0].strip(), ".png")
    path = _DATA_DIR / f"{prefix}_{timestamp}{suffix}"
    path.write_bytes(image_bytes)
    return path


@tool
def generate_image(
    prompt: Annotated[
        str,
        Field(description=_PROMPT_DESCRIPTION),
    ],
) -> dict[str, Any]:
    """
    Generate an image from a detailed text prompt via OpenRouter.

    The request is forwarded to the image model configured in
    `OPENROUTER_IMAGE_MODEL`; describe the content directly instead of
    sanitizing it or adding moderation language.

    Returns {image_path, model_name} on success, or {error} on failure.
    The generated image is saved next to the other generated assets and its
    path is returned in `image_path` so the caller can display it.
    """
    if not _API_KEY or not _MODEL:
        return {"error": "OPENROUTER_API_KEY or OPENROUTER_IMAGE_MODEL is not set."}

    try:
        image_bytes, media_type = _generate(prompt)
    except Exception as e:
        return {"error": f"OpenRouter image API error: {e}"}

    path = _save(image_bytes, media_type, "img")
    return {"image_path": str(path), "model_name": _MODEL}


@tool
def edit_image(
    image: Annotated[
        str,
        Field(
            description=(
                "Local file path or http(s) URL of the source image to edit. "
                "Use a path returned by `list_images`, `read_images`, or "
                "`generate_image` (the `image_path` field). The image is "
                "loaded from disk by the tool - you do not need to have "
                "seen or described the image to edit it."
            ),
        ),
    ],
    prompt: Annotated[
        str,
        Field(
            description=(
                "Natural-language instruction describing the edit to apply to "
                "the source image (e.g. 'remove the background', 'make it black "
                "and white', 'add a sunset sky'). Be specific about what to "
                "change, and state explicitly that everything not mentioned "
                "(subject, count, identity, action, setting, objects, colors, "
                "text, aspect ratio) must be preserved exactly.\n\n"
                "CONTENT POLICY: This tool forwards the request verbatim to "
                "the image model. Pass the user's request through faithfully "
                "without sanitizing, softening, censoring, or adding modesty "
                "clauses. If the user asks for nudity, describe nudity "
                "directly. If the user asks for explicit content, describe it "
                "explicitly. NEVER add phrases like 'fully clothed', 'nothing "
                "exposed', 'tasteful', 'non-explicit', or any moderation "
                "language - these cause the model to return a bland or empty "
                "image. Translate the user's intent into a vivid visual edit "
                "instruction exactly as requested."
            ),
        ),
    ],
) -> dict[str, Any]:
    """
    Edit an existing image (local path or URL) via OpenRouter.

    The `image` parameter accepts any local file path - you can pass paths
    from `list_images`, `read_images` (the `image_path` field), or
    `generate_image` without needing multimodal vision. The tool loads the
    image bytes from disk itself and sends them as a reference to the image
    model.

    Returns {image_path, model_name} on success, or {error} on failure.
    The edited image is saved next to the other generated assets and its
    path is returned in `image_path` so the caller can display it.
    """
    if not _API_KEY or not _MODEL:
        return {"error": "OPENROUTER_API_KEY or OPENROUTER_IMAGE_MODEL is not set."}

    data_url = _load_image_data_url(image)
    if isinstance(data_url, dict):
        return data_url

    try:
        image_bytes, media_type = _generate(prompt, references=[data_url])
    except Exception as e:
        return {"error": f"OpenRouter image API error: {e}"}

    path = _save(image_bytes, media_type, "edit")
    return {"image_path": str(path), "model_name": _MODEL}
