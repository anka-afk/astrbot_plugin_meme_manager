from base64 import b64decode
from copy import deepcopy
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from aiocqhttp import Event
from astrbot_plugin_meme_manager import main as plugin_main
from astrbot_plugin_meme_manager.main import MemeSender
from astrbot_plugin_meme_manager.mixins import event_handlers
from astrbot_plugin_meme_manager.mixins.event_handlers import (
    LLM_REQUEST_ORIGIN_EXTRA_KEY,
)
from PIL import Image as PillowImage

from astrbot.api.provider import LLMResponse
from astrbot.core.config.default import DEFAULT_CONFIG
from astrbot.core.message.components import Image, Plain
from astrbot.core.message.message_event_result import (
    MessageChain,
    MessageEventResult,
    ResultContentType,
)
from astrbot.core.pipeline.respond.stage import RespondStage
from astrbot.core.pipeline.result_decorate import stage as decorate_stage
from astrbot.core.pipeline.result_decorate.stage import ResultDecorateStage
from astrbot.core.platform.astr_message_event import AstrMessageEvent
from astrbot.core.platform.astrbot_message import AstrBotMessage, MessageMember
from astrbot.core.platform.message_type import MessageType
from astrbot.core.platform.platform_metadata import PlatformMetadata
from astrbot.core.platform.sources.aiocqhttp.aiocqhttp_message_event import (
    AiocqhttpMessageEvent,
)
from astrbot.core.platform.sources.webchat.webchat_event import WebChatMessageEvent
from astrbot.core.platform.sources.webchat.webchat_queue_mgr import webchat_queue_mgr


def mock_semantic_validation(monkeypatch, resolve):
    def resolve_batch(event, values, pack):
        return {
            value: (value, path)
            for value in values
            if (path := resolve(event, value, pack)) is not None
        }

    monkeypatch.setattr(event_handlers, "validate_selected_id", resolve)
    monkeypatch.setattr(event_handlers, "validate_selected_ids", resolve_batch)


@pytest.fixture
def reply_context(tmp_path):
    mapping = {"happy": "开心", "sad": "难过", "angry": "生气"}
    for tag in mapping:
        directory = tmp_path / tag
        directory.mkdir()
        PillowImage.new("RGB", (2, 2)).save(directory / "meme.png")
    sender = object.__new__(MemeSender)
    sender.config = {
        "generation": {
            "markup": {"enable_alternative": False, "enable_repeated_detection": False},
            "matching": {"enable_loose_matching": False},
        }
    }
    sender.category_mapping = mapping
    sender.trigger_scope = "only_chat_llm"
    sender.emotions_probability = 0
    sender.emotion_llm_enabled = False
    sender.remove_invalid_alternative_markup = False
    sender.convert_static_to_gif = False
    sender.enable_mixed_message = False
    sender.mixed_message_probability = 100
    sender.send_image_as_base64 = False
    sender.streaming_compatibility = True
    sender.content_cleanup_rule = r"&&[a-zA-Z]*&&"
    sender._semantic_mode_active = lambda event, **kwargs: False
    sender._resolve_runtime_pack_context = lambda **kwargs: {
        "category_mapping": mapping,
        "pack_dir": tmp_path,
    }
    sender._get_runtime_memes_dir_for_event = lambda event: tmp_path
    sender._send_meme_image = AsyncMock()
    state = {LLM_REQUEST_ORIGIN_EXTRA_KEY: "chat"}
    event = SimpleNamespace(
        get_extra=lambda key, default=None: state.get(key, default),
        set_extra=lambda key, value: state.update({key: value}),
        get_result=lambda: state.get("result"),
        get_platform_name=lambda: "test",
    )
    return sender, event, state, tmp_path


@pytest.fixture
def qq_reply_context(reply_context, monkeypatch):
    sender, _, _, root = reply_context
    sender.emotions_probability = 100
    del sender._send_meme_image
    monkeypatch.setattr(
        "astrbot.core.platform.astr_message_event.Metric.upload", AsyncMock()
    )

    message = AstrBotMessage()
    message.type = MessageType.GROUP_MESSAGE
    message.group_id = "333"
    message.sender = MessageMember("222", "tester")
    message.message_id = "444"
    message.self_id = "111"
    message.raw_message = Event({"group_id": 333, "self_id": 111})
    event = AiocqhttpMessageEvent(
        "test",
        message,
        PlatformMetadata("aiocqhttp", "test", "qq-test"),
        "333",
        AsyncMock(),
    )
    return sender, event, root / "happy" / "meme.png"


