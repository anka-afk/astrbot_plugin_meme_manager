"""不依赖 `astrbot.core` 的纯 Python 宿主对象适配辅助函数。

将对宿主管理器、提供方元数据与人格快照的只读读取收口到本模块，
确保纯业务模块（如语义索引、任务状态机）可在未导入 `astrbot.core`
的情况下复用同一套兼容逻辑。
"""

from __future__ import annotations

from collections.abc import Collection, Mapping
from typing import Any

__all__ = [
    "can_reload_plugin",
    "get_plugin_reload_manager",
    "get_provider_id",
    "get_provider_model_name",
    "get_provider_signature_payload",
    "is_provider_registered",
    "list_personas",
    "provider_supports_modalities",
    "reload_plugin",
    "resolve_platform_name",
]

_PERSONA_MAPPING_KEYS = ("persona_id", "id", "name", "prompt", "system_prompt")
_DEFAULT_MODEL_CONFIG_KEYS = ("model", "model_name", "chat_model")


def _normalize_persona_entry(persona: Any) -> dict[str, str] | None:
    """将不同版本 AstrBot 的人格项归一化为只读字典快照。

    Args:
        persona: 宿主返回的人格字典或对象。

    Returns:
        包含 id、name、prompt 的新字典；格式不受支持或不含有效字段时返回 None。
    """
    if isinstance(persona, Mapping):
        if not any(key in persona for key in _PERSONA_MAPPING_KEYS):
            return None
        raw_id = persona.get("persona_id")
        if raw_id is None or not str(raw_id).strip():
            raw_id = persona.get("id")
        raw_prompt = persona.get("prompt")
        if raw_prompt is None:
            raw_prompt = persona.get("system_prompt")
        return {
            "id": str(raw_id or "").strip(),
            "name": str(persona.get("name") or "").strip(),
            "prompt": str(raw_prompt or ""),
        }

    persona_id = getattr(persona, "persona_id", None)
    if persona_id is None:
        persona_id = getattr(persona, "id", None)
    name = getattr(persona, "name", None)
    prompt = getattr(persona, "system_prompt", None)
    if prompt is None:
        prompt = getattr(persona, "prompt", None)
    if persona_id is None and name is None and prompt is None:
        return None

    normalized_id = str(persona_id or "").strip()
    normalized_name = str(name or "").strip() or normalized_id
    return {
        "id": normalized_id,
        "name": normalized_name,
        "prompt": str(prompt or ""),
    }


def list_personas(context: Any) -> list[dict[str, str]]:
    """以只读快照形式读取宿主当前人格列表。

    兼容 AstrBot v3 `provider_manager.personas` 字典列表，以及
    v4 `persona_manager` 对象列表；当某个来源为空列表时继续尝试其他来源，
    且调用方修改返回值不会影响宿主状态。

    Args:
        context: AstrBot 插件上下文。

    Returns:
        归一化后的人格快照列表，每项包含 id、name 与 prompt 字段。
    """
    if context is None:
        return []

    candidates: list[Any] = []
    provider_manager = getattr(context, "provider_manager", None)
    if provider_manager is not None:
        candidates.append(getattr(provider_manager, "personas", None))

    persona_manager = getattr(context, "persona_manager", None)
    if persona_manager is not None:
        candidates.append(getattr(persona_manager, "personas_v3", None))
        candidates.append(getattr(persona_manager, "personas", None))

    raw_personas: Any = None
    for candidate in candidates:
        if isinstance(candidate, (list, tuple)) and candidate:
            raw_personas = candidate
            break

    if not raw_personas:
        return []

    normalized: list[dict[str, str]] = []
    for item in raw_personas:
        entry = _normalize_persona_entry(item)
        if entry is not None:
            normalized.append(entry)
    return normalized


def is_provider_registered(context: Any, provider_id: str) -> bool | None:
    """检查指定提供方是否已注册到宿主实例表。

    Args:
        context: AstrBot 插件上下文。
        provider_id: 待查询的提供方 ID。

    Returns:
        宿主暴露实例表时返回该提供方是否已注册（空 ID 返回 False）；
        若当前宿主不暴露该内部表则返回 None。
    """
    if context is None:
        return None
    provider_manager = getattr(context, "provider_manager", None)
    inst_map = getattr(provider_manager, "inst_map", None)
    if not isinstance(inst_map, Mapping):
        return None
    if not isinstance(provider_id, str) or not provider_id.strip():
        return False
    return provider_id in inst_map


