import asyncio
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor
import time
from types import SimpleNamespace

import pytest
from backend.semantic import index
from backend.semantic.models import SemanticImage
from backend.semantic.storage import save_metadata


class SyncEmbeddingProvider:
    provider_config = {"id": "provider-id", "embedding_model": "model-name"}

    @staticmethod
    def get_dim():
        return 2

    def __init__(self):
        self.calls = []

    def get_embedding(self, text):
        self.calls.append(text)
        return [3, 4]


class AsyncEmbeddingProvider(SyncEmbeddingProvider):
    async def get_embedding(self, text):
        self.calls.append(text)
        return [0, 2]

    async def get_embeddings(self, texts):
        return [[1, 0] for _ in texts]


@pytest.mark.parametrize(
    ("value", "expected"),
    [(0, 0), ("12", 12), (" 3 ", 3), (-1, None), (True, None), ("bad", None)],
)
def test_manifest_integer_parser(value, expected):
    assert index._manifest_int(value) == expected


def test_embedding_adapter_reads_metadata_and_readiness():
    provider = SyncEmbeddingProvider()
    adapter = index.EmbeddingAdapter(provider)
    assert adapter.provider_id == "provider-id"
    assert adapter.model_name == "model-name"
    assert adapter.dimension == 2
    assert adapter.ready
    assert adapter.signature == "provider-id:model-name:2"


def test_embedding_adapter_supports_meta_and_model_attributes():
    class Provider:
        model_name = "attribute-model"

        @staticmethod
        def meta():
            return SimpleNamespace(id="meta-id")

        @staticmethod
        def get_dim():
            return 3

        @staticmethod
        def get_embedding(text):
            return [1, 0, 0]

    adapter = index.EmbeddingAdapter(Provider())
    assert adapter.signature == "meta-id:attribute-model:3"


@pytest.mark.asyncio
async def test_embedding_adapter_normalizes_and_caches_queries():
    index._QUERY_VECTOR_CACHE.clear()
    provider = SyncEmbeddingProvider()
    adapter = index.EmbeddingAdapter(provider)
    assert await adapter.embed(" text ") == pytest.approx([0.6, 0.8])
    assert await adapter.embed("text") == pytest.approx([0.6, 0.8])
    assert provider.calls == ["text"]


@pytest.mark.asyncio
async def test_embedding_adapter_supports_async_batch_and_fallback():
    async_provider = AsyncEmbeddingProvider()
    async_adapter = index.EmbeddingAdapter(async_provider)
    assert await async_adapter.embed("text", use_cache=False) == [0, 1]
    assert await async_adapter.embed_many(["a", "b"]) == [[1, 0], [1, 0]]

    sync_provider = SyncEmbeddingProvider()
    sync_adapter = index.EmbeddingAdapter(sync_provider)
    assert await sync_adapter.embed_many(["a", "b"]) == [
        pytest.approx([0.6, 0.8]),
        pytest.approx([0.6, 0.8]),
    ]


@pytest.mark.asyncio
async def test_embedding_adapter_rejects_missing_or_invalid_provider_results():
    with pytest.raises(RuntimeError):
        await index.EmbeddingAdapter(None).embed("text")

    provider = SyncEmbeddingProvider()
    provider.get_embedding = lambda text: [1, 2, 3]
    with pytest.raises(RuntimeError, match="维度不一致"):
        await index.EmbeddingAdapter(provider).embed("text", use_cache=False)

    provider.get_embeddings = lambda texts: "invalid"
    with pytest.raises(RuntimeError, match="格式无效"):
        await index.EmbeddingAdapter(provider).embed_many(["text"])


def test_index_paths_validate_pack_id_and_manifest_loading(tmp_path):
    assert index.index_dir(tmp_path, "pack-id") == (
        tmp_path.resolve() / "semantic_indexes" / "pack-id"
    )
    with pytest.raises(ValueError):
        index.index_dir(tmp_path, "../bad")
    assert index.load_index_manifest(tmp_path, "pack-id") == {}
    manifest_path = index.index_manifest_path(tmp_path, "pack-id")
    manifest_path.parent.mkdir(parents=True)
    manifest_path.write_text('{"item_count": 1}', encoding="utf-8")
    assert index.load_index_manifest(tmp_path, "pack-id") == {"item_count": 1}
    manifest_path.write_text("not-json", encoding="utf-8")
    assert index.load_index_manifest(tmp_path, "pack-id") == {}


