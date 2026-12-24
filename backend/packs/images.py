import asyncio
import hashlib
import io
import os
import shutil
import tempfile
import time
import uuid
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path

from PIL import Image as PILImage
from werkzeug.utils import secure_filename

from astrbot.api import logger

from .categories import is_safe_category_name, resolve_safe_category_directory
from .resolver import resolve_pack_context, resolve_pack_paths

IMAGE_EXTENSIONS = (".png", ".jpg", ".jpeg", ".gif", ".webp")
CHAT_UPLOAD_EXTENSIONS = {
    "JPEG": ".jpg",
    "PNG": ".png",
    "GIF": ".gif",
    "WEBP": ".webp",
}


@dataclass
class _CategorySnapshot:
    root: Path
    categories: frozenset[str]
    lock: asyncio.Lock = field(default_factory=asyncio.Lock, init=False)
    mtime_ns: int = field(default=0, init=False)
    expires_at: float = field(default=0, init=False)
    available: frozenset[str] = field(default_factory=frozenset, init=False)

    def scan(self) -> frozenset[str]:
        """Find nonempty categories on a worker without retaining image paths."""
        available = set()
        for name in self.categories:
            try:
                directory = resolve_safe_category_directory(self.root, name)
                if any(
                    image.suffix.lower() in IMAGE_EXTENSIONS and image.is_file()
                    for image in directory.iterdir()
                ):
                    available.add(name)
            except (OSError, RuntimeError, ValueError):
                # Older pathlib versions report symlink loops as RuntimeError.
                continue
        return frozenset(available)


# Clear the snapshots themselves so an in-flight scan cannot repopulate the cache.
category_snapshots = lru_cache(maxsize=64)(_CategorySnapshot)


async def available_meme_categories(context: dict, mapping: dict) -> frozenset[str]:
    """Get categories containing images in at least one bound pack.

    Args:
        context: Resolved pack paths for the current request.
        mapping: Current category descriptions, excluding the review bucket.

    Returns:
        Category names only. Delivery still checks the files independently.
    """
    names = frozenset(mapping)
    if not names:
        return frozenset()
    roots = [
        Path(directory) / "memes" for directory in context.get("pack_dirs", {}).values()
    ] or [Path(context["memes_dir"])]
    available = set()
    for root in roots:
        snapshot = category_snapshots(root, names)
        async with snapshot.lock:
            try:
                mtime_ns = (await asyncio.to_thread(root.stat)).st_mtime_ns
            except OSError:
                snapshot.expires_at = 0
                continue
            # Editing files in existing categories need not change the root mtime.
            if mtime_ns != snapshot.mtime_ns or time.monotonic() >= snapshot.expires_at:
                snapshot.available = await asyncio.to_thread(snapshot.scan)
                snapshot.mtime_ns = mtime_ns
                snapshot.expires_at = time.monotonic() + 30
            available.update(snapshot.available)
    return frozenset(available)


def _get_memes_root(pack_id: str | None = None) -> Path:
    """解析目标资源包的表情目录。

    Args:
        pack_id: 目标资源包 ID；为空时沿用当前默认资源包。

    Returns:
        目标资源包的表情目录绝对路径。
    """
    if pack_id:
        return Path(resolve_pack_paths(pack_id)["memes_dir"]).resolve()
    return Path(resolve_pack_context()["memes_dir"]).resolve()


class DuplicateEmojiError(ValueError):
    """上传的表情已存在于目标分类时抛出。"""

    def __init__(self, existing_filename: str):
        self.existing_filename = existing_filename
        super().__init__(f"同一分类中已存在相同文件：{existing_filename}")


def _is_supported_image(filename: str) -> bool:
    return filename.lower().endswith(IMAGE_EXTENSIONS)


def _get_category_path(category: str, pack_id: str | None = None) -> Path:
    """解析分类目录，并禁止目录穿越。

    Args:
        category: 只能包含单个目录段的分类名称。
        pack_id: 目标资源包 ID；为空时沿用当前默认资源包。

    Returns:
        位于当前表情目录内的分类绝对路径。

    Raises:
        ValueError: 分类名称非法或解析后的路径超出表情目录。
    """
    normalized = str(category or "").strip()
    if not is_safe_category_name(normalized):
        raise ValueError("分类名称非法")

    memes_root = _get_memes_root(pack_id)
    category_path = (memes_root / normalized).resolve()
    try:
        category_path.relative_to(memes_root)
    except ValueError as exc:
        raise ValueError("分类路径超出表情目录") from exc
    return category_path