def provider_supports_modalities(
    provider: Any,
    required: str | Collection[str],
    *,
    default_when_undeclared: bool = True,
) -> bool:
    """检查提供方声明的模态是否满足全部要求。

    同时兼容提供方对象直接暴露 `modalities` 属性及旧版 `provider_config["modalities"]`；
    当 `provider.modalities` 为空集合时自动回退到 `provider_config["modalities"]`。

    Args:
        provider: 提供方实例或元数据对象。
        required: 必需的模态标识或模态标识集合（如 `("tool_use",)`、`("image",)`）。
        default_when_undeclared: 提供方未声明有效模态时的默认返回值。

    Returns:
        提供方是否满足所有要求的模态。
    """
    if provider is None:
        return default_when_undeclared

    modalities = getattr(provider, "modalities", None)
    if not isinstance(modalities, (list, tuple, set, frozenset)) or not modalities:
        provider_config = getattr(provider, "provider_config", None)
        modalities = (
            provider_config.get("modalities")
            if isinstance(provider_config, Mapping)
            else None
        )
    if not isinstance(modalities, (list, tuple, set, frozenset)) or not modalities:
        return default_when_undeclared

    available = {
        normalized
        for item in modalities
        if (normalized := str(item or "").strip().lower())
    }
    if not available:
        return default_when_undeclared

    required_items = (required,) if isinstance(required, str) else required
    return all(str(item or "").strip().lower() in available for item in required_items)


def get_provider_id(provider: Any) -> str:
    """提取提供方的唯一标识。

    Args:
        provider: 提供方实例或元数据对象。

    Returns:
        提供方 ID 字符串；无法解析时返回空字符串。
    """
    if provider is None:
        return ""
    meta = getattr(provider, "meta", None)
    if callable(meta):
        try:
            value = getattr(meta(), "id", "")
            if isinstance(value, str) and value.strip():
                return value.strip()
        except Exception:
            pass
    direct_id = getattr(provider, "id", None)
    if isinstance(direct_id, str) and direct_id.strip():
        return direct_id.strip()
    provider_config = getattr(provider, "provider_config", None)
    if isinstance(provider_config, Mapping):
        value = provider_config.get("id")
        if isinstance(value, str) and value.strip():
            return value.strip()
    return ""


def get_provider_model_name(
    provider: Any,
    *,
    config_keys: tuple[str, ...] = _DEFAULT_MODEL_CONFIG_KEYS,
    prefer_get_model: bool = False,
) -> str:
    """提取提供方的模型名称。

    Args:
        provider: 提供方实例或元数据对象。
        config_keys: 从 `provider_config` 回退读取时按序检查的键名。
        prefer_get_model: 是否优先调用 `provider.get_model()` 及常见模型属性
            （适用于向量提供方适配器）。

    Returns:
        去除首尾空白后的模型名称；无法解析时返回空字符串。
    """
    if provider is None:
        return ""

    if prefer_get_model:
        method = getattr(provider, "get_model", None)
        if callable(method):
            try:
                value = method()
                if isinstance(value, str) and value.strip():
                    return value.strip()
            except Exception:
                pass
        for attr in ("model_name", "model", "embed_model"):
            value = getattr(provider, attr, None)
            if isinstance(value, str) and value.strip():
                return value.strip()
    else:
        meta = getattr(provider, "meta", None)
        if callable(meta):
            try:
                model = getattr(meta(), "model", "")
                if isinstance(model, str) and model.strip():
                    return model.strip()
            except Exception:
                pass
        direct_model = getattr(provider, "model", None)
        if isinstance(direct_model, str) and direct_model.strip():
            return direct_model.strip()

    provider_config = getattr(provider, "provider_config", None)
    if isinstance(provider_config, Mapping):
        for key in config_keys:
            value = provider_config.get(key)
            if isinstance(value, str) and value.strip():
                return value.strip()
    return ""


