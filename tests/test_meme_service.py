"""Exercise the public meme service without creating a message event."""

import asyncio
import inspect
import json
import sys
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import pytest
from astrbot_plugin_meme_manager.backend.delivery_history import DeliveryHistory
from astrbot_plugin_meme_manager.backend.packs import storage
from astrbot_plugin_meme_manager.main import MemeSender
from astrbot_plugin_meme_manager.mixins import event_handlers
from PIL import Image as PillowImage
from test_multi_pack import runtime as runtime
from test_multi_pack import semantic_runtime as semantic_runtime

from astrbot.api import star
from astrbot.api.message_components import Image
from astrbot.api.provider import LLMResponse

pytestmark = pytest.mark.asyncio
GROUP = "bot:GroupMessage:123"
FRIEND = "bot:FriendMessage:456"


@pytest.mark.parametrize("has_service", [True, False])
async def test_register_service_on_supported_hosts_only(monkeypatch, has_service):
    sender = object.__new__(MemeSender)
    sender.auto_collect_manager = SimpleNamespace(start=AsyncMock())
    sender.context = SimpleNamespace()
    provide = Mock()
    if has_service:
        sender.context.service = SimpleNamespace(provide=provide)
    decorate = Mock(return_value=lambda contract: contract)
    monkeypatch.setattr(star, "service_contract", decorate, raising=False)
    module_name = "astrbot_plugin_meme_manager.service_protocol"
    with patch.dict(sys.modules):
        sys.modules.pop(module_name, None)
        await sender.initialize()
    sender.auto_collect_manager.start.assert_awaited_once_with(
        defer_missing_provider=True
    )
    if not has_service:
        decorate.assert_not_called()
        return
    decorate.assert_called_once_with("meme-send")
    provide.assert_called_once()
    ((contract, instance),) = provide.call_args.args
    assert instance is sender
    for name in ("pick_meme", "send_meme"):
        for cls in (contract, MemeSender):
            method = getattr(cls, name)
            assert inspect.iscoroutinefunction(method)
            params = inspect.signature(method).parameters
            assert list(params) == ["self", "umo", "text", "persona_id"]
            assert all(
                params[k].kind == inspect.Parameter.KEYWORD_ONLY
                for k in ("umo", "text", "persona_id")
            )
            assert params["persona_id"].default is None


@pytest.fixture
def service(semantic_runtime, tmp_path, monkeypatch):
    sender, _, _, context = semantic_runtime
    sad = context["pack_dirs"]["pack-b"] / "memes/sad/meme.png"
    sad.parent.mkdir()
    PillowImage.new("RGB", (2, 2)).save(sad)
    monkeypatch.setattr(event_handlers, "get_astrbot_temp_path", lambda: str(tmp_path))
    storage.save_selection_rules(
        [
            {"id": "group", "scope": "session", "target": "123", "pack_id": "pack-a"},
            {
                "id": "persona",
                "scope": "persona",
                "target": "remote",
                "pack_id": "pack-b",
            },
            {"id": "default", "scope": "default", "pack_id": "pack-a"},
        ]
    )
    sender._delivery_history = DeliveryHistory()
    sender.emotion_llm_enabled = True
    sender.emotion_llm_provider_id = ""
    sender.selection_backend = "chat"
    sender.decision_client = SimpleNamespace(ready=False)
    sender.semantic_enabled = False
    sender.max_memes_per_message = 1
    sender.context = SimpleNamespace(
        send_message=AsyncMock(return_value=True),
        get_platform_inst=lambda _: SimpleNamespace(
            meta=lambda: SimpleNamespace(name="test")
        ),
        persona_manager=SimpleNamespace(
            resolve_selected_persona=AsyncMock(
                return_value=("remote", None, None, False)
            )
        ),
        get_current_chat_provider_id=AsyncMock(return_value="target-chat"),
        llm_generate=AsyncMock(
            return_value=LLMResponse(role="assistant", completion_text='["happy"]')
        ),
    )
    return sender