@pytest.mark.asyncio
@pytest.mark.parametrize("text, sub_type", [("", 1), ("hello", None)])
async def test_qq_reply_stickers_through_pipeline(
    qq_reply_context, monkeypatch, text, sub_type
):
    sender, event, path = qq_reply_context
    send = event.bot.send_group_msg
    sender.enable_mixed_message = True
    await sender._mark_llm_request_origin_impl(event)
    response = LLMResponse(role="assistant", completion_text=f"&&happy&& {text}")
    await sender._resp_impl(event, response)
    chain = response.result_chain or MessageChain([Plain(response.completion_text)])
    event.set_result(
        MessageEventResult(
            chain=chain.chain,
            result_content_type=ResultContentType.LLM_RESULT,
        )
    )

    config = deepcopy(DEFAULT_CONFIG)
    config["platform_settings"].update(reply_with_mention=True, reply_with_quote=True)
    config["platform_settings"]["segmented_reply"]["enable"] = False
    config["provider_tts_settings"]["enable"] = False
    config["t2i"] = False
    context = SimpleNamespace(
        astrbot_config=config,
        plugin_manager=SimpleNamespace(
            context=SimpleNamespace(
                get_using_tts_provider_async=AsyncMock(return_value=None),
                get_config=lambda **kwargs: config,
            )
        ),
    )
    decorator = ResultDecorateStage()
    respond = RespondStage()
    await decorator.initialize(context)
    await respond.initialize(context)
    handler = SimpleNamespace(
        handler_module_path="meme_test",
        handler_name="on_decorating_result",
        handler=sender._on_decorating_result_impl,
    )
    monkeypatch.setitem(
        decorate_stage.star_map,
        "meme_test",
        SimpleNamespace(name="meme_test", plugin_id="test/meme_test"),
    )
    with monkeypatch.context() as patch:
        patch.setattr(
            decorate_stage.star_handlers_registry,
            "get_handlers_by_event_type",
            lambda *args, **kwargs: [handler],
        )
        async for _ in decorator.process(event):
            pass
    send.assert_not_awaited()

    async def after_sent(current, _):
        await sender._after_message_sent_impl(current)
        return False

    monkeypatch.setattr(
        "astrbot.core.pipeline.respond.stage.call_event_hook", after_sent
    )
    await respond.process(event)

    send.assert_awaited_once()
    sent = send.await_args.kwargs
    assert (sent["group_id"], sent["self_id"]) == (333, 111)
    parts = sent["message"]
    assert parts[0]["type"] == "reply" and str(parts[0]["data"]["id"]) == "444"
    assert parts[1]["type"] == "at" and str(parts[1]["data"]["qq"]) == "222"
    (picture,) = [part["data"] for part in parts if part["type"] == "image"]
    assert picture.get("sub_type") == sub_type
    assert b64decode(picture["file"].removeprefix("base64://")) == path.read_bytes()


@pytest.mark.asyncio
@pytest.mark.parametrize("transport_timeout", [False, True])
async def test_qq_sticker_send_failure(
    qq_reply_context, monkeypatch, transport_timeout
):
    sender, event, path = qq_reply_context
    send = event.bot.send_group_msg
    image = Image.fromFileSystem(str(path))
    if transport_timeout:
        send.side_effect = TimeoutError("unknown delivery status")
        with pytest.raises(TimeoutError, match="unknown delivery status"):
            await sender._send_meme_image(event, image)
    else:
        encoded = await image.convert_to_base64()
        monkeypatch.setattr(
            Image, "convert_to_base64", AsyncMock(side_effect=[ValueError(), encoded])
        )
        await sender._send_meme_image(event, image)

    send.assert_awaited_once()
    (part,) = send.await_args.kwargs["message"]
    assert part["type"] == "image"
    assert part["data"].get("sub_type") == (1 if transport_timeout else None)