def test_index_file_accepts_only_generated_snapshot_names(tmp_path):
    valid = "index-" + "a" * 32 + ".faiss"
    assert index._index_file(tmp_path, "pack-id", {"index_file": valid}).name == valid
    assert (
        index._index_file(tmp_path, "pack-id", {"index_file": "../escape.faiss"}).name
        == "index.faiss"
    )


def test_faiss_index_round_trip_under_unicode_path(tmp_path, monkeypatch):
    faiss = pytest.importorskip("faiss")
    np = pytest.importorskip("numpy")
    monkeypatch.setattr(index, "_FAISS_INDEX_CACHE", index._FAISS_INDEX_CACHE.copy())
    data_dir = tmp_path / "分类"
    pack_id = "pack-id"
    faiss_index = faiss.IndexIDMap2(faiss.IndexFlatIP(2))
    vectors = np.array([[1, 0], [0, 1]], dtype=np.float32)
    faiss_index.add_with_ids(vectors, np.array([10, 20], dtype=np.int64))

    filename = index._write_faiss_index(data_dir, pack_id, faiss_index)
    manifest = {"index_file": filename}
    snapshot = index._index_file(data_dir, pack_id, manifest)
    assert snapshot.read_bytes() == faiss.serialize_index(faiss_index).tobytes()

    index._FAISS_INDEX_CACHE.clear()
    loaded = index._read_faiss_index(data_dir, pack_id, manifest)
    assert loaded is not None
    assert loaded.search(vectors, 1)[1].tolist() == [[10], [20]]


def test_manifest_writer_and_snapshot_cleanup(tmp_path):
    index._write_manifest(tmp_path, "pack-id", {"item_count": 1})
    assert index.load_index_manifest(tmp_path, "pack-id") == {"item_count": 1}
    root = index.index_dir(tmp_path, "pack-id")
    active = "index-" + "0" * 32 + ".faiss"
    (root / active).write_bytes(b"active")
    names = []
    for number in range(4):
        name = f"index-{number + 1:032x}.faiss"
        (root / name).write_bytes(str(number).encode())
        names.append(name)
    index._cleanup_old_index_snapshots(tmp_path, "pack-id", active)
    remaining = {path.name for path in root.glob("index-*.faiss")}
    assert active in remaining
    assert len(remaining) == 3


def build_ready_item():
    image = SemanticImage(
        content_sha256="a" * 64,
        relative_path="memes/happy/meme.png",
        category="happy",
        caption="猫在笑",
        tags=["猫"],
        caption_status="done",
        embedding_status="done",
    )
    image.category_review_status = "auto_match"
    image.category_review_context_hash = image.category_context_hash
    image.text_hash = index.text_hash(image.vector_text)
    return image.to_dict()


def test_index_is_ready_validates_manifest_index_and_metadata(tmp_path, monkeypatch):
    item = build_ready_item()
    digest = "entry-id"
    manifest = {
        "index_format": index.INDEX_FORMAT,
        "metadata_schema_version": index.SCHEMA_VERSION,
        "item_count": 1,
        "embedding_dimension": 2,
        "embedding_provider_id": "provider",
        "embedding_model": "model",
        "items": {digest: {"faiss_id": 1, "text_hash": item["text_hash"]}},
    }
    monkeypatch.setattr(index, "load_index_manifest", lambda *args: manifest)
    monkeypatch.setattr(
        index, "_read_faiss_index", lambda *args: SimpleNamespace(ntotal=1, d=2)
    )
    metadata = {"images": {digest: item}}
    assert index.index_is_ready(
        tmp_path,
        "pack-id",
        metadata,
        embedding_provider_id="provider",
        embedding_model="model",
        embedding_dimension=2,
    )
    assert not index.index_is_ready(
        tmp_path, "pack-id", metadata, embedding_provider_id="other"
    )
    manifest["item_count"] = 0
    assert not index.index_is_ready(tmp_path, "pack-id", metadata)


