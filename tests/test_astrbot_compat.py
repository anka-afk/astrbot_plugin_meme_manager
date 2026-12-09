"""受支持的新旧 AstrBot 版本共用的协议约定。"""

import ast
import importlib
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml
from astrbot_plugin_meme_manager import astrbot_compat
from astrbot_plugin_meme_manager.backend import (
    host_compat,
    manual_collect,
    message_tool,
)
from astrbot_plugin_meme_manager.main import MemeSender
from astrbot_plugin_meme_manager.mixins import event_handlers

from astrbot.api import FunctionTool, ToolSet
from astrbot.api.event import MessageChain, ResultContentType
from astrbot.api.message_components import Image, Plain, Reply
from astrbot.api.platform import MessageType

RECOMMENDED_PLUGIN_CATEGORIES = frozenset(
    {
        "utility",
        "ai_context",
        "entertainment",
        "game",
        "media",
        "productivity",
        "integration",
        "platform_adapter",
        "provider_adapter",
        "other",
    }
)
FORBIDDEN_HOST_INTERNAL_ATTRS = frozenset(
    {
        "provider_manager",
        "platform_manager",
        "persona_manager",
        "conversation_manager",
        "_star_manager",
        "provider_config",
    }
)
EXCLUDED_TOP_LEVEL_DIRS = frozenset(
    {".git", ".github", ".pytest_cache", "__pycache__", "data", "pages", "tests"}
)
COMPAT_MODULES = frozenset({"astrbot_compat.py", "backend/host_compat.py"})


def _iter_production_python_files(root: Path):
    for path in sorted(root.rglob("*.py")):
        rel = path.relative_to(root)
        if rel.parts[0] in EXCLUDED_TOP_LEVEL_DIRS or "__pycache__" in rel.parts:
            continue
        if rel.as_posix() in COMPAT_MODULES:
            continue
        yield path


def test_public_exports_preserve_runtime_type_identity():
    assert message_tool.FunctionTool is FunctionTool
    assert message_tool.Plain is Plain
    assert message_tool.MessageChain is MessageChain
    assert event_handlers.ToolSet is ToolSet
    assert event_handlers.Image is Image
    assert event_handlers.Plain is Plain
    assert event_handlers.ResultContentType is ResultContentType
    assert event_handlers.MessageType is MessageType
    assert Image(file="https://example.com/image.png").type == "Image"
    assert manual_collect.Reply is Reply


def test_session_and_context_contract():
    session = astrbot_compat.MessageSession.from_str("test:GroupMessage:123")
    assert str(session) == "test:GroupMessage:123"
    assert session.message_type is MessageType.GROUP_MESSAGE
    assert astrbot_compat.ContextWrapper(context=session).context is session
    assert astrbot_compat.get_star_handlers_registry() is not None


@pytest.mark.parametrize(
    "module_with_missing_dependency",
    [
        "astrbot.core.astr_agent_runtime.main_agent.providers",
        "astrbot.core.astr_main_agent.providers",
    ],
)
def test_image_routing_does_not_mask_missing_dependencies(
    monkeypatch, module_with_missing_dependency
):
    def import_with_missing_dependency(name):
        if name == module_with_missing_dependency:
            raise ModuleNotFoundError(
                "Missing routing dependency", name="routing_dependency"
            )
        raise ModuleNotFoundError("Routing module unavailable", name=name)

    monkeypatch.setattr(astrbot_compat, "import_module", import_with_missing_dependency)
    with pytest.raises(ModuleNotFoundError) as error:
        astrbot_compat.get_image_chat_routing()
    assert error.value.name == "routing_dependency"