@pytest.mark.asyncio
@pytest.mark.parametrize("enabled", [False, True])
@pytest.mark.parametrize("empty_pack", [False, True])
async def test_final_filter_runs_after_selection(reply_context, enabled, empty_pack):
    sender, event, state, _ = reply_context
    sender.filter_all_tags = enabled
    sender.emotions_probability = 100
    if empty_pack:
        sender.category_mapping.clear()
    response = LLMResponse(
        role="assistant", completion_text="Hello &&happy&& :unknown: [unknown]"
    )
    await sender._resp_impl(event, response)
    assert state["found_emotions"] == ([] if empty_pack else ["happy"])
    state["result"] = MessageEventResult(
        chain=[Plain(response.completion_text)],
        result_content_type=ResultContentType.LLM_RESULT,
    )
    await sender._on_decorating_result_impl(event)
    visible = "".join(
        component.text
        for component in state["result"].chain
        if isinstance(component, Plain)
    )
    expected = "Hello"
    if not enabled:
        expected = (
            "Hello &&happy&& :unknown: [unknown]"
            if empty_pack
            else "Hello  :unknown: [unknown]"
        )
    assert visible == expected
    assert bool(state.get("meme_manager_pending_images")) is not empty_pack


@pytest.mark.asyncio
@pytest.mark.parametrize("chunk_size", [1, 3, 1000])
async def test_empty_pack_stream_final_filter(reply_context, chunk_size):
    sender, event, _, _ = reply_context
    sender.filter_all_tags = True
    sender.category_mapping.clear()
    text = "Hello &&missing&& :missing: [missing] (missing)"

    async def source():
        for index in range(0, len(text), chunk_size):
            yield MessageChain([Plain(text[index : index + chunk_size])])

    visible = "".join(
        [
            component.text
            async for chunk in sender._filter_meme_stream(event, source())
            for component in chunk.chain
            if isinstance(component, Plain)
        ]
    )
    assert visible == "Hello    "


@pytest.mark.asyncio
@pytest.mark.parametrize("streaming", [False, True])
@pytest.mark.parametrize("mixed", [False, True])
@pytest.mark.parametrize("chain_response", [False, True])
async def test_marker_only_reply_delivers_all_images_without_blank_text(
    reply_context, streaming, mixed, chain_response
):
    sender, event, state, _ = reply_context
    sender.emotions_probability = 100
    sender.enable_mixed_message = mixed
    response = LLMResponse(
        role="assistant", completion_text="&&happy&&\n&&sad&&\n&&angry&&"
    )
    if chain_response:
        response.result_chain = MessageChain([Plain(response.completion_text)])
        sender.streaming_compatibility = False
    await sender._resp_impl(event, response)
    assert response.completion_text == ""
    assert response.result_chain
    assert state["found_emotions"] == ["happy", "sad", "angry"]
    state["result"] = MessageEventResult(
        chain=response.result_chain.chain,
        result_content_type=ResultContentType.STREAMING_FINISH
        if streaming
        else ResultContentType.LLM_RESULT,
    )
    await sender._on_decorating_result_impl(event)
    if streaming:
        assert sender._send_meme_image.await_count == 3
        assert not state["result"].chain
    else:
        assert len(state["result"].chain) == 3
        assert all(isinstance(component, Image) for component in state["result"].chain)
        assert not await RespondStage()._is_empty_message_chain(state["result"].chain)
        assert not state.get("meme_manager_pending_images")
        await sender._after_message_sent_impl(event)
        sender._send_meme_image.assert_not_awaited()


@pytest.mark.asyncio
async def test_text_reply_still_respects_attachment_probability(reply_context):
    sender, event, state, _ = reply_context
    response = LLMResponse(role="assistant", completion_text="你好 &&happy&&")
    await sender._resp_impl(event, response)
    assert response.completion_text == "你好"
    assert not state.get("meme_manager_image_only_reply")
    state["result"] = MessageEventResult(
        chain=[Plain(response.completion_text)],
        result_content_type=ResultContentType.LLM_RESULT,
    )
    await sender._on_decorating_result_impl(event)
    assert len(state["result"].chain) == 1
    assert isinstance(state["result"].chain[0], Plain)
    assert not state.get("meme_manager_pending_images")