def test_reconstruct_reusable_vectors_matches_digest_or_text_hash():
    class Vector:
        def __init__(self, values):
            self.values = values

        def tolist(self):
            return self.values

    class OldIndex:
        @staticmethod
        def reconstruct(faiss_id):
            return Vector([3, 4])

    manifest = {
        "index_format": index.INDEX_FORMAT,
        "metadata_schema_version": index.SCHEMA_VERSION,
        "items": {
            "old": {"faiss_id": 1, "text_hash": "same"},
        },
    }
    vectors = index._reconstruct_reusable_vectors(
        OldIndex(), manifest, [("new", {"text_hash": "same"})]
    )
    assert vectors["new"] == pytest.approx([0.6, 0.8])
    assert index._reconstruct_reusable_vectors(None, manifest, []) == {}


def test_single_thread_faiss_sets_and_restores_threads_across_edge_cases():
    state = {"threads": 16, "set_calls": []}

    class FakeFaiss:
        @staticmethod
        def omp_get_max_threads():
            return state["threads"]

        @staticmethod
        def omp_set_num_threads(value):
            state["set_calls"].append(value)
            state["threads"] = value

    with index._single_thread_faiss(FakeFaiss):
        assert state["threads"] == 1
        with index._single_thread_faiss(FakeFaiss):
            assert state["threads"] == 1
        assert state["threads"] == 1
    assert state["threads"] == 16
    assert state["set_calls"] == [1, 16]

    state["set_calls"].clear()
    with pytest.raises(RuntimeError, match="boom"):
        with index._single_thread_faiss(FakeFaiss):
            assert state["threads"] == 1
            raise RuntimeError("boom")
    assert state["threads"] == 16
    assert state["set_calls"] == [1, 16]

    state["threads"] = 1
    state["set_calls"].clear()
    with index._single_thread_faiss(FakeFaiss):
        assert state["threads"] == 1
    assert state["set_calls"] == []

    # 缺少 OpenMP 控制符号或模块为 None 时应安全降级。
    with index._single_thread_faiss(None):
        pass
    with index._single_thread_faiss(SimpleNamespace()):
        pass


def test_single_thread_faiss_serializes_concurrent_calls_without_clobbering_threads():
    state = {"threads": 16}
    observed_inside = []

    class SharedGlobalOmpFaiss:
        @staticmethod
        def omp_get_max_threads():
            return state["threads"]

        @staticmethod
        def omp_set_num_threads(value):
            state["threads"] = value

    def worker(_):
        with index._single_thread_faiss(SharedGlobalOmpFaiss):
            observed_inside.append(state["threads"])
            time.sleep(0.01)
            observed_inside.append(state["threads"])

    with ThreadPoolExecutor(max_workers=6) as executor:
        list(executor.map(worker, range(12)))

    assert observed_inside
    assert set(observed_inside) == {1}
    assert state["threads"] == 16