def _iter_category_image_paths(category_path: Path) -> list[Path]:
    if not category_path.is_dir():
        return []
    return [
        path
        for path in category_path.iterdir()
        if path.is_file() and _is_supported_image(path.name)
    ]


def _calculate_file_hash(content: bytes) -> str:
    return hashlib.sha256(content).hexdigest()


def _find_duplicate_image(category_path: Path, content_hash: str) -> Path | None:
    for existing_path in _iter_category_image_paths(category_path):
        try:
            if _calculate_file_hash(existing_path.read_bytes()) == content_hash:
                return existing_path
        except OSError as exc:
            logger.warning(
                "读取现有文件失败，跳过判重: %s, 错误: %s", existing_path, exc
            )
    return None


def _build_available_file_path(category_path: Path, filename: str) -> Path:
    candidate = category_path / filename
    if not candidate.exists():
        return candidate

    suffix = Path(filename).suffix
    stem = Path(filename).stem
    index = 1
    while True:
        candidate = category_path / f"{stem}_{index}{suffix}"
        if not candidate.exists():
            return candidate
        index += 1


def save_chat_upload_image(
    memes_root: str | Path,
    category: str,
    content: bytes,
) -> dict[str, str]:
    """将聊天上传的原始字节原子保存到指定表情包分类。

    调用方负责路由与分类授权。本方法仅使用
    传入的 ``memes_root``，不会解析全局默认表情包，
    因此运行时选包变化不会改变写入目标。

    Args:
        memes_root: 目标表情包的规范 ``memes`` 目录。
        category: 该表情包已接受的单路径段分类。
        content: 原始图片字节，逐字节保留动画帧。

    Returns:
        包含保存后绝对路径和最终文件名的字典。

    Raises:
        DuplicateEmojiError: 同一分类已存在字节完全相同的图片。
        ValueError: 内容为空、损坏或不受支持，或分类
            不安全、超出表情包目录。
        OSError: 无法原子写入图片。
    """
    if not content:
        raise ValueError("上传图片内容为空")

    # 先校验再创建目录，避免被拒绝的字节留下分类目录。
    try:
        with PILImage.open(io.BytesIO(content)) as image:
            image_format = str(image.format or "").upper()
            image.verify()
        # verify() 会接受部分截断的 JPEG 数据，因此直接从原始字节
        # 解码首帧，不重新编码或改变图片内容。
        with PILImage.open(io.BytesIO(content)) as image:
            image.load()
    except Exception as exc:
        raise ValueError("上传内容不是有效图片") from exc
    extension = CHAT_UPLOAD_EXTENSIONS.get(image_format)
    if not extension:
        raise ValueError(f"不支持的表情图片格式: {image_format or 'unknown'}")

    root = Path(memes_root).resolve()
    category_path = resolve_safe_category_directory(root, category)
    if category_path.is_dir():
        duplicate_path = _find_duplicate_image(
            category_path, _calculate_file_hash(content)
        )
        if duplicate_path is not None:
            raise DuplicateEmojiError(duplicate_path.name)

    # 已配置分类尚无目录属于正常情况；创建后重新解析，
    # 避免期间出现的符号链接使路径超出表情包。
    category_path.mkdir(parents=True, exist_ok=True)
    category_path = category_path.resolve()
    try:
        category_path.relative_to(root)
    except ValueError as exc:
        raise ValueError("分类目录逃逸表情目录") from exc
    if not category_path.is_dir():
        raise OSError("分类目录不可用")

    filename = f"{uuid.uuid4().hex}{extension}"
    temp_path: Path | None = None
    created_target: Path | None = None
    completed = False
    try:
        fd, temp_name = tempfile.mkstemp(
            prefix=f".{filename}.", suffix=".tmp", dir=category_path
        )
        temp_path = Path(temp_name)
        with os.fdopen(fd, "wb") as file_obj:
            file_obj.write(content)
            file_obj.flush()
            os.fsync(file_obj.fileno())

        while True:
            file_path = _build_available_file_path(category_path, filename)
            try:
                # 独占预留最终文件名，然后原子替换预留文件。
                # 绝不覆盖已有文件，即使受控的 UUID 碰撞
                # 生成了相同的文件名。
                reservation_fd = os.open(
                    file_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600
                )
            except FileExistsError:
                filename = f"{uuid.uuid4().hex}{extension}"
                continue
            os.close(reservation_fd)
            created_target = file_path
            break

        os.replace(temp_path, file_path)
        temp_path = None
        if not file_path.is_file() or file_path.stat().st_size != len(content):
            raise OSError("图片保存后校验失败")
        completed = True
        return {"path": str(file_path), "filename": file_path.name}
    except Exception as exc:
        raise OSError(f"保存图片失败: {exc}") from exc
    finally:
        if temp_path is not None:
            temp_path.unlink(missing_ok=True)
        if created_target is not None and not completed:
            created_target.unlink(missing_ok=True)