@pytest.mark.asyncio
@pytest.mark.parametrize("chunk_size", [1, 2, 5, 1000])
async def test_webchat_stream_cleans_tags_without_decorating_hook(
    reply_context, monkeypatch, chunk_size
):
    sender, fixture_event, state, _ = reply_context
    sender.emotions_probability = 100
    event = object.__new__(WebChatMessageEvent)
    event.__dict__.update(fixture_event.__dict__)
    event.message_obj = SimpleNamespace(message_id="tag-cleanup")
    event.session = SimpleNamespace(session_id="test")
    event.get_platform_name = lambda: "webchat"
    original_send = event.send = AsyncMock()
    monkeypatch.setattr(AstrMessageEvent, "send_streaming", AsyncMock())
    queue = AsyncMock(return_value=True)
    monkeypatch.setattr(webchat_queue_mgr, "put_back_queue", queue)
    text = "哈喽！晚上好呀。\n&&greeting&&\n&&happy&&\n`&&sad&&`"
    expected = "哈喽！晚上好呀。\n\n\n`&&sad&&`"
    response = LLMResponse(role="assistant", completion_text=text)

    async def source():
        # 平台启动生成器时才会初始化请求。
        state["meme_manager_stream_filtered"] = False
        for offset in range(0, len(text), chunk_size):
            yield MessageChain([Plain(text[offset : offset + chunk_size])])
        await sender._resp_impl(event, response)

    await sender._mark_llm_request_origin_impl(event)
    state["result"] = MessageEventResult(
        result_content_type=ResultContentType.STREAMING_RESULT,
        async_stream=source(),
    )
    # 实际宿主阶段会有意跳过插件的装饰钩子。
    assert [item async for item in ResultDecorateStage().process(event)] == []
    await event.send_streaming(state["result"].async_stream, True)
    payloads = [call.args[1] for call in queue.await_args_list]
    assert "".join(p["data"] for p in payloads if p["type"] == "plain") == expected
    assert payloads[-1]["type"] == "complete"
    assert payloads[-1]["data"] == expected
    assert response.completion_text == expected
    original_send.assert_not_awaited()
    assert state["found_emotions"] is None
    sender._send_meme_image.assert_awaited_once()
    state["result"] = MessageEventResult(
        chain=[Plain(response.completion_text)],
        result_content_type=ResultContentType.STREAMING_FINISH,
    )
    await sender._on_decorating_result_impl(event)
    sender._send_meme_image.assert_awaited_once()


@pytest.mark.asyncio
async def test_nonstream_reply_cleans_known_and_unknown_tags(reply_context):
    sender, event, state, _ = reply_context
    sender.emotions_probability = 100
    response = LLMResponse(
        role="assistant", completion_text="哈喽！\n&&greeting&&\n&&happy&&"
    )
    await sender._resp_impl(event, response)
    assert response.completion_text == "哈喽！"
    state["result"] = MessageEventResult(
        chain=[Plain(response.completion_text)],
        result_content_type=ResultContentType.LLM_RESULT,
    )
    await sender._on_decorating_result_impl(event)
    assert [c.text for c in state["result"].chain if isinstance(c, Plain)] == ["哈喽！"]
    await sender._after_message_sent_impl(event)
    sender._send_meme_image.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("escape", [r"\n", r"\r\n"])
async def test_nonstream_reply_normalizes_newline_before_meme(reply_context, escape):
    sender, event, state, _ = reply_context
    sender.emotions_probability = 100
    response = LLMResponse(
        role="assistant", completion_text=f"前文{escape}&&happy&&后文"
    )
    await sender._resp_impl(event, response)
    assert response.completion_text == "前文\n后文"
    state["result"] = MessageEventResult(
        chain=[Plain(response.completion_text)],
        result_content_type=ResultContentType.LLM_RESULT,
    )
    await sender._on_decorating_result_impl(event)
    assert [part.text for part in state["result"].chain if isinstance(part, Plain)] == [
        "前文\n后文"
    ]
    await sender._after_message_sent_impl(event)
    sender._send_meme_image.assert_awaited_once()