async def test_concurrent_picks_isolate_target_session_and_persona(service, runtime):
    service.convert_static_to_gif = service.send_image_as_base64 = True
    results = await asyncio.gather(
        service.pick_meme(umo=GROUP, text="group"),
        service.pick_meme(umo=FRIEND, text="friend"),
        service.pick_meme(umo=FRIEND, text="override", persona_id="other"),
    )
    for result, pack in zip(results, ["pack-a", "pack-b", "pack-a"], strict=True):
        original = runtime.packs / pack / "memes/happy/meme.png"
        assert original.is_file()
        assert result == {
            "status": "picked",
            "reason": "",
            "paths": [str(original)],
            "sent": 0,
        }
    service.context.send_message.assert_not_awaited()
    service.context.persona_manager.resolve_selected_persona.assert_any_await(
        umo=FRIEND, platform_name="test"
    )
    service.context.get_current_chat_provider_id.assert_any_await(umo=FRIEND)
    assert not service._delivery_history.recent(FRIEND)


@pytest.mark.parametrize(
    "field, value, reason",
    [
        ("meme_tool_only", True, "tool_only"),
        ("emotion_llm_enabled", False, "selector_disabled"),
        ("emotions_probability", 0, "probability"),
        ("max_memes_per_message", 0, "limit"),
        ("selection_backend", "decision", "selector_unavailable"),
    ],
)
async def test_policy_skips_before_calling_selector(service, field, value, reason):
    setattr(service, field, value)
    for method in (service.pick_meme, service.send_meme):
        assert await method(umo=FRIEND, text="&&happy&&") == {
            "status": "skipped",
            "reason": reason,
            "paths": [],
            "sent": 0,
        }
    service.context.llm_generate.assert_not_awaited()
    service.context.send_message.assert_not_awaited()


@pytest.mark.parametrize(
    "umo,text", [("bad", "hello"), ("bot:GroupMessage:", "hello"), (GROUP, " ")]
)
async def test_invalid_request_does_not_reach_model_or_platform(service, umo, text):
    result = await service.send_meme(umo=umo, text=text)
    assert result == {
        "status": "error",
        "reason": "invalid_request",
        "paths": [],
        "sent": 0,
    }
    service.context.llm_generate.assert_not_awaited()
    service.context.send_message.assert_not_awaited()


@pytest.mark.parametrize(
    "response, status, reason",
    [
        (None, "skipped", "selector_unavailable"),
        ("[]", "skipped", "no_match"),
        ('["sad"]', "error", "selection_failed"),
        (RuntimeError("offline"), "error", "selection_failed"),
    ],
)
async def test_no_fallback_to_embedded_tag(service, response, status, reason):
    if response is None:
        service.context.get_current_chat_provider_id.return_value = ""
    elif isinstance(response, Exception):
        service.context.llm_generate.side_effect = response
    else:
        service.context.llm_generate.return_value.completion_text = response
    result = await service.send_meme(umo=GROUP, text="Report &&happy&&")
    assert result == {"status": status, "reason": reason, "paths": [], "sent": 0}
    service.context.send_message.assert_not_awaited()


async def test_decision_selector_does_not_need_chat_provider(service, runtime):
    service.selection_backend = "decision"
    service.decision_client = SimpleNamespace(
        ready=True,
        evaluate=AsyncMock(
            return_value={"selection": {"type": "choice", "choice": "c1"}}
        ),
    )
    result = await service.pick_meme(umo=FRIEND, text="Report")
    assert result["paths"] == [str(runtime.packs / "pack-b/memes/sad/meme.png")]
    service.context.get_current_chat_provider_id.assert_not_awaited()
    service.context.llm_generate.assert_not_awaited()


async def test_persona_lookup_failure_cannot_send_from_default_pack(service):
    service.context.persona_manager.resolve_selected_persona.side_effect = RuntimeError(
        "persona store offline"
    )
    result = await service.send_meme(umo=FRIEND, text="Report")
    assert result == {
        "status": "error",
        "reason": "selection_failed",
        "paths": [],
        "sent": 0,
    }
    service.context.llm_generate.assert_not_awaited()
    service.context.send_message.assert_not_awaited()