async def scan_emoji_folder():
    """扫描表情包目录，返回所有分类及其表情文件。"""

    def scan() -> dict[str, list[str]]:
        emoji_data = {}
        memes_root = _get_memes_root()
        memes_root.mkdir(parents=True, exist_ok=True)
        for category in os.listdir(memes_root):
            if category.startswith(".") or not is_safe_category_name(category):
                continue
            category_path = _get_category_path(category)
            if not category_path.is_dir():
                continue
            emoji_data[category] = [
                path.name for path in _iter_category_image_paths(category_path)
            ]
        return emoji_data

    return await asyncio.to_thread(scan)


def get_emoji_by_category(category):
    """获取指定类别下的所有表情包"""
    category_path = _get_category_path(category)
    if not category_path.is_dir():
        return []
    return [path.name for path in _iter_category_image_paths(category_path)]


def add_emoji_to_category(category, image_file, pack_id: str | None = None):
    """
    添加表情包到指定类别

    Args:
        category: 类别名
        image_file: 上传的文件对象
        pack_id: 目标资源包 ID；为空时沿用当前默认资源包

    Returns:
        dict[str, str]: 保存后的文件路径和最终文件名
    """
    if not image_file:
        logger.error("没有接收到文件")
        raise ValueError("没有接收到文件")

    if not image_file.filename:
        logger.error("文件名为空")
        raise ValueError("文件名为空")

    filename = Path(str(image_file.filename).replace("\\", "/")).name
    original_suffix = Path(filename).suffix.lower()
    if original_suffix not in IMAGE_EXTENSIONS:
        raise ValueError("表情文件扩展名非法")

    # 确保类别目录存在
    category_path = _get_category_path(category, pack_id)
    category_path.mkdir(parents=True, exist_ok=True)

    # 保存文件

    # 中文名称可能被 secure_filename 完全移除，因此需要单独保留合法扩展名。
    safe_filename = secure_filename(filename)
    if Path(safe_filename).suffix.lower() != original_suffix:
        safe_stem = secure_filename(Path(filename).stem)
        if not safe_stem:
            name_hash = hashlib.sha256(filename.encode("utf-8")).hexdigest()[:12]
            safe_stem = f"image_{name_hash}"
        safe_filename = f"{safe_stem}{original_suffix}"

    # 如果文件名被修改了，记录日志
    if safe_filename != filename:
        logger.info(f"文件名已从 {filename} 修改为安全的文件名 {safe_filename}")
        filename = safe_filename

    created_path: Path | None = None

    try:
        # 检查目录是否可写
        if not os.access(category_path, os.W_OK):
            logger.error(f"没有权限写入目录: {category_path}")
            raise OSError(f"没有权限写入目录: {category_path}")

        # 检查磁盘空间是否足够
        _, _, free = shutil.disk_usage(category_path)
        # 假设文件不会超过10MB，保险起见检查是否至少有10MB
        if free < 10 * 1024 * 1024:
            logger.error(f"磁盘空间不足: 只有 {free / 1024 / 1024:.2f}MB")
            raise OSError("磁盘空间不足")

        # 直接以二进制方式读取和写入文件，避免FileStorage.save可能存在的问题
        image_file.stream.seek(0)  # 确保从头开始读取
        content = image_file.stream.read()
        if not content:
            logger.error("文件内容为空")
            raise OSError("上传文件内容为空")

        content_hash = _calculate_file_hash(content)
        duplicate_path = _find_duplicate_image(category_path, content_hash)
        if duplicate_path is not None:
            logger.info(
                "跳过重复文件上传: 类别=%s, 上传名=%s, 已存在文件=%s",
                category,
                filename,
                duplicate_path.name,
            )
            raise DuplicateEmojiError(duplicate_path.name)

        file_path = _build_available_file_path(category_path, filename)

        # 记录日志，包括绝对路径
        logger.info(f"准备保存文件到: {file_path.absolute()}")

        # 以二进制写入模式保存文件，仅记录本次真正新建的文件路径
        created_path = file_path
        with open(file_path, "wb") as f:
            f.write(content)

        # 验证文件是否成功保存
        if not file_path.exists():
            logger.error(f"文件保存失败，{file_path} 不存在")
            raise OSError(f"文件保存失败，{file_path} 不存在")

        file_size = file_path.stat().st_size
        if file_size == 0:
            logger.error(f"文件保存失败，{file_path} 大小为0")
            raise OSError(f"文件保存失败，{file_path} 大小为0")

        logger.info(f"文件成功保存到 {file_path}, 大小: {file_size} 字节")
        return {"path": str(file_path), "filename": file_path.name}

    except Exception as e:
        if isinstance(e, DuplicateEmojiError):
            raise
        logger.error(f"保存文件时出错: {str(e)}", exc_info=True)
        # 仅删除本次新建的部分上传文件，避免误删同名已有表情
        if created_path is not None and created_path.exists():
            try:
                created_path.unlink()  # 删除文件
                logger.info(f"已删除部分上传的文件: {created_path}")
            except Exception as del_e:
                logger.error(f"无法删除部分上传的文件: {del_e}")
        raise OSError(f"保存文件时出错: {str(e)}")