@pytest.mark.asyncio
async def test_stream_uses_pack_and_semantics_initialized_inside_source(reply_context):
    sender, event, state, _ = reply_context
    sender._semantic_mode_active = lambda event: bool(state.get("semantic"))

    async def source():
        state["semantic"] = True
        yield MessageChain([Plain("你好 meme:0123456789ab")])

    output = [chunk async for chunk in sender._filter_meme_stream(event, source())]
    assert "".join(c.get_plain_text() for c in output) == "你好 "


@pytest.mark.asyncio
async def test_stream_wrapper_filters_chunks_once_and_preserves_metadata(reply_context):
    sender, event, state, _ = reply_context
    reasoning = MessageChain([Plain("&&sad&&")], type="reasoning")
    chunks = [
        MessageChain([Plain("你好 &&ha")], use_markdown_=True),
        MessageChain([Plain("ppy&&\n`&&sad&&`")], use_markdown_=True),
    ]
    closed = []

    async def source():
        try:
            yield None
            yield reasoning
            for chunk in chunks:
                yield chunk
        finally:
            closed.append(True)

    state["result"] = MessageEventResult(
        result_content_type=ResultContentType.STREAMING_RESULT,
        async_stream=source(),
    )
    output = []

    async def deliver(generator, use_fallback=False):
        assert use_fallback
        output.extend([chunk async for chunk in generator])

    event.send_streaming = deliver
    await sender._mark_llm_request_origin_impl(event)
    wrapped = event.send_streaming
    await sender._mark_llm_request_origin_impl(event)
    assert event.send_streaming is wrapped
    await event.send_streaming(state["result"].async_stream, use_fallback=True)
    assert output[0] is reasoning
    visible = "".join(
        component.text for chunk in output[1:] for component in chunk.chain
    )
    assert visible == "你好 \n`&&sad&&`"
    assert all(chunk.use_markdown_ for chunk in output[1:])
    assert chunks[0].chain[0].text == "你好 &&ha"
    assert closed == [True]
    sender._send_meme_image.assert_not_awaited()


@pytest.mark.asyncio
async def test_stream_cancellation_closes_original_generator(reply_context):
    sender, event, _, _ = reply_context
    closed = []

    async def source():
        try:
            yield MessageChain([Plain("正在回复")])
            yield MessageChain([Plain("&&happy&&")])
        finally:
            closed.append(True)

    wrapped = sender._filter_meme_stream(event, source())
    first = await anext(wrapped)
    assert first.chain[0].text == "正在回复"
    await wrapped.aclose()
    assert closed == [True]


@pytest.mark.asyncio
async def test_stream_final_response_selects_images_without_replacement_message(
    reply_context,
):
    sender, event, state, _ = reply_context
    sender.emotions_probability = 100
    event.get_platform_name = lambda: "webchat"
    original_send = event.send = AsyncMock()
    response = LLMResponse(role="assistant", completion_text="&&happy&&&&sad&&")

    async def source():
        for delta in ("&&ha", "ppy&&&", "&sad&&"):
            yield MessageChain([Plain(delta)])
        await sender._resp_impl(event, response)

    state["result"] = MessageEventResult(
        result_content_type=ResultContentType.STREAMING_RESULT,
        async_stream=source(),
    )

    async def deliver(generator, use_fallback=False):
        assert [chunk async for chunk in generator] == []

    event.send_streaming = deliver
    await sender._mark_llm_request_origin_impl(event)
    await event.send_streaming(state["result"].async_stream)
    assert state["found_emotions"] is None
    assert sender._send_meme_image.await_count == 2
    original_send.assert_not_awaited()
    state["result"] = MessageEventResult(
        chain=response.result_chain.chain,
        result_content_type=ResultContentType.STREAMING_FINISH,
    )
    await sender._on_decorating_result_impl(event)
    assert sender._send_meme_image.await_count == 2


