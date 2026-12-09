"""使用 AstrBot 核心 EmbeddingProvider 和真实 FAISS 的本地语义索引。"""

from __future__ import annotations

import asyncio
import contextlib
import json
import math
import os
import re
import tempfile
import threading
import uuid
from collections import OrderedDict
from pathlib import Path
from typing import Any

from ..host_compat import get_provider_id, get_provider_model_name
from ..packs.protocol import validate_pack_id
from .models import (
    REVIEW_CATEGORY,
    SCHEMA_VERSION,
    SemanticImage,
    build_id_map,
    normalize_vector,
    semantic_caption_is_complete,
    text_hash,
    utc_now,
)
from .storage import (
    file_sha256,
    load_metadata,
    refresh_metadata_inventory_snapshot,
    safe_relative_path,
    save_metadata,
)

INDEX_FORMAT = "faiss-indexflatip-v1"
QUERY_CACHE_SIZE = 128
INDEX_CACHE_SIZE = 16
_QUERY_VECTOR_CACHE: OrderedDict[tuple[str, str], tuple[float, ...]] = OrderedDict()
_FAISS_INDEX_CACHE: OrderedDict[str, tuple[tuple[int, int], Any]] = OrderedDict()
_FAISS_INDEX_CACHE_LOCK = threading.RLock()
_FAISS_OMP_LOCK = threading.RLock()


async def _run_blocking(function: Any, *args: Any, **kwargs: Any) -> Any:
    """运行同步工作，并在取消前等待工作线程安全收尾。

    Args:
        function: 要在工作线程中执行的同步可调用对象。
        *args: 传递给可调用对象的位置参数。
        **kwargs: 传递给可调用对象的关键字参数。

    Returns:
        同步可调用对象的返回值。

    Raises:
        asyncio.CancelledError: 调用协程被取消且工作线程已经收尾。
    """
    worker = asyncio.create_task(asyncio.to_thread(function, *args, **kwargs))
    try:
        return await asyncio.shield(worker)
    except asyncio.CancelledError:
        try:
            await asyncio.shield(worker)
        except Exception:
            pass
        raise


def _manifest_int(value: Any) -> int | None:
    """从不可信的索引清单字段中解析非负整数。

    Args:
        value: 原始 JSON 字段值。

    Returns:
        解析后的整数；字段无效时返回 ``None``。
    """
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        parsed = value
    elif isinstance(value, str) and value.strip().isdigit():
        parsed = int(value.strip())
    else:
        return None
    return parsed if parsed >= 0 else None


def _import_faiss_modules():
    try:
        import faiss
        import numpy as np
    except ModuleNotFoundError as exc:
        raise RuntimeError("AstrBot 当前环境缺少 faiss-cpu，无法建立语义索引") from exc
    return faiss, np


@contextlib.contextmanager
def _single_thread_faiss(faiss_module: Any):
    """在当前调用期间临时将 FAISS OpenMP 线程数限制为 1。

    避免在多 worker 线程池中触发 Linux ``libgomp`` 为每个工作线程永久创建
    OpenMP 线程池而泄漏线程与内存；通过可重入锁序列化临界区，防止在
    ``omp_set_num_threads`` 为进程级状态的平台上并发调用互相覆盖，并在退出时
    恢复原设置，不影响同进程其他插件的多核计算。

    Args:
        faiss_module: 已导入的 ``faiss`` 模块或测试替身。
    """
    get_max = getattr(faiss_module, "omp_get_max_threads", None)
    set_num = getattr(faiss_module, "omp_set_num_threads", None)
    if not callable(set_num):
        yield
        return

    with _FAISS_OMP_LOCK:
        previous: int | None = None
        if callable(get_max):
            try:
                value = int(get_max())
                if value > 0:
                    previous = value
            except Exception:
                previous = None
        if previous == 1:
            yield
            return
        changed = False
        try:
            set_num(1)
            changed = True
        except Exception:
            changed = False
        try:
            yield
        finally:
            if changed and previous is not None:
                try:
                    set_num(previous)
                except Exception:
                    pass