def get_provider_signature_payload(provider: Any) -> dict[str, Any]:
    """提取用于缓存签名的提供方配置快照。

    旧版宿主提供 `provider_config` 时直接返回其浅拷贝，保证缓存键兼容；
    若未来宿主不暴露原始配置字典，则回退为只读元数据摘要，避免不同模型撞键。

    Args:
        provider: 提供方实例或元数据对象。

    Returns:
        可 JSON 序列化的字典快照。
    """
    if provider is None:
        return {}
    provider_config = getattr(provider, "provider_config", None)
    if isinstance(provider_config, Mapping) and provider_config:
        return dict(provider_config)

    payload: dict[str, Any] = {}
    provider_id = get_provider_id(provider)
    if provider_id:
        payload["id"] = provider_id
    model = get_provider_model_name(provider)
    if model:
        payload["model"] = model
    provider_type = getattr(provider, "provider_type", None)
    if isinstance(provider_type, str) and provider_type.strip():
        payload["provider_type"] = provider_type.strip()
    modalities = getattr(provider, "modalities", None)
    if isinstance(modalities, (list, tuple, set, frozenset)) and modalities:
        payload["modalities"] = sorted(
            {
                normalized
                for item in modalities
                if (normalized := str(item or "").strip().lower())
            }
        )
    return payload


def resolve_platform_name(context: Any, platform_id: str) -> str:
    """根据平台实例 ID 解析平台适配器类型名称。

    优先调用公开的 `context.get_platform_inst(platform_id)`，不可用时再回退到
    `platform_manager.get_insts()` 与 `platform_manager.platform_insts`。

    Args:
        context: AstrBot 插件上下文。
        platform_id: 目标平台实例 ID。

    Returns:
        对应的平台类型名称；未找到时返回空字符串。
    """
    if context is None or not platform_id:
        return ""

    get_platform_inst = getattr(context, "get_platform_inst", None)
    if callable(get_platform_inst):
        try:
            platform = get_platform_inst(platform_id)
        except Exception:
            platform = None
        if platform is not None:
            meta_fn = getattr(platform, "meta", None)
            if callable(meta_fn):
                try:
                    name = getattr(meta_fn(), "name", "")
                    if isinstance(name, str) and name.strip():
                        return name.strip()
                except Exception:
                    pass

    platform_manager = getattr(context, "platform_manager", None)
    if platform_manager is None:
        return ""

    platforms: Any = None
    get_insts = getattr(platform_manager, "get_insts", None)
    if callable(get_insts):
        try:
            platforms = get_insts()
        except Exception:
            platforms = None
    if platforms is None:
        platforms = getattr(platform_manager, "platform_insts", None) or ()

    for platform in platforms:
        meta_fn = getattr(platform, "meta", None)
        if not callable(meta_fn):
            continue
        try:
            meta = meta_fn()
        except Exception:
            continue
        if getattr(meta, "id", None) == platform_id:
            return str(getattr(meta, "name", "") or "")
    return ""


def get_plugin_reload_manager(context: Any) -> Any:
    """读取宿主提供的插件重载管理器（若可用）。

    Args:
        context: AstrBot 插件上下文。

    Returns:
        提供可调用 `reload` 方法的宿主管理器；不可用时返回 None。
    """
    if context is None:
        return None
    manager = getattr(context, "_star_manager", None)
    if manager is not None and callable(getattr(manager, "reload", None)):
        return manager
    return None


def can_reload_plugin(context: Any) -> bool:
    """判断当前宿主是否支持插件原地重载。

    Args:
        context: AstrBot 插件上下文。

    Returns:
        是否具备可用的插件重载能力。
    """
    return get_plugin_reload_manager(context) is not None


async def reload_plugin(context: Any, plugin_name: str) -> bool:
    """通过宿主重载管理器重载指定插件。

    同时兼容返回 `(success, error)` 元组与直接返回布尔值的重载实现。

    Args:
        context: AstrBot 插件上下文。
        plugin_name: 待重载的插件名称。

    Returns:
        插件是否重载成功。
    """
    manager = get_plugin_reload_manager(context)
    if manager is None:
        return False
    result = await manager.reload(plugin_name)
    if isinstance(result, tuple):
        return bool(result[0]) if result else False
    return bool(result)