@pytest.mark.asyncio
async def test_stream_error_propagates_and_closes_source(reply_context):
    sender, event, _, _ = reply_context
    closed = []

    async def source():
        try:
            yield MessageChain([Plain("正常文本")])
            raise ValueError("source failure")
        finally:
            closed.append(True)

    with pytest.raises(ValueError, match="source failure"):
        async for _ in sender._filter_meme_stream(event, source()):
            pass
    assert closed == [True]


@pytest.mark.asyncio
async def test_adjacent_plain_components_share_literal_context(reply_context):
    sender, event, state, _ = reply_context
    original = [Plain("```\n"), Plain("&&happy&&\n"), Plain("```")]
    state["result"] = MessageEventResult(
        chain=original, result_content_type=ResultContentType.LLM_RESULT
    )
    await sender._on_decorating_result_impl(event)
    assert state["result"].chain[0].text == "```\n&&happy&&\n```"
    assert original[0].text == "```\n"
    sender._send_meme_image.assert_not_awaited()


@pytest.mark.asyncio
async def test_compatibility_interface_parses_split_plain_markers(reply_context):
    sender, event, _, _ = reply_context
    sender._build_emotion_images_for_event = AsyncMock(return_value=([], []))
    original = [Plain("你好 &&ha"), Plain("ppy&&")]
    prepared = await sender.compat_prepare_message(event, MessageChain(original))
    assert prepared["emotions"] == ["happy"]
    assert prepared["cleaned_chain"].chain[0].text == "你好"
    assert original[0].text == "你好 &&ha"


@pytest.mark.asyncio
@pytest.mark.parametrize("tag", ["missing", "samplejoy", "samplecomfort"])
async def test_invalid_marker_does_not_create_an_image_reply(reply_context, tag):
    sender, event, state, _ = reply_context
    response = LLMResponse(role="assistant", completion_text=f"&&{tag}&&")
    await sender._resp_impl(event, response)
    assert response.completion_text == ""
    assert not response.result_chain
    assert not state.get("meme_manager_image_only_reply")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("text", "enabled", "repeated", "expected", "remaining"),
    [
        ("happy", False, False, [], "happy"),
        ("happy", True, False, ["happy"], ""),
        ("sad\nhappy", True, False, ["sad", "happy"], ""),
        ("I am happy today.", True, True, [], "I am happy today."),
        ("你好happy", True, True, [], "你好happy"),
        ("`happy`", True, True, [], "`happy`"),
        ("    happy", True, True, [], "happy"),
        ("```\nhappy\n```", True, True, [], "```\nhappy\n```"),
        ("https://example.com/happy", True, True, [], "https://example.com/happy"),
        (
            "<thinking>\nhappy\n</thinking>",
            True,
            True,
            [],
            "<thinking>\nhappy\n</thinking>",
        ),
        ("happyhappy", False, True, ["happy"], ""),
        ("happyhappy", False, False, [], "happyhappy"),
        ("xhappyhappyx", True, True, [], "xhappyhappyx"),
        ("`happyhappy`\nhappyhappy", False, True, ["happy"], "`happyhappy`"),
        ("samplejoy", True, True, [], "samplejoy"),
    ],
)
async def test_category_fallback_preserves_normal_and_protected_text(
    reply_context, text, enabled, repeated, expected, remaining
):
    sender, event, state, _ = reply_context
    sender.config["generation"]["matching"]["enable_loose_matching"] = enabled
    sender.config["generation"]["markup"]["enable_repeated_detection"] = repeated
    response = LLMResponse(role="assistant", completion_text=text)
    await sender._resp_impl(event, response)
    assert state["found_emotions"] == expected
    assert response.completion_text == remaining


@pytest.mark.asyncio
async def test_category_fallback_uses_request_pack_instead_of_global_mapping(
    reply_context,
):
    sender, event, state, _ = reply_context
    sender.config["generation"]["matching"]["enable_loose_matching"] = True
    sender._resolve_runtime_pack_context = lambda **kwargs: {
        "category_mapping": {"自定义": "custom category"}
    }
    response = LLMResponse(role="assistant", completion_text="happy\n自定义")
    await sender._resp_impl(event, response)
    assert state["found_emotions"] == ["自定义"]
    assert response.completion_text == "happy"


