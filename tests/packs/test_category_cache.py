import asyncio
import os
import threading
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from astrbot_plugin_meme_manager.backend.packs import images
from astrbot_plugin_meme_manager.backend.packs.images import available_meme_categories
from astrbot_plugin_meme_manager.main import MemeSender

pytestmark = pytest.mark.asyncio


async def test_concurrent_prompts_share_one_off_loop_scan(tmp_path, monkeypatch):
    category = tmp_path / "happy"
    category.mkdir()
    (category / "meme.PNG").touch()
    sender = object.__new__(MemeSender)
    sender.emotion_llm_enabled = sender.semantic_enabled = False
    sender._reply_model_supports_tools = lambda event: False
    sender._remove_meme_tool = lambda req: None
    sender._build_meme_prompt = lambda descriptions: descriptions
    mapping = {"happy": "Joy"}
    sender._resolve_runtime_pack_context = lambda **kwargs: {
        "category_mapping": mapping,
        "memes_dir": tmp_path,
    }
    scans = []
    original = Path.iterdir

    def traced(path):
        if path == category:
            scans.append(threading.get_ident())
        return original(path)

    monkeypatch.setattr(Path, "iterdir", traced)
    requests = [SimpleNamespace(system_prompt="Persona") for _ in range(8)]
    await asyncio.gather(*(sender._apply_request_prompt(req) for req in requests))
    assert all("Joy" in req.system_prompt for req in requests)
    mapping["happy"] = "Delighted"
    await sender._apply_request_prompt(requests[0])
    assert "Delighted" in requests[0].system_prompt
    assert "Joy" not in requests[0].system_prompt
    assert len(scans) == 1
    assert scans[0] != threading.get_ident()


async def test_pack_isolation_ttl_and_root_mtime(tmp_path, monkeypatch):
    now = 500.0
    monkeypatch.setattr(images, "time", SimpleNamespace(monotonic=lambda: now))
    primary, secondary = tmp_path / "a", tmp_path / "b"
    for pack in (primary, secondary):
        (pack / "memes" / "happy").mkdir(parents=True)
    (secondary / "memes" / "happy" / "a.webp").touch()
    single = {"pack_dirs": {"a": primary}}
    multi = {"pack_dirs": {"a": primary, "b": secondary}}
    mapping = {"happy": "Happy", "sad": "Sad"}
    assert await available_meme_categories(multi, mapping) == {"happy"}
    assert not await available_meme_categories(single, mapping)
    root = primary / "memes"
    timestamp = root.stat().st_mtime_ns
    (root / "happy" / "meme.gif").touch()
    os.utime(root, ns=(timestamp, timestamp))
    now += 29
    assert not await available_meme_categories(single, mapping)
    now += 1
    assert await available_meme_categories(single, mapping) == {"happy"}
    (root / "sad").mkdir()
    (root / "sad" / "meme.jpg").touch()
    os.utime(root, ns=(timestamp, timestamp + 2_000_000_000))
    assert await available_meme_categories(single, mapping) == {"happy", "sad"}
    assert await available_meme_categories(single, {"sad": "Sad"}) == {"sad"}


async def test_reload_detaches_in_flight_scan(tmp_path, monkeypatch):
    category = tmp_path / "happy"
    category.mkdir()
    mapping = {"happy": "Happy"}
    context = {"memes_dir": tmp_path, "category_mapping": mapping}
    sender = object.__new__(MemeSender)
    sender._resolve_runtime_pack_context = lambda: context
    sender._apply_persona_prompts = Mock()
    started = threading.Event()
    release = threading.Event()
    old_snapshot = images.category_snapshots(tmp_path, frozenset(mapping))

    def paused_scan():
        started.set()
        release.wait(timeout=5)
        return frozenset()

    monkeypatch.setattr(old_snapshot, "scan", paused_scan)
    first = asyncio.create_task(available_meme_categories(context, mapping))
    try:
        assert await asyncio.to_thread(started.wait, 3)
        (category / "new.png").touch()
        sender._reload_personas()
        assert await available_meme_categories(context, mapping) == {"happy"}
    finally:
        release.set()
        await first
    assert await available_meme_categories(context, mapping) == {"happy"}


async def test_inaccessible_category_does_not_hide_healthy_ones(tmp_path, monkeypatch):
    (tmp_path / "happy").mkdir()
    (tmp_path / "happy" / "meme.png").touch()
    resolve = images.resolve_safe_category_directory

    def resolve_with_loop(root, category):
        if category == "loop":
            raise RuntimeError("Symlink loop")
        return resolve(root, category)

    monkeypatch.setattr(images, "resolve_safe_category_directory", resolve_with_loop)
    available = await available_meme_categories(
        {"memes_dir": tmp_path}, {"happy": "Happy", "loop": "Broken", "../x": "Invalid"}
    )
    assert available == {"happy"}