def faiss_is_available() -> bool:
    try:
        _import_faiss_modules()
        return True
    except RuntimeError:
        return False


class EmbeddingAdapter:
    """为 AstrBot 核心 EmbeddingProvider 提供统一调用和小型查询缓存。"""

    def __init__(self, provider: Any, provider_id: str = ""):
        self.provider = provider
        self.provider_id = provider_id or self._read_provider_id(provider)
        self.model_name = self._read_model_name(provider)

    @staticmethod
    def _read_provider_id(provider: Any) -> str:
        return get_provider_id(provider)

    @staticmethod
    def _read_model_name(provider: Any) -> str:
        return get_provider_model_name(
            provider,
            config_keys=("embedding_model", "model", "model_name"),
            prefer_get_model=True,
        )

    @property
    def dimension(self) -> int:
        method = getattr(self.provider, "get_dim", None)
        if not callable(method):
            return 0
        try:
            return int(method() or 0)
        except Exception:
            return 0

    @property
    def ready(self) -> bool:
        return bool(
            self.provider is not None
            and self.provider_id
            and self.dimension > 0
            and callable(getattr(self.provider, "get_embedding", None))
        )

    @property
    def signature(self) -> str:
        return f"{self.provider_id}:{self.model_name}:{self.dimension}"

    async def embed(self, text: str, *, use_cache: bool = True) -> list[float]:
        if not self.ready:
            raise RuntimeError("未配置 AstrBot 核心向量模型")
        normalized_text = str(text or "").strip()
        cache_key = (self.signature, normalized_text)
        if use_cache and cache_key in _QUERY_VECTOR_CACHE:
            vector = _QUERY_VECTOR_CACHE.pop(cache_key)
            _QUERY_VECTOR_CACHE[cache_key] = vector
            return list(vector)

        result = self.provider.get_embedding(normalized_text)
        if hasattr(result, "__await__"):
            result = await result
        vector = normalize_vector(result)
        if len(vector) != self.dimension:
            raise RuntimeError(
                f"向量模型返回维度不一致：期望 {self.dimension}，实际 {len(vector)}"
            )
        if use_cache:
            _QUERY_VECTOR_CACHE[cache_key] = tuple(vector)
            while len(_QUERY_VECTOR_CACHE) > QUERY_CACHE_SIZE:
                _QUERY_VECTOR_CACHE.popitem(last=False)
        return vector

    async def embed_many(self, texts: list[str]) -> list[list[float]]:
        if not self.ready:
            raise RuntimeError("未配置 AstrBot 核心向量模型")
        method = getattr(self.provider, "get_embeddings", None)
        if callable(method):
            result = method(texts)
            if hasattr(result, "__await__"):
                result = await result
            if not isinstance(result, (list, tuple)):
                tolist = getattr(result, "tolist", None)
                if callable(tolist):
                    converted = tolist()
                    if isinstance(converted, list):
                        result = converted
                    else:
                        raise RuntimeError("向量模型返回格式无效")
                else:
                    raise RuntimeError("向量模型返回格式无效")
            vectors = [normalize_vector(item) for item in result]
            if any(len(vector) != self.dimension for vector in vectors):
                raise RuntimeError("向量模型返回维度不一致")
            return vectors
        return [await self.embed(text, use_cache=False) for text in texts]


def index_dir(plugin_data_dir: Path | str, pack_id: str) -> Path:
    value = validate_pack_id(pack_id)
    return Path(plugin_data_dir).resolve() / "semantic_indexes" / value


def index_manifest_path(plugin_data_dir: Path | str, pack_id: str) -> Path:
    return index_dir(plugin_data_dir, pack_id) / "index_manifest.json"


def _index_file(
    plugin_data_dir: Path | str,
    pack_id: str,
    manifest: dict[str, Any] | None = None,
) -> Path:
    root = index_dir(plugin_data_dir, pack_id)
    filename = str((manifest or {}).get("index_file") or "").strip()
    if (
        filename
        and Path(filename).name == filename
        and re.fullmatch(r"index-[0-9a-f]{32}\.faiss", filename)
    ):
        return root / filename
    return root / "index.faiss"


