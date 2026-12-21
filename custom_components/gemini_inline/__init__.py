"""Send one camera snapshot with a Gemini prompt, without a Files API upload."""

import asyncio
from time import monotonic

from google.genai import types
import probatio as vol

from homeassistant.components import camera
from homeassistant.components.ai_task.const import DATA_COMPONENT, DEFAULT_SYSTEM_PROMPT
from homeassistant.components.ai_task.permissions import async_check_permissions
from homeassistant.components.google_generative_ai_conversation.ai_task import (
    GoogleGenerativeAITaskEntity,
)
from homeassistant.components.google_generative_ai_conversation.const import (
    CONF_CHAT_MODEL,
    RECOMMENDED_AI_TASK_MAX_TOKENS,
)
from homeassistant.core import HomeAssistant, ServiceCall, ServiceResponse, SupportsResponse
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers.typing import ConfigType

DOMAIN = "gemini_inline"
CONFIG_SCHEMA = cv.empty_config_schema(DOMAIN)
MAX_IMAGE_BYTES = 1024 * 1024
TIMEOUT_SECONDS = 8

ANALYZE_SCHEMA = vol.Schema(
    {
        vol.Required("entity_id"): cv.entity_domain("camera"),
        vol.Required("ai_task"): cv.entity_domain("ai_task"),
        vol.Required("instructions"): vol.All(cv.string, str.strip, vol.Length(min=1)),
    }
)


async def async_setup(hass: HomeAssistant, config: ConfigType) -> bool:
    """Register a response-only action."""
    hass.services.async_register(
        DOMAIN, "analyze_camera", _analyze_camera,
        schema=ANALYZE_SCHEMA,
        supports_response=SupportsResponse.ONLY,
    )
    return True


async def _analyze_camera(call: ServiceCall) -> ServiceResponse:
    """Apply the same access checks as a native AI task with a camera attachment."""
    camera_id = call.data["entity_id"]
    task_id = call.data["ai_task"]
    await async_check_permissions(
        call.hass, task_id,
        [{"media_content_id": f"media-source://camera/{camera_id}"}],
        call.context,
    )
    # Resolve anew after a Gemini reload. Never persist credentials or image data.
    task = call.hass.data[DATA_COMPONENT].get_entity(task_id)
    if not isinstance(task, GoogleGenerativeAITaskEntity) or not task.available:
        raise HomeAssistantError(f"{task_id} is not an available Google Gemini task")

    start = monotonic()
    try:
        async with asyncio.timeout(TIMEOUT_SECONDS):
            image = await camera.async_get_image(call.hass, camera_id, timeout=4)
            captured = monotonic()
            mime = image.content_type.partition(";")[0].strip().lower()
            if mime not in {"image/jpeg", "image/png", "image/webp"}:
                raise HomeAssistantError("Unsupported snapshot format")
            if not 0 < len(image.content) <= MAX_IMAGE_BYTES:
                raise HomeAssistantError("Snapshot is empty or exceeds 1 MiB")
            text = await _generate(task, call.data["instructions"], image.content, mime)
    except TimeoutError:
        raise HomeAssistantError("Gemini inline camera analysis timed out") from None
    except HomeAssistantError:
        raise
    except Exception as err:
        # Keep SDK error bodies out of traces and let continue_on_error run fallback.
        raise HomeAssistantError(
            f"Gemini inline camera analysis failed ({type(err).__name__})"
        ) from None

    if not text:
        raise HomeAssistantError("Gemini returned no description")
    return {
        "data": text,
        "camera_ms": round((captured - start) * 1000),
        "total_ms": round((monotonic() - start) * 1000),
    }


async def _generate(
    task: GoogleGenerativeAITaskEntity, prompt: str, data: bytes, mime: str
) -> str:
    """Reuse the loaded Gemini client and this task's model and safety settings."""
    config = task.create_generate_content_config(RECOMMENDED_AI_TASK_MAX_TOKENS)
    config.system_instruction = DEFAULT_SYSTEM_PROMPT
    config.automatic_function_calling = types.AutomaticFunctionCallingConfig(disable=True)
    model = task.subentry.data.get(CONF_CHAT_MODEL, task.default_model)
    chat = task.entry.runtime_data.aio.chats.create(model=model, config=config)
    stream = await chat.send_message_stream(
        message=[prompt, types.Part.from_bytes(data=data, mime_type=mime)]
    )
    parts = []
    async for chunk in stream:
        if chunk.text:
            parts.append(chunk.text)
    return "".join(parts).strip()