@pytest.mark.asyncio
@pytest.mark.parametrize("filter_all", [False, True])
@pytest.mark.parametrize("candidate_valid", [False, True])
@pytest.mark.parametrize("body", ["", "正文\n\n"])
@pytest.mark.parametrize("chunk_size", [1, 7, 1000])
async def test_unterminated_semantic_reply_cleans_marker_and_validates_candidate(
    reply_context, monkeypatch, filter_all, candidate_valid, body, chunk_size
):
    sender, event, state, root = reply_context
    sender.filter_all_tags = filter_all
    sender.emotions_probability = 100
    sender._semantic_mode_active = lambda event: True
    identifier = "meme:addb64526374"
    validated = []

    def validate(event, value, pack):
        validated.append(value)
        return root / "happy" / "meme.png" if candidate_valid else None

    mock_semantic_validation(monkeypatch, validate)
    text = f"{body}&&{identifier}"

    async def source():
        for index in range(0, len(text), chunk_size):
            yield MessageChain([Plain(text[index : index + chunk_size])])

    visible = "".join(
        [
            component.text
            async for chunk in sender._filter_meme_stream(event, source())
            for component in chunk.chain
            if isinstance(component, Plain)
        ]
    )
    assert visible == body
    response = LLMResponse(role="assistant", completion_text=text)
    await sender._resp_semantic_impl(event, response, text)
    assert response.completion_text == body.strip()
    assert validated == [identifier]
    assert state["meme_manager_semantic_selected_ids"] == (
        [identifier] if candidate_valid else []
    )
    assert bool(state.get("meme_manager_image_only_reply")) == (
        candidate_valid and not body
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("streaming", [False, True])
async def test_semantic_image_only_reply_keeps_multiple_selections(
    reply_context, monkeypatch, streaming
):
    sender, event, state, root = reply_context
    sender.emotions_probability = 100
    sender._semantic_mode_active = lambda event: True
    paths = {
        f"meme:{index:012x}": root / tag / "meme.png"
        for index, tag in enumerate(("happy", "sad", "angry"), 1)
    }
    mock_semantic_validation(monkeypatch, lambda event, value, pack: paths.get(value))
    text = "\n".join(f"&&{value}&&" for value in paths)
    response = LLMResponse(role="assistant", completion_text=text)
    await sender._resp_semantic_impl(event, response, text)
    assert response.completion_text == ""
    assert response.result_chain
    state["result"] = MessageEventResult(
        chain=response.result_chain.chain,
        result_content_type=ResultContentType.STREAMING_FINISH
        if streaming
        else ResultContentType.LLM_RESULT,
    )
    await sender._on_decorating_result_impl(event)
    if streaming:
        assert sender._send_meme_image.await_count == 3
    else:
        assert len(state["result"].chain) == 3
        assert all(isinstance(component, Image) for component in state["result"].chain)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "text", ["这次用文字说明。", "这次用文字说明。\n&&meme:ffffffffffff&&"]
)
async def test_semantic_abstention_does_not_send_first_candidate(
    reply_context, monkeypatch, text
):
    sender, event, state, root = reply_context
    sender._semantic_mode_active = lambda event: True
    state["meme_manager_semantic_mode"] = "tool"
    state["meme_manager_semantic_default_id"] = "meme:000000000001"
    mock_semantic_validation(
        monkeypatch,
        lambda event, value, pack: (
            root / "happy" / "meme.png" if value == "meme:000000000001" else None
        ),
    )
    response = LLMResponse(role="assistant", completion_text=text)
    await sender._resp_semantic_impl(event, response, text)
    assert state["meme_manager_semantic_selected_ids"] == []
    assert response.completion_text == "这次用文字说明。"
    state["result"] = MessageEventResult(
        chain=[Plain(response.completion_text)],
        result_content_type=ResultContentType.LLM_RESULT,
    )
    await sender._on_decorating_result_impl(event)
    assert len(state["result"].chain) == 1
    assert isinstance(state["result"].chain[0], Plain)
    assert not state.get("meme_manager_pending_images")


