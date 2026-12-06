from ..config_schema import resolve_model_group
from .base import BaseAIClient
from .google_client import GoogleAIClient
from .openai_client import OpenAIClient


def get_ai_client(project_id: int, model_group_name: str, use_sdk: bool = True) -> BaseAIClient:
    target_group = resolve_model_group(project_id, model_group_name)
    api_url = str(target_group.get("api_url") or "").strip()
    api_key = str(target_group.get("api_key") or "").strip()
    if api_url:
        return OpenAIClient(
            api_key=api_key,
            api_url=api_url,
            config=target_group,
            use_sdk=use_sdk,
        )
    return GoogleAIClient(
        api_key=api_key,
        config=target_group,
    )


__all__ = [
    "BaseAIClient",
    "OpenAIClient",
    "GoogleAIClient",
    "get_ai_client",
]
