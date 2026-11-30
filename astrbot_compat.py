"""尚无共享公开 API 的 AstrBot 内部依赖与宿主适配层。

可选依赖采用延迟导入，避免增强功能不可用时阻止插件加载；
对宿主管理器与提供方内部结构的只读访问委托给 `backend.host_compat`。
"""

from importlib import import_module
from inspect import signature

# 先初始化公开 API，否则旧核心会通过 star_tools 发生循环导入。
import astrbot.api  # noqa: F401
from astrbot.core.agent.message import ImageURLPart, Message, TextPart, ToolCall
from astrbot.core.agent.run_context import ContextWrapper
from astrbot.core.platform.message_session import MessageSession
from astrbot.core.star.filter.command import CommandFilter
from astrbot.core.star.filter.command_group import CommandGroupFilter
from astrbot.core.utils.astrbot_path import (
    get_astrbot_plugin_data_path,
    get_astrbot_temp_path,
)
from astrbot.core.utils.session_waiter import SessionFilter

from .backend.host_compat import (
    can_reload_plugin,
    get_plugin_reload_manager,
    get_provider_id,
    get_provider_model_name,
    get_provider_signature_payload,
    is_provider_registered,
    list_personas,
    provider_supports_modalities,
    reload_plugin,
    resolve_platform_name,
)

__all__ = [
    "ContextWrapper",
    "ImageURLPart",
    "Message",
    "MessageSession",
    "CommandFilter",
    "CommandGroupFilter",
    "SessionFilter",
    "TextPart",
    "ToolCall",
    "can_reload_plugin",
    "get_astrbot_plugin_data_path",
    "get_astrbot_temp_path",
    "get_plugin_reload_manager",
    "get_provider_id",
    "get_provider_model_name",
    "get_provider_signature_payload",
    "get_star_handlers_registry",
    "get_image_chat_routing",
    "is_aiocqhttp_message_event",
    "is_builtin_message_tool",
    "is_provider_registered",
    "list_personas",
    "provider_supports_modalities",
    "reload_plugin",
    "resolve_effective_persona_id",
    "resolve_platform_name",
]


def get_star_handlers_registry():
    """仅在应用旧版 Mixin 兼容处理时加载注册表。

    Returns:
        AstrBot 共享的处理器注册表。
    """
    from astrbot.core.star.star_handler import star_handlers_registry

    return star_handlers_registry


def get_image_chat_routing():
    """跨受支持模块布局解析主代理的图片路由函数。

    Returns:
        回退提供方解析函数与图片提供方选择函数组成的二元组。
    """
    for module_name in (
        "astrbot.core.astr_agent_runtime.main_agent.providers",
        "astrbot.core.astr_main_agent.providers",
    ):
        try:
            providers = import_module(module_name)
        except ModuleNotFoundError as exc:
            # 父级包缺失同样说明当前布局不可用。
            if exc.name and (
                exc.name == module_name or module_name.startswith(f"{exc.name}.")
            ):
                continue
            raise
        return providers.resolve_fallback_providers, providers.select_image_provider

    from astrbot.core.astr_main_agent import (
        _get_fallback_chat_providers,
        _select_image_chat_provider,
    )

    return _get_fallback_chat_providers, _select_image_chat_provider


def is_builtin_message_tool(tool):
    """跨受支持模块布局识别 AstrBot 内置消息工具。

    Args:
        tool: 挂载在当前请求上的工具对象。

    Returns:
        工具是否来自 AstrBot 内置消息工具模块。
    """
    return type(tool).__module__ in (
        "astrbot.core.astr_agent_runtime.tools.message_tools",
        "astrbot.core.tools.message_tools",
    )


async def resolve_effective_persona_id(context, event, request=None) -> str:
    """使用宿主的人格解析逻辑确定目标会话的实际人格。

    Args:
        context: AstrBot 插件上下文。
        event: 标识目标会话的请求事件或外发事件。
        request: 当前模型请求（若可用）。

    Returns:
        解析出的实际人格 ID；未选择人格或宿主不支持时返回空字符串。
    """
    persona_manager = getattr(context, "persona_manager", None)
    resolve_persona = getattr(persona_manager, "resolve_selected_persona", None)
    if not callable(resolve_persona):
        return ""
    umo = event.unified_msg_origin
    options = {"umo": umo, "platform_name": event.get_platform_name()}
    if "conversation_persona_id" in signature(resolve_persona).parameters:
        # 旧版 AstrBot 既在会话配置中保存人格，也在对话对象上保存人格。
        if request is None:
            manager = getattr(context, "conversation_manager", None)
            if manager is not None:
                cid = await manager.get_curr_conversation_id(umo)
                conversation = await manager.get_conversation(umo, cid) if cid else None
            else:
                conversation = None
        else:
            conversation = request.conversation
        options["conversation_persona_id"] = getattr(conversation, "persona_id", None)
    result = await resolve_persona(**options)
    return result[0] or ""


def is_aiocqhttp_message_event(event) -> bool:
    """检查事件是否使用 OneBot 序列化器发送外发消息。

    Args:
        event: 待发送消息的事件对象。

    Returns:
        事件是否来自 AstrBot 的 aiocqhttp 适配器。
    """
    if event.get_platform_name() != "aiocqhttp":
        return False

    try:
        from astrbot.core.platform.sources.aiocqhttp.aiocqhttp_message_event import (
            AiocqhttpMessageEvent,
        )
    except ImportError:
        return False
    return isinstance(event, AiocqhttpMessageEvent)