@pytest.mark.asyncio
async def test_build_and_search_index_enforce_single_thread_faiss(
    tmp_path, monkeypatch
):
    real_faiss = pytest.importorskip("faiss")
    np = pytest.importorskip("numpy")
    monkeypatch.setattr(index, "_FAISS_INDEX_CACHE", OrderedDict())
    monkeypatch.setattr(index, "_QUERY_VECTOR_CACHE", index._QUERY_VECTOR_CACHE.copy())
    index._QUERY_VECTOR_CACHE.clear()

    recorded_threads: list[tuple[str, int]] = []
    initial_threads = real_faiss.omp_get_max_threads()
    if initial_threads <= 1:
        real_faiss.omp_set_num_threads(4)
        baseline_threads = real_faiss.omp_get_max_threads()
    else:
        baseline_threads = initial_threads

    class TrackedIndex:
        def __init__(self, inner):
            self._inner = inner

        def add_with_ids(self, matrix, ids):
            recorded_threads.append(("add_with_ids", real_faiss.omp_get_max_threads()))
            return self._inner.add_with_ids(matrix, ids)

        def search(self, query_vector, k):
            recorded_threads.append(("search", real_faiss.omp_get_max_threads()))
            return self._inner.search(query_vector, k)

        def reconstruct(self, faiss_id):
            recorded_threads.append(("reconstruct", real_faiss.omp_get_max_threads()))
            return self._inner.reconstruct(faiss_id)

        def __getattr__(self, name):
            return getattr(self._inner, name)

    class SpyFaiss:
        omp_get_max_threads = staticmethod(real_faiss.omp_get_max_threads)
        omp_set_num_threads = staticmethod(real_faiss.omp_set_num_threads)
        PyCallbackIOReader = real_faiss.PyCallbackIOReader
        PyCallbackIOWriter = real_faiss.PyCallbackIOWriter
        IndexFlatIP = real_faiss.IndexFlatIP

        @staticmethod
        def IndexIDMap2(base):
            return TrackedIndex(real_faiss.IndexIDMap2(base))

        @staticmethod
        def normalize_L2(matrix):
            recorded_threads.append(("normalize_L2", real_faiss.omp_get_max_threads()))
            return real_faiss.normalize_L2(matrix)

        @staticmethod
        def write_index(idx, writer):
            recorded_threads.append(("write_index", real_faiss.omp_get_max_threads()))
            raw = idx._inner if isinstance(idx, TrackedIndex) else idx
            return real_faiss.write_index(raw, writer)

        @staticmethod
        def read_index(reader):
            recorded_threads.append(("read_index", real_faiss.omp_get_max_threads()))
            return TrackedIndex(real_faiss.read_index(reader))

    monkeypatch.setattr(index, "_import_faiss_modules", lambda: (SpyFaiss, np))

    pack_dir = tmp_path / "pack"
    data_dir = tmp_path / "data"
    image_path = pack_dir / "memes" / "happy" / "meme.png"
    image_path.parent.mkdir(parents=True, exist_ok=True)
    image_path.write_bytes(b"fake-png-content")
    sha = index.file_sha256(image_path)
    image = SemanticImage(
        content_sha256=sha,
        relative_path="memes/happy/meme.png",
        category="happy",
        caption="开心的猫",
        tags=["猫", "开心"],
        caption_status="done",
        embedding_status="pending",
    )
    image.category_review_status = "auto_match"
    image.category_review_context_hash = image.category_context_hash
    metadata = {"images": {sha: image.to_dict()}}
    save_metadata(pack_dir, metadata)

    adapter = index.EmbeddingAdapter(SyncEmbeddingProvider())
    try:
        await index.build_index(pack_dir, data_dir, "pack-id", adapter)
        # 清空缓存触发真实 read_index + reconstruct + 并发 search_index。
        index._FAISS_INDEX_CACHE.clear()
        await index.build_index(pack_dir, data_dir, "pack-id", adapter)
        index._FAISS_INDEX_CACHE.clear()
        loaded_metadata = index.load_metadata(pack_dir)
        results = await asyncio.gather(
            *(
                index.search_index(
                    data_dir,
                    "pack-id",
                    "开心",
                    adapter,
                    loaded_metadata,
                    top_k=3,
                    min_score=0.0,
                    pack_dir=pack_dir,
                )
                for _ in range(4)
            )
        )
        assert all(
            len(batch) == 1
            and batch[0]["entry_id"] == image.entry_id
            and batch[0]["content_sha256"] == sha
            for batch in results
        )
        ops = {op for op, _ in recorded_threads}
        assert {
            "normalize_L2",
            "add_with_ids",
            "write_index",
            "read_index",
            "reconstruct",
            "search",
        } <= ops
        assert all(threads == 1 for _, threads in recorded_threads), recorded_threads
        assert real_faiss.omp_get_max_threads() == baseline_threads
    finally:
        real_faiss.omp_set_num_threads(initial_threads)