@pytest.mark.asyncio
async def test_semantic_search_exposes_candidates_without_preselecting(
    reply_context, monkeypatch
):
    import json

    sender, event, state, root = reply_context
    sender._semantic_mode_active = lambda event, **kwargs: True
    sender._resolve_runtime_pack_context = lambda **kwargs: {
        "pack_id": "pack",
        "pack_ids": ["pack"],
        "pack_dir": root,
    }
    sender._resolve_embedding_provider = lambda pack: object()
    sender.semantic_top_k = 3
    sender.semantic_min_score = 0
    state["meme_manager_semantic_mode"] = "tool"
    state["meme_manager_semantic_verified_pack_ids"] = "pack"
    candidate = {"id": "meme:000000000001", "caption": "安慰对方"}
    search = AsyncMock(return_value={"ok": True, "candidates": [candidate]})
    monkeypatch.setattr(plugin_main, "search_memes_multi_pack", search)
    monkeypatch.setattr(
        plugin_main, "candidate_records_multi_pack", lambda contexts, items: items
    )
    first = json.loads(await sender.search_memes_tool(event, "安慰对方"))
    assert first["candidates"] == [candidate]
    assert state["meme_manager_semantic_candidates"][candidate["id"]] == candidate
    assert not state.get("meme_manager_semantic_selected_ids")
    assert not state.get("meme_manager_semantic_default_id")
    second = json.loads(await sender.search_memes_tool(event, "换一个关键词"))
    assert second["ok"] is False
    search.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "limit,expected", [(-10, 3), (-1, 3), (0, 0), (1, 1), (2, 2), (5, 3)]
)
@pytest.mark.parametrize("streaming", [False, True])
@pytest.mark.parametrize("mixed", [False, True])
@pytest.mark.parametrize("semantic", [False, True])
@pytest.mark.parametrize("text", ["", "Hello"])
async def test_reply_meme_limit_preserves_text_and_selection_order(
    reply_context, monkeypatch, limit, expected, streaming, mixed, semantic, text
):
    sender, event, state, root = reply_context
    sender.max_memes_per_message = limit
    sender.emotions_probability = 100
    sender.enable_mixed_message = mixed
    tags = ["happy", "sad", "angry"]
    if semantic:
        sender._semantic_mode_active = lambda event: True
        paths = {
            f"meme:{index:012x}": root / tag / "meme.png"
            for index, tag in enumerate(tags, 1)
        }
        mock_semantic_validation(
            monkeypatch,
            lambda event, value, pack: paths.get(value),
        )
        markers = " ".join(f"&&{value}&&" for value in paths)
    else:
        markers = " ".join(f"&&{tag}&&" for tag in tags)
    response = LLMResponse(role="assistant", completion_text=f"{text} {markers}")
    if semantic:
        await sender._resp_semantic_impl(event, response, response.completion_text)
    else:
        await sender._resp_impl(event, response)
    assert response.completion_text == text
    state["result"] = MessageEventResult(
        chain=[Plain(text)],
        result_content_type=ResultContentType.STREAMING_FINISH
        if streaming
        else ResultContentType.LLM_RESULT,
    )
    await sender._on_decorating_result_impl(event)
    await sender._after_message_sent_impl(event)
    images = [part for part in state["result"].chain if isinstance(part, Image)]
    images.extend(call.args[1] for call in sender._send_meme_image.await_args_list)
    assert len(images) == expected
    assert [
        Path(image.file.removeprefix("file:///")).parent.name for image in images
    ] == tags[:expected]
    assert (
        "".join(part.text for part in state["result"].chain if isinstance(part, Plain))
        == text
    )
    await sender._on_decorating_result_impl(event)
    await sender._after_message_sent_impl(event)
    assert sender._send_meme_image.await_count <= expected


@pytest.mark.asyncio
@pytest.mark.parametrize("limit,expected", [(-2, 3), (0, 0), (1, 1)])
async def test_compat_preparation_respects_meme_limit(reply_context, limit, expected):
    sender, event, _, _ = reply_context
    sender.max_memes_per_message = limit
    sender.emotions_probability = 100
    prepared = await sender.compat_prepare_message(
        event, "Hello &&happy&& &&sad&& &&angry&&"
    )
    assert len(prepared["images"]) == expected
    assert prepared["cleaned_chain"].chain[0].text == "Hello"