async def test_deleted_selector_does_not_fall_back_to_session_model(service):
    service.emotion_llm_provider_id = "removed"
    service.context.get_provider_by_id = Mock(return_value=None)
    result = await service.pick_meme(umo=FRIEND, text="Report")
    assert result == {
        "status": "skipped",
        "reason": "selector_unavailable",
        "paths": [],
        "sent": 0,
    }
    service.context.get_current_chat_provider_id.assert_not_awaited()
    service.context.llm_generate.assert_not_awaited()


async def test_semantic_selector_returns_revalidated_source(service, runtime):
    service.semantic_enabled = True
    service._semantic_pack_ready = lambda **kwargs: True
    service._build_emotion_semantic_query = AsyncMock(return_value="joy")

    async def choose(**kwargs):
        data = json.loads(kwargs["prompt"].splitlines()[-1])
        assert data["kind"] == "semantic"
        candidate = data["candidates"][0]
        assert candidate["caption"] == "pack-b"
        return LLMResponse(
            role="assistant", completion_text=json.dumps([candidate["id"]])
        )

    service.context.llm_generate.side_effect = choose
    result = await service.pick_meme(umo=FRIEND, text="Report")
    assert result["paths"] == [str(runtime.packs / "pack-b/memes/happy/meme.png")]


async def test_send_only_images_respects_limit_and_records_target(service):
    service.context.llm_generate.return_value.completion_text = '["sad","happy"]'
    result = await service.send_meme(umo=FRIEND, text="Report")
    assert result == {"status": "sent", "reason": "", "paths": [], "sent": 1}
    service.context.get_current_chat_provider_id.assert_awaited_once_with(umo=FRIEND)
    kwargs = service.context.llm_generate.await_args.kwargs
    assert kwargs["chat_provider_id"] == "target-chat"
    assert "Report" in kwargs["prompt"]
    service.context.send_message.assert_awaited_once()
    session, chain = service.context.send_message.await_args.args
    assert str(session) == FRIEND
    assert len(chain.chain) == 1 and isinstance(chain.chain[0], Image)
    assert service._delivery_history.recent(FRIEND)[0]["category"] == "sad"
    assert not service._delivery_history.recent(GROUP)


async def test_cached_category_cannot_deliver_a_removed_file(service, runtime):
    picked = await service.pick_meme(umo=GROUP, text="Report")
    assert picked["status"] == "picked"
    (runtime.packs / "pack-a/memes/happy/meme.png").unlink()
    result = await service.send_meme(umo=GROUP, text="Report")
    assert result == {"status": "skipped", "reason": "no_match", "paths": [], "sent": 0}
    service.context.send_message.assert_not_awaited()
    assert not service._delivery_history.recent(GROUP)


@pytest.mark.parametrize(
    "outcome", [False, RuntimeError("offline"), asyncio.CancelledError()]
)
async def test_failed_second_send_cleans_gifs_and_records_first(
    service, tmp_path, outcome
):
    service.max_memes_per_message = 2
    service.convert_static_to_gif = True
    service.context.llm_generate.return_value.completion_text = '["happy","sad"]'
    service.context.send_message.side_effect = [True, outcome]
    if isinstance(outcome, asyncio.CancelledError):
        with pytest.raises(asyncio.CancelledError):
            await service.send_meme(umo=FRIEND, text="Report")
    else:
        result = await service.send_meme(umo=FRIEND, text="Report")
        assert result == {
            "status": "error",
            "reason": "send_failed",
            "paths": [],
            "sent": 1,
        }
    assert service.context.send_message.await_count == 2
    assert all(
        call.args[1].chain[0].file.endswith(".gif")
        for call in service.context.send_message.await_args_list
    )
    assert not list(tmp_path.glob("*.gif"))
    assert [r["category"] for r in service._delivery_history.recent(FRIEND)] == [
        "happy"
    ]