def load_index_manifest(plugin_data_dir: Path | str, pack_id: str) -> dict[str, Any]:
    path = index_manifest_path(plugin_data_dir, pack_id)
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, json.JSONDecodeError):
        return {}


def _read_faiss_index(
    plugin_data_dir: Path | str,
    pack_id: str,
    manifest: dict[str, Any] | None = None,
):
    effective_manifest = (
        manifest
        if isinstance(manifest, dict)
        else load_index_manifest(plugin_data_dir, pack_id)
    )
    path = _index_file(plugin_data_dir, pack_id, effective_manifest)
    if not path.is_file():
        return None
    try:
        stat = path.stat()
        cache_key = str(path)
        fingerprint = (stat.st_mtime_ns, stat.st_size)
        with _FAISS_INDEX_CACHE_LOCK:
            cached = _FAISS_INDEX_CACHE.get(cache_key)
            if cached and cached[0] == fingerprint:
                _FAISS_INDEX_CACHE.move_to_end(cache_key)
                return cached[1]
        faiss, _ = _import_faiss_modules()
        # Python handles Unicode paths that FAISS's filename API cannot open on Windows.
        with path.open("rb") as file_obj:
            with _single_thread_faiss(faiss):
                index = faiss.read_index(faiss.PyCallbackIOReader(file_obj.read))
        with _FAISS_INDEX_CACHE_LOCK:
            _FAISS_INDEX_CACHE[cache_key] = (fingerprint, index)
            _FAISS_INDEX_CACHE.move_to_end(cache_key)
            while len(_FAISS_INDEX_CACHE) > INDEX_CACHE_SIZE:
                _FAISS_INDEX_CACHE.popitem(last=False)
        return index
    except Exception:
        return None