def delete_emoji_from_category(category, image_file, pack_id: str | None = None):
    """删除指定类别下的表情包"""
    category_path = _get_category_path(category, pack_id)
    if not category_path.is_dir():
        return False

    image_name = Path(image_file).name
    image_path = category_path / image_name
    if image_path.is_file() and _is_supported_image(image_path.name):
        image_path.unlink()
        return True
    return False


def batch_delete_emojis(
    category: str, image_files: list[str], pack_id: str | None = None
) -> dict[str, object]:
    """批量删除指定类别下的表情包。"""
    category_path = _get_category_path(category, pack_id)
    if not category_path.is_dir():
        return {
            "category_exists": False,
            "deleted_files": [],
            "missing_files": [],
        }

    deleted_files = []
    missing_files = []
    for image_file in dict.fromkeys(image_files):
        if delete_emoji_from_category(category, image_file, pack_id):
            deleted_files.append(Path(image_file).name)
        else:
            missing_files.append(Path(image_file).name)

    return {
        "category_exists": True,
        "deleted_files": deleted_files,
        "missing_files": missing_files,
    }


def move_emoji_to_category(
    source_category: str,
    image_file: str,
    target_category: str,
    pack_id: str | None = None,
) -> dict[str, object]:
    """将单个表情包移动到另一个类别。"""
    source_category_path = _get_category_path(source_category, pack_id)
    if not source_category_path.is_dir():
        return {
            "source_category_exists": False,
            "target_category": target_category,
            "filename": Path(image_file).name,
            "moved": False,
            "conflict": False,
            "missing": True,
        }

    target_category_path = _get_category_path(target_category, pack_id)
    target_category_path.mkdir(parents=True, exist_ok=True)

    image_name = Path(image_file).name
    source_image_path = source_category_path / image_name
    target_image_path = target_category_path / image_name

    if not source_image_path.is_file() or not _is_supported_image(
        source_image_path.name
    ):
        return {
            "source_category_exists": True,
            "target_category": target_category,
            "filename": image_name,
            "moved": False,
            "conflict": False,
            "missing": True,
        }

    if target_image_path.exists():
        return {
            "source_category_exists": True,
            "target_category": target_category,
            "filename": image_name,
            "moved": False,
            "conflict": True,
            "missing": False,
        }

    shutil.move(str(source_image_path), str(target_image_path))
    return {
        "source_category_exists": True,
        "source_category": source_category,
        "target_category": target_category,
        "filename": image_name,
        "moved": True,
        "conflict": False,
        "missing": False,
    }


def batch_move_emojis(
    source_category: str,
    image_files: list[str],
    target_category: str,
    pack_id: str | None = None,
) -> dict[str, object]:
    """批量将表情包移动到另一个类别。"""
    source_category_path = _get_category_path(source_category, pack_id)
    if not source_category_path.is_dir():
        return {
            "source_category_exists": False,
            "moved_files": [],
            "missing_files": [],
            "conflicting_files": [],
        }

    moved_files = []
    missing_files = []
    conflicting_files = []

    for image_file in dict.fromkeys(image_files):
        result = move_emoji_to_category(
            source_category, image_file, target_category, pack_id
        )
        if result["moved"]:
            moved_files.append(result["filename"])
        elif result["conflict"]:
            conflicting_files.append(result["filename"])
        elif result["missing"]:
            missing_files.append(result["filename"])

    return {
        "source_category_exists": True,
        "source_category": source_category,
        "target_category": target_category,
        "moved_files": moved_files,
        "missing_files": missing_files,
        "conflicting_files": conflicting_files,
    }