def test_internal_imports_and_host_managers_stay_in_compat_modules():
    root = Path(__file__).resolve().parents[1]
    for path in _iter_production_python_files(root):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom):
                module = node.module or ""
                assert not module.startswith("astrbot.core"), f"{path}:{node.lineno}"
                assert not (
                    module == "astrbot"
                    and any(alias.name == "core" for alias in node.names)
                ), f"{path}:{node.lineno}"
            elif isinstance(node, ast.Import):
                assert not any(
                    alias.name.startswith("astrbot.core") for alias in node.names
                ), f"{path}:{node.lineno}"
            elif isinstance(node, ast.Attribute):
                assert node.attr not in FORBIDDEN_HOST_INTERNAL_ATTRS, (
                    f"{path}:{node.lineno}: 直接访问 .{node.attr} 应收口到 compat 模块"
                )
            elif (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Name)
                and node.func.id in {"getattr", "hasattr", "setattr", "delattr"}
                and len(node.args) >= 2
                and isinstance(node.args[1], ast.Constant)
                and node.args[1].value in FORBIDDEN_HOST_INTERNAL_ATTRS
            ):
                pytest.fail(
                    f"{path}:{node.lineno}: 反射访问 {node.args[1].value!r} 应收口到 compat 模块"
                )


def test_host_compat_has_no_astrbot_imports():
    root = Path(__file__).resolve().parents[1]
    tree = ast.parse((root / "backend" / "host_compat.py").read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            assert not (node.module or "").startswith("astrbot")
        elif isinstance(node, ast.Import):
            assert not any(alias.name.startswith("astrbot") for alias in node.names)


def test_metadata_yaml_declares_v430_marketplace_category():
    root = Path(__file__).resolve().parents[1]
    metadata = yaml.safe_load((root / "metadata.yaml").read_text(encoding="utf-8"))
    assert metadata["name"] == "meme_manager"
    assert metadata["category"] == "media"
    assert metadata["category"] in RECOMMENDED_PLUGIN_CATEGORIES
    assert metadata["display_name"]
    assert metadata["short_desc"]
    assert metadata["astrbot_version"]
    assert isinstance(metadata["tags"], list) and metadata["tags"]
    assert metadata["views"] == [{"name": "app", "title": "表情包管理器"}]
    assert (root / "pages" / "app" / "index.html").is_file()
    try:
        from astrbot.core.message.interactive_ui import ViewSpec
    except ImportError:
        pass
    else:
        specs = [ViewSpec.model_validate(item) for item in metadata["views"]]
        assert [(spec.name, spec.target, spec.title) for spec in specs] == [
            ("app", "plugin_page", "表情包管理器")
        ]


def test_list_personas_supports_v3_v4_fallbacks_and_stays_read_only():
    host_personas = [
        {"name": "alice", "prompt": "原设定"},
        {"id": "bob", "prompt": "次设定"},
        {"persona_id": "cat", "system_prompt": "喵"},
        {},
        object(),
    ]
    v3_context = SimpleNamespace(
        provider_manager=SimpleNamespace(personas=host_personas)
    )
    snapshot = astrbot_compat.list_personas(v3_context)
    assert snapshot == [
        {"id": "", "name": "alice", "prompt": "原设定"},
        {"id": "bob", "name": "", "prompt": "次设定"},
        {"id": "cat", "name": "", "prompt": "喵"},
    ]
    snapshot[0]["prompt"] = "已篡改"
    assert host_personas[0]["prompt"] == "原设定"

    # provider_manager.personas 为空列表时应继续回退到 persona_manager。
    fallback_context = SimpleNamespace(
        provider_manager=SimpleNamespace(personas=[]),
        persona_manager=SimpleNamespace(
            personas_v3=[],
            personas=[
                SimpleNamespace(persona_id="cat", name="   ", system_prompt="喵"),
                SimpleNamespace(id="dog", prompt="汪"),
            ],
        ),
    )
    assert astrbot_compat.list_personas(fallback_context) == [
        {"id": "cat", "name": "cat", "prompt": "喵"},
        {"id": "dog", "name": "dog", "prompt": "汪"},
    ]

    v3_cache_context = SimpleNamespace(
        persona_manager=SimpleNamespace(
            personas_v3=[{"name": "cached", "prompt": "缓存人格"}]
        )
    )
    assert astrbot_compat.list_personas(v3_cache_context) == [
        {"id": "", "name": "cached", "prompt": "缓存人格"}
    ]

    sdk_like_context = SimpleNamespace(
        persona_manager=SimpleNamespace(
            personas=[
                SimpleNamespace(id="fox", name="小狐狸", system_prompt="灵动语气")
            ]
        )
    )
    assert astrbot_compat.list_personas(sdk_like_context) == [
        {"id": "fox", "name": "小狐狸", "prompt": "灵动语气"}
    ]
    assert astrbot_compat.list_personas(None) == []


@pytest.mark.asyncio
async def test_provider_platform_and_reload_compat_helpers():
    async def reload_tuple(name):
        return name == "meme_manager", None

    async def reload_bool(name):
        return name == "meme_manager"

    public_platform = SimpleNamespace(
        meta=lambda: SimpleNamespace(id="public1", name="telegram")
    )
    context = SimpleNamespace(
        provider_manager=SimpleNamespace(inst_map={"vision": object()}),
        get_platform_inst=lambda pid: public_platform if pid == "public1" else None,
        platform_manager=SimpleNamespace(
            get_insts=lambda: [
                SimpleNamespace(
                    meta=lambda: SimpleNamespace(id="qq1", name="aiocqhttp")
                ),
                SimpleNamespace(
                    meta=lambda: (_ for _ in ()).throw(RuntimeError("bad"))
                ),
            ]
        ),
        _star_manager=SimpleNamespace(reload=reload_tuple),
    )
    assert astrbot_compat.is_provider_registered(context, "vision") is True
    assert astrbot_compat.is_provider_registered(context, "missing") is False
    assert astrbot_compat.is_provider_registered(context, "") is False
    assert astrbot_compat.is_provider_registered(context, "   ") is False
    assert astrbot_compat.is_provider_registered(SimpleNamespace(), "vision") is None
    assert astrbot_compat.is_provider_registered(None, "vision") is None

    assert astrbot_compat.resolve_platform_name(context, "public1") == "telegram"
    assert astrbot_compat.resolve_platform_name(context, "qq1") == "aiocqhttp"
    assert astrbot_compat.resolve_platform_name(context, "unknown") == ""
    assert astrbot_compat.resolve_platform_name(None, "qq1") == ""

    legacy_platform_ctx = SimpleNamespace(
        platform_manager=SimpleNamespace(
            platform_insts=[
                SimpleNamespace(meta=lambda: SimpleNamespace(id="p2", name="webchat")),
                SimpleNamespace(meta="not-callable"),
            ]
        )
    )
    assert astrbot_compat.resolve_platform_name(legacy_platform_ctx, "p2") == "webchat"

    assert astrbot_compat.can_reload_plugin(context) is True
    assert await astrbot_compat.reload_plugin(context, "meme_manager") is True
    assert await astrbot_compat.reload_plugin(context, "other") is False

    bool_reload_ctx = SimpleNamespace(_star_manager=SimpleNamespace(reload=reload_bool))
    assert await astrbot_compat.reload_plugin(bool_reload_ctx, "meme_manager") is True

    non_callable_ctx = SimpleNamespace(_star_manager=SimpleNamespace(reload=None))
    assert astrbot_compat.get_plugin_reload_manager(non_callable_ctx) is None
    assert astrbot_compat.can_reload_plugin(non_callable_ctx) is False
    assert await astrbot_compat.reload_plugin(non_callable_ctx, "meme_manager") is False
    assert astrbot_compat.get_plugin_reload_manager(None) is None

    provider_v4 = SimpleNamespace(
        modalities=[],
        provider_config={"modalities": ["Tool_Use", "Image"], "model": "cfg-model"},
        meta=lambda: SimpleNamespace(id="v4-id", model="meta-model"),
    )
    provider_text_only = SimpleNamespace(
        modalities=[],
        provider_config={"modalities": ["text"]},
    )
    provider_sdk = SimpleNamespace(
        id="sdk-id",
        provider_type="openai",
        modalities={"tool_use"},
        model="sdk-model",
    )
    provider_blank_modalities = SimpleNamespace(
        modalities=["  ", None],
        provider_config={"model": "   ", "model_name": " gpt-4o ", "chat_model": "old"},
        meta=lambda: (_ for _ in ()).throw(RuntimeError("meta failed")),
    )
    provider_string_modalities = SimpleNamespace(modalities="image")

    assert astrbot_compat.provider_supports_modalities(
        provider_v4, ("tool_use", "image")
    )
    assert astrbot_compat.provider_supports_modalities(provider_v4, "image")
    assert not astrbot_compat.provider_supports_modalities(
        provider_text_only, ("image",), default_when_undeclared=True
    )
    assert astrbot_compat.provider_supports_modalities(provider_sdk, ("tool_use",))
    assert not astrbot_compat.provider_supports_modalities(provider_sdk, ("image",))
    assert astrbot_compat.provider_supports_modalities(
        provider_blank_modalities, ("tool_use",), default_when_undeclared=True
    )
    assert not astrbot_compat.provider_supports_modalities(
        provider_blank_modalities, ("image",), default_when_undeclared=False
    )
    assert not astrbot_compat.provider_supports_modalities(
        provider_string_modalities, ("image",), default_when_undeclared=False
    )
    assert astrbot_compat.provider_supports_modalities(
        None, ("image",), default_when_undeclared=True
    )
    assert not astrbot_compat.provider_supports_modalities(
        None, ("image",), default_when_undeclared=False
    )

    assert astrbot_compat.get_provider_id(provider_v4) == "v4-id"
    assert astrbot_compat.get_provider_id(provider_sdk) == "sdk-id"
    assert astrbot_compat.get_provider_model_name(provider_v4) == "meta-model"
    assert astrbot_compat.get_provider_model_name(provider_sdk) == "sdk-model"
    assert astrbot_compat.get_provider_model_name(provider_blank_modalities) == "gpt-4o"
    assert astrbot_compat.get_provider_model_name(None) == ""
    assert astrbot_compat.get_provider_signature_payload(provider_v4) == {
        "modalities": ["Tool_Use", "Image"],
        "model": "cfg-model",
    }
    assert astrbot_compat.get_provider_signature_payload(provider_sdk) == {
        "id": "sdk-id",
        "model": "sdk-model",
        "provider_type": "openai",
        "modalities": ["tool_use"],
    }
    assert astrbot_compat.get_provider_signature_payload(None) == {}


@pytest.mark.asyncio
async def test_resolve_effective_persona_id_handles_missing_managers():
    event = SimpleNamespace(
        unified_msg_origin="qq:GroupMessage:123",
        get_platform_name=lambda: "aiocqhttp",
    )
    assert await astrbot_compat.resolve_effective_persona_id(None, event) == ""
    assert (
        await astrbot_compat.resolve_effective_persona_id(SimpleNamespace(), event)
        == ""
    )


def test_semantic_task_module_works_under_top_level_backend_package(tmp_path):
    task_module = importlib.import_module("backend.semantic.task")
    provider = SimpleNamespace(
        provider_config={"modalities": ["image"], "model": "vision-v1"}
    )
    context = SimpleNamespace(
        get_provider_by_id=lambda pid: provider if pid == "v1" else None,
        llm_generate=lambda **kwargs: None,
    )
    manager = task_module.SemanticTaskManager(
        tmp_path, context=context, config={"vision_provider_id": "v1"}
    )
    assert manager._vision_provider_details() == {
        "id": "v1",
        "model": "vision-v1",
        "ready": True,
    }
    assert host_compat.get_provider_model_name(provider) == "vision-v1"


@pytest.mark.asyncio
async def test_apply_persona_prompts_and_terminate_never_mutate_host_personas():
    original_prompt = "基础人格\n\n<!-- meme_manager_prompt:start -->\n旧提示\n<!-- meme_manager_prompt:end -->"
    host_personas = [
        {"name": "default", "prompt": original_prompt},
        {"id": "fox", "name": "小狐狸", "prompt": "狐狸设定"},
    ]
    sender = object.__new__(MemeSender)
    sender.context = SimpleNamespace(
        provider_manager=SimpleNamespace(personas=host_personas)
    )
    sender.persona_base_prompts = {}
    sender.img_sync = None

    sender._apply_persona_prompts()
    assert sender.persona_base_prompts == {"default": "基础人格", "fox": "狐狸设定"}
    assert host_personas[0]["prompt"] == original_prompt

    await sender.terminate()
    assert host_personas[0]["prompt"] == original_prompt
    assert sender.persona_base_prompts == {}

    # 宿主不提供 provider_manager 时，初始化同步与卸载均应平稳退化。
    sender.context = SimpleNamespace()
    sender._apply_persona_prompts()
    assert sender.persona_base_prompts == {}
    await sender.terminate()