def _write_faiss_index(plugin_data_dir: Path | str, pack_id: str, index: Any) -> str:
    faiss, _ = _import_faiss_modules()
    filename = f"index-{uuid.uuid4().hex}.faiss"
    path = index_dir(plugin_data_dir, pack_id) / filename
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temp_name = tempfile.mkstemp(prefix=".index.", suffix=".faiss", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as file_obj:
            with _single_thread_faiss(faiss):
                faiss.write_index(index, faiss.PyCallbackIOWriter(file_obj.write))
            file_obj.flush()
            try:
                os.fsync(file_obj.fileno())
            except OSError:
                pass
        os.replace(temp_name, path)
        stat = path.stat()
        cache_key = str(path)
        with _FAISS_INDEX_CACHE_LOCK:
            _FAISS_INDEX_CACHE[cache_key] = ((stat.st_mtime_ns, stat.st_size), index)
            _FAISS_INDEX_CACHE.move_to_end(cache_key)
            while len(_FAISS_INDEX_CACHE) > INDEX_CACHE_SIZE:
                _FAISS_INDEX_CACHE.popitem(last=False)
        return filename
    finally:
        if os.path.exists(temp_name):
            os.unlink(temp_name)


def _cleanup_old_index_snapshots(
    plugin_data_dir: Path | str, pack_id: str, active_filename: str
) -> None:
    """保留当前和最近两个快照，避免清单切换时删除并发读者仍要打开的文件。"""
    root = index_dir(plugin_data_dir, pack_id)
    try:
        snapshots = sorted(
            (
                path
                for path in root.glob("index-*.faiss")
                if path.is_file() and path.name != active_filename
            ),
            key=lambda path: path.stat().st_mtime_ns,
            reverse=True,
        )
    except OSError:
        return
    for stale in snapshots[2:]:
        try:
            with _FAISS_INDEX_CACHE_LOCK:
                _FAISS_INDEX_CACHE.pop(str(stale), None)
            stale.unlink()
        except OSError:
            continue


def _write_manifest(
    plugin_data_dir: Path | str, pack_id: str, manifest: dict[str, Any]
) -> None:
    path = index_manifest_path(plugin_data_dir, pack_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temp_name = tempfile.mkstemp(
        prefix=".manifest.", suffix=".json", dir=path.parent
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as file_obj:
            json.dump(manifest, file_obj, ensure_ascii=False, indent=2)
            file_obj.flush()
            os.fsync(file_obj.fileno())
        os.replace(temp_name, path)
    finally:
        if os.path.exists(temp_name):
            os.unlink(temp_name)


def index_is_ready(
    plugin_data_dir: Path | str,
    pack_id: str,
    metadata: dict[str, Any] | None = None,
    embedding_provider_id: str | None = None,
    embedding_model: str | None = None,
    embedding_dimension: int | None = None,
    *,
    allow_partial: bool = False,
) -> bool:
    """检查已保存索引是否匹配当前语义记录。

    Args:
        plugin_data_dir: 本地索引所在目录。
        pack_id: 表情包标识符。
        metadata: 当前语义记录。
        embedding_provider_id: 预期的提供方标识符（如有指定）。
        embedding_model: 预期的模型名称（如有指定）。
        embedding_dimension: 预期的向量维度（如有指定）。
        allow_partial: 接受至少有一个未变更且已完成条目的索引。

    Returns:
        索引是否包含所需的匹配条目与提供方签名。
    """
    manifest = load_index_manifest(plugin_data_dir, pack_id)
    if manifest.get("index_format") != INDEX_FORMAT:
        return False
    if str(manifest.get("metadata_schema_version") or "") != SCHEMA_VERSION:
        return False
    item_count = _manifest_int(manifest.get("item_count", 0))
    manifest_dimension = _manifest_int(manifest.get("embedding_dimension", 0))
    if item_count is None or item_count <= 0 or manifest_dimension is None:
        return False
    if embedding_provider_id and str(
        manifest.get("embedding_provider_id") or ""
    ) != str(embedding_provider_id):
        return False
    if embedding_model is not None and str(
        manifest.get("embedding_model") or ""
    ) != str(embedding_model):
        return False
    if embedding_dimension and manifest_dimension != int(embedding_dimension):
        return False

    index = _read_faiss_index(plugin_data_dir, pack_id, manifest)
    if index is None or int(index.ntotal) != item_count:
        return False
    if int(index.d) != manifest_dimension:
        return False

    current = metadata or {}
    images = current.get("images", {})
    manifest_items = manifest.get("items", {})
    if not isinstance(manifest_items, dict) or len(manifest_items) != item_count:
        return False
    if not allow_partial and any(
        not semantic_caption_is_complete(item) or item.get("embedding_status") != "done"
        for item in images.values()
        if isinstance(item, dict) and item.get("category") != REVIEW_CATEGORY
    ):
        return False
    indexable = {
        digest: item
        for digest, item in images.items()
        if isinstance(item, dict)
        and item.get("category") != REVIEW_CATEGORY
        and semantic_caption_is_complete(item)
        and item.get("embedding_status") == "done"
        and item.get("caption")
        and item.get("tags")
        and item.get("text_hash")
    }
    if not indexable or (not allow_partial and len(indexable) != item_count):
        return False
    valid_count = 0
    for digest, item in indexable.items():
        current_hash = text_hash(SemanticImage.from_dict(item).vector_text)
        manifest_item = manifest_items.get(digest)
        matches = (
            str(item.get("text_hash") or "") == current_hash
            and isinstance(manifest_item, dict)
            and str(manifest_item.get("text_hash") or "") == current_hash
        )
        if not matches and not allow_partial:
            return False
        valid_count += int(matches)
    return valid_count > 0


def _reconstruct_reusable_vectors(
    old_index: Any,
    old_manifest: dict[str, Any],
    candidates: list[tuple[str, dict[str, Any]]],
) -> dict[str, list[float]]:
    if old_index is None or old_manifest.get("index_format") != INDEX_FORMAT:
        return {}
    if str(old_manifest.get("metadata_schema_version") or "") != SCHEMA_VERSION:
        return {}
    old_items = old_manifest.get("items", {})
    if not isinstance(old_items, dict):
        return {}
    old_items_by_text_hash: dict[str, dict[str, Any]] = {}
    for old_item in old_items.values():
        if not isinstance(old_item, dict):
            continue
        old_hash = str(old_item.get("text_hash") or "")
        if old_hash and old_hash not in old_items_by_text_hash:
            old_items_by_text_hash[old_hash] = old_item
    vectors: dict[str, list[float]] = {}
    try:
        active_faiss, _ = _import_faiss_modules()
    except RuntimeError:
        active_faiss = None
    with _single_thread_faiss(active_faiss):
        for digest, item in candidates:
            old_item = old_items.get(digest)
            if not isinstance(old_item, dict):
                old_item = old_items_by_text_hash.get(str(item.get("text_hash") or ""))
            if not isinstance(old_item, dict):
                continue
            if str(old_item.get("text_hash") or "") != str(item.get("text_hash") or ""):
                continue
            try:
                vector = old_index.reconstruct(int(old_item["faiss_id"]))
                vectors[digest] = normalize_vector(vector.tolist())
            except Exception:
                continue
    return vectors


async def build_index(
    pack_dir: Path | str,
    plugin_data_dir: Path | str,
    pack_id: str,
    embedding: EmbeddingAdapter,
    *,
    force: bool = False,
    incremental_only: bool = False,
    target_entry_ids: set[str] | None = None,
) -> dict[str, Any]:
    """构建 FAISS 索引，并复用兼容向量。

    Args:
        pack_dir: 表情包图片与语义记录所在目录。
        plugin_data_dir: 包含本地索引的插件运行数据目录。
        pack_id: 表情包标识符。
        embedding: 用于生成缺失向量的提供方适配器。
        force: 重新生成全部向量，不复用已保存索引。
        incremental_only: 拒绝损坏的现有索引，避免通过向量提供方
            重新生成未变更条目的向量。
        target_entry_ids: 仅为这些条目生成向量；若更新需要
            生成其他条目的向量，则拒绝更新。

    Returns:
        已保存的索引清单及生成统计信息。

    Raises:
        RuntimeError: 没有可用的描述，或现有向量无法
            在请求的更新范围内复用。
    """
    if not embedding.ready:
        raise RuntimeError("未配置 AstrBot 核心向量模型")
    faiss, np = await _run_blocking(_import_faiss_modules)
    metadata = await _run_blocking(load_metadata, pack_dir)

    def collect_candidates() -> tuple[list[tuple[str, dict[str, Any]]], list[str]]:
        memes_root = (Path(pack_dir).resolve() / "memes").resolve()
        collected: list[tuple[str, dict[str, Any]]] = []
        stale: list[str] = []
        for digest, value in metadata.get("images", {}).items():
            if not isinstance(value, dict):
                stale.append(digest)
                continue
            source = safe_relative_path(pack_dir, value.get("relative_path", ""))
            if (
                source is None
                or not source.is_relative_to(memes_root)
                or not source.is_file()
            ):
                stale.append(digest)
                continue
            if value.get(
                "category"
            ) == REVIEW_CATEGORY or not semantic_caption_is_complete(value):
                continue
            if not value.get("caption") or not value.get("tags"):
                continue
            current_hash = text_hash(SemanticImage.from_dict(value).vector_text)
            value["text_hash"] = current_hash
            collected.append((str(digest), value))
        return collected, stale

    candidates, stale_keys = await _run_blocking(collect_candidates)
    if not candidates:
        raise RuntimeError("没有已完成的语义描述，无法建立索引")

    old_manifest = await _run_blocking(load_index_manifest, plugin_data_dir, pack_id)
    same_provider = bool(
        old_manifest.get("index_format") == INDEX_FORMAT
        and str(old_manifest.get("metadata_schema_version") or "") == SCHEMA_VERSION
        and old_manifest.get("embedding_provider_id") == embedding.provider_id
        and old_manifest.get("embedding_model", "") == embedding.model_name
        and _manifest_int(old_manifest.get("embedding_dimension", 0))
        == embedding.dimension
    )
    old_index = None
    if same_provider and not force:
        old_index = await _run_blocking(
            _read_faiss_index, plugin_data_dir, pack_id, old_manifest
        )
    if (
        incremental_only
        and (
            old_manifest
            or index_manifest_path(plugin_data_dir, pack_id).exists()
            or any(index_dir(plugin_data_dir, pack_id).glob("index*.faiss"))
        )
        and (
            old_index is None
            or int(old_index.d) != embedding.dimension
            or int(old_index.ntotal) != _manifest_int(old_manifest.get("item_count"))
            or not isinstance(old_manifest.get("items"), dict)
            or len(old_manifest["items"]) != int(old_index.ntotal)
        )
    ):
        raise RuntimeError("现有向量索引无法复用，请使用全量重建")
    vectors = {}
    if old_index is not None:
        vectors = await _run_blocking(
            _reconstruct_reusable_vectors, old_index, old_manifest, candidates
        )

    pending = [(digest, item) for digest, item in candidates if digest not in vectors]
    old_items = old_manifest.get("items", {})
    old_text_hashes = {
        str(item.get("text_hash"))
        for item in (old_items.values() if isinstance(old_items, dict) else ())
        if isinstance(item, dict) and item.get("text_hash")
    }
    if incremental_only and any(
        item.get("text_hash") in old_text_hashes for _, item in pending
    ):
        raise RuntimeError("现有索引中的未变更向量无法读取，请使用全量重建")
    target_ids = {str(value) for value in (target_entry_ids or set()) if str(value)}
    if target_entry_ids is not None:
        candidate_ids = {digest for digest, _ in candidates}
        missing_targets = target_ids - candidate_ids
        if missing_targets:
            raise RuntimeError("当前图片已不在可建立索引的语义记录中，请重新打开")
        unexpected_pending = [
            digest for digest, _ in pending if digest not in target_ids
        ]
        if unexpected_pending:
            raise RuntimeError(
                "现有索引缺少其他图片的可复用向量，无法只更新当前图片；"
                "请先在语义页完成一次整包向量重建"
            )
    if stale_keys:
        images_map = metadata.get("images")
        if isinstance(images_map, dict):
            for stale_key in stale_keys:
                images_map.pop(stale_key, None)
    for _, item in pending:
        item["embedding_status"] = "running"
    for digest, item in candidates:
        if digest in vectors:
            item["embedding_status"] = "done"
            item["error"] = None
    if pending:
        await _run_blocking(save_metadata, pack_dir, metadata)

    if pending:
        try:
            try:
                generated = await embedding.embed_many(
                    [SemanticImage.from_dict(item).vector_text for _, item in pending]
                )
                if len(generated) != len(pending):
                    raise RuntimeError("向量模型返回数量与输入不一致")
                for (digest, item), vector in zip(pending, generated):
                    vectors[digest] = vector
                    item["embedding_status"] = "done"
                    item["error"] = None
                    item["updated_at"] = utc_now()
            except Exception:
                for digest, item in pending:
                    try:
                        vectors[digest] = await embedding.embed(
                            SemanticImage.from_dict(item).vector_text,
                            use_cache=False,
                        )
                        item["embedding_status"] = "done"
                        item["error"] = None
                    except Exception:
                        item["embedding_status"] = "failed"
                        item["error"] = "向量生成失败"
                    item["updated_at"] = utc_now()
        except asyncio.CancelledError:
            for _, item in pending:
                item["embedding_status"] = "pending"
                item["error"] = None
                item["updated_at"] = utc_now()
            metadata["requires_local_index_rebuild"] = True
            await _run_blocking(save_metadata, pack_dir, metadata)
            raise
    failed_pending = [
        digest
        for digest, item in pending
        if digest not in vectors or item.get("embedding_status") != "done"
    ]
    if target_entry_ids is not None and failed_pending:
        metadata["requires_local_index_rebuild"] = True
        await _run_blocking(save_metadata, pack_dir, metadata)
        raise RuntimeError("当前图片向量更新失败，旧索引已保持不变")
    if target_entry_ids is not None:
        changed_targets = []
        for digest, item in candidates:
            if digest not in target_ids:
                continue
            source = safe_relative_path(pack_dir, item.get("relative_path", ""))
            if (
                source is None
                or not source.is_file()
                or file_sha256(source) != str(item.get("content_sha256") or "")
            ):
                item["embedding_status"] = "pending"
                item["error"] = None
                item["updated_at"] = utc_now()
                changed_targets.append(digest)
        if changed_targets:
            metadata["requires_local_index_rebuild"] = True
            await _run_blocking(save_metadata, pack_dir, metadata)
            raise RuntimeError("向量生成期间图片已被删除、移动或替换，旧索引已保持不变")

    def persist_index() -> dict[str, Any]:
        """构建并持久化 FAISS 索引及关联元数据。

        Returns:
            已写入磁盘的索引清单。
        """
        # 发布新索引快照前先校验文件清单；路径枚举失败时
        # 必须保留先前的清单不变。
        refresh_metadata_inventory_snapshot(pack_dir, metadata)
        successful = [
            (digest, item)
            for digest, item in sorted(candidates)
            if digest in vectors and item.get("embedding_status") == "done"
        ]
        if not successful:
            metadata["requires_local_index_rebuild"] = True
            save_metadata(pack_dir, metadata)
            raise RuntimeError("向量生成全部失败，旧索引已保持不变")
        manifest_items: dict[str, dict[str, Any]] = {}
        with _single_thread_faiss(faiss):
            base_index = faiss.IndexFlatIP(embedding.dimension)
            index = faiss.IndexIDMap2(base_index)
            if successful:
                matrix = np.asarray(
                    [vectors[digest] for digest, _ in successful], dtype="float32"
                )
                faiss.normalize_L2(matrix)
                ids = np.arange(1, len(successful) + 1, dtype="int64")
                index.add_with_ids(matrix, ids)
                for faiss_id, (digest, item) in zip(ids.tolist(), successful):
                    manifest_items[digest] = {
                        "faiss_id": faiss_id,
                        "text_hash": str(item.get("text_hash") or ""),
                    }

        index_filename = _write_faiss_index(plugin_data_dir, pack_id, index)
        manifest = {
            "pack_id": pack_id,
            "metadata_schema_version": SCHEMA_VERSION,
            "index_format": INDEX_FORMAT,
            "index_file": index_filename,
            "embedding_provider_id": embedding.provider_id,
            "embedding_model": embedding.model_name,
            "embedding_dimension": embedding.dimension,
            "distance": "cosine",
            "item_count": len(successful),
            "items": manifest_items,
            "built_at": utc_now(),
        }
        _write_manifest(plugin_data_dir, pack_id, manifest)
        metadata["requires_local_index_rebuild"] = bool(failed_pending)
        save_metadata(pack_dir, metadata)
        _cleanup_old_index_snapshots(plugin_data_dir, pack_id, index_filename)
        return manifest

    manifest = await _run_blocking(persist_index)
    return {
        **manifest,
        "requested_embedding_count": len(pending),
        "reused_vector_count": len(vectors) - len(pending) + len(failed_pending),
        "targeted_update": target_entry_ids is not None,
        "target_entry_ids": sorted(target_ids),
    }


async def search_index(
    plugin_data_dir: Path | str,
    pack_id: str,
    query: str,
    embedding: EmbeddingAdapter,
    metadata: dict[str, Any] | None = None,
    *,
    top_k: int = 5,
    min_score: float = 0.25,
    pack_dir: Path | str | None = None,
) -> list[dict[str, Any]]:
    """搜索有效条目；提供表情包目录时检查当前文件。

    Args:
        plugin_data_dir: 本地语义索引所在目录。
        pack_id: 表情包标识符。
        query: 待生成向量并检索的文本。
        embedding: 已配置的向量提供方适配器。
        metadata: 与表情包对应的语义记录。
        top_k: 最多返回的有效结果数量。
        min_score: 最低余弦相似度分数。
        pack_dir: 表情包根目录，用于排除已删除或替换的候选文件。

    Returns:
        按排名排列、语义内容及可选文件仍有效的条目。
    """
    manifest = await _run_blocking(load_index_manifest, plugin_data_dir, pack_id)
    if manifest.get("index_format") != INDEX_FORMAT:
        return []
    manifest_dimension = _manifest_int(manifest.get("embedding_dimension", 0))
    if (
        manifest.get("embedding_provider_id") != embedding.provider_id
        or manifest.get("embedding_model", "") != embedding.model_name
        or manifest_dimension != embedding.dimension
    ):
        return []
    index = await _run_blocking(_read_faiss_index, plugin_data_dir, pack_id, manifest)
    if (
        index is None
        or int(index.ntotal) <= 0
        or int(index.d) != embedding.dimension
        or int(top_k) <= 0
    ):
        return []
    data = metadata or {}
    raw_manifest_items = manifest.get("items", {})
    if not isinstance(raw_manifest_items, dict):
        return []
    query_embedding = await embedding.embed(str(query or ""))

    def rank_candidates() -> list[dict[str, Any]]:
        """在不阻塞事件循环的情况下排序并校验候选。

        Returns:
            有效候选；跳过过时条目时会扩大搜索范围。
        """
        id_to_digest = {}
        for digest, item in raw_manifest_items.items():
            if not isinstance(item, dict):
                continue
            faiss_id = _manifest_int(item.get("faiss_id"))
            if faiss_id is not None:
                id_to_digest[faiss_id] = digest
        faiss, np = _import_faiss_modules()
        query_vector = np.asarray([query_embedding], dtype="float32")
        with _single_thread_faiss(faiss):
            faiss.normalize_L2(query_vector)
        result_limit = min(int(top_k), int(index.ntotal))
        checked_ids = set()
        ranked = []
        while True:
            with _single_thread_faiss(faiss):
                scores, ids = index.search(query_vector, result_limit)
            for score, faiss_id in zip(scores[0].tolist(), ids[0].tolist()):
                score_value = float(score)
                if not math.isfinite(score_value) or int(faiss_id) < 0:
                    continue
                if score_value < float(min_score):
                    break
                if int(faiss_id) in checked_ids:
                    continue
                checked_ids.add(int(faiss_id))
                digest = id_to_digest.get(int(faiss_id))
                item = data.get("images", {}).get(digest) if digest else None
                if (
                    not isinstance(item, dict)
                    or item.get("category") == REVIEW_CATEGORY
                    or not semantic_caption_is_complete(item)
                    or item.get("embedding_status") != "done"
                    or str(raw_manifest_items[digest].get("text_hash") or "")
                    != text_hash(SemanticImage.from_dict(item).vector_text)
                ):
                    continue
                if pack_dir is not None:
                    try:
                        source = safe_relative_path(
                            pack_dir, item.get("relative_path", "")
                        )
                        if (
                            source is None
                            or not source.is_file()
                            or file_sha256(source)
                            != str(item.get("content_sha256") or "")
                        ):
                            continue
                    except OSError:
                        continue
                ranked.append((score_value, digest, item))
                if len(ranked) >= int(top_k):
                    break
            last_score = float(scores[0][-1]) if len(scores[0]) else float("nan")
            if (
                len(ranked) >= int(top_k)
                or result_limit >= int(index.ntotal)
                or (math.isfinite(last_score) and last_score < float(min_score))
            ):
                break
            # 复用查询向量，仅校验新获取的候选。
            result_limit = min(result_limit * 2, int(index.ntotal))
        if not ranked:
            return []
        # 公开 ID 必须在完整元数据集（包含未索引与待审核条目）中保持无歧义。
        all_entry_ids = set(raw_manifest_items)
        if isinstance(data.get("images"), dict):
            all_entry_ids.update(str(key) for key in data["images"])
        id_map = build_id_map(all_entry_ids)
        return [
            {
                "id": id_map[digest],
                "entry_id": digest,
                "content_sha256": str(item.get("content_sha256") or ""),
                "category": str(item.get("category") or ""),
                "category_tag": str(item.get("category_tag") or ""),
                "caption": str(item.get("caption") or ""),
                "tags": item.get("tags") or [],
                "score": score,
            }
            for score, digest, item in ranked
        ]

    return await _run_blocking(rank_candidates)