def copy_emoji_to_category(
    source_category: str,
    image_file: str,
    target_category: str,
    pack_id: str | None = None,
) -> dict[str, object]:
    """将单个表情包复制到另一个类别。"""
    source_category_path = _get_category_path(source_category, pack_id)
    if not source_category_path.is_dir():
        return {
            "source_category_exists": False,
            "target_category": target_category,
            "filename": Path(image_file).name,
            "copied": False,
            "conflict": False,
            "missing": True,
        }

    target_category_path = _get_category_path(target_category, pack_id)
    target_category_path.mkdir(parents=True, exist_ok=True)

    image_name = Path(image_file).name
    source_image_path = source_category_path / image_name
    target_image_path = target_category_path / image_name

    if not source_image_path.is_file() or not _is_supported_image(
        source_image_path.name
    ):
        return {
            "source_category_exists": True,
            "target_category": target_category,
            "filename": image_name,
            "copied": False,
            "conflict": False,
            "missing": True,
        }

    if target_image_path.exists():
        return {
            "source_category_exists": True,
            "target_category": target_category,
            "filename": image_name,
            "copied": False,
            "conflict": True,
            "missing": False,
        }

    shutil.copy2(source_image_path, target_image_path)
    return {
        "source_category_exists": True,
        "source_category": source_category,
        "target_category": target_category,
        "filename": image_name,
        "copied": True,
        "conflict": False,
        "missing": False,
    }


def batch_copy_emojis(
    source_category: str,
    image_files: list[str],
    target_category: str,
    pack_id: str | None = None,
) -> dict[str, object]:
    """批量将表情包复制到另一个类别。"""
    source_category_path = _get_category_path(source_category, pack_id)
    if not source_category_path.is_dir():
        return {
            "source_category_exists": False,
            "copied_files": [],
            "missing_files": [],
            "conflicting_files": [],
        }

    copied_files = []
    missing_files = []
    conflicting_files = []

    for image_file in dict.fromkeys(image_files):
        result = copy_emoji_to_category(
            source_category, image_file, target_category, pack_id
        )
        if result["copied"]:
            copied_files.append(result["filename"])
        elif result["conflict"]:
            conflicting_files.append(result["filename"])
        elif result["missing"]:
            missing_files.append(result["filename"])

    return {
        "source_category_exists": True,
        "source_category": source_category,
        "target_category": target_category,
        "copied_files": copied_files,
        "missing_files": missing_files,
        "conflicting_files": conflicting_files,
    }


def clear_category_emojis(
    category: str, pack_id: str | None = None
) -> dict[str, object]:
    """清空指定类别下的所有表情包，但保留类别目录和配置。"""
    category_path = _get_category_path(category, pack_id)
    if not category_path.is_dir():
        return {
            "category_exists": False,
            "deleted_files": [],
        }

    deleted_files = []
    for image_path in _iter_category_image_paths(category_path):
        image_path.unlink()
        deleted_files.append(image_path.name)

    return {
        "category_exists": True,
        "deleted_files": deleted_files,
    }


def clear_all_emojis(pack_id: str | None = None) -> dict[str, object]:
    """清空所有类别中的表情包，但保留目录和配置。"""
    deleted_by_category = {}
    memes_root = _get_memes_root(pack_id)
    if not memes_root.exists():
        return {"deleted_by_category": deleted_by_category}

    for category_path in memes_root.iterdir():
        if (
            not category_path.is_dir()
            or category_path.name.startswith(".")
            or not is_safe_category_name(category_path.name)
        ):
            continue
        result = clear_category_emojis(category_path.name, pack_id)
        deleted_files = result["deleted_files"]
        if deleted_files:
            deleted_by_category[category_path.name] = len(deleted_files)

    return {"deleted_by_category": deleted_by_category}


def update_emoji_in_category(category, old_image_file, new_image_file):
    """更新（替换）表情包文件"""
    category_path = _get_category_path(category)

    if not category_path.is_dir():
        return False
    old_image_name = Path(str(old_image_file or "")).name
    old_image_path = category_path / old_image_name
    if old_image_path.is_file() and _is_supported_image(old_image_name):
        filename = secure_filename(str(new_image_file.filename or ""))
        if not filename or not _is_supported_image(filename):
            raise ValueError("表情文件名或扩展名非法")
        target_path = category_path / filename
        same_target = target_path.exists() and os.path.samefile(
            target_path, old_image_path
        )
        if not same_target and target_path.exists():
            target_path = _build_available_file_path(category_path, filename)
        temp_path = _build_available_file_path(category_path, f".tmp_{filename}")
        try:
            new_image_file.save(str(temp_path))
            os.replace(temp_path, target_path)
        except Exception:
            temp_path.unlink(missing_ok=True)
            raise
        if not same_target:
            old_image_path.unlink(missing_ok=True)
        return True
    return False
