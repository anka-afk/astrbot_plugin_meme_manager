import asyncio
import base64
import binascii
import hashlib
import inspect
import io
import json
import mimetypes
import re
import secrets
import time
import zipfile
from pathlib import Path, PureWindowsPath
from typing import Any
from urllib.parse import urlsplit

from PIL import Image as PILImage
from quart import jsonify, make_response, request, send_file
from werkzeug.exceptions import RequestEntityTooLarge

from astrbot.api import logger

from ..astrbot_compat import can_reload_plugin, list_personas, reload_plugin
from ..backend.packs import storage as pack_storage
from ..backend.packs.categories import CategoryManager, is_safe_category_name
from ..backend.packs.images import (
    DuplicateEmojiError,
    add_emoji_to_category,
    batch_copy_emojis,
    batch_delete_emojis,
    batch_move_emojis,
    category_snapshots,
    clear_all_emojis,
    clear_category_emojis,
    delete_emoji_from_category,
    get_emoji_by_category,
    move_emoji_to_category,
    scan_emoji_folder,
)
from ..backend.packs.protocol import validate_pack_id
from ..backend.packs.resolver import _normalize_pack_ids, resolve_pack_paths
from ..backend.packs.storage import (
    InstallCancelledError,
    create_local_pack,
    export_pack_archive,
    export_runtime_backup,
    fetch_and_cache_community_index,
    find_cached_pack_entry,
    get_pack_detail,
    get_pack_export_capabilities,
    get_selection_rules,
    import_pack_archive,
    import_runtime_backup,
    inspect_pack_archive,
    install_first_official_pack_from_index,
    install_pack_from_github_source,
    list_installed_packs,
    load_cached_community_index,
    save_selection_rules,
    set_default_pack,
    uninstall_pack,
)
from ..backend.packs.transfer import transfer_pack_images
from ..backend.packs.updates import (
    apply_update,
    community_update_status,
    plan_update,
    prepare_update,
    restore_update,
)
from ..backend.plugin_settings import describe_settings, validate_settings_changes
from ..backend.semantic.index import EmbeddingAdapter, index_is_ready
from ..backend.semantic.storage import (
    get_category_review_overview,
    get_image_semantic_detail,
    import_metadata_file,
    invalidate_semantic_metadata,
    load_metadata,
    metadata_items,
)
from ..config import (
    COMMUNITY_INDEX_URL,
    PACKS_DIR,
    PLUGIN_DATA_DIR,
    TEMP_DIR,
)

PLUGIN_NAME = "meme_manager"
WEBUI_LOG_PREFIX = f"[{PLUGIN_NAME}][WebUI]"
MAX_PREVIEW_IMAGE_BYTES = 8 * 1024 * 1024
MAX_ORIGINAL_IMAGE_BYTES = 32 * 1024 * 1024
IMAGE_MIME_TYPES = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".gif": "image/gif",
    ".webp": "image/webp",
}
PREVIEW_IMAGE_MAX_DIMENSION = 512
IMG_HOST_STATUS_CACHE_TTL_SECONDS = 15
PACK_IMPORT_SESSION_TTL_SECONDS = 60 * 60
MAX_PACK_ARCHIVE_BYTES = 1024 * 1024 * 1024
MAX_PACK_UPLOAD_REQUEST_BYTES = MAX_PACK_ARCHIVE_BYTES + 1024 * 1024
COMMUNITY_INSTALL_JOB_TTL_SECONDS = 30 * 60
# 连通性测试只展示稳定文案，不暴露上游细节和凭据。
DECISION_TEST_MESSAGES = {
    "invalid_provider": "请选择有效的决策服务提供方。",
    "missing_base_url": "请填写决策服务基础地址。",
    "invalid_base_url": "决策服务基础地址需要填写完整的 HTTP 或 HTTPS 地址。",
    "missing_account_id": "请填写 Cloudflare 账户 ID。",
    "invalid_account_id": "Cloudflare 账户 ID 需为 32 位十六进制字符。",
    "invalid_workspace_id": "请填写有效的百炼业务空间 ID。",
    "invalid_region": "请选择百炼业务空间所在地域。",
    "missing_token": "请填写决策服务密钥。",
    "invalid_token": "决策服务密钥包含无效字符。",
    "missing_model": "请填写决策模型 ID。",
    "invalid_model": "决策模型 ID 包含无效字符。",
    "unsupported_model": "决策模型 ID 仅支持 clef、clef-flash、clef-omni。",
    "invalid_timeout": "决策服务超时时间无效。",
    "invalid_max_concurrency": "决策服务并发上限无效。",
    "unauthorized": "鉴权失败：请检查密钥是否有效并具备该模型权限。",
    "forbidden": "服务拒绝了该请求：请检查密钥权限或账户状态。",
    "insufficient_credits": "Cloudflare 账户余额不足，或尚未启用 Workers AI。",
    "not_found": "未找到该服务或模型：请检查服务地址与模型 ID。",
    "bad_request": "服务拒绝了测试请求：请确认模型 ID 与服务类型匹配。",
    "invalid_request": "测试请求不符合该服务的接口约定。",
    "rate_limited": "请求过于频繁，请稍后再试。",
    "request_timeout": "服务处理超时，请稍后重试。",
    "timeout": "连接超时：请检查网络或服务地址是否可访问。",
    "network_error": "无法连接到服务：请检查地址、网络或代理设置。",
    "server_error": "服务端错误，请稍后重试。",
    "invalid_response": "服务返回了无法识别的结果：请确认服务类型与模型 ID。",
    "response_too_large": "服务返回内容过大，已中止读取。",
    "closed": "决策服务客户端已关闭，请刷新页面后重试。",
}
DECISION_TEST_FALLBACK = "决策服务测试失败，请检查配置与服务日志。"


def _parse_int(value, default: int = -1) -> int:
    """把路径参数或表单字段解析为整数，失败时返回默认值。"""
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


class WebAPIMixin:
    """包含所有 WebUI 仪表盘 API 的注册与处理逻辑"""

    def _get_github_accelerator_url(self) -> str:
        value = self._read_config_value(
            ("community", "github_accelerator_url"),
            default="https://ghfast.top/",
        )
        return str(value or "").strip()

    def _register_web_apis(self):
        self._register_webui_api(
            "preview/manifest",
            self._api_preview_manifest,
            ["GET"],
            "Read preview configuration and file revisions",
        )
        # 将所有路由委托给 _register_webui_api
        self._register_webui_api(
            "emoji", self._api_get_emojis, ["GET"], "获取所有分类的表情列表"
        )
        self._register_webui_api(
            "emoji/<category>",
            self._api_get_emoji_by_category,
            ["GET"],
            "获取某个分类下的表情",
        )
        self._register_webui_api(
            "emoji/add/<category>",
            self._api_add_emoji,
            ["POST"],
            "上传表情到指定分类（表单字段 file）",
        )
        self._register_webui_api(
            "emoji/add/<pack_id>/<category>",
            self._api_add_emoji_to_pack,
            ["POST"],
            "上传表情到指定表情包的分类（表单字段 file）",
        )
        self._register_webui_api(
            "emoji/delete", self._api_delete_emoji, ["POST"], "删除单个表情"
        )
        self._register_webui_api(
            "emoji/batch_delete",
            self._api_batch_delete_emojis,
            ["POST"],
            "批量删除表情",
        )
        self._register_webui_api(
            "emoji/move", self._api_move_emoji, ["POST"], "移动单个表情到其他分类"
        )
        self._register_webui_api(
            "emoji/batch_move", self._api_batch_move_emojis, ["POST"], "批量移动表情"
        )
        self._register_webui_api(
            "packs/move-images",
            self._api_transfer_pack_images,
            ["POST"],
            "Preview or move selected images between packs",
        )
        self._register_webui_api(
            "emoji/batch_copy", self._api_batch_copy_emojis, ["POST"], "批量复制表情"
        )
        self._register_webui_api(
            "emoji/clear_all",
            self._api_clear_all_emojis,
            ["POST"],
            "清空所有表情（保留分类）",
        )

        self._register_webui_api(
            "emotions", self._api_get_emotions, ["GET"], "获取分类描述"
        )
        self._register_webui_api(
            "category/delete", self._api_delete_category, ["POST"], "删除分类及其文件"
        )
        self._register_webui_api(
            "category/clear",
            self._api_clear_category,
            ["POST"],
            "清空分类内表情（保留分类）",
        )
        self._register_webui_api(
            "category/restore", self._api_restore_category, ["POST"], "恢复或创建分类"
        )
        self._register_webui_api(
            "category/rename", self._api_rename_category, ["POST"], "重命名分类"
        )
        self._register_webui_api(
            "category/update_description",
            self._api_update_description,
            ["POST"],
            "更新分类描述",
        )
        self._register_webui_api(
            "category/remove_from_config",
            self._api_remove_from_config,
            ["POST"],
            "仅从配置中移除分类",
        )

        self._register_webui_api(
            "sync/status", self._api_sync_status, ["GET"], "获取配置同步状态"
        )
        self._register_webui_api(
            "sync/config", self._api_sync_config, ["POST"], "同步配置与文件系统"
        )

        self._register_webui_api(
            "img_host/sync/status",
            self._api_img_host_sync_status,
            ["GET"],
            "图床同步状态",
        )
        self._register_webui_api(
            "img_host/sync/upload",
            self._api_img_host_sync_upload,
            ["POST"],
            "开始上传至图床",
        )
        self._register_webui_api(
            "img_host/sync/download",
            self._api_img_host_sync_download,
            ["POST"],
            "开始从图床下载",
        )
        self._register_webui_api(
            "img_host/sync/overwrite_to_remote",
            self._api_img_host_sync_overwrite_to_remote,
            ["POST"],
            "覆盖远程图床（以本地为准）",
        )
        self._register_webui_api(
            "img_host/sync/overwrite_from_remote",
            self._api_img_host_sync_overwrite_from_remote,
            ["POST"],
            "覆盖本地（以远程为准）",
        )
        self._register_webui_api(
            "img_host/sync/progress",
            self._api_img_host_sync_progress,
            ["GET"],
            "同步进度 SSE 流",
        )
        self._register_webui_api(
            "img_host/sync/task_status",
            self._api_img_host_sync_task_status,
            ["GET"],
            "当前同步任务状态",
        )
        self._register_webui_api(
            "img_host/sync/cancel",
            self._api_img_host_sync_cancel,
            ["POST"],
            "停止图床同步任务",
        )

        self._register_webui_api(
            "meme_image", self._api_serve_meme_image, ["GET"], "直接返回表情图片文件"
        )
        self._register_webui_api(
            "meme_image_data",
            self._api_get_meme_image_data,
            ["GET"],
            "获取表情图片的 Data URL（预览）",
        )
        self._register_webui_api(
            "meme_image_semantic",
            self._api_get_meme_image_semantic,
            ["GET"],
            "获取单张表情图片的语义描述",
        )
        self._register_webui_api(
            "semantic/reviews",
            self._api_semantic_reviews,
            ["GET"],
            "获取分类审核状态和统计",
        )
        self._register_webui_api(
            "semantic/confirm_category",
            self._api_semantic_confirm_category,
            ["POST"],
            "人工确认图片当前分类",
        )
        self._register_webui_api(
            "semantic/propose_image_revision",
            self._api_semantic_propose_image_revision,
            ["POST"],
            "按人工复审意见生成单张图片语义候选",
        )
        self._register_webui_api(
            "semantic/save_image",
            self._api_semantic_save_image,
            ["POST"],
            "保存单张图片人工语义",
        )
        self._register_webui_api(
            "semantic/save_image_and_vector",
            self._api_semantic_save_image_and_vector,
            ["POST"],
            "保存单张图片人工语义并更新该图向量",
        )
        self._register_webui_api(
            "semantic/restore_image_auto",
            self._api_semantic_restore_image_auto,
            ["POST"],
            "显式放弃单张图片人工语义",
        )

        # 第三阶段：支持表情包上下文的 API
        self._register_webui_api(
            "packs",
            self._api_list_packs,
            ["GET"],
            "获取已安装表情包列表",
        )
        self._register_webui_api(
            "packs/<pack_id>",
            self._api_get_pack_detail,
            ["GET"],
            "获取单个表情包详情",
        )
        self._register_webui_api(
            "packs/default",
            self._api_set_default_pack,
            ["POST"],
            "设置默认表情包",
        )
        self._register_webui_api(
            "packs/export",
            self._api_export_pack,
            ["POST"],
            "导出表情包压缩文件",
        )
        self._register_webui_api(
            "packs/export/status",
            self._api_pack_export_status,
            ["GET"],
            "获取表情包可导出能力",
        )
        self._register_webui_api(
            "packs/export/download",
            self._api_download_pack,
            ["GET"],
            "导出并下载表情包压缩文件",
        )
        self._register_webui_api(
            "packs/import",
            self._api_import_pack,
            ["POST"],
            "导入表情包压缩文件",
        )
        self._register_webui_api(
            "packs/import/stage",
            self._api_stage_pack_import,
            ["POST"],
            "上传并预检表情包压缩文件",
        )
        self._register_webui_api(
            "packs/import/session",
            self._api_start_pack_import_session,
            ["POST"],
            "创建表情包压缩文件分片导入会话",
        )
        self._register_webui_api(
            "packs/import/session/chunk/<session_id>/<index>/<total_chunks>",
            self._api_upload_pack_import_chunk,
            ["POST"],
            "上传表情包压缩文件分片（表单字段 file）",
        )
        self._register_webui_api(
            "packs/import/apply",
            self._api_apply_pack_import,
            ["POST"],
            "确认导入已预检的表情包",
        )
        self._register_webui_api(
            "packs/uninstall",
            self._api_uninstall_pack,
            ["POST"],
            "卸载表情包",
        )
        self._register_webui_api(
            "packs/create", self._api_create_local_pack, ["POST"], "创建本地表情包"
        )
        self._register_webui_api(
            "community/updates",
            self._api_community_updates,
            ["GET"],
            "查询更新与安装状态",
        )
        self._register_webui_api(
            "community/update",
            self._api_community_update,
            ["POST"],
            "预览或执行资源包更新",
        )
        self._register_webui_api(
            "community/update/status",
            self._api_community_update_status,
            ["GET"],
            "查询更新任务",
        )
        self._register_webui_api(
            "community/update/image_data",
            self._api_community_update_image_data,
            ["GET"],
            "预览更新中的表情图片",
        )
        self._register_webui_api(
            "community/index/fetch",
            self._api_fetch_community_index,
            ["POST"],
            "拉取并缓存社区索引",
        )
        self._register_webui_api(
            "community/index/cache",
            self._api_get_cached_community_index,
            ["GET"],
            "读取已缓存的社区索引",
        )
        self._register_webui_api(
            "community/install",
            self._api_install_community_pack,
            ["POST"],
            "按社区 source 安装表情包",
        )
        self._register_webui_api(
            "community/install/start",
            self._api_start_community_pack_install,
            ["POST"],
            "启动社区表情包安装任务",
        )
        self._register_webui_api(
            "community/install/status",
            self._api_community_pack_install_status,
            ["GET"],
            "获取社区表情包安装进度",
        )
        self._register_webui_api(
            "community/install/cancel",
            self._api_cancel_community_pack_install,
            ["POST"],
            "取消社区表情包安装任务",
        )
        self._register_webui_api(
            "community/install_official_first",
            self._api_install_official_first_pack,
            ["POST"],
            "安装官方首个表情包",
        )
        self._register_webui_api(
            "settings/rules",
            self._api_settings_rules,
            ["GET", "POST"],
            "获取或保存表情包选择规则",
        )
        self._register_webui_api(
            "settings/config",
            self._api_settings_config,
            ["GET", "POST"],
            "Read and update shared plugin configuration",
        )
        self._register_webui_api(
            "settings/decision-models",
            self._api_settings_decision_models,
            ["POST"],
            "Read the public decision model catalog without saving settings",
        )
        self._register_webui_api(
            "settings/decision-test",
            self._api_settings_decision_test,
            ["POST"],
            "使用当前草稿发起一次最小决策服务连通性测试",
        )
        self._register_webui_api(
            "settings/targets",
            self._api_settings_targets,
            ["GET"],
            "获取规则 target 建议值",
        )
        self._register_webui_api(
            "settings/backup/export",
            self._api_export_runtime_backup,
            ["POST"],
            "导出运行时全量备份",
        )
        self._register_webui_api(
            "settings/backup/import",
            self._api_import_runtime_backup,
            ["POST"],
            "导入运行时全量备份",
        )
        self._register_webui_api(
            "settings/backup/import/session",
            self._api_start_runtime_backup_import_session,
            ["POST"],
            "创建运行时全量备份分片导入会话",
        )
        self._register_webui_api(
            "settings/backup/import/session/chunk/<session_id>/<index>/<total_chunks>",
            self._api_upload_runtime_backup_import_chunk,
            ["POST"],
            "上传运行时全量备份分片（表单字段 file）",
        )
        self._register_webui_api(
            "bridge/auth_token",
            self._api_bridge_auth_token,
            ["GET"],
            "获取当前会话 Bearer Token（用于插件页安全跳转）",
        )
        for endpoint, handler, methods in (
            ("auto-collect/inbox", self._api_auto_collect_inbox, ["GET"]),
            ("auto-collect/inbox/image", self._api_auto_collect_image, ["GET"]),
            (
                "auto-collect/inbox/image_data",
                self._api_auto_collect_image_data,
                ["GET"],
            ),
            ("auto-collect/inbox/accept", self._api_auto_collect_accept, ["POST"]),
            ("auto-collect/inbox/discard", self._api_auto_collect_discard, ["POST"]),
        ):
            self._register_webui_api(
                endpoint, handler, methods, "Review collected images"
            )
        self._register_webui_api(
            "semantic/status", self._api_semantic_status, ["GET"], "获取语义化任务状态"
        )
        self._register_webui_api(
            "semantic/items", self._api_semantic_items, ["GET"], "获取语义图片记录"
        )
        self._register_webui_api(
            "semantic/start", self._api_semantic_start, ["POST"], "开始语义化任务"
        )
        self._register_webui_api(
            "semantic/auto-inbox/import",
            self._api_semantic_import_auto_inbox,
            ["POST"],
            "将自动收集待整理桶合入语义包",
        )
        self._register_webui_api(
            "semantic/pause", self._api_semantic_pause, ["POST"], "暂停语义化任务"
        )
        self._register_webui_api(
            "semantic/resume", self._api_semantic_resume, ["POST"], "继续语义化任务"
        )
        self._register_webui_api(
            "semantic/retry", self._api_semantic_retry, ["POST"], "重试失败语义项"
        )
        self._register_webui_api(
            "semantic/rebuild-index",
            self._api_semantic_rebuild_index,
            ["POST"],
            "重建语义向量索引",
        )
        self._register_webui_api(
            "semantic/clear-local-state",
            self._api_semantic_clear_local_state,
            ["POST"],
            "清理本机语义任务与向量",
        )
        self._register_webui_api(
            "semantic/delete-all",
            self._api_semantic_delete_all,
            ["POST"],
            "删除当前资源包全部语义化数据",
        )

    def _register_webui_api(self, route, handler, methods, desc):
        """注册 API 处理器，并根据状态记录请求日志。

        Args:
            route: 相对于插件前缀的 API 路径。
            handler: 异步请求处理器。
            methods: 处理器支持的 HTTP 方法。
            desc: 传给 WebUI API 注册表的描述。
        """
        route_path = f"/{PLUGIN_NAME}/{route.strip('/')}"

        async def logged_handler(*args, **kwargs):
            started_at = time.monotonic()
            logger.debug(f"{WEBUI_LOG_PREFIX} {request.method} {route_path} 开始")
            try:
                response = await handler(*args, **kwargs)
                if route in {
                    "meme_image_data",
                    "preview/manifest",
                    "auto-collect/inbox/image_data",
                }:
                    response = await make_response(response)
                    if response.status_code >= 400:
                        response.headers["Cache-Control"] = "no-store"
            except Exception:
                elapsed_ms = int((time.monotonic() - started_at) * 1000)
                logger.error(
                    f"{WEBUI_LOG_PREFIX} {request.method} {route_path} 失败 耗时={elapsed_ms}ms",
                    exc_info=True,
                )
                raise
            elapsed_ms = int((time.monotonic() - started_at) * 1000)
            status_code = self._get_webui_response_status(response)
            log_response = logger.debug
            if isinstance(status_code, int):
                if status_code >= 500:
                    log_response = logger.error
                elif status_code >= 400:
                    log_response = logger.warning
            log_response(
                f"{WEBUI_LOG_PREFIX} {request.method} {route_path} 完成 状态={status_code} 耗时={elapsed_ms}ms"
            )
            return response

        logged_handler.__name__ = f"webui_{handler.__name__}"
        self.context.register_web_api(route_path, logged_handler, methods, desc)

    @staticmethod
    def _get_webui_response_status(response) -> int | str:
        if isinstance(response, tuple) and len(response) > 1:
            return response[1]
        return getattr(response, "status_code", "unknown")

    async def _semantic_request_pack_id(self, data: dict | None = None) -> str:
        payload = data or {}
        pack_id = str(
            payload.get("pack_id")
            or request.args.get("pack_id")
            or request.args.get("managed_pack_id")
            or ""
        ).strip()
        if not pack_id:
            pack_id = str(
                getattr(self, "_resolve_runtime_pack_context", lambda: {})().get(
                    "pack_id"
                )
                or ""
            )
        if not pack_id:
            raise ValueError("pack_id 不能为空")
        pack_id = validate_pack_id(pack_id)
        pack_dir = (PACKS_DIR / pack_id).resolve()
        try:
            pack_dir.relative_to(PACKS_DIR.resolve())
        except ValueError as exc:
            raise ValueError("pack_id 无效") from exc
        if not pack_dir.is_dir():
            raise FileNotFoundError(f"表情包 {pack_id} 不存在")
        return pack_id

    def _semantic_operation_guard(self, pack_id: str, operation: str) -> None:
        if getattr(self, "_img_host_local_operation", None):
            self._get_img_host_sync_task_status()
        manager = getattr(self, "semantic_task_manager", None)
        if manager is not None:
            manager.assert_pack_mutation_allowed(pack_id, operation)

    def _semantic_rebuild_guidance(self, pack_id: str) -> dict:
        """返回切换或导入资源包后是否需要补建本机向量。"""
        guidance = {
            "semantic_rebuild_required": False,
            "semantic_rebuild_pack_id": str(pack_id or "").strip(),
        }
        if not guidance["semantic_rebuild_pack_id"] or not bool(
            getattr(self, "semantic_enabled", False)
        ):
            return guidance
        manager = getattr(self, "semantic_task_manager", None)
        if manager is None:
            return guidance
        try:
            status = manager.status(guidance["semantic_rebuild_pack_id"])
        except Exception as exc:
            logger.warning(
                "读取资源包向量重建提示失败: %s | pack_id=%s",
                exc,
                guidance["semantic_rebuild_pack_id"],
            )
            return guidance
        task_status = str(status.get("task_status") or "")
        guidance.update(
            {
                "semantic_rebuild_required": bool(
                    status.get("dimension_rebuild_required")
                    and status.get("semantic_caption_complete")
                    and task_status not in {"running", "paused"}
                ),
                "semantic_task_status": task_status,
                "semantic_caption_complete": bool(
                    status.get("semantic_caption_complete")
                ),
                "semantic_index_ready": bool(status.get("index_ready")),
                "semantic_embedding_provider_id": str(
                    status.get("embedding_provider_id") or ""
                ),
                "semantic_embedding_model": str(status.get("embedding_model") or ""),
                "semantic_embedding_dimension": int(
                    status.get("embedding_configured_dimension", 0) or 0
                ),
            }
        )
        return guidance

    def _get_runtime_file_lock(self) -> asyncio.Lock:
        if not hasattr(self, "_runtime_file_lock"):
            self._runtime_file_lock = asyncio.Lock()
        return self._runtime_file_lock

    async def _run_guarded_pack_file_operation(
        self,
        pack_id: str,
        operation: str,
        function,
        *args,
        serialize_runtime_metadata: bool = False,
        **kwargs,
    ):
        """在整个文件快照期间阻止同一表情包启动语义任务。"""

        async def _execute():
            manager = getattr(self, "semantic_task_manager", None)
            locked = False
            if manager is not None and pack_id:
                manager.begin_external_pack_operation(pack_id, operation)
                locked = True
            kwargs["operation_guard"] = (
                None if locked else self._semantic_operation_guard
            )
            worker = asyncio.create_task(asyncio.to_thread(function, *args, **kwargs))
            try:
                return await asyncio.shield(worker)
            except asyncio.CancelledError:
                # 浏览器断开或请求超时时，to_thread 中的磁盘操作不会自动停止。
                # 必须等它真正收尾后再释放外部操作锁，否则语义任务可能与仍在
                # 运行的导出/覆盖线程同时改动同一个表情包。
                try:
                    await asyncio.shield(worker)
                except Exception:
                    pass
                raise
            finally:
                if locked:
                    manager.end_external_pack_operation(pack_id)

        if serialize_runtime_metadata:
            async with self._get_runtime_file_lock():
                return await _execute()
        return await _execute()

    async def _run_guarded_runtime_file_operation(
        self,
        operation: str,
        function,
        *args,
        **kwargs,
    ):
        """在运行时全局文件操作期间持有所有已安装表情包的锁。"""
        async with self._get_runtime_file_lock():
            manager = getattr(self, "semantic_task_manager", None)
            pack_ids = (
                sorted(path.name for path in PACKS_DIR.iterdir() if path.is_dir())
                if PACKS_DIR.is_dir()
                else []
            )
            locked_pack_ids = []
            if manager is not None:
                try:
                    for pack_id in pack_ids:
                        manager.begin_external_pack_operation(pack_id, operation)
                        locked_pack_ids.append(pack_id)
                except Exception:
                    for pack_id in reversed(locked_pack_ids):
                        manager.end_external_pack_operation(pack_id)
                    raise

            kwargs["operation_guard"] = (
                None if manager is not None else self._semantic_operation_guard
            )
            worker = asyncio.create_task(asyncio.to_thread(function, *args, **kwargs))
            try:
                return await asyncio.shield(worker)
            except asyncio.CancelledError:
                try:
                    await asyncio.shield(worker)
                except Exception:
                    pass
                raise
            finally:
                for pack_id in reversed(locked_pack_ids):
                    manager.end_external_pack_operation(pack_id)

    @staticmethod
    def _prepare_archive_upload_request() -> None:
        """覆盖 Quart 兼容层默认的 16 MB 请求上限。"""
        try:
            request.max_content_length = MAX_PACK_UPLOAD_REQUEST_BYTES
        except (AttributeError, RuntimeError):
            # 新版 AstrBot 使用 Starlette 上传对象，不需要在这里调整限制。
            pass

    @staticmethod
    async def _save_uploaded_file(uploaded_file, destination: Path) -> None:
        """同时兼容 Quart 的异步 save 与旧版同步 save。"""
        save_method = uploaded_file.save
        if inspect.iscoroutinefunction(save_method):
            await save_method(str(destination))
            return
        result = await asyncio.to_thread(save_method, str(destination))
        if inspect.isawaitable(result):
            await result

    @staticmethod
    def _pack_import_session_paths(token: str) -> tuple[Path, Path]:
        normalized = str(token or "").strip().lower()
        if len(normalized) != 32 or any(
            character not in "0123456789abcdef" for character in normalized
        ):
            raise ValueError("导入凭证无效，请重新选择压缩包")
        session_dir = TEMP_DIR / "pack_import_sessions"
        session_dir.mkdir(parents=True, exist_ok=True)
        return session_dir / f"{normalized}.zip", session_dir / f"{normalized}.json"

    @staticmethod
    def _cleanup_pack_import_sessions() -> None:
        session_dir = TEMP_DIR / "pack_import_sessions"
        if not session_dir.is_dir():
            return
        expire_before = time.time() - PACK_IMPORT_SESSION_TTL_SECONDS
        for path in session_dir.iterdir():
            try:
                if path.is_file() and path.stat().st_mtime < expire_before:
                    path.unlink()
            except OSError:
                continue

    def _guard_default_pack_file_operation(self, operation: str):
        pack_id = str(self._resolve_runtime_pack_context().get("pack_id") or "").strip()
        try:
            if pack_id:
                self._semantic_operation_guard(pack_id, operation)
        except RuntimeError as exc:
            return jsonify({"message": str(exc)}), 409
        return None

    async def _run_default_pack_mutation(self, operation: str, mutation):
        """让分类/移动操作与同图包语义任务共享同一把锁。"""
        return await self._run_pack_mutation("", operation, mutation)

    async def _run_pack_mutation(self, pack_id: str, operation: str, mutation):
        """在目标表情包的语义锁内执行变更。

        Args:
            pack_id: 目标表情包 ID；为空表示运行时默认表情包。
            operation: 操作名称，用于语义任务的冲突提示。
            mutation: 不含 await 的同步变更函数。

        Returns:
            变更函数的返回值。
        """
        explicit_pack_id = str(pack_id or "").strip()
        locked_pack_id = (
            explicit_pack_id
            or str(self._resolve_runtime_pack_context().get("pack_id") or "").strip()
        )
        manager = getattr(self, "semantic_task_manager", None)
        if manager is None or not locked_pack_id:
            return mutation()

        def guarded_mutation():
            if not explicit_pack_id:
                current_pack_id = str(
                    self._resolve_runtime_pack_context().get("pack_id") or ""
                ).strip()
                if current_pack_id != locked_pack_id:
                    raise RuntimeError("默认资源包已切换，请重新执行当前操作")
            return mutation()

        return await manager.run_locked_pack_mutation(
            locked_pack_id, operation, guarded_mutation
        )

    def _invalidate_default_pack_semantics(self) -> None:
        self._invalidate_pack_semantics("")

    def _invalidate_pack_semantics(self, pack_id: str | None = None) -> None:
        """刷新目标表情包的语义元数据。

        Args:
            pack_id: 目标表情包 ID；为空时使用运行时默认表情包。
        """
        category_snapshots.cache_clear()
        if pack_id:
            try:
                pack_dir = Path(resolve_pack_paths(pack_id)["pack_dir"]).resolve()
            except (ValueError, FileNotFoundError):
                return
        else:
            pack_dir = Path(self._resolve_runtime_pack_context()["pack_dir"]).resolve()
        if not (pack_dir / "semantic_metadata.json").is_file():
            return
        try:
            invalidate_semantic_metadata(pack_dir)
        except Exception as exc:
            logger.error("图片变更后刷新语义元数据失败: %s", exc, exc_info=True)

    async def _run_img_host_local_cleanup(self, active: dict) -> None:
        category_snapshots.cache_clear()
        pack_id = str(active.get("pack_id") or "").strip()
        manager = getattr(self, "semantic_task_manager", None)
        try:
            if manager is not None and pack_id:
                pack_dir = PACKS_DIR / pack_id
                if (pack_dir / "semantic_metadata.json").is_file():
                    try:
                        await asyncio.to_thread(invalidate_semantic_metadata, pack_dir)
                    except Exception as exc:
                        logger.error(
                            "图床任务结束后刷新语义元数据失败: %s",
                            exc,
                            exc_info=True,
                        )
        finally:
            if manager is not None and pack_id:
                manager.end_external_pack_operation(pack_id)
            if getattr(self, "_img_host_local_operation", None) is active:
                self._img_host_local_operation = None

    async def _finish_img_host_local_operation_async(self) -> None:
        active = getattr(self, "_img_host_local_operation", None)
        if not isinstance(active, dict):
            return
        cleanup_task = active.get("cleanup_task")
        if cleanup_task is None:
            if active.get("finishing"):
                return
            active["finishing"] = True
            cleanup_task = asyncio.create_task(self._run_img_host_local_cleanup(active))
            active["cleanup_task"] = cleanup_task
            self._img_host_cleanup_task = cleanup_task
        await cleanup_task

    def _finish_img_host_local_operation(
        self, *, skip_invalidation: bool = False
    ) -> None:
        active = getattr(self, "_img_host_local_operation", None)
        if not isinstance(active, dict) or active.get("finishing"):
            return
        pack_id = str(active.get("pack_id") or "").strip()
        manager = getattr(self, "semantic_task_manager", None)
        pack_dir = PACKS_DIR / pack_id if pack_id else None
        needs_invalidation = bool(
            not skip_invalidation
            and manager is not None
            and pack_dir is not None
            and (pack_dir / "semantic_metadata.json").is_file()
        )
        if needs_invalidation:
            try:
                loop = asyncio.get_running_loop()
            except RuntimeError:
                loop = None
            if loop is not None:
                active["finishing"] = True
                cleanup_task = loop.create_task(
                    self._run_img_host_local_cleanup(active)
                )
                active["cleanup_task"] = cleanup_task
                self._img_host_cleanup_task = cleanup_task
                return
        active["finishing"] = True
        category_snapshots.cache_clear()
        try:
            if manager is not None and pack_id:
                if needs_invalidation and pack_dir is not None:
                    try:
                        invalidate_semantic_metadata(pack_dir)
                    except Exception as exc:
                        logger.error(
                            "图床任务结束后刷新语义元数据失败: %s",
                            exc,
                            exc_info=True,
                        )
        finally:
            if manager is not None and pack_id:
                manager.end_external_pack_operation(pack_id)
            if getattr(self, "_img_host_local_operation", None) is active:
                self._img_host_local_operation = None

    @staticmethod
    def _resolve_webui_read_pack_context() -> tuple[dict | None, tuple | None]:
        """解析 WebUI 只读接口的显式 managed_pack_id；未指定时回退默认包，非法或不存在时返回错误。"""
        managed_pack_id = str(request.args.get("managed_pack_id") or "").strip()
        if not managed_pack_id:
            return None, None
        try:
            managed_pack_id = validate_pack_id(managed_pack_id)
        except ValueError as exc:
            return None, (jsonify({"message": str(exc)}), 400)

        pack_dir = (PACKS_DIR / managed_pack_id).resolve()
        packs_root = PACKS_DIR.resolve()
        try:
            pack_dir.relative_to(packs_root)
        except ValueError:
            return None, (jsonify({"message": "目标表情包路径无效"}), 400)
        if not pack_dir.is_dir():
            return None, (jsonify({"message": f"表情包不存在: {managed_pack_id}"}), 404)

        return (
            {
                "pack_id": managed_pack_id,
                "pack_dir": pack_dir,
                "memes_dir": pack_dir / "memes",
                "memes_data_path": pack_dir / "memes_data.json",
                "manifest_path": pack_dir / "manifest.json",
            },
            None,
        )

    @staticmethod
    async def _read_json_object(*, allow_empty: bool = False):
        """安全解析 JSON 对象请求体；非对象或损坏的 JSON 输入统一返回 400。"""
        raw = (await request.get_data()).strip()
        if not raw:
            if allow_empty:
                return {}, None
            return None, (jsonify({"message": "请求体必须为 JSON 对象"}), 400)
        data = await request.get_json(silent=True)
        if not isinstance(data, dict):
            return None, (jsonify({"message": "请求体必须为 JSON 对象"}), 400)
        return data, None

    @staticmethod
    def _resolve_webui_pack_view_context() -> dict | None:
        managed_pack_id = str(request.args.get("managed_pack_id") or "").strip()
        if not managed_pack_id:
            return None
        try:
            managed_pack_id = validate_pack_id(managed_pack_id)
        except ValueError:
            return None

        pack_dir = (PACKS_DIR / managed_pack_id).resolve()
        packs_root = PACKS_DIR.resolve()
        try:
            pack_dir.relative_to(packs_root)
        except ValueError:
            return None
        if not pack_dir.is_dir():
            return None

        return {
            "pack_id": managed_pack_id,
            "pack_dir": pack_dir,
            "memes_dir": pack_dir / "memes",
            "memes_data_path": pack_dir / "memes_data.json",
            "manifest_path": pack_dir / "manifest.json",
        }

    @staticmethod
    def _resolve_webui_write_pack(data: dict | None = None):
        """解析请求的表情包，或为旧调用保留默认选包。

        Args:
            data: 可选的已解码请求体。

        Returns:
            表情包 ID 及可选的校验错误响应。
        """
        payload = data if isinstance(data, dict) else {}
        pack_id = str(
            payload.get("managed_pack_id")
            or payload.get("pack_id")
            or request.args.get("managed_pack_id")
            or ""
        ).strip()
        try:
            if pack_id:
                resolve_pack_paths(pack_id)
        except ValueError as exc:
            return "", (jsonify({"message": str(exc)}), 400)
        except FileNotFoundError as exc:
            return "", (jsonify({"message": str(exc)}), 404)
        return pack_id, None

    def _category_manager_for(
        self, pack_id: str | None = None, ensure_files: bool = True
    ) -> CategoryManager:
        """返回目标表情包对应的分类管理器。

        Args:
            pack_id: 目标表情包 ID；为空时使用运行时默认表情包的分类管理器。
            ensure_files: 是否允许补齐目标包的描述文件；只读场景可关闭。
        """
        if not pack_id:
            return self.category_manager
        return CategoryManager(pack_id, ensure_files=ensure_files)

    @staticmethod
    def _scan_pack_emojis(memes_dir: Path) -> dict:
        emojis = {}
        if not memes_dir.is_dir():
            return emojis
        for category_dir in memes_dir.iterdir():
            if not category_dir.is_dir() or category_dir.name.startswith("."):
                continue
            category = category_dir.name
            files = []
            for file_path in category_dir.iterdir():
                if file_path.is_file() and file_path.suffix.lower() in {
                    ".png",
                    ".jpg",
                    ".jpeg",
                    ".gif",
                    ".webp",
                }:
                    files.append(file_path.name)
            emojis[category] = files
        return emojis

    @staticmethod
    def _load_pack_descriptions(view_context: dict) -> dict:
        descriptions = {}
        memes_data_path = view_context["memes_data_path"]
        if memes_data_path.is_file():
            try:
                with memes_data_path.open(encoding="utf-8-sig") as file_obj:
                    data = json.load(file_obj)
                if isinstance(data, dict):
                    descriptions.update(
                        {
                            str(key): str(value)
                            for key, value in data.items()
                            if str(key).strip()
                        }
                    )
            except Exception:
                pass

        manifest_path = view_context["manifest_path"]
        if manifest_path.is_file():
            try:
                with manifest_path.open(encoding="utf-8-sig") as file_obj:
                    manifest = json.load(file_obj)
                categories = (
                    manifest.get("categories", {}) if isinstance(manifest, dict) else {}
                )
                if isinstance(categories, dict):
                    for category_name, category_meta in categories.items():
                        key = str(category_name or "").strip()
                        if not key or key in descriptions:
                            continue
                        if isinstance(category_meta, dict):
                            descriptions[key] = str(
                                category_meta.get("description") or "请添加描述"
                            )
                        else:
                            descriptions[key] = str(category_meta or "请添加描述")
            except Exception:
                pass

        return descriptions

    async def _api_get_emojis(self):
        view_context, error = self._resolve_webui_read_pack_context()
        if error:
            return error
        if view_context:
            emoji_data = await asyncio.to_thread(
                self._scan_pack_emojis, view_context["memes_dir"]
            )
        else:
            emoji_data = await scan_emoji_folder()
        for category in emoji_data:
            if not isinstance(emoji_data[category], list):
                emoji_data[category] = []
        return jsonify(emoji_data)

    async def _api_bridge_auth_token(self):
        auth_header = request.headers.get("Authorization", "").strip()
        if auth_header.startswith("Bearer "):
            token = auth_header.removeprefix("Bearer ").strip()
            if token:
                return jsonify({"token": token}), 200
        return jsonify({"message": "当前请求缺少 Bearer Token"}), 401

    async def _api_get_emoji_by_category(self, category):
        if not is_safe_category_name(str(category or "")):
            return jsonify({"message": "分类名称非法"}), 400
        view_context, error = self._resolve_webui_read_pack_context()
        if error:
            return error
        if view_context:
            category_path = view_context["memes_dir"] / category
            if not category_path.is_dir():
                emojis = []
            else:
                emojis = [
                    file_path.name
                    for file_path in category_path.iterdir()
                    if file_path.is_file()
                    and file_path.suffix.lower()
                    in {
                        ".png",
                        ".jpg",
                        ".jpeg",
                        ".gif",
                        ".webp",
                    }
                ]
        else:
            emojis = await asyncio.to_thread(get_emoji_by_category, category)
        if emojis is None:
            return jsonify({"message": "分类未找到"}), 404
        return jsonify(emojis if isinstance(emojis, list) else []), 200

    async def _api_add_emoji(self, category):
        """上传表情到默认包的指定分类。"""
        return await self._upload_emoji_to_category("", category)

    async def _api_add_emoji_to_pack(self, pack_id, category):
        """上传表情到指定表情包的指定分类。"""
        return await self._upload_emoji_to_category(pack_id, category)

    async def _upload_emoji_to_category(self, pack_id, category):
        try:
            if not is_safe_category_name(str(category or "")):
                return jsonify({"message": "分类名称非法"}), 400
            target_pack_id, error = self._resolve_webui_write_pack(
                {"managed_pack_id": pack_id}
            )
            if error:
                return error
            files = await request.files
            if not files or "file" not in files:
                return jsonify({"message": "没有找到上传的图片文件"}), 400
            image_file = files["file"]
            if not image_file or not image_file.filename:
                return jsonify({"message": "无效的图片文件"}), 400
            logger.info(
                f"收到上传请求: 表情包={target_pack_id or '默认包'}, "
                f"类别={category}, 文件名={image_file.filename}"
            )
            try:

                def mutate():
                    add_result = add_emoji_to_category(
                        category, image_file, target_pack_id or None
                    )
                    self._category_manager_for(target_pack_id).sync_with_filesystem()
                    self._invalidate_pack_semantics(target_pack_id)
                    return add_result

                result = await self._run_pack_mutation(
                    target_pack_id, "上传表情图片", mutate
                )
                self._reload_personas()
                logger.info(f"表情添加成功: {result['path']}")
                return (
                    jsonify(
                        {
                            "message": "表情添加成功",
                            "path": result["path"],
                            "category": category,
                            "filename": result["filename"],
                            "pack_id": target_pack_id,
                        }
                    ),
                    201,
                )
            except DuplicateEmojiError as e:
                logger.info(f"跳过重复表情: {e}")
                return (
                    jsonify(
                        {
                            "message": str(e),
                            "code": "duplicate_emoji",
                            "category": category,
                            "filename": e.existing_filename,
                        }
                    ),
                    409,
                )
            except ValueError as e:
                return jsonify({"message": str(e)}), 400
            except FileNotFoundError as e:
                return jsonify({"message": str(e)}), 404
            except RuntimeError as e:
                return jsonify({"message": str(e)}), 409
        except Exception as e:
            logger.error(f"处理上传请求时出错: {e}", exc_info=True)
            return jsonify({"message": f"处理上传请求时出错: {str(e)}"}), 500

    async def _api_delete_emoji(self):
        data, error = await self._read_json_object()
        if error:
            return error
        category = data.get("category")
        image_file = data.get("image_file")
        if category and not is_safe_category_name(str(category)):
            return jsonify({"message": "分类名称非法"}), 400
        if not category or not image_file:
            return jsonify({"message": "分类和文件名不能为空"}), 400
        pack_id, error = self._resolve_webui_write_pack(data)
        if error:
            return error

        def mutate():
            deleted = delete_emoji_from_category(category, image_file, pack_id or None)
            if deleted:
                self._invalidate_pack_semantics(pack_id)
            return deleted

        try:
            deleted = await self._run_pack_mutation(pack_id, "删除表情图片", mutate)
        except RuntimeError as exc:
            return jsonify({"message": str(exc)}), 409
        if deleted:
            return (
                jsonify(
                    {
                        "message": "表情删除成功",
                        "category": category,
                        "filename": image_file,
                    }
                ),
                200,
            )
        return jsonify({"message": "表情未找到"}), 404

    async def _api_batch_delete_emojis(self):
        data, error = await self._read_json_object()
        if error:
            return error
        category = data.get("category")
        image_files = data.get("image_files")
        if category and not is_safe_category_name(str(category)):
            return jsonify({"message": "分类名称非法"}), 400
        if not category or not isinstance(image_files, list) or not image_files:
            return jsonify({"message": "分类和文件名列表不能为空"}), 400
        pack_id, error = self._resolve_webui_write_pack(data)
        if error:
            return error

        def mutate():
            delete_result = batch_delete_emojis(category, image_files, pack_id or None)
            if delete_result.get("deleted_files"):
                self._invalidate_pack_semantics(pack_id)
            return delete_result

        try:
            result = await self._run_pack_mutation(pack_id, "批量删除表情图片", mutate)
        except RuntimeError as exc:
            return jsonify({"message": str(exc)}), 409
        if not result["category_exists"]:
            return jsonify({"message": "分类未找到"}), 404
        return (
            jsonify(
                {
                    "message": "批量删除完成",
                    "category": category,
                    "deleted_files": result["deleted_files"],
                    "missing_files": result["missing_files"],
                    "deleted_count": len(result["deleted_files"]),
                    "missing_count": len(result["missing_files"]),
                }
            ),
            200,
        )

    async def _api_move_emoji(self):
        data, error = await self._read_json_object()
        if error:
            return error
        source_category = data.get("source_category")
        target_category = data.get("target_category")
        image_file = data.get("image_file")
        if (
            source_category
            and target_category
            and not all(
                is_safe_category_name(str(value))
                for value in (source_category, target_category)
            )
        ):
            return jsonify({"message": "分类名称非法"}), 400
        if not source_category or not target_category or not image_file:
            return jsonify({"message": "源分类、目标分类和文件名不能为空"}), 400
        if source_category == target_category:
            return jsonify({"message": "源分类和目标分类不能相同"}), 400
        pack_id, error = self._resolve_webui_write_pack(data)
        if error:
            return error

        def mutate():
            move_result = move_emoji_to_category(
                source_category, image_file, target_category, pack_id or None
            )
            if move_result.get("moved"):
                self._invalidate_pack_semantics(pack_id)
            return move_result

        try:
            result = await self._run_pack_mutation(pack_id, "移动表情图片", mutate)
        except RuntimeError as exc:
            return jsonify({"message": str(exc)}), 409
        if not result["source_category_exists"]:
            return jsonify({"message": "源分类未找到"}), 404
        if result["conflict"]:
            return jsonify({"message": "目标文件已存在"}), 409
        if result["missing"]:
            return jsonify({"message": "表情未找到"}), 404
        return (
            jsonify(
                {
                    "message": "表情移动成功",
                    "source_category": result["source_category"],
                    "target_category": result["target_category"],
                    "filename": result["filename"],
                }
            ),
            200,
        )

    async def _api_transfer_pack_images(self):
        """持有两个表情包操作锁时预览或执行传输。

        Returns:
            分类方案、每张图片的结果，或校验、冲突响应。
        """
        locked = []
        manager = getattr(self, "semantic_task_manager", None)
        try:
            data = await request.get_json()
            if not isinstance(data, dict):
                raise ValueError("请求格式无效")
            installed = {pack["id"] for pack in list_installed_packs()}
            pack_ids = [data.get("source_pack_id"), data.get("target_pack_id")]
            if any(
                not isinstance(pack_id, str) or pack_id not in installed
                for pack_id in pack_ids
            ):
                raise ValueError("请选择已安装的来源和目标表情包")
            if manager is None:
                raise RuntimeError("表情包任务管理器尚未就绪，请稍后重试")
            for pack_id in sorted(set(pack_ids)):
                manager.begin_external_pack_operation(pack_id, "跨表情包移动")
                locked.append(pack_id)
            worker = asyncio.create_task(
                asyncio.to_thread(transfer_pack_images, PACKS_DIR, data)
            )
            try:
                result = await asyncio.shield(worker)
            except asyncio.CancelledError:
                try:
                    await asyncio.shield(worker)
                except Exception:
                    pass
                raise
            finally:
                if not data.get("preview", True):
                    category_snapshots.cache_clear()
            if (
                result.get("moved")
                and self._resolve_runtime_pack_context().get("pack_id") in pack_ids
            ):
                try:
                    await self.reload_emotions()
                except Exception:
                    result["warnings"].append(
                        "图片已移动，运行时分类刷新失败，请刷新或重启插件"
                    )
            return jsonify(result), 200
        except (ValueError, FileNotFoundError) as exc:
            return jsonify({"message": str(exc)}), 400
        except RuntimeError as exc:
            return jsonify({"message": str(exc)}), 409
        except OSError:
            logger.exception("准备跨包图片传输失败")
            return jsonify({"message": "分类配置无法保存，尚未执行图片移动"}), 500
        finally:
            for pack_id in reversed(locked):
                manager.end_external_pack_operation(pack_id)

    async def _api_batch_move_emojis(self):
        data, error = await self._read_json_object()
        if error:
            return error
        source_category = data.get("source_category")
        target_category = data.get("target_category")
        image_files = data.get("image_files")
        if (
            source_category
            and target_category
            and not all(
                is_safe_category_name(str(value))
                for value in (source_category, target_category)
            )
        ):
            return jsonify({"message": "分类名称非法"}), 400
        if (
            not source_category
            or not target_category
            or not isinstance(image_files, list)
            or not image_files
        ):
            return jsonify({"message": "源分类、目标分类和文件名列表不能为空"}), 400
        if source_category == target_category:
            return jsonify({"message": "源分类和目标分类不能相同"}), 400
        pack_id, error = self._resolve_webui_write_pack(data)
        if error:
            return error

        def mutate():
            move_result = batch_move_emojis(
                source_category, image_files, target_category, pack_id or None
            )
            if move_result.get("moved_files"):
                self._invalidate_pack_semantics(pack_id)
            return move_result

        try:
            result = await self._run_pack_mutation(pack_id, "批量移动表情图片", mutate)
        except RuntimeError as exc:
            return jsonify({"message": str(exc)}), 409
        if not result["source_category_exists"]:
            return jsonify({"message": "源分类未找到"}), 404
        return (
            jsonify(
                {
                    "message": "批量移动完成",
                    "source_category": source_category,
                    "target_category": target_category,
                    "moved_files": result["moved_files"],
                    "missing_files": result["missing_files"],
                    "conflicting_files": result["conflicting_files"],
                    "moved_count": len(result["moved_files"]),
                    "missing_count": len(result["missing_files"]),
                    "conflict_count": len(result["conflicting_files"]),
                }
            ),
            200,
        )

    async def _api_batch_copy_emojis(self):
        data, error = await self._read_json_object()
        if error:
            return error
        source_category = data.get("source_category")
        target_category = data.get("target_category")
        image_files = data.get("image_files")
        if (
            source_category
            and target_category
            and not all(
                is_safe_category_name(str(value))
                for value in (source_category, target_category)
            )
        ):
            return jsonify({"message": "分类名称非法"}), 400
        if (
            not source_category
            or not target_category
            or not isinstance(image_files, list)
            or not image_files
        ):
            return jsonify({"message": "源分类、目标分类和文件名列表不能为空"}), 400
        pack_id, error = self._resolve_webui_write_pack(data)
        if error:
            return error

        def mutate():
            copy_result = batch_copy_emojis(
                source_category, image_files, target_category, pack_id or None
            )
            if copy_result.get("copied_files"):
                self._invalidate_pack_semantics(pack_id)
            return copy_result

        try:
            result = await self._run_pack_mutation(pack_id, "批量复制表情图片", mutate)
        except RuntimeError as exc:
            return jsonify({"message": str(exc)}), 409
        if not result["source_category_exists"]:
            return jsonify({"message": "源分类未找到"}), 404
        return (
            jsonify(
                {
                    "message": "批量复制完成",
                    "source_category": source_category,
                    "target_category": target_category,
                    "copied_files": result["copied_files"],
                    "missing_files": result["missing_files"],
                    "conflicting_files": result["conflicting_files"],
                    "copied_count": len(result["copied_files"]),
                    "missing_count": len(result["missing_files"]),
                    "conflict_count": len(result["conflicting_files"]),
                }
            ),
            200,
        )

    async def _api_clear_all_emojis(self):
        data, error = await self._read_json_object(allow_empty=True)
        if error:
            return error
        pack_id, error = self._resolve_webui_write_pack(data)
        if error:
            return error

        def mutate():
            clear_result = clear_all_emojis(pack_id or None)
            if any(clear_result.get("deleted_by_category", {}).values()):
                self._invalidate_pack_semantics(pack_id)
            return clear_result

        try:
            result = await self._run_pack_mutation(pack_id, "清空全部表情图片", mutate)
        except RuntimeError as exc:
            return jsonify({"message": str(exc)}), 409
        deleted_count = sum(result["deleted_by_category"].values())
        return (
            jsonify(
                {
                    "message": "所有表情已清空",
                    "deleted_by_category": result["deleted_by_category"],
                    "deleted_count": deleted_count,
                    "affected_categories": len(result["deleted_by_category"]),
                }
            ),
            200,
        )

    async def _api_get_emotions(self):
        try:
            view_context, error = self._resolve_webui_read_pack_context()
            if error:
                return error
            if view_context:
                descriptions = await asyncio.to_thread(
                    self._load_pack_descriptions, view_context
                )
            else:
                descriptions = await asyncio.to_thread(
                    self.category_manager.get_descriptions
                )
            return jsonify(descriptions)
        except Exception as e:
            logger.error(f"获取标签描述失败: {e}")
            return jsonify({"error": "获取标签描述失败"}), 500

    async def _api_delete_category(self):
        try:
            data, error = await self._read_json_object()
            if error:
                return error
            category = data.get("category")
            if not category:
                return jsonify({"message": "分类不能为空"}), 400
            pack_id, error = self._resolve_webui_write_pack(data)
            if error:
                return error
            deleted = await self._run_pack_mutation(
                pack_id,
                "删除表情分类",
                lambda: self._category_manager_for(pack_id).delete_category(category),
            )
            if deleted:
                self._reload_personas()
                return jsonify({"message": "分类删除成功"}), 200
            return jsonify({"message": "分类删除失败"}), 500
        except RuntimeError as e:
            return jsonify({"message": str(e)}), 409
        except Exception as e:
            return jsonify({"message": f"分类删除失败: {str(e)}"}), 500

    async def _api_clear_category(self):
        data, error = await self._read_json_object()
        if error:
            return error
        category = data.get("category")
        if category and not is_safe_category_name(str(category)):
            return jsonify({"message": "分类名称非法"}), 400
        if not category:
            return jsonify({"message": "分类不能为空"}), 400
        pack_id, error = self._resolve_webui_write_pack(data)
        if error:
            return error

        def mutate():
            clear_result = clear_category_emojis(category, pack_id or None)
            if clear_result.get("deleted_files"):
                self._invalidate_pack_semantics(pack_id)
            return clear_result

        try:
            result = await self._run_pack_mutation(pack_id, "清空表情分类", mutate)
        except RuntimeError as exc:
            return jsonify({"message": str(exc)}), 409
        if not result["category_exists"]:
            return jsonify({"message": "分类未找到"}), 404
        return (
            jsonify(
                {
                    "message": "分类表情已清空",
                    "category": category,
                    "deleted_files": result["deleted_files"],
                    "deleted_count": len(result["deleted_files"]),
                }
            ),
            200,
        )

    async def _api_restore_category(self):
        try:
            data, error = await self._read_json_object()
            if error:
                return error
            category = data.get("category")
            description = data.get("description", "请添加描述")
            if not category:
                return jsonify({"message": "分类不能为空"}), 400
            pack_id, error = self._resolve_webui_write_pack(data)
            if error:
                return error
            created = await self._run_pack_mutation(
                pack_id,
                "创建表情分类",
                lambda: self._category_manager_for(pack_id).create_category(
                    category, description
                ),
            )
            if created:
                self._reload_personas()
                return (
                    jsonify({"message": "分类创建成功", "description": description}),
                    200,
                )
            return jsonify({"message": "分类创建失败"}), 500
        except RuntimeError as e:
            return jsonify({"message": str(e)}), 409
        except Exception as e:
            return jsonify({"message": f"分类创建失败: {str(e)}"}), 500

    async def _api_rename_category(self):
        try:
            data, error = await self._read_json_object()
            if error:
                return error
            old_name = data.get("old_name")
            new_name = data.get("new_name")
            if not old_name or not new_name:
                return jsonify({"message": "旧分类名和新分类名不能为空"}), 400
            pack_id, error = self._resolve_webui_write_pack(data)
            if error:
                return error
            renamed = await self._run_pack_mutation(
                pack_id,
                "重命名表情分类",
                lambda: self._category_manager_for(pack_id).rename_category(
                    old_name, new_name
                ),
            )
            if renamed:
                self._reload_personas()
                return jsonify({"message": "分类重命名成功"}), 200
            return jsonify({"message": "分类重命名失败"}), 500
        except RuntimeError as e:
            return jsonify({"message": str(e)}), 409
        except Exception as e:
            return jsonify({"message": f"分类重命名失败: {str(e)}"}), 500

    async def _api_update_description(self):
        try:
            data, error = await self._read_json_object()
            if error:
                return error
            category = data.get("tag")
            description = data.get("description")
            if not category or not description:
                return jsonify({"message": "分类和描述不能为空"}), 400
            pack_id, error = self._resolve_webui_write_pack(data)
            if error:
                return error
            updated = await self._run_pack_mutation(
                pack_id,
                "更新表情分类描述",
                lambda: self._category_manager_for(pack_id).update_description(
                    category, description
                ),
            )
            if updated:
                self._reload_personas()
                return jsonify({"category": category, "description": description}), 200
            return jsonify({"message": "更新分类描述失败"}), 500
        except RuntimeError as e:
            return jsonify({"message": str(e)}), 409
        except Exception as e:
            return jsonify({"message": f"更新分类描述失败: {str(e)}"}), 500

    async def _api_remove_from_config(self):
        try:
            data, error = await self._read_json_object()
            if error:
                return error
            category = data.get("category")
            if not category:
                return jsonify({"message": "分类不能为空"}), 400
            pack_id, error = self._resolve_webui_write_pack(data)
            if error:
                return error
            removed = await self._run_pack_mutation(
                pack_id,
                "移除表情分类配置",
                lambda: self._category_manager_for(pack_id).remove_from_config(
                    category
                ),
            )
            if removed:
                self._reload_personas()
                return jsonify({"message": "已从配置中移除分类"}), 200
            return jsonify({"message": "从配置中移除分类失败"}), 500
        except RuntimeError as e:
            return jsonify({"message": str(e)}), 409
        except Exception as e:
            return jsonify({"message": f"从配置中移除分类失败: {str(e)}"}), 500

    async def _api_sync_status(self):
        try:
            view_context, error = self._resolve_webui_read_pack_context()
            if error:
                return error
            missing_in_config, deleted_categories = await asyncio.to_thread(
                lambda: self._category_manager_for(
                    view_context["pack_id"] if view_context else "",
                    ensure_files=False,
                ).get_sync_status()
            )
            return jsonify(
                {
                    "status": "ok",
                    "missing_in_config": missing_in_config,
                    "deleted_categories": deleted_categories,
                    "differences": {
                        "missing_in_config": missing_in_config,
                        "deleted_categories": deleted_categories,
                    },
                }
            )
        except Exception as e:
            logger.error(f"获取同步状态失败: {e}")
            return jsonify({"error": "获取同步状态失败"}), 500

    async def _api_sync_config(self):
        try:
            data, error = await self._read_json_object(allow_empty=True)
            if error:
                return error
            pack_id, error = self._resolve_webui_write_pack(data)
            if error:
                return error
            logger.info("开始同步配置...")
            synced = await self._run_pack_mutation(
                pack_id,
                "同步表情分类配置",
                lambda: self._category_manager_for(pack_id).sync_with_filesystem(),
            )
            if synced:
                self._reload_personas()
                logger.info("配置同步成功")
                return jsonify({"message": "配置同步成功"}), 200
            logger.warning("配置同步失败")
            return jsonify({"message": "配置同步失败"}), 500
        except RuntimeError as e:
            return jsonify({"message": str(e)}), 409
        except Exception as e:
            logger.error(f"配置同步失败: {e}")
            return jsonify({"message": f"配置同步失败: {str(e)}"}), 500

    def _get_provider_label(self) -> str:
        if self.img_sync_provider_type == "lsky":
            return "兰空图床（开源版 2.x）"
        if self.img_sync_provider_type == "cloudflare_r2":
            return "Cloudflare R2"
        if self.img_sync_provider_type == "stardots":
            return "StarDots"
        if self.img_sync_provider_type == "webdav":
            return "WebDAV"
        if self.img_sync and hasattr(self.img_sync, "provider"):
            return self.img_sync.provider.__class__.__name__
        return "未知图床"

    @staticmethod
    def _resolve_requested_sync_pack_id(payload: dict | None = None) -> str:
        managed_pack_id = str(request.args.get("managed_pack_id") or "").strip()
        if managed_pack_id:
            return managed_pack_id
        if isinstance(payload, dict):
            for key in ("managed_pack_id", "pack_id"):
                value = str(payload.get(key) or "").strip()
                if value:
                    return value
        return ""

    def _get_img_host_sync_task_status(self) -> dict:
        """提供工作进程进度，仅在进程退出后释放表情包锁。

        Returns:
            当前或最近一次已完成的同步状态。
        """
        if not self.img_sync:
            self._finish_img_host_local_operation()
            return {
                "available": False,
                "running": False,
                "completed": True,
                "success": False,
                "message": "图床服务未配置",
            }
        status = self.img_sync.get_task_status()
        status["managed_pack_id"] = getattr(self, "_img_sync_pack_id", "")
        if not status["running"]:
            previous = self._last_img_host_sync_task_status or {}
            if status.get("task_id") and (
                previous.get("task_id") != status["task_id"] or previous.get("running")
            ):
                self._invalidate_img_host_status_cache()
            self._finish_img_host_local_operation()
            self._last_img_host_sync_task_status = dict(status)
        return status

    def _ensure_img_host_status_cache(self) -> dict[str, dict]:
        cache = getattr(self, "_img_host_sync_status_cache", None)
        if isinstance(cache, dict):
            return cache
        cache = {}
        self._img_host_sync_status_cache = cache
        return cache

    def _invalidate_img_host_status_cache(self, pack_id: str | None = None) -> None:
        cache = self._ensure_img_host_status_cache()
        if not pack_id:
            cache.clear()
            return
        target_pack_id = str(pack_id).strip()
        keys_to_remove = [key for key in cache if key.startswith(f"{target_pack_id}::")]
        for key in keys_to_remove:
            cache.pop(key, None)

    def _get_img_host_status_cache_ttl(self) -> int:
        raw_value = self._read_config_value(
            ("sync", "status_cache_ttl_seconds"),
            default=IMG_HOST_STATUS_CACHE_TTL_SECONDS,
        )
        try:
            ttl = int(raw_value)
        except (TypeError, ValueError):
            return IMG_HOST_STATUS_CACHE_TTL_SECONDS
        return max(0, min(ttl, 300))

    @staticmethod
    def _make_img_host_status_cache_key(pack_id: str, local_dir: Path | str) -> str:
        normalized_pack_id = str(pack_id or "").strip() or "__default__"
        normalized_local_dir = str(local_dir or "").replace("\\", "/").rstrip("/")
        return f"{normalized_pack_id}::{normalized_local_dir}"

    def _start_img_host_sync_task(self, task: str, pack_id: str | None = None) -> dict:
        sync_client = self._ensure_img_sync_for_pack(pack_id)
        if not sync_client:
            raise RuntimeError("图床服务未配置")

        status = self._get_img_host_sync_task_status()
        if not status.get("available", False):
            raise RuntimeError(status.get("message") or "图床服务未配置")
        if status.get("running"):
            raise RuntimeError("已有同步任务正在运行，请等待当前任务完成")

        effective_pack_id = str(
            getattr(self, "_img_sync_pack_id", "")
            or pack_id
            or self._resolve_runtime_pack_context().get("pack_id")
        ).strip()
        self._invalidate_img_host_status_cache(effective_pack_id or pack_id)
        self._last_img_host_sync_task_status = None
        changes_local_files = task in {"overwrite_from_remote", "download"}
        manager = getattr(self, "semantic_task_manager", None)
        if changes_local_files and manager is not None and effective_pack_id:
            operation_name = (
                "从远端覆盖本地表情包"
                if task == "overwrite_from_remote"
                else "从图床下载表情包"
            )
            manager.begin_external_pack_operation(effective_pack_id, operation_name)
            self._img_host_local_operation = {
                "pack_id": effective_pack_id,
                "operation": operation_name,
                "finishing": False,
            }
        try:
            sync_client.sync_process = sync_client._start_sync_process(task)

            async def _monitor_img_host_sync() -> None:
                joined = False
                try:
                    await asyncio.to_thread(sync_client.sync_process.join)
                    joined = True
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    logger.error("等待图床同步进程结束失败: %s", exc, exc_info=True)
                finally:
                    await self._finish_img_host_local_operation_async()
                if joined:
                    self._get_img_host_sync_task_status()

            # 即使浏览器断开，也要在工作线程刷新语义元数据并释放表情包操作。
            monitor = asyncio.create_task(_monitor_img_host_sync())
            self._img_host_sync_monitor = monitor
        except Exception:
            if changes_local_files:
                self._finish_img_host_local_operation(skip_invalidation=True)
            raise
        return self._get_img_host_sync_task_status()

    async def _api_img_host_sync_status(self):
        try:
            pack_id = self._resolve_requested_sync_pack_id()
            sync_client = self._ensure_img_sync_for_pack(pack_id)
            if not sync_client:
                return jsonify({"error": "图床服务未配置"}), 400

            task_status = self._get_img_host_sync_task_status()
            cache_ttl = self._get_img_host_status_cache_ttl()
            resolved_pack_id = str(
                getattr(self, "_img_sync_pack_id", "") or pack_id
            ).strip()
            cache_key = self._make_img_host_status_cache_key(
                resolved_pack_id, getattr(sync_client, "local_dir", "")
            )
            cache_store = self._ensure_img_host_status_cache()
            now = time.monotonic()
            if not task_status.get("running") and cache_ttl > 0:
                cached_entry = cache_store.get(cache_key)
                if (
                    cached_entry
                    and (now - cached_entry.get("created_at", 0.0)) < cache_ttl
                ):
                    cached_payload = dict(cached_entry.get("payload") or {})
                    cached_payload["status_cache_hit"] = True
                    cached_payload["status_cache_ttl"] = cache_ttl
                    return jsonify(cached_payload)

            status = await asyncio.to_thread(sync_client.check_status)
            status["upload_count"] = len(status.get("to_upload", []))
            status["download_count"] = len(status.get("to_download", []))
            status["remote_extra_count"] = len(status.get("to_delete_remote", []))
            status["local_extra_count"] = len(status.get("to_delete_local", []))
            status["provider_label"] = self._get_provider_label()
            status["status_cache_hit"] = False
            status["status_cache_ttl"] = cache_ttl
            if resolved_pack_id:
                status["managed_pack_id"] = resolved_pack_id

            if not task_status.get("running") and cache_ttl > 0:
                cache_store[cache_key] = {
                    "created_at": now,
                    "payload": dict(status),
                }
            return jsonify(status)
        except FileNotFoundError as e:
            return jsonify({"error": str(e)}), 404
        except ValueError as e:
            return jsonify({"error": str(e)}), 400
        except Exception as e:
            error_text = str(e)
            lower_error_text = error_text.lower()
            is_rate_limited = any(
                keyword in lower_error_text
                for keyword in (
                    "exceed times limit",
                    "rate limit",
                    "too many requests",
                    "调用频次",
                    "调用次数",
                    "请求频率",
                )
            )
            if is_rate_limited:
                return (
                    jsonify(
                        {
                            "error": "图床接口触发频率限制，请稍后再试",
                            "details": error_text,
                        }
                    ),
                    429,
                )
            return jsonify({"error": error_text}), 500

    async def _api_img_host_sync_upload(self):
        try:
            payload = await request.get_json(silent=True)
            pack_id = self._resolve_requested_sync_pack_id(payload)
            if not self._ensure_img_sync_for_pack(pack_id):
                return jsonify({"message": "图床服务未配置"}), 400
            task_status = self._start_img_host_sync_task("upload", pack_id=pack_id)
            return jsonify({"success": True, "task": task_status})
        except FileNotFoundError as e:
            return jsonify({"message": str(e)}), 404
        except ValueError as e:
            return jsonify({"message": str(e)}), 400
        except Exception as e:
            status_code = (
                409
                if any(
                    marker in str(e)
                    for marker in ("已有同步任务", "语义任务", "语义队列")
                )
                else 500
            )
            return jsonify({"message": str(e)}), status_code

    async def _api_img_host_sync_overwrite_to_remote(self):
        try:
            payload = await request.get_json(silent=True)
            pack_id = self._resolve_requested_sync_pack_id(payload)
            if not self._ensure_img_sync_for_pack(pack_id):
                return jsonify({"message": "图床服务未配置"}), 400
            task_status = self._start_img_host_sync_task(
                "overwrite_to_remote", pack_id=pack_id
            )
            return jsonify({"success": True, "task": task_status})
        except FileNotFoundError as e:
            return jsonify({"message": str(e)}), 404
        except ValueError as e:
            return jsonify({"message": str(e)}), 400
        except Exception as e:
            status_code = (
                409
                if any(
                    marker in str(e)
                    for marker in ("已有同步任务", "语义任务", "语义队列")
                )
                else 500
            )
            return jsonify({"message": str(e)}), status_code

    async def _api_img_host_sync_overwrite_from_remote(self):
        try:
            payload = await request.get_json(silent=True)
            pack_id = self._resolve_requested_sync_pack_id(payload)
            if not self._ensure_img_sync_for_pack(pack_id):
                return jsonify({"message": "图床服务未配置"}), 400
            task_status = self._start_img_host_sync_task(
                "overwrite_from_remote", pack_id=pack_id
            )
            return jsonify({"success": True, "task": task_status})
        except FileNotFoundError as e:
            return jsonify({"message": str(e)}), 404
        except ValueError as e:
            return jsonify({"message": str(e)}), 400
        except Exception as e:
            status_code = (
                409
                if any(
                    marker in str(e)
                    for marker in ("已有同步任务", "语义任务", "语义队列")
                )
                else 500
            )
            return jsonify({"message": str(e)}), status_code

    async def _api_img_host_sync_download(self):
        try:
            payload = await request.get_json(silent=True)
            pack_id = self._resolve_requested_sync_pack_id(payload)
            if not self._ensure_img_sync_for_pack(pack_id):
                return jsonify({"message": "图床服务未配置"}), 400
            task_status = self._start_img_host_sync_task("download", pack_id=pack_id)
            return jsonify({"success": True, "task": task_status})
        except FileNotFoundError as e:
            return jsonify({"message": str(e)}), 404
        except ValueError as e:
            return jsonify({"message": str(e)}), 400
        except Exception as e:
            status_code = (
                409
                if any(
                    marker in str(e)
                    for marker in ("已有同步任务", "语义任务", "语义队列")
                )
                else 500
            )
            return jsonify({"message": str(e)}), status_code

    async def _api_img_host_sync_task_status(self):
        return jsonify(self._get_img_host_sync_task_status())

    async def _api_img_host_sync_cancel(self):
        """取消当前图片传输，不阻塞事件循环。"""
        payload = await request.get_json(silent=True)
        pack_id = self._resolve_requested_sync_pack_id(payload)
        if pack_id and pack_id != getattr(self, "_img_sync_pack_id", ""):
            return jsonify({"message": "当前同步任务属于其他表情包"}), 409
        if self.img_sync:
            await asyncio.to_thread(self.img_sync.stop_sync)
        return jsonify(self._get_img_host_sync_task_status())

    async def _api_img_host_sync_progress(self):
        async def generate():
            while True:
                status = self._get_img_host_sync_task_status()
                yield f"data: {json.dumps(status)}\n\n"
                if status.get("completed"):
                    return
                if status.get("running"):
                    await asyncio.sleep(1)
                else:
                    return

        response = await make_response(
            generate(),
            {
                "Content-Type": "text/event-stream",
                "Cache-Control": "no-cache",
                "Connection": "keep-alive",
            },
        )
        response.timeout = None
        return response

    async def _api_serve_meme_image(self):
        category = request.args.get("category", "")
        filename = request.args.get("filename", "")
        if (
            not is_safe_category_name(category)
            or not is_safe_category_name(filename)
            or Path(filename).suffix.lower() not in pack_storage.IMAGE_EXTENSIONS
        ):
            return jsonify({"message": "Invalid image path"}), 400
        view_context = self._resolve_webui_pack_view_context()
        if request.args.get("managed_pack_id") and view_context is None:
            return jsonify({"message": "Pack not found"}), 404
        memes_root = (
            view_context["memes_dir"].resolve()
            if view_context
            else Path(self._resolve_runtime_pack_context()["memes_dir"]).resolve()
        )
        file_path = (memes_root / category / filename).resolve()
        try:
            file_path.relative_to(memes_root)
        except ValueError:
            return jsonify({"status": "error", "message": "非法路径"}), 403
        if not file_path.is_file():
            return jsonify({"status": "error", "message": "文件不存在"}), 404
        response = await send_file(
            str(file_path), mimetype=IMAGE_MIME_TYPES[Path(filename).suffix.lower()]
        )
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Content-Security-Policy"] = "default-src 'none'; sandbox"
        return response

    @staticmethod
    def _preview_revision(file_path: Path) -> str:
        """不读取图片字节，确定文件身份与预览生成方案。

        Args:
            file_path: 已解析的图片路径。

        Returns:
            根据文件身份、元数据及生成方案版本得到的不透明修订号。
        """
        stat = file_path.stat()
        identity = (
            f"{file_path}:{stat.st_mtime_ns}:{stat.st_ctime_ns}:{stat.st_size}:"
            f"{PREVIEW_IMAGE_MAX_DIMENSION}:webp82-v1"
        )
        return hashlib.sha256(identity.encode()).hexdigest()

    async def _api_preview_manifest(self):
        """返回当前文件修订号及共享预览并发设置。

        Returns:
            不缓存且限定表情包范围的预览清单。
        """
        context = self._resolve_webui_pack_view_context()
        if request.args.get("managed_pack_id") and context is None:
            return jsonify({"message": "Pack not found"}), 404
        context = context or self._resolve_runtime_pack_context()
        root = Path(context["memes_dir"]).resolve()

        def scan():
            # 目录遍历和文件状态查询不能阻塞事件循环。
            versions = {}
            for category, filenames in self._scan_pack_emojis(root).items():
                for filename in filenames:
                    path = (root / category / filename).resolve()
                    if not path.is_relative_to(root):
                        continue
                    try:
                        versions[f"{category}/{filename}"] = self._preview_revision(
                            path
                        )
                    except OSError:
                        continue
            return versions

        concurrency = self._read_config_value(
            ("webui", "preview_concurrency"), default=2
        )
        if type(concurrency) is not int or not 1 <= concurrency <= 8:
            concurrency = 2
        response = jsonify(
            {
                "pack_id": context["pack_id"],
                "concurrency": concurrency,
                "versions": await asyncio.to_thread(scan),
            }
        )
        response.headers["Cache-Control"] = "no-store"
        return response

    async def _api_get_meme_image_data(self):
        category = request.args.get("category", "")
        filename = request.args.get("filename", "")
        if (
            not is_safe_category_name(category)
            or not is_safe_category_name(filename)
            or Path(filename).suffix.lower() not in pack_storage.IMAGE_EXTENSIONS
        ):
            return jsonify({"message": "Invalid image path"}), 400
        size = request.args.get("size", "preview")
        if size not in {"preview", "original"}:
            return jsonify({"message": "Invalid preview size"}), 400
        view_context = self._resolve_webui_pack_view_context()
        if request.args.get("managed_pack_id") and view_context is None:
            return jsonify({"message": "Pack not found"}), 404
        memes_root = (
            view_context["memes_dir"].resolve()
            if view_context
            else Path(self._resolve_runtime_pack_context()["memes_dir"]).resolve()
        )
        file_path = (memes_root / category / filename).resolve()

        try:
            file_path.relative_to(memes_root)
        except ValueError:
            return jsonify({"status": "error", "message": "Invalid path"}), 403

        if not file_path.exists() or not file_path.is_file():
            return jsonify({"status": "error", "message": "File not found"}), 404

        revision = self._preview_revision(file_path)
        requested_revision = request.args.get("v", "")
        if requested_revision and requested_revision != revision:
            return (
                jsonify({"message": "Image changed; reload the preview"}),
                409,
                {"Cache-Control": "no-store"},
            )
        cache_headers = {
            "Cache-Control": (
                "private, max-age=86400" if requested_revision else "private, no-cache"
            ),
            "Vary": "Authorization",
            "ETag": f'"{revision}-{size}"',
        }
        if request.if_none_match.contains(f"{revision}-{size}"):
            return "", 304, cache_headers

        max_bytes = (
            MAX_ORIGINAL_IMAGE_BYTES if size == "original" else MAX_PREVIEW_IMAGE_BYTES
        )
        file_size = file_path.stat().st_size
        if file_size > max_bytes:
            return (
                jsonify(
                    {
                        "status": "error",
                        "message": "Image is too large to preview in the plugin page",
                        "size": file_size,
                        "max_size": max_bytes,
                    }
                ),
                413,
            )

        mime_type = IMAGE_MIME_TYPES[Path(filename).suffix.lower()]
        if size == "preview" and mime_type != "image/gif":
            try:
                data_url, mime_type = await asyncio.to_thread(
                    self._build_preview_data_url, file_path
                )
            except Exception as exc:
                logger.warning(f"生成预览缩略图失败，回退原图数据: {exc}")
                data_url = await asyncio.to_thread(
                    self._build_file_data_url, file_path, mime_type
                )
        else:
            data_url = await asyncio.to_thread(
                self._build_file_data_url, file_path, mime_type
            )

        # 读取期间版本发生变化时，不能按旧版本缓存字节。
        if self._preview_revision(file_path) != revision:
            return (
                jsonify({"message": "Image changed; reload the preview"}),
                409,
                {"Cache-Control": "no-store"},
            )
        response = jsonify(
            {
                "category": category,
                "filename": filename,
                "mime_type": mime_type,
                "size": file_size,
                "data_url": data_url,
            }
        )
        response.headers.update(cache_headers)
        return response

    async def _api_get_meme_image_semantic(self):
        category = str(request.args.get("category", "") or "").strip()
        filename = str(request.args.get("filename", "") or "").strip()
        if not self._safe_semantic_image_name(
            category
        ) or not self._safe_semantic_image_name(filename):
            return jsonify({"message": "分类或文件名无效"}), 400
        view_context = self._resolve_webui_pack_view_context()
        if request.args.get("managed_pack_id") and view_context is None:
            return jsonify({"message": "Pack not found"}), 404
        memes_root = (
            view_context["memes_dir"].resolve()
            if view_context
            else Path(self._resolve_runtime_pack_context()["memes_dir"]).resolve()
        )
        pack_dir = (
            view_context["pack_dir"].resolve()
            if view_context
            else memes_root.parent.resolve()
        )
        pack_id = str(
            (view_context or {}).get("pack_id") or pack_dir.name or ""
        ).strip()
        requested_file_path = memes_root / category / filename
        if requested_file_path.is_symlink():
            return jsonify({"message": "不允许通过符号链接读取图片语义"}), 400
        file_path = requested_file_path.resolve()

        try:
            file_path.relative_to(memes_root)
        except ValueError:
            return jsonify({"message": "图片路径无效"}), 403
        if not file_path.is_file():
            return jsonify({"message": "图片不存在"}), 404

        try:
            detail = await asyncio.to_thread(
                get_image_semantic_detail, pack_dir, file_path
            )
            return jsonify(
                {
                    "pack_id": pack_id,
                    "category": category,
                    "filename": filename,
                    "semantic": detail,
                }
            )
        except (FileNotFoundError, ValueError) as exc:
            return jsonify({"message": str(exc)}), 400
        except Exception as exc:
            logger.error("读取图片语义失败: %s", exc, exc_info=True)
            return jsonify({"message": "读取图片语义失败"}), 500

    @staticmethod
    def _safe_semantic_image_name(value: str) -> bool:
        normalized = str(value or "").strip()
        return bool(
            normalized
            and normalized not in {".", ".."}
            and Path(normalized).name == normalized
            and "/" not in normalized
            and "\\" not in normalized
        )

    async def _semantic_image_edit_request(
        self, data: dict[str, Any]
    ) -> tuple[str, str, str, Path]:
        pack_id = await self._semantic_request_pack_id(data)
        expected_pack_id = str(data.get("expected_pack_id") or "").strip()
        if not expected_pack_id:
            raise ValueError("缺少图包编辑快照，请重新打开图片后再操作")
        if expected_pack_id != pack_id:
            raise RuntimeError("当前图包已经切换，请重新打开图片后再编辑")
        expected_digest = str(data.get("expected_content_sha256") or "").strip().lower()
        expected_entry_id = str(data.get("expected_entry_id") or "").strip().lower()
        if not re.fullmatch(r"[0-9a-f]{64}", expected_digest) or not re.fullmatch(
            r"[0-9a-f]{64}", expected_entry_id
        ):
            raise ValueError("图片编辑快照无效，请重新打开图片后再操作")
        category = str(data.get("category") or "").strip()
        filename = str(data.get("filename") or "").strip()
        if not self._safe_semantic_image_name(
            category
        ) or not self._safe_semantic_image_name(filename):
            raise ValueError("分类或文件名无效")
        pack_dir = (PACKS_DIR / pack_id).resolve()
        memes_root = (pack_dir / "memes").resolve()
        requested_image_path = memes_root / category / filename
        if requested_image_path.is_symlink():
            raise ValueError("不允许通过符号链接编辑图片")
        image_path = requested_image_path.resolve()
        try:
            image_path.relative_to(memes_root)
        except ValueError as exc:
            raise ValueError("图片路径无效") from exc
        return pack_id, category, filename, image_path

    async def _api_semantic_save_image(self):
        return await self._api_semantic_save_image_impl(update_vector=False)

    async def _api_semantic_save_image_and_vector(self):
        return await self._api_semantic_save_image_impl(update_vector=True)

    async def _api_semantic_propose_image_revision(self):
        try:
            data, error = await self._read_json_object()
            if error:
                return error
            (
                pack_id,
                category,
                filename,
                image_path,
            ) = await self._semantic_image_edit_request(data)
            proposal = await self.semantic_task_manager.propose_image_semantic_revision(
                pack_id,
                image_path,
                review_instruction=str(data.get("review_instruction") or ""),
                expected_content_sha256=str(data.get("expected_content_sha256") or ""),
                expected_entry_id=str(data.get("expected_entry_id") or ""),
            )
            return jsonify(
                {
                    "message": "视觉模型已重写语义并选择分类候选；检查后请点击保存，当前语义尚未改变",
                    "pack_id": pack_id,
                    "category": category,
                    "filename": filename,
                    "proposal": proposal,
                }
            ), 200
        except FileNotFoundError as exc:
            return jsonify({"message": str(exc)}), 404
        except ValueError as exc:
            return jsonify({"message": str(exc)}), 400
        except RuntimeError as exc:
            status = 503 if "没有可用的视觉模型" in str(exc) else 409
            return jsonify({"message": str(exc)}), status
        except Exception as exc:
            logger.error("按人工复审意见生成图片语义失败: %s", exc, exc_info=True)
            return jsonify({"message": f"视觉模型生成失败：{str(exc)[:300]}"}), 502

    async def _api_semantic_save_image_impl(self, *, update_vector: bool):
        try:
            data, error = await self._read_json_object()
            if error:
                return error
            (
                pack_id,
                category,
                filename,
                image_path,
            ) = await self._semantic_image_edit_request(data)
            result = await self.semantic_task_manager.save_image_manual_semantic(
                pack_id,
                image_path,
                caption=str(data.get("caption") or ""),
                tags=data.get("tags", []),
                visible_text=str(data.get("visible_text") or ""),
                category_decision=str(data.get("category_decision") or "keep"),
                expected_content_sha256=str(data.get("expected_content_sha256") or ""),
                expected_entry_id=str(data.get("expected_entry_id") or ""),
                update_vector=update_vector,
                target_category=str(data.get("target_category") or ""),
            )
            vector_status = str(result.get("vector_update", {}).get("status") or "")
            moved = bool(result.get("moved"))
            if not update_vector:
                message = "人工语义已保存，向量等待更新"
            elif vector_status == "done":
                message = (
                    "人工语义已保存，分类已移动，当前图片向量已更新"
                    if moved
                    else "人工语义已保存，当前图片向量已更新"
                )
            else:
                base_message = str(
                    result.get("vector_update", {}).get("message")
                    or "人工语义已保存，向量等待更新"
                )
                message = f"分类已移动；{base_message}" if moved else base_message
            return jsonify(
                {
                    "message": message,
                    "pack_id": pack_id,
                    "category": category,
                    "filename": filename,
                    **result,
                }
            ), 200
        except FileExistsError as exc:
            return jsonify({"message": str(exc)}), 409
        except FileNotFoundError as exc:
            return jsonify({"message": str(exc)}), 404
        except RuntimeError as exc:
            return jsonify({"message": str(exc)}), 409
        except ValueError as exc:
            return jsonify({"message": str(exc)}), 400
        except Exception as exc:
            logger.error("保存图片人工语义失败: %s", exc, exc_info=True)
            return jsonify({"message": "保存图片人工语义失败"}), 500

    async def _api_semantic_restore_image_auto(self):
        try:
            data, error = await self._read_json_object()
            if error:
                return error
            (
                pack_id,
                category,
                filename,
                image_path,
            ) = await self._semantic_image_edit_request(data)
            detail = await self.semantic_task_manager.restore_image_auto_semantic(
                pack_id,
                image_path,
                expected_content_sha256=str(data.get("expected_content_sha256") or ""),
                expected_entry_id=str(data.get("expected_entry_id") or ""),
            )
            return jsonify(
                {
                    "message": "已放弃当前图片的人工修改，恢复为自动生成状态",
                    "pack_id": pack_id,
                    "category": category,
                    "filename": filename,
                    "semantic": detail,
                }
            ), 200
        except FileNotFoundError as exc:
            return jsonify({"message": str(exc)}), 404
        except RuntimeError as exc:
            return jsonify({"message": str(exc)}), 409
        except ValueError as exc:
            return jsonify({"message": str(exc)}), 400
        except Exception as exc:
            logger.error("恢复图片自动语义失败: %s", exc, exc_info=True)
            return jsonify({"message": "恢复图片自动语义失败"}), 500

    async def _api_semantic_reviews(self):
        try:
            pack_id = await self._semantic_request_pack_id()
            return jsonify(
                {
                    "pack_id": pack_id,
                    **get_category_review_overview(PACKS_DIR / pack_id),
                }
            ), 200
        except FileNotFoundError as exc:
            return jsonify({"message": str(exc)}), 404
        except ValueError as exc:
            return jsonify({"message": str(exc)}), 400
        except Exception as exc:
            logger.error("读取分类审核状态失败: %s", exc, exc_info=True)
            return jsonify({"message": "读取分类审核状态失败"}), 500

    async def _api_semantic_confirm_category(self):
        try:
            data, error = await self._read_json_object()
            if error:
                return error
            (
                pack_id,
                category,
                filename,
                image_path,
            ) = await self._semantic_image_edit_request(data)
            detail = await self.semantic_task_manager.confirm_category(
                pack_id,
                image_path,
                expected_content_sha256=str(data.get("expected_content_sha256") or ""),
                expected_entry_id=str(data.get("expected_entry_id") or ""),
            )
            return jsonify(
                {
                    "message": "已确认当前分类正确",
                    "pack_id": pack_id,
                    "category": category,
                    "filename": filename,
                    "semantic": detail,
                }
            ), 200
        except FileNotFoundError as exc:
            return jsonify({"message": str(exc)}), 404
        except RuntimeError as exc:
            return jsonify({"message": str(exc)}), 409
        except ValueError as exc:
            return jsonify({"message": str(exc)}), 400
        except Exception as exc:
            logger.error("确认图片分类失败: %s", exc, exc_info=True)
            return jsonify({"message": "确认图片分类失败"}), 500

    @staticmethod
    def _build_file_data_url(file_path, mime_type: str) -> str:
        with open(file_path, "rb") as image_file:
            encoded = base64.b64encode(image_file.read()).decode("ascii")
        return f"data:{mime_type};base64,{encoded}"

    @staticmethod
    def _build_preview_data_url(file_path) -> tuple[str, str]:
        resample_filter = getattr(
            getattr(PILImage, "Resampling", PILImage),
            "LANCZOS",
            PILImage.BICUBIC,
        )
        with PILImage.open(file_path) as image:
            image.thumbnail(
                (PREVIEW_IMAGE_MAX_DIMENSION, PREVIEW_IMAGE_MAX_DIMENSION),
                resample_filter,
            )
            if image.mode not in {"RGB", "RGBA"}:
                image = image.convert("RGBA")
            output = io.BytesIO()
            image.save(output, format="WEBP", quality=82, method=4)
        encoded = base64.b64encode(output.getvalue()).decode("ascii")
        return f"data:image/webp;base64,{encoded}", "image/webp"

    async def _api_list_packs(self):
        try:
            return jsonify({"packs": await asyncio.to_thread(list_installed_packs)})
        except Exception as e:
            logger.error(f"获取已安装表情包列表失败: {e}", exc_info=True)
            return jsonify({"message": f"获取已安装表情包列表失败: {str(e)}"}), 500

    async def _api_get_pack_detail(self, pack_id: str):
        try:
            return jsonify(await asyncio.to_thread(get_pack_detail, pack_id))
        except FileNotFoundError as e:
            return jsonify({"message": str(e)}), 404
        except RuntimeError as e:
            return jsonify({"message": str(e)}), 409
        except ValueError as e:
            return jsonify({"message": str(e)}), 400
        except Exception as e:
            logger.error(f"获取表情包详情失败: {e}", exc_info=True)
            return jsonify({"message": f"获取表情包详情失败: {str(e)}"}), 500

    async def _api_semantic_status(self):
        try:
            pack_id = await self._semantic_request_pack_id()
            self._get_img_host_sync_task_status()
            result = self.semantic_task_manager.status(pack_id)
            metadata = await asyncio.to_thread(
                load_metadata, PACKS_DIR / pack_id, scan_legacy=False
            )
            provider = EmbeddingAdapter(
                self.semantic_task_manager._resolve_embedding_provider(pack_id),
                str(getattr(self, "semantic_embedding_provider_id", "") or ""),
            )
            result["index_ready"] = index_is_ready(
                PLUGIN_DATA_DIR,
                pack_id,
                metadata,
                provider.provider_id,
                provider.model_name,
                provider.dimension,
            )
            result["semantic_enabled"] = bool(getattr(self, "semantic_enabled", False))
            result["semantic_config_ready"] = bool(
                not result["semantic_enabled"] or result.get("embedding_provider_ready")
            )
            manager = getattr(self, "auto_collect_manager", None)
            result["auto_collect_inbox"] = (
                await manager.pending_status(pack_id)
                if manager is not None
                else {"visible": False, "count": 0, "items": []}
            )
            return jsonify(result), 200
        except FileNotFoundError as exc:
            return jsonify({"message": str(exc)}), 404
        except ValueError as exc:
            return jsonify({"message": str(exc)}), 400
        except Exception as exc:
            logger.error("读取语义状态失败: %s", exc, exc_info=True)
            return jsonify({"message": "读取语义状态失败"}), 500

    async def _api_semantic_items(self):
        try:
            pack_id = await self._semantic_request_pack_id()
            try:
                page = max(1, int(request.args.get("page", 1) or 1))
            except (TypeError, ValueError):
                page = 1
            try:
                page_size = int(request.args.get("page_size", 20) or 20)
            except (TypeError, ValueError):
                page_size = 20
            page_size = min(100, max(10, page_size))
            all_items = await asyncio.to_thread(
                metadata_items, PACKS_DIR / pack_id, request.args.get("status")
            )
            total = len(all_items)
            total_pages = max(1, (total + page_size - 1) // page_size)
            page = min(page, total_pages)
            start = (page - 1) * page_size
            return jsonify(
                {
                    "pack_id": pack_id,
                    "items": all_items[start : start + page_size],
                    "total": total,
                    "page": page,
                    "page_size": page_size,
                    "total_pages": total_pages,
                }
            ), 200
        except (FileNotFoundError, ValueError) as exc:
            return jsonify({"message": str(exc)}), 400
        except Exception as exc:
            logger.error("读取语义记录失败: %s", exc, exc_info=True)
            return jsonify({"message": "读取语义记录失败"}), 500

    async def _api_semantic_start(self):
        try:
            data, error = await self._read_json_object(allow_empty=True)
            if error:
                return error
            pack_id = await self._semantic_request_pack_id(data)
            self._get_img_host_sync_task_status()
            external_data = (
                data.get("external_metadata")
                if isinstance(data.get("external_metadata"), dict)
                else None
            )
            external_path = data.get("external_metadata_path")
            if external_path:
                source = Path(str(external_path)).expanduser().resolve()
                allowed_roots = [PLUGIN_DATA_DIR.resolve(), TEMP_DIR.resolve()]
                if not any(
                    source == root or root in source.parents for root in allowed_roots
                ):
                    raise ValueError("外部语义文件必须位于插件数据目录或临时目录")
                external_data = import_metadata_file(source)
            result = await self.semantic_task_manager.start(
                pack_id,
                mode=str(data.get("mode") or "full"),
                force=bool(data.get("force", False)),
                concurrency=data.get("concurrency"),
                external_data=external_data,
            )
            return jsonify(result), 202
        except FileNotFoundError as exc:
            return jsonify({"message": str(exc)}), 404
        except RuntimeError as exc:
            return jsonify({"message": str(exc)}), 409
        except ValueError as exc:
            return jsonify({"message": str(exc)}), 400
        except Exception as exc:
            logger.error("启动语义任务失败: %s", exc, exc_info=True)
            return jsonify({"message": "启动语义任务失败"}), 500

    async def _api_auto_collect_inbox(self):
        """返回所选表情包的全部待处理图片。

        Returns:
            JSON 复核状态或校验错误响应。
        """
        try:
            pack_id = await self._semantic_request_pack_id()
            return jsonify(await self.auto_collect_manager.pending_status(pack_id)), 200
        except (ValueError, FileNotFoundError) as exc:
            return jsonify({"message": str(exc)}), 400

    async def _api_auto_collect_image(self):
        """提供经过身份验证且限定表情包范围的待处理图片。

        Returns:
            图片响应或校验错误响应。
        """
        try:
            pack_id = await self._semantic_request_pack_id()
            path = self.auto_collect_manager.pending_image_path(
                pack_id, str(request.args.get("id") or "")
            )
            content = await asyncio.to_thread(path.read_bytes)
            extension = await asyncio.to_thread(
                self.auto_collect_manager._validate_image, content
            )
            mime = {
                ".jpg": "image/jpeg",
                ".png": "image/png",
                ".gif": "image/gif",
                ".webp": "image/webp",
            }[extension]
            response = await send_file(
                io.BytesIO(content),
                mimetype=mime,
                attachment_filename=f"candidate{extension}",
            )
            response.headers["X-Content-Type-Options"] = "nosniff"
            return response
        except (ValueError, FileNotFoundError) as exc:
            return jsonify({"message": str(exc)}), 404

    async def _api_auto_collect_image_data(self):
        """为嵌入式仪表盘返回经过身份验证的图片数据 URL。

        Returns:
            编码为数据 URL 的原始图片字节。
        """
        try:
            pack_id = await self._semantic_request_pack_id()
            path = self.auto_collect_manager.pending_image_path(
                pack_id, str(request.args.get("id") or "")
            )
            content = await asyncio.to_thread(path.read_bytes)
            extension = await asyncio.to_thread(
                self.auto_collect_manager._validate_image, content
            )
            etag = hashlib.sha256(content).hexdigest()
            headers = {
                "Cache-Control": "private, no-cache",
                "Vary": "Authorization",
                "ETag": f'"{etag}"',
            }
            if request.if_none_match.contains(etag):
                return "", 304, headers
            mime = {
                ".jpg": "image/jpeg",
                ".png": "image/png",
                ".gif": "image/gif",
                ".webp": "image/webp",
            }[extension]
            response = jsonify(
                {
                    "data_url": f"data:{mime};base64,{base64.b64encode(content).decode('ascii')}"
                }
            )
            response.headers.update(headers)
            return response, 200
        except (ValueError, FileNotFoundError) as exc:
            return jsonify({"message": str(exc)}), 404

    async def _api_auto_collect_accept(self):
        """仅接收明确选中的已收集图片。

        Returns:
            导入数量或校验、冲突响应。
        """
        try:
            data = await request.get_json() or {}
            if not isinstance(data, dict):
                raise ValueError("请求格式无效")
            pack_id = await self._semantic_request_pack_id(data)
            result = await self.auto_collect_manager.accept_pending(
                pack_id, data.get("items")
            )
            return jsonify(result), 200
        except FileNotFoundError as exc:
            return jsonify({"message": str(exc)}), 404
        except ValueError as exc:
            return jsonify({"message": str(exc)}), 400
        except RuntimeError as exc:
            return jsonify({"message": str(exc)}), 409

    async def _api_auto_collect_discard(self):
        """丢弃选中的已收集图片，可选择记住拒收结果。

        Returns:
            丢弃数量或校验响应。
        """
        try:
            data = await request.get_json() or {}
            if not isinstance(data, dict) or not isinstance(
                data.get("remember_rejection", False), bool
            ):
                raise ValueError("请求格式无效")
            pack_id = await self._semantic_request_pack_id(data)
            result = await self.auto_collect_manager.discard_pending(
                pack_id, data.get("ids"), data.get("remember_rejection", False)
            )
            return jsonify(result), 200
        except FileNotFoundError as exc:
            return jsonify({"message": str(exc)}), 404
        except ValueError as exc:
            return jsonify({"message": str(exc)}), 400

    async def _api_semantic_import_auto_inbox(self):
        """导入当前表情包对应的自动收集待整理图片。

        Returns:
            包含导入计数的 Quart JSON 响应。
        """
        try:
            data, error = await self._read_json_object(allow_empty=True)
            if error:
                return error
            pack_id = await self._semantic_request_pack_id(data)
            manager = getattr(self, "auto_collect_manager", None)
            if manager is None:
                raise RuntimeError("自动收集管理器不可用")
            result = await manager.import_pending(pack_id)
            return jsonify(
                {
                    "message": (
                        f"已合入 {result['imported']} 张待整理图片"
                        + (
                            f"，跳过 {result['duplicates']} 张重复图片"
                            if result["duplicates"]
                            else ""
                        )
                        + (
                            f"，{result['failed']} 张处理失败"
                            if result["failed"]
                            else ""
                        )
                    ),
                    **result,
                }
            ), 200
        except FileNotFoundError as exc:
            return jsonify({"message": str(exc)}), 404
        except RuntimeError as exc:
            return jsonify({"message": str(exc)}), 409
        except ValueError as exc:
            return jsonify({"message": str(exc)}), 400
        except Exception as exc:
            logger.error(
                "[meme_manager] 导入自动收集待整理桶失败：%s",
                exc,
                exc_info=True,
            )
            return jsonify({"message": "合入自动收集待整理桶失败"}), 500

    async def _api_semantic_pause(self):
        return await self._api_semantic_task_action("pause")

    async def _api_semantic_resume(self):
        return await self._api_semantic_task_action("resume")

    async def _api_semantic_retry(self):
        try:
            data, error = await self._read_json_object(allow_empty=True)
            if error:
                return error
            pack_id = await self._semantic_request_pack_id(data)
            self._get_img_host_sync_task_status()
            result = await self.semantic_task_manager.start(
                pack_id,
                mode="retry_failed",
                concurrency=data.get("concurrency"),
            )
            return jsonify(result), 202
        except FileNotFoundError as exc:
            return jsonify({"message": str(exc)}), 404
        except RuntimeError as exc:
            return jsonify({"message": str(exc)}), 409
        except ValueError as exc:
            return jsonify({"message": str(exc)}), 400
        except Exception as exc:
            logger.error("重试语义任务失败: %s", exc, exc_info=True)
            return jsonify({"message": "重试语义任务失败"}), 500

    async def _api_semantic_task_action(self, action: str):
        try:
            data, error = await self._read_json_object(allow_empty=True)
            if error:
                return error
            pack_id = await self._semantic_request_pack_id(data)
            self._get_img_host_sync_task_status()
            if action == "resume":
                result = await self.semantic_task_manager.resume(
                    pack_id, concurrency=data.get("concurrency")
                )
            else:
                result = await getattr(self.semantic_task_manager, action)(pack_id)
            return jsonify(result), 200
        except FileNotFoundError as exc:
            return jsonify({"message": str(exc)}), 404
        except RuntimeError as exc:
            return jsonify({"message": str(exc)}), 409
        except ValueError as exc:
            return jsonify({"message": str(exc)}), 400
        except Exception as exc:
            logger.error("语义任务操作失败: %s", exc, exc_info=True)
            return jsonify({"message": "语义任务操作失败"}), 500

    async def _api_semantic_rebuild_index(self):
        try:
            data, error = await self._read_json_object(allow_empty=True)
            if error:
                return error
            pack_id = await self._semantic_request_pack_id(data)
            self._get_img_host_sync_task_status()
            result = await self.semantic_task_manager.rebuild_index(
                pack_id, force=bool(data.get("force", False))
            )
            return jsonify({"message": "向量索引已建立", **result}), 200
        except FileNotFoundError as exc:
            return jsonify({"message": str(exc)}), 404
        except RuntimeError as exc:
            return jsonify({"message": str(exc)}), 409
        except ValueError as exc:
            return jsonify({"message": str(exc)}), 400
        except Exception as exc:
            logger.error("重建语义索引失败: %s", exc, exc_info=True)
            return jsonify({"message": "重建语义索引失败"}), 500

    async def _api_semantic_clear_local_state(self):
        try:
            data, error = await self._read_json_object(allow_empty=True)
            if error:
                return error
            pack_id = await self._semantic_request_pack_id(data)
            result = await self.semantic_task_manager.clear_local_semantic_state(
                pack_id
            )
            return jsonify(
                {"message": "已清理本机任务与向量，图片描述已保留", **result}
            ), 200
        except FileNotFoundError as exc:
            return jsonify({"message": str(exc)}), 404
        except RuntimeError as exc:
            return jsonify({"message": str(exc)}), 409
        except ValueError as exc:
            return jsonify({"message": str(exc)}), 400
        except Exception as exc:
            logger.error("清理本机语义状态失败: %s", exc, exc_info=True)
            return jsonify({"message": "清理本机语义状态失败"}), 500

    async def _api_semantic_delete_all(self):
        try:
            data, error = await self._read_json_object(allow_empty=True)
            if error:
                return error
            pack_id = await self._semantic_request_pack_id(data)
            result = await self.semantic_task_manager.delete_all_semantic_data(pack_id)
            return jsonify(
                {
                    "message": "已删除当前资源包的全部语义化数据，原图片已保留",
                    **result,
                }
            ), 200
        except FileNotFoundError as exc:
            return jsonify({"message": str(exc)}), 404
        except RuntimeError as exc:
            return jsonify({"message": str(exc)}), 409
        except ValueError as exc:
            return jsonify({"message": str(exc)}), 400
        except Exception as exc:
            logger.error("删除全部语义化数据失败: %s", exc, exc_info=True)
            return jsonify({"message": "删除全部语义化数据失败"}), 500

    async def _api_set_default_pack(self):
        try:
            data, error = await self._read_json_object()
            if error:
                return error
            pack_id = str(data.get("pack_id") or "").strip()
            if not pack_id:
                return jsonify({"message": "pack_id 不能为空"}), 400
            async with self._get_runtime_file_lock():
                result = set_default_pack(pack_id)
                self._reload_personas()
            result.update(self._semantic_rebuild_guidance(pack_id))
            return jsonify({"message": "默认表情包设置成功", **result}), 200
        except FileNotFoundError as e:
            return jsonify({"message": str(e)}), 404
        except ValueError as e:
            return jsonify({"message": str(e)}), 400
        except Exception as e:
            logger.error(f"设置默认表情包失败: {e}", exc_info=True)
            return jsonify({"message": f"设置默认表情包失败: {str(e)}"}), 500

    @staticmethod
    def _resolve_webui_export_output_dir(output_dir: Any) -> Path | None:
        """限制 WebUI 导出路径仅允许默认备份目录或其内部相对子目录。"""
        if output_dir is None:
            return None
        if not isinstance(output_dir, str):
            raise ValueError("导出目录格式无效")
        raw = output_dir.strip()
        if not raw:
            return None
        if "\x00" in raw or raw.startswith("~"):
            raise ValueError("导出目录仅支持默认备份目录下的相对子目录")
        rel = Path(raw)
        win_rel = PureWindowsPath(raw)
        if (
            rel.is_absolute()
            or rel.root
            or win_rel.drive
            or win_rel.root
            or ".." in rel.parts
        ):
            raise ValueError("导出目录仅支持默认备份目录下的相对子目录")
        backup_root = pack_storage.BACKUP_DIR.resolve()
        candidate = backup_root / rel
        resolved = candidate.resolve()
        try:
            resolved.relative_to(backup_root)
        except ValueError as exc:
            raise ValueError("导出目录超出了允许的备份目录") from exc
        current = candidate
        while current != backup_root and current != current.parent:
            if current.is_symlink() or getattr(current, "is_junction", lambda: False)():
                raise ValueError("导出目录不能包含符号链接或目录联接")
            current = current.parent
        return resolved

    async def _api_export_pack(self):
        try:
            data = await request.get_json()
            if data is not None and not isinstance(data, dict):
                return jsonify({"message": "请求格式无效"}), 400
            payload = data or {}
            pack_id = str(payload.get("pack_id") or "").strip()
            output_dir = self._resolve_webui_export_output_dir(
                payload.get("output_dir")
            )
            export_mode = str(payload.get("export_mode") or "share").strip().lower()
            include_value = payload.get(
                "include_semantic", payload.get("semantic", True)
            )
            include_semantic = str(include_value).lower() not in {
                "0",
                "false",
                "no",
                "off",
            }
            result = await self._run_guarded_pack_file_operation(
                pack_id,
                "导出资源包",
                export_pack_archive,
                pack_id,
                output_dir=output_dir,
                include_semantic=include_semantic,
                export_mode=export_mode,
            )
            return jsonify({"message": "导出成功", **result}), 200
        except FileNotFoundError as e:
            return jsonify({"message": str(e)}), 404
        except RuntimeError as e:
            return jsonify({"message": str(e)}), 409
        except ValueError as e:
            return jsonify({"message": str(e)}), 400
        except Exception as e:
            logger.error(f"导出表情包失败: {e}", exc_info=True)
            return jsonify({"message": f"导出表情包失败: {str(e)}"}), 500

    async def _api_pack_export_status(self):
        try:
            pack_id = str(request.args.get("pack_id") or "").strip()
            result = await asyncio.to_thread(get_pack_export_capabilities, pack_id)
            return jsonify(result), 200
        except FileNotFoundError as exc:
            return jsonify({"message": str(exc)}), 404
        except ValueError as exc:
            return jsonify({"message": str(exc)}), 400
        except Exception as exc:
            logger.error("读取表情包导出能力失败: %s", exc, exc_info=True)
            return jsonify({"message": "读取表情包导出能力失败"}), 500

    async def _api_download_pack(self):
        try:
            pack_id = str(request.args.get("pack_id") or "").strip()
            export_mode = str(request.args.get("mode") or "share").strip().lower()
            result = await self._run_guarded_pack_file_operation(
                pack_id,
                "导出资源包",
                export_pack_archive,
                pack_id,
                export_mode=export_mode,
            )
            return await send_file(
                result["archive_path"],
                mimetype="application/zip",
                as_attachment=True,
                attachment_filename=result["archive_filename"],
            )
        except FileNotFoundError as exc:
            return jsonify({"message": str(exc)}), 404
        except RuntimeError as exc:
            return jsonify({"message": str(exc)}), 409
        except ValueError as exc:
            return jsonify({"message": str(exc)}), 400
        except Exception as exc:
            logger.error("下载表情包失败: %s", exc, exc_info=True)
            return jsonify({"message": "下载表情包失败"}), 500

    async def _api_import_pack(self):
        temp_zip_path = None
        try:
            self._prepare_archive_upload_request()
            content_length = request.content_length
            if (
                content_length is not None
                and content_length > MAX_PACK_UPLOAD_REQUEST_BYTES
            ):
                return jsonify({"message": "压缩包超过 1 GB，无法通过 WebUI 导入"}), 413
            form = await request.form
            overwrite = str(form.get("overwrite", "false")).lower() in {
                "1",
                "true",
                "yes",
                "on",
            }
            set_as_default = str(form.get("set_as_default", "false")).lower() in {
                "1",
                "true",
                "yes",
                "on",
            }
            overwrite_manual_semantics = str(
                form.get("overwrite_manual_semantics", "false")
            ).lower() in {"1", "true", "yes", "on"}

            files = await request.files
            if not files or "file" not in files:
                return jsonify({"message": "缺少上传文件字段 file"}), 400

            archive_file = files["file"]
            if not archive_file or not archive_file.filename:
                return jsonify({"message": "无效的压缩包文件"}), 400

            filename = str(archive_file.filename)
            if not filename.lower().endswith(".zip"):
                return jsonify({"message": "仅支持 zip 压缩包"}), 400

            temp_dir = TEMP_DIR
            temp_dir.mkdir(parents=True, exist_ok=True)
            safe_name = f"import_{int(time.time() * 1000)}_{secrets.token_hex(8)}.zip"
            temp_zip_path = (temp_dir / safe_name).resolve()
            await self._save_uploaded_file(archive_file, temp_zip_path)

            suggested_pack_id = Path(filename).stem
            if overwrite:
                inspection = await asyncio.to_thread(
                    inspect_pack_archive,
                    temp_zip_path,
                    suggested_pack_id=suggested_pack_id,
                )
                result = await self._run_guarded_pack_file_operation(
                    str(inspection.get("pack_id") or ""),
                    "覆盖安装资源包",
                    import_pack_archive,
                    temp_zip_path,
                    serialize_runtime_metadata=True,
                    overwrite=True,
                    set_as_default=set_as_default,
                    suggested_pack_id=suggested_pack_id,
                    preserve_existing_manual=not overwrite_manual_semantics,
                )
            else:
                result = await self._run_guarded_runtime_file_operation(
                    "安装资源包",
                    import_pack_archive,
                    temp_zip_path,
                    overwrite=False,
                    set_as_default=set_as_default,
                    suggested_pack_id=suggested_pack_id,
                    preserve_existing_manual=not overwrite_manual_semantics,
                )
            self._reload_personas()
            return jsonify({"message": "导入成功", **result}), 200
        except FileExistsError as e:
            return jsonify({"message": str(e)}), 409
        except RuntimeError as e:
            return jsonify({"message": str(e)}), 409
        except RequestEntityTooLarge:
            return jsonify({"message": "压缩包超过 1 GB，无法通过 WebUI 导入"}), 413
        except (FileNotFoundError, ValueError) as e:
            return jsonify({"message": str(e)}), 400
        except Exception as e:
            logger.error(f"导入表情包失败: {e}", exc_info=True)
            return jsonify({"message": f"导入表情包失败: {str(e)}"}), 500
        finally:
            if temp_zip_path and temp_zip_path.exists():
                try:
                    temp_zip_path.unlink()
                except Exception:
                    pass

    async def _api_stage_pack_import(self):
        archive_path = None
        metadata_path = None
        try:
            self._prepare_archive_upload_request()
            self._cleanup_pack_import_sessions()
            content_length = request.content_length
            if (
                content_length is not None
                and content_length > MAX_PACK_UPLOAD_REQUEST_BYTES
            ):
                return jsonify({"message": "压缩包超过 1 GB，无法通过 WebUI 导入"}), 413
            files = await request.files
            if not files or "file" not in files:
                return jsonify({"message": "缺少上传文件字段 file"}), 400
            archive_file = files["file"]
            filename = str(getattr(archive_file, "filename", "") or "").strip()
            if not filename or not filename.lower().endswith(".zip"):
                return jsonify({"message": "请选择 zip 格式的表情包"}), 400

            token = secrets.token_hex(16)
            archive_path, metadata_path = self._pack_import_session_paths(token)
            await self._save_uploaded_file(archive_file, archive_path)
            if archive_path.stat().st_size > MAX_PACK_ARCHIVE_BYTES:
                raise ValueError("压缩包超过 1 GB，无法通过 WebUI 导入")

            suggested_pack_id = Path(filename).stem
            inspection = await asyncio.to_thread(
                inspect_pack_archive,
                archive_path,
                suggested_pack_id=suggested_pack_id,
            )
            metadata_path.write_text(
                json.dumps(
                    {
                        "filename": filename,
                        "suggested_pack_id": suggested_pack_id,
                        "pack_id": str(inspection.get("pack_id") or ""),
                        "created_at": time.time(),
                    },
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )
            return jsonify(
                {
                    "message": "压缩包检查完成，请确认后导入",
                    "import_token": token,
                    **inspection,
                }
            ), 200
        except (FileNotFoundError, ValueError, zipfile.BadZipFile) as exc:
            for path in (archive_path, metadata_path):
                if path and path.exists():
                    path.unlink()
            return jsonify({"message": str(exc)}), 400
        except RequestEntityTooLarge:
            for path in (archive_path, metadata_path):
                if path and path.exists():
                    path.unlink()
            return jsonify({"message": "压缩包超过 1 GB，无法通过 WebUI 导入"}), 413
        except Exception as exc:
            for path in (archive_path, metadata_path):
                if path and path.exists():
                    path.unlink()
            logger.error("预检导入压缩包失败: %s", exc, exc_info=True)
            return jsonify({"message": "预检导入压缩包失败"}), 500

    async def _api_start_pack_import_session(self):
        """为大型表情包压缩文件创建分块导入会话。

        仪表盘限制单次请求体大小，超过限制的压缩文件
        会分块上传，在此重新组装后检查。

        Returns:
            已创建的会话标识或校验错误。
        """
        try:
            self._cleanup_pack_import_sessions()
            data, error = await self._read_json_object()
            if error:
                return error
            session_id = secrets.token_hex(16)
            filename = str(data.get("filename") or "").strip()
            total_chunks = _parse_int(data.get("total_chunks"), 0)
            archive_path, metadata_path = self._pack_import_session_paths(session_id)
            if not filename or not filename.lower().endswith(".zip"):
                raise ValueError("请选择 zip 格式的表情包")
            if not 1 <= total_chunks <= 2000:
                raise ValueError("分片数量无效")
            archive_path.write_bytes(b"")
            metadata_path.write_text(
                json.dumps(
                    {
                        "filename": filename,
                        "total_chunks": total_chunks,
                        "received_chunks": 0,
                        "created_at": time.time(),
                        "state": "uploading",
                    },
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )
            return (
                jsonify(
                    {
                        "message": "导入会话已创建",
                        "session_id": session_id,
                        "total_chunks": total_chunks,
                    }
                ),
                200,
            )
        except ValueError as exc:
            return jsonify({"message": str(exc)}), 400
        except (OSError, RuntimeError, TypeError, KeyError) as exc:
            logger.error("创建表情包导入会话失败：%s", exc, exc_info=True)
            return jsonify({"message": "创建导入会话失败"}), 500

    async def _api_upload_pack_import_chunk(self, session_id, index, total_chunks):
        """追加一个压缩文件分块，完整接收后检查压缩文件。

        Args:
            session_id: 会话接口创建的导入会话。
            index: 从零开始的分块索引。
            total_chunks: 本次上传的分块总数。

        Returns:
            进度信息或压缩文件检查结果。
        """
        archive_path = None
        metadata_path = None
        discard_session = False
        try:
            self._prepare_archive_upload_request()
            self._cleanup_pack_import_sessions()
            archive_path, metadata_path = self._pack_import_session_paths(session_id)
            files = await request.files
            if not files or "file" not in files:
                raise ValueError("缺少上传文件字段 file")
            uploaded_file = files["file"]
            read = getattr(uploaded_file, "read", None) or uploaded_file.stream.read
            if inspect.iscoroutinefunction(read):
                chunk = await read()
            else:
                chunk = await asyncio.to_thread(read)
                if inspect.isawaitable(chunk):
                    chunk = await chunk

            # 收到请求体后读取最新状态，检查分块顺序与记录已追加分块
            # 之间不能让出执行权。
            if not metadata_path.is_file():
                raise ValueError("导入会话已失效，请重新选择压缩包")
            session_data = json.loads(metadata_path.read_text(encoding="utf-8"))
            if not isinstance(session_data, dict):
                raise TypeError("导入会话已失效，请重新选择压缩包")
            if session_data.get("state") != "uploading":
                return jsonify({"message": "压缩包已上传完成，请勿重复上传分片"}), 409
            chunk_index = _parse_int(index)
            chunk_total = _parse_int(total_chunks)
            if chunk_total != int(session_data.get("total_chunks") or 0):
                raise ValueError("分片总数与会话不一致，请重新上传")
            if not 0 <= chunk_index < chunk_total:
                raise ValueError("分片序号无效")
            if chunk_index != session_data["received_chunks"]:
                return jsonify({"message": "分片重复或顺序错误，请按顺序上传"}), 409
            if archive_path.stat().st_size + len(chunk) > MAX_PACK_ARCHIVE_BYTES:
                raise ValueError("压缩包超过 1 GB，无法通过 WebUI 导入")
            discard_session = True
            with archive_path.open("ab") as handle:
                handle.write(chunk)
            session_data["received_chunks"] = chunk_index + 1
            if chunk_index + 1 == chunk_total:
                session_data["state"] = "inspecting"
            metadata_path.write_text(
                json.dumps(session_data, ensure_ascii=False), encoding="utf-8"
            )
            if chunk_index + 1 < chunk_total:
                discard_session = False
                return (
                    jsonify(
                        {
                            "message": "分片已接收",
                            "received": chunk_index + 1,
                            "total": chunk_total,
                        }
                    ),
                    200,
                )

            filename = str(session_data.get("filename") or "")
            suggested_pack_id = Path(filename).stem
            inspection_task = asyncio.create_task(
                asyncio.to_thread(
                    inspect_pack_archive,
                    archive_path,
                    suggested_pack_id=suggested_pack_id,
                )
            )
            try:
                inspection = await asyncio.shield(inspection_task)
            except asyncio.CancelledError:
                # 在检查工作任务退出前，保持压缩文件可用。
                await asyncio.gather(inspection_task, return_exceptions=True)
                raise
            metadata_path.write_text(
                json.dumps(
                    {
                        "filename": filename,
                        "suggested_pack_id": suggested_pack_id,
                        "pack_id": str(inspection.get("pack_id") or ""),
                        "created_at": time.time(),
                        "state": "ready",
                    },
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )
            discard_session = False
            return (
                jsonify(
                    {
                        "message": "压缩包检查完成，请确认后导入",
                        "import_token": str(session_id).strip().lower(),
                        **inspection,
                    }
                ),
                200,
            )
        except (FileNotFoundError, TypeError, ValueError, zipfile.BadZipFile) as exc:
            return jsonify({"message": str(exc)}), 400
        except RequestEntityTooLarge:
            return jsonify({"message": "分片超过允许大小，请重新选择压缩包"}), 413
        except (OSError, RuntimeError, KeyError) as exc:
            logger.error("分块导入表情包失败：%s", exc, exc_info=True)
            return jsonify({"message": "分片导入失败"}), 500
        finally:
            if discard_session:
                for path in (archive_path, metadata_path):
                    if path:
                        path.unlink(missing_ok=True)

    async def _api_apply_pack_import(self):
        try:
            self._cleanup_pack_import_sessions()
            data, error = await self._read_json_object()
            if error:
                return error
            token = str(data.get("import_token") or "").strip()
            archive_path, metadata_path = self._pack_import_session_paths(token)
            if not archive_path.is_file() or not metadata_path.is_file():
                raise ValueError("导入凭证已过期，请重新选择压缩包")
            session_data = json.loads(metadata_path.read_text(encoding="utf-8"))
            if not isinstance(session_data, dict):
                raise ValueError("导入凭证损坏，请重新选择压缩包")
            if session_data.get("state", "ready") != "ready":
                return jsonify({"message": "压缩包尚未完成上传和检查"}), 409

            overwrite = str(data.get("overwrite", "false")).lower() in {
                "1",
                "true",
                "yes",
                "on",
            }
            set_as_default = str(data.get("set_as_default", "false")).lower() in {
                "1",
                "true",
                "yes",
                "on",
            }
            overwrite_manual_semantics = str(
                data.get("overwrite_manual_semantics", "false")
            ).lower() in {"1", "true", "yes", "on"}
            import_kwargs = {
                "overwrite": overwrite,
                "set_as_default": set_as_default,
                "suggested_pack_id": str(session_data.get("suggested_pack_id") or ""),
                "preserve_existing_manual": not overwrite_manual_semantics,
            }
            if overwrite:
                result = await self._run_guarded_pack_file_operation(
                    str(session_data.get("pack_id") or ""),
                    "覆盖安装资源包",
                    import_pack_archive,
                    archive_path,
                    serialize_runtime_metadata=True,
                    **import_kwargs,
                )
            else:
                result = await self._run_guarded_runtime_file_operation(
                    "安装资源包",
                    import_pack_archive,
                    archive_path,
                    **import_kwargs,
                )
            archive_path.unlink(missing_ok=True)
            metadata_path.unlink(missing_ok=True)
            self._reload_personas()
            result.update(
                self._semantic_rebuild_guidance(str(result.get("pack_id") or ""))
            )
            return jsonify({"message": "表情包导入成功", **result}), 200
        except RuntimeError as exc:
            return jsonify({"message": str(exc)}), 409
        except FileExistsError as exc:
            return jsonify({"message": str(exc)}), 409
        except (FileNotFoundError, ValueError, json.JSONDecodeError) as exc:
            return jsonify({"message": str(exc)}), 400
        except Exception as exc:
            logger.error("确认导入表情包失败: %s", exc, exc_info=True)
            return jsonify({"message": "确认导入表情包失败"}), 500

    async def _api_uninstall_pack(self):
        try:
            data, error = await self._read_json_object()
            if error:
                return error
            pack_id = str(data.get("pack_id") or "").strip()
            if not pack_id:
                return jsonify({"message": "pack_id 不能为空"}), 400
            result = await self._run_guarded_pack_file_operation(
                pack_id,
                "卸载资源包",
                uninstall_pack,
                pack_id,
                serialize_runtime_metadata=True,
            )
            self._reload_personas()
            return jsonify({"message": "卸载成功", **result}), 200
        except FileNotFoundError as e:
            return jsonify({"message": str(e)}), 404
        except RuntimeError as e:
            return jsonify({"message": str(e)}), 409
        except ValueError as e:
            return jsonify({"message": str(e)}), 400
        except Exception as e:
            logger.error(f"卸载表情包失败: {e}", exc_info=True)
            return jsonify({"message": f"卸载表情包失败: {str(e)}"}), 500

    async def _api_create_local_pack(self):
        """创建并注册一个空的本地表情包。

        Returns:
            已创建的表情包标识或校验错误。
        """
        try:
            data, error = await self._read_json_object()
            if error:
                return error
            result = await self._run_guarded_runtime_file_operation(
                "创建表情包",
                create_local_pack,
                data.get("name"),
                data.get("description", ""),
                pack_id=data.get("pack_id"),
            )
            self._reload_personas()
            return jsonify(result), 200
        except (ValueError, RuntimeError) as exc:
            return jsonify({"message": str(exc)}), 400
        except Exception as exc:
            logger.error("创建本地表情包失败：%s", exc, exc_info=True)
            return jsonify({"message": "创建失败，请重试"}), 500

    async def _api_community_updates(self):
        """读取目录中最新的安装与更新状态。

        Returns:
            各表情包的可用状态及恢复备份。
        """
        try:
            return jsonify(
                {"packs": await asyncio.to_thread(community_update_status)}
            ), 200
        except FileNotFoundError:
            return jsonify({"packs": {}}), 200
        except Exception as exc:
            logger.error("读取更新状态失败：%s", exc, exc_info=True)
            return jsonify({"message": "读取更新状态失败，请重试"}), 500

    async def _api_community_update(self):
        """同步预览，或启动持久保存状态的后台更新操作。

        Returns:
            预览结果，或可在请求结束后轮询的任务 ID。
        """
        try:
            data = await request.get_json() or {}
            if not isinstance(data, dict):
                raise ValueError("请求必须是对象")
            action = data.get("action")
            if action == "cancel":
                job = getattr(self, "_community_update_jobs", {}).get(
                    str(data.get("job_id") or "")
                )
                if job is None:
                    raise ValueError("更新任务不存在，请刷新广场检查结果")
                if job["action"] != "prepare":
                    raise ValueError("写入或恢复已经开始，不能取消")
                job["cancel_requested"] = True
                if job["state"] == "completed":
                    job["state"] = "cancelled"
                return jsonify({"message": "已请求取消检查更新"}), 200
            if action in {"preview", "restore_preview"}:
                data["preview"] = True
                result = await self._run_guarded_runtime_file_operation(
                    "预览资源包更新",
                    plan_update if action == "preview" else restore_update,
                    data,
                )
                return jsonify(result), 200
            if action not in {"prepare", "apply", "restore"}:
                raise ValueError("更新操作无效")
            jobs = getattr(self, "_community_update_jobs", None)
            if jobs is None:
                jobs = self._community_update_jobs = {}
                self._community_update_tasks = set()
            if any(job["state"] == "running" for job in jobs.values()):
                return jsonify({"message": "已有更新任务正在执行，请稍后重试"}), 409
            for key in list(jobs):
                if time.time() - jobs[key]["created_at"] > 86400:
                    del jobs[key]
            job_id = secrets.token_hex(16)
            jobs[job_id] = {
                "id": job_id,
                "state": "running",
                "created_at": time.time(),
                "action": action,
            }
            task = asyncio.create_task(self._run_community_update_job(job_id, data))
            self._community_update_tasks.add(task)
            task.add_done_callback(self._community_update_tasks.discard)
            return jsonify({"job_id": job_id}), 202
        except (ValueError, FileNotFoundError, RuntimeError) as exc:
            return jsonify({"message": str(exc)}), 409
        except Exception as exc:
            logger.error("准备更新请求失败：%s", exc, exc_info=True)
            return jsonify({"message": "更新预览失败，请刷新重试"}), 500

    async def _run_community_update_job(self, job_id: str, data: dict):
        """在后台任务结束前持续持有文件操作锁。

        Args:
            job_id: 服务器生成的轮询标识符。
            data: 已校验的操作及更新选择。
        """
        job = self._community_update_jobs[job_id]
        try:
            if data["action"] == "prepare":
                pack_id = str(data.get("pack_id") or "")
                result = await self._run_guarded_pack_file_operation(
                    pack_id,
                    "准备资源包更新",
                    prepare_update,
                    pack_id,
                    github_accelerator_url=self._get_github_accelerator_url(),
                    cancel_check=lambda: bool(job.get("cancel_requested")),
                )
            else:
                data["preview"] = False
                result = await self._run_guarded_runtime_file_operation(
                    "更新或恢复资源包",
                    apply_update if data["action"] == "apply" else restore_update,
                    data,
                )
                self._reload_personas()
            if job.get("cancel_requested"):
                job.update(state="cancelled", message="已取消检查更新")
            else:
                job.update(state="completed", result=result)
        except InstallCancelledError:
            job.update(state="cancelled", message="已取消检查更新")
        except Exception as exc:
            logger.error("社区更新任务失败：%s", exc, exc_info=True)
            job.update(state="failed", message=str(exc))

    async def _api_community_update_status(self):
        """返回运行中或已完成的更新任务。

        Returns:
            当前任务状态；过期或重启后返回未找到响应。
        """
        job = getattr(self, "_community_update_jobs", {}).get(
            str(request.args.get("job_id") or "")
        )
        if job is None:
            return jsonify({"message": "更新任务不存在，请刷新广场检查结果"}), 404
        return jsonify(job), 200

    async def _api_community_update_image_data(self):
        """从有效的更新会话中返回大小受限的预览。

        Returns:
            一张本地或上游图片的预览数据 URL。
        """
        token = str(request.args.get("session") or "")
        side = request.args.get("side")
        relative = str(request.args.get("path") or "")
        if not re.fullmatch(r"[0-9a-f]{32}", token) or side not in {
            "local",
            "upstream",
        }:
            return jsonify({"message": "更新预览参数无效"}), 400
        parts = Path(relative).parts
        if (
            len(parts) != 3
            or parts[0] != "memes"
            or not is_safe_category_name(parts[1])
            or parts[2] in {".", ".."}
            or Path(parts[2]).suffix.lower() not in pack_storage.IMAGE_EXTENSIONS
        ):
            return jsonify({"message": "图片路径无效"}), 400
        session = pack_storage.TEMP_DIR / "community_updates" / token
        record = pack_storage._load_json(session / "session.json", {})
        if not record or time.time() - record.get("created_at", 0) > 14400:
            return jsonify({"message": "更新预览已过期"}), 404
        try:
            pack_id = validate_pack_id(record["pack_id"])
        except (KeyError, ValueError):
            return jsonify({"message": "表情包 ID 无效"}), 400
        root = (
            pack_storage.PACKS_DIR / pack_id
            if side == "local"
            else session / "candidate"
        ).resolve()
        if side == "upstream" and relative not in record.get("remote", {}).get(
            "files", {}
        ):
            return jsonify({"message": "图片不存在"}), 404
        file_path = (root / relative).resolve()
        if not file_path.is_relative_to(root) or not file_path.is_file():
            return jsonify({"message": "图片不存在"}), 404
        if file_path.stat().st_size > MAX_PREVIEW_IMAGE_BYTES:
            return jsonify({"message": "图片过大，无法预览"}), 413
        mime_type = (
            mimetypes.guess_type(file_path.name)[0] or "application/octet-stream"
        )
        if mime_type == "image/gif":
            data_url = await asyncio.to_thread(
                self._build_file_data_url, file_path, mime_type
            )
        else:
            data_url, mime_type = await asyncio.to_thread(
                self._build_preview_data_url, file_path
            )
        response = jsonify({"data_url": data_url, "mime_type": mime_type})
        response.headers["Cache-Control"] = "private, no-store"
        return response

    async def _api_fetch_community_index(self):
        """在事件循环外获取目录及远端版本。

        Returns:
            已缓存的目录响应及 HTTP 状态码。
        """
        try:
            index_url = COMMUNITY_INDEX_URL
            cache_data = await asyncio.to_thread(
                fetch_and_cache_community_index,
                index_url,
                github_accelerator_url=self._get_github_accelerator_url(),
            )
            packs = cache_data.get("index", {}).get("packs", [])
            return (
                jsonify(
                    {
                        "message": "社区索引拉取成功",
                        "fetched_at": cache_data.get("fetched_at"),
                        "source_url": cache_data.get("source_url"),
                        "pack_count": len(packs) if isinstance(packs, list) else 0,
                        "index": cache_data.get("index", {}),
                    }
                ),
                200,
            )
        except ValueError as e:
            return jsonify({"message": str(e)}), 400
        except Exception as e:
            logger.error(f"拉取社区索引失败: {e}", exc_info=True)
            return jsonify({"message": f"拉取社区索引失败: {str(e)}"}), 500

    async def _api_get_cached_community_index(self):
        try:
            cache_data = load_cached_community_index()
            packs = cache_data.get("index", {}).get("packs", [])
            return (
                jsonify(
                    {
                        "fetched_at": cache_data.get("fetched_at"),
                        "source_url": cache_data.get("source_url"),
                        "pack_count": len(packs) if isinstance(packs, list) else 0,
                        "index": cache_data.get("index", {}),
                    }
                ),
                200,
            )
        except FileNotFoundError as e:
            return jsonify({"message": str(e)}), 404
        except ValueError as e:
            return jsonify({"message": str(e)}), 400
        except Exception as e:
            logger.error(f"读取社区索引缓存失败: {e}", exc_info=True)
            return jsonify({"message": f"读取社区索引缓存失败: {str(e)}"}), 500

    async def _api_install_community_pack(self):
        data = None
        try:
            data, error = await self._read_json_object()
            if error:
                return error
            payload = data
            overwrite = bool(payload.get("overwrite", False))
            set_as_default = bool(payload.get("set_as_default", False))
            pack_id = str(payload.get("pack_id") or "").strip()

            source = payload.get("source")
            if not isinstance(source, dict):
                if not pack_id:
                    return (
                        jsonify(
                            {
                                "message": "请提供 source 或 pack_id（用于从缓存索引安装）"
                            }
                        ),
                        400,
                    )
                source = find_cached_pack_entry(pack_id).get("source")
                if not isinstance(source, dict):
                    return jsonify({"message": "缓存条目缺少 source 信息"}), 400

            result = await self._run_guarded_runtime_file_operation(
                "安装社区资源包",
                install_pack_from_github_source,
                source=source,
                overwrite=overwrite,
                set_as_default=set_as_default,
                github_accelerator_url=self._get_github_accelerator_url(),
            )
            self._reload_personas()
            return jsonify({"message": "社区表情包安装成功", **result}), 200
        except FileExistsError as e:
            return jsonify({"message": str(e)}), 409
        except RuntimeError as e:
            return jsonify({"message": str(e)}), 409
        except (FileNotFoundError, ValueError) as e:
            logger.warning(
                "社区表情包安装参数或资源错误: %s | pack_id=%s | payload_source=%s",
                e,
                str((data or {}).get("pack_id") or "").strip(),
                bool(isinstance((data or {}).get("source"), dict)),
            )
            return jsonify({"message": str(e)}), 400
        except Exception as e:
            logger.error(f"安装社区表情包失败: {e}", exc_info=True)
            return jsonify({"message": f"安装社区表情包失败: {str(e)}"}), 500

    async def _api_start_community_pack_install(self):
        """创建后台安装任务，供资源广场轮询真实下载进度。"""
        try:
            payload, error = await self._read_json_object()
            if error:
                return error
            source = payload.get("source")
            pack_id = str(payload.get("pack_id") or "").strip()
            if not isinstance(source, dict):
                if not pack_id:
                    return jsonify({"message": "请提供 source 或 pack_id"}), 400
                source = find_cached_pack_entry(pack_id).get("source")
                if not isinstance(source, dict):
                    return jsonify({"message": "缓存条目缺少 source 信息"}), 400

            jobs = self._community_install_jobs
            now = time.time()
            for stale_job_id, stale_job in list(jobs.items()):
                if (
                    stale_job.get("status") != "running"
                    and now - float(stale_job.get("updated_at") or now)
                    > COMMUNITY_INSTALL_JOB_TTL_SECONDS
                ):
                    jobs.pop(stale_job_id, None)
            running_job = next(
                (
                    job
                    for job in jobs.values()
                    if job.get("status") in {"running", "cancelling"}
                ),
                None,
            )
            if running_job:
                return (
                    jsonify(
                        {
                            "message": "已有表情包正在安装，请稍候",
                            "job_id": running_job.get("job_id"),
                        }
                    ),
                    409,
                )

            job_id = secrets.token_urlsafe(18)
            jobs[job_id] = {
                "job_id": job_id,
                "status": "running",
                "phase": "queued",
                "message": "正在准备安装任务",
                "progress": 0,
                "downloaded_bytes": 0,
                "total_bytes": None,
                "result": None,
                "cancel_requested": False,
                "source_label": str(pack_id or source.get("repo") or ""),
                "created_at": now,
                "updated_at": now,
            }
            task = asyncio.create_task(
                self._run_community_pack_install_job(
                    job_id,
                    source,
                    overwrite=bool(payload.get("overwrite", False)),
                    set_as_default=bool(payload.get("set_as_default", False)),
                )
            )
            self._community_install_tasks.add(task)
            task.add_done_callback(self._community_install_tasks.discard)
            return jsonify({"job_id": job_id}), 202
        except (FileNotFoundError, ValueError) as e:
            return jsonify({"message": str(e)}), 400
        except Exception as e:
            logger.error(f"启动社区表情包安装任务失败: {e}", exc_info=True)
            return jsonify({"message": f"启动安装任务失败: {str(e)}"}), 500

    async def _run_community_pack_install_job(
        self,
        job_id: str,
        source: dict,
        overwrite: bool,
        set_as_default: bool,
    ) -> None:
        """运行社区表情包安装任务并维护可轮询状态。

        Args:
            job_id: 安装任务的不可预测标识。
            source: GitHub 来源描述。
            overwrite: 是否覆盖同名表情包。
            set_as_default: 是否将安装结果设为默认表情包。
        """
        job = self._community_install_jobs[job_id]
        phase_messages = {
            "connecting": "正在连接下载源",
            "downloading": "正在下载资源包",
            "extracting": "正在解压资源包",
            "preparing": "正在校验并整理文件",
            "installing": "正在写入表情包",
        }
        phase_progress = {
            "connecting": 3,
            "extracting": 88,
            "preparing": 93,
            "installing": 97,
        }

        def update_progress(
            phase: str, downloaded_bytes: int, total_bytes: int | None
        ) -> None:
            if job.get("cancel_requested"):
                raise InstallCancelledError("安装已取消")
            progress = phase_progress.get(phase, job["progress"])
            if phase == "downloading" and total_bytes:
                progress = 5 + round(min(downloaded_bytes / total_bytes, 1) * 80)
            elif phase == "downloading":
                progress = None
            job.update(
                {
                    "phase": phase,
                    "message": phase_messages.get(phase, "正在安装表情包"),
                    "progress": progress,
                    "downloaded_bytes": downloaded_bytes,
                    "total_bytes": total_bytes,
                    "updated_at": time.time(),
                }
            )

        try:
            result = await self._run_guarded_runtime_file_operation(
                "安装社区资源包",
                install_pack_from_github_source,
                source=source,
                overwrite=overwrite,
                set_as_default=set_as_default,
                github_accelerator_url=self._get_github_accelerator_url(),
                progress_callback=update_progress,
                cancel_check=lambda: bool(job.get("cancel_requested")),
            )
            self._reload_personas()
            job.update(
                {
                    "status": "succeeded",
                    "phase": "completed",
                    "message": "表情包安装完成",
                    "progress": 100,
                    "result": result,
                    "updated_at": time.time(),
                }
            )
        except InstallCancelledError:
            job.update(
                {
                    "status": "cancelled",
                    "phase": "cancelled",
                    "message": "安装已取消",
                    "updated_at": time.time(),
                }
            )
        except asyncio.CancelledError:
            job.update(
                {
                    "status": "cancelled",
                    "phase": "cancelled",
                    "message": "安装任务已停止",
                    "updated_at": time.time(),
                }
            )
            raise
        except Exception as e:
            logger.error(f"社区表情包后台安装失败: {e}", exc_info=True)
            job.update(
                {
                    "status": "failed",
                    "phase": "failed",
                    "message": str(e),
                    "updated_at": time.time(),
                }
            )

    async def _api_community_pack_install_status(self):
        """返回指定社区表情包安装任务的当前进度。"""
        job_id = str(request.args.get("job_id") or "").strip()
        if not job_id:
            active_jobs = [
                job
                for job in self._community_install_jobs.values()
                if job.get("status") in {"running", "cancelling"}
            ]
            if not active_jobs:
                return jsonify({"status": "idle"}), 200
            job = max(active_jobs, key=lambda item: float(item.get("created_at") or 0))
            return jsonify(job.copy()), 200
        job = self._community_install_jobs.get(job_id)
        if not job:
            return jsonify({"message": "安装任务不存在或已过期"}), 404
        return jsonify(job.copy()), 200

    async def _api_cancel_community_pack_install(self):
        """请求协作式取消正在运行的社区表情包安装任务。"""
        payload, error = await self._read_json_object()
        if error:
            return error
        job_id = str(payload.get("job_id") or "").strip()
        if not job_id:
            return jsonify({"message": "job_id 不能为空"}), 400
        job = self._community_install_jobs.get(job_id)
        if not job:
            return jsonify({"message": "安装任务不存在或已过期"}), 404
        if job.get("status") not in {"running", "cancelling"}:
            return jsonify(job.copy()), 200
        job.update(
            {
                "status": "cancelling",
                "message": "正在取消安装，请稍候",
                "cancel_requested": True,
                "updated_at": time.time(),
            }
        )
        return jsonify(job.copy()), 202

    async def _api_install_official_first_pack(self):
        data = None
        try:
            data, error = await self._read_json_object(allow_empty=True)
            if error:
                return error
            payload = data
            overwrite = bool(payload.get("overwrite", False))
            set_as_default = bool(payload.get("set_as_default", True))

            result = await self._run_guarded_runtime_file_operation(
                "安装官方资源包",
                install_first_official_pack_from_index,
                index_url=COMMUNITY_INDEX_URL,
                overwrite=overwrite,
                set_as_default=set_as_default,
                github_accelerator_url=self._get_github_accelerator_url(),
            )
            self._reload_personas()
            return jsonify({"message": "官方表情包安装成功", **result}), 200
        except FileExistsError as e:
            return jsonify({"message": str(e)}), 409
        except RuntimeError as e:
            return jsonify({"message": str(e)}), 409
        except (FileNotFoundError, ValueError) as e:
            logger.warning(
                "安装官方首个表情包失败: %s | payload=%s",
                e,
                data,
            )
            return jsonify({"message": str(e)}), 400
        except Exception as e:
            logger.error(f"安装官方首个表情包失败: {e}", exc_info=True)
            return jsonify({"message": f"安装官方首个表情包失败: {str(e)}"}), 500

    async def _api_settings_decision_models(self):
        """读取模型候选，不保存凭据或发起推理。

        Returns:
            模型 ID 和名称，或脱敏后的错误。预设服务返回本地固定目录。
        """
        from ..backend.decision import DECISION_PROVIDERS, DecisionClient, DecisionError

        data = await request.get_json(silent=True)
        if not isinstance(data, dict):
            return jsonify({"message": "请求格式不正确。"}), 400
        provider = data.get("provider", "systemone")
        if not isinstance(provider, str):
            return jsonify({"message": "请选择有效的决策服务提供方。"}), 400
        provider = provider.strip().casefold()
        if provider not in DECISION_PROVIDERS:
            return jsonify({"message": "请选择有效的决策服务提供方。"}), 400
        config = {"provider": provider, "timeout": 8}
        if provider == "systemone":
            base_url = data.get("base_url")
            if (
                not isinstance(base_url, str)
                or not base_url.strip()
                or len(base_url) > 4096
            ):
                return jsonify({"message": "请填写完整的决策服务基础地址。"}), 400
            config["base_url"] = base_url
        client = DecisionClient(config)
        try:
            models = await client.list_models()
            return jsonify({"models": models}), 200
        except DecisionError as error:
            message = {
                "invalid_base_url": "请检查决策服务基础地址。",
                "timeout": "获取模型列表超时，可重试或直接填写模型 ID。",
                "not_found": "该服务未提供模型列表，可直接填写模型 ID。",
                "rate_limited": "获取列表过于频繁，请稍后重试或直接填写模型 ID。",
            }.get(error.code, "暂时无法获取模型列表，可直接填写模型 ID。")
            return jsonify(
                {"message": message}
            ), 400 if error.code == "invalid_base_url" else 502
        finally:
            await client.close()

    async def _api_settings_decision_test(self):
        """使用当前草稿发起一次最小连通性测试。

        省略字段保留已保存的值，显式空字符串表示清除，草稿不会写入配置。

        Returns:
            测试状态、模型、耗时和用量，或不含上游细节的稳定失败原因。
        """
        from ..backend.decision import DecisionClient, DecisionError

        data = await request.get_json(silent=True)
        if not isinstance(data, dict):
            return jsonify({"ok": False, "message": "请求格式不正确。"}), 400
        names = (
            "provider",
            "account_id",
            "base_url",
            "token",
            "model",
            "bailian_workspace_id",
            "bailian_region",
            "bailian_token",
            "ustc_token",
        )
        if any(name in data and not isinstance(data[name], str) for name in names):
            return jsonify({"ok": False, "message": "配置字段需要填写文本。"}), 400
        try:
            _, values = describe_settings(self.config)
        except Exception:
            logger.exception("读取决策服务配置失败")
            return jsonify({"ok": False, "message": "读取配置失败，请重试。"}), 500
        saved = values.get("decision_service")
        saved = saved if isinstance(saved, dict) else {}
        draft = {name: data.get(name, saved.get(name)) for name in names}
        if "token" not in data:
            saved_provider = (
                str(saved.get("provider") or "systemone").strip().casefold()
                or "systemone"
            )
            draft_provider = (
                str(draft.get("provider") or "systemone").strip().casefold()
                or "systemone"
            )
            same_target = draft_provider == saved_provider
            if same_target and draft_provider == "systemone":
                saved_url_client = DecisionClient(
                    {"provider": "systemone", "base_url": saved.get("base_url")}
                )
                draft_url_client = DecisionClient(
                    {"provider": "systemone", "base_url": draft.get("base_url")}
                )
                if (
                    saved_url_client._base_url_valid()
                    and draft_url_client._base_url_valid()
                ):
                    saved_parts = urlsplit(saved_url_client._endpoint())
                    draft_parts = urlsplit(draft_url_client._endpoint())
                    saved_port = saved_parts.port or (
                        443 if saved_parts.scheme.lower() == "https" else 80
                    )
                    draft_port = draft_parts.port or (
                        443 if draft_parts.scheme.lower() == "https" else 80
                    )
                    same_target = (
                        saved_parts.scheme.lower() == draft_parts.scheme.lower()
                        and (saved_parts.hostname or "").lower()
                        == (draft_parts.hostname or "").lower()
                        and saved_port == draft_port
                        and saved_parts.path == draft_parts.path
                    )
                else:
                    same_target = False
            if not same_target:
                draft["token"] = ""
        draft["timeout"] = data.get("timeout", saved.get("timeout", 15))
        draft["max_concurrency"] = 1
        client = DecisionClient(draft)
        # 限制测试等待时间，同时保留客户端对非法超时配置的判断。
        client.timeout = min(client.timeout, 20.0)
        started = time.monotonic()
        try:
            answers = await client.evaluate(
                {"task": "connectivity_check"},
                {
                    "ping": {
                        "type": "choice",
                        "instructions": (
                            "这是一次插件设置页发起的连通性测试。"
                            "收到请求并能正常作答时请选择 pong。"
                        ),
                        "criteria": {
                            "pong": "已收到测试请求并能正常作答。",
                            "unavailable": "当前无法完成本次测试。",
                        },
                    }
                },
            )
        except DecisionError as error:
            return jsonify(
                {
                    "ok": False,
                    "reason": error.code,
                    "message": DECISION_TEST_MESSAGES.get(
                        error.code, DECISION_TEST_FALLBACK
                    ),
                }
            ), 200
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("决策服务连通性测试失败")
            return jsonify({"ok": False, "message": DECISION_TEST_FALLBACK}), 200
        finally:
            await client.close()
        latency_ms = int(round((time.monotonic() - started) * 1000))
        model = answers.model or client.model
        message = f"连接成功：{model}，用时 {latency_ms} ms"
        if answers.credits is not None:
            message += f"，消耗 {answers.credits:g} 积分"
        elif isinstance(answers.usage, dict):
            input_tokens = answers.usage.get("input_tokens")
            if type(input_tokens) in {int, float}:
                message += f"，输入 {input_tokens:g} tokens"
        answer = answers.get("ping")
        confidence = answer.get("confidence") if isinstance(answer, dict) else None
        return jsonify(
            {
                "ok": True,
                "message": f"{message}。",
                "provider": client.provider,
                "model": model,
                "latency_ms": latency_ms,
                "choice": answer.get("choice") if isinstance(answer, dict) else "",
                "confidence": (
                    confidence if type(confidence) in {int, float} else None
                ),
                "usage": answers.usage,
                "credits": answers.credits,
            }
        ), 200

    async def _api_settings_config(self):
        """编辑同一份 AstrBotConfig，并通过 AstrBot 插件管理器重载。

        Returns:
            隐藏敏感信息后的配置快照或校验、冲突响应。
        """
        try:
            from ..backend.decision import DecisionClient

            data = await request.get_json() if request.method == "POST" else None
            snapshot, values = describe_settings(self.config)
            providers = {"chat": [], "embedding": []}
            provider_list_errors = []
            for kind, getter in (
                ("chat", self.context.get_all_providers),
                ("embedding", self.context.get_all_embedding_providers),
            ):
                try:
                    for provider in getter():
                        meta = provider.meta()
                        providers[kind].append(
                            {"id": meta.id, "model": meta.model or ""}
                        )
                except Exception:
                    provider_list_errors.append(kind)
            snapshot["providers"] = providers
            snapshot["provider_list_errors"] = provider_list_errors
            snapshot["decision_service_status"] = DecisionClient(
                values.get("decision_service", {})
            ).status()
            if request.method == "GET":
                return jsonify(snapshot), 200
            if not isinstance(data, dict):
                return jsonify({"message": "请求格式不正确。"}), 400
            if data.get("revision") != snapshot["revision"]:
                return jsonify(
                    {
                        "message": "配置已在其他页面更新。请重新加载后再保存，避免覆盖新的设置。"
                    }
                ), 409
            updated = validate_settings_changes(
                values, snapshot["fields"], data.get("changes"), self.config.schema
            )
            if not can_reload_plugin(self.context):
                return jsonify({"message": "暂时无法应用设置，请重载插件后重试。"}), 503
            metadata = self.context.get_registered_star(PLUGIN_NAME)
            if metadata is None or metadata.star_cls is not self:
                return jsonify(
                    {"message": "插件已经重新加载，请刷新设置页面后重试。"}
                ), 409
            if any(
                not task.done()
                for task in (
                    *getattr(self, "_community_install_tasks", set()),
                    *getattr(self, "_community_update_tasks", set()),
                )
            ):
                return jsonify(
                    {"message": "正在安装或更新表情包，请等待完成后再保存设置。"}
                ), 409
            task_manager = getattr(self, "semantic_task_manager", None)
            if task_manager:
                if (
                    task_manager.active_pack_tasks()
                    or task_manager._external_pack_operations
                ):
                    return jsonify(
                        {"message": "正在处理表情包任务，请等待完成后再保存设置。"}
                    ), 409
            sync = getattr(self, "img_sync", None)
            sync_process = getattr(sync, "sync_process", None)
            if sync_process and sync_process.is_alive():
                return jsonify(
                    {"message": "图床正在同步，请等待完成后再保存设置。"}
                ), 409
            # 在让出执行权之前，使用 AstrBot 的原子配置写入器同步保存。
            try:
                self.config.clear()
                self.config.save_config(updated)
            except Exception:
                self.config.clear()
                self.config.update(values)
                raise
            snapshot, _ = describe_settings(self.config)
            snapshot["providers"] = providers
            snapshot["provider_list_errors"] = provider_list_errors
            snapshot["decision_service_status"] = DecisionClient(
                updated.get("decision_service", {})
            ).status()
        except ValueError as error:
            return jsonify({"message": str(error)}), 400
        except Exception:
            logger.exception("读取或保存插件设置失败")
            return jsonify(
                {"message": "读取或保存配置失败，请检查服务日志后重试。"}
            ), 500
        try:
            if await reload_plugin(self.context, PLUGIN_NAME):
                return jsonify(
                    {**snapshot, "applied": True, "message": "设置已保存并生效。"}
                ), 200
        except Exception:
            logger.exception("插件设置已保存，但重新加载失败")
        return jsonify(
            {
                **snapshot,
                "applied": False,
                "message": "设置已保存，但插件重载失败。请在 AstrBot 插件管理中重载此插件。",
            }
        ), 200

    async def _api_settings_rules(self):
        if request.method == "GET":
            try:
                return jsonify(get_selection_rules()), 200
            except Exception as e:
                logger.error(f"获取规则失败: {e}", exc_info=True)
                return jsonify({"message": f"获取规则失败: {str(e)}"}), 500

        try:
            data, error = await self._read_json_object()
            if error:
                return error
            rules = data.get("rules", [])
            async with self._get_runtime_file_lock():
                before = get_selection_rules()
                before_map = {
                    str(item.get("id") or ""): _normalize_pack_ids(
                        item.get("pack_ids") or item.get("pack_id")
                    )
                    for item in before.get("rules", [])
                    if isinstance(item, dict)
                }
                saved = save_selection_rules(rules)
                self._reload_personas()
            rebuild_packs = []
            if bool(getattr(self, "semantic_enabled", False)):
                for item in saved.get("rules", []):
                    if not isinstance(item, dict):
                        continue
                    rule_id = str(item.get("id") or "")
                    pack_ids = _normalize_pack_ids(
                        item.get("pack_ids") or item.get("pack_id")
                    )
                    for pack_id in pack_ids:
                        if pack_id in before_map.get(rule_id, []):
                            continue
                        status = self.semantic_task_manager.status(pack_id)
                        if status.get("dimension_rebuild_required") and status.get(
                            "semantic_caption_complete"
                        ):
                            rebuild_packs.append(pack_id)
            saved["semantic_rebuild_packs"] = sorted(set(rebuild_packs))
            return jsonify({"message": "规则保存成功", **saved}), 200
        except ValueError as e:
            return jsonify({"message": str(e)}), 400
        except Exception as e:
            logger.error(f"保存规则失败: {e}", exc_info=True)
            return jsonify({"message": f"保存规则失败: {str(e)}"}), 500

    async def _api_export_runtime_backup(self):
        try:
            data = await request.get_json()
            if data is not None and not isinstance(data, dict):
                return jsonify({"message": "请求格式无效"}), 400
            output_dir = self._resolve_webui_export_output_dir(
                (data or {}).get("output_dir")
            )
            result = await self._run_guarded_runtime_file_operation(
                "导出全量备份",
                export_runtime_backup,
                output_dir=output_dir,
            )
            return jsonify({"message": "全量备份导出成功", **result}), 200
        except ValueError as e:
            return jsonify({"message": str(e)}), 400
        except RuntimeError as e:
            return jsonify({"message": str(e)}), 409
        except Exception as e:
            logger.error(f"导出全量备份失败: {e}", exc_info=True)
            return jsonify({"message": f"导出全量备份失败: {str(e)}"}), 500

    async def _api_settings_targets(self):
        try:
            rules_payload = get_selection_rules()
            rules = (
                rules_payload.get("rules", [])
                if isinstance(rules_payload, dict)
                else []
            )

            session_targets = []
            seen_session_targets = set()
            if isinstance(rules, list):
                for rule in rules:
                    if not isinstance(rule, dict):
                        continue
                    if str(rule.get("scope") or "").strip() != "session":
                        continue
                    target = str(rule.get("target") or "").strip()
                    if not target or target in seen_session_targets:
                        continue
                    seen_session_targets.add(target)
                    session_targets.append(target)

            persona_targets = []
            for index, persona in enumerate(list_personas(self.context)):
                if hasattr(self, "_get_persona_key"):
                    persona_id = str(self._get_persona_key(persona, index)).strip()
                else:
                    persona_id = str(
                        persona.get("id") or persona.get("name") or index
                    ).strip()
                if not persona_id:
                    continue
                persona_name = str(persona.get("name") or persona_id)
                persona_targets.append({"id": persona_id, "label": persona_name})

            return (
                jsonify(
                    {
                        "persona_targets": persona_targets,
                        "session_targets": session_targets,
                    }
                ),
                200,
            )
        except Exception as e:
            logger.error(f"获取规则 target 建议值失败: {e}", exc_info=True)
            return jsonify({"message": f"获取规则 target 建议值失败: {str(e)}"}), 500

    async def _api_import_runtime_backup(self):
        temp_zip_path = None
        try:
            self._prepare_archive_upload_request()
            overwrite_param = request.args.get("overwrite")
            form = await request.form
            json_payload = await request.get_json(silent=True)

            overwrite_raw = overwrite_param
            if overwrite_raw is None:
                if isinstance(form, dict) and form.get("overwrite") is not None:
                    overwrite_raw = form.get("overwrite")
                elif isinstance(json_payload, dict):
                    overwrite_raw = json_payload.get("overwrite", "false")
                else:
                    overwrite_raw = "false"

            overwrite = str(overwrite_raw).lower() in {
                "1",
                "true",
                "yes",
                "on",
            }

            TEMP_DIR.mkdir(parents=True, exist_ok=True)
            safe_name = (
                f"runtime_restore_{int(time.time() * 1000)}_{secrets.token_hex(8)}.zip"
            )
            temp_zip_path = (TEMP_DIR / safe_name).resolve()

            files = await request.files
            if files and "file" in files:
                archive_file = files["file"]
                if not archive_file or not archive_file.filename:
                    return jsonify({"message": "无效的备份文件"}), 400
                if not str(archive_file.filename).lower().endswith(".zip"):
                    return jsonify({"message": "仅支持 zip 备份文件"}), 400
                await self._save_uploaded_file(archive_file, temp_zip_path)
            elif isinstance(json_payload, dict):
                file_name = str(json_payload.get("file_name") or "").strip()
                file_b64 = str(json_payload.get("file_b64") or "").strip()
                if not file_name or not file_name.lower().endswith(".zip"):
                    return jsonify({"message": "仅支持 zip 备份文件"}), 400
                if not file_b64:
                    return jsonify({"message": "缺少 file_b64"}), 400
                max_b64_length = ((MAX_PACK_ARCHIVE_BYTES + 2) // 3) * 4
                if len(file_b64) > max_b64_length:
                    raise RequestEntityTooLarge()

                def _decode_and_write_backup() -> None:
                    raw_bytes = base64.b64decode(file_b64, validate=True)
                    if len(raw_bytes) > MAX_PACK_ARCHIVE_BYTES:
                        raise RequestEntityTooLarge()
                    temp_zip_path.write_bytes(raw_bytes)

                try:
                    await asyncio.to_thread(_decode_and_write_backup)
                except (ValueError, binascii.Error):
                    return jsonify({"message": "file_b64 非法"}), 400
            else:
                return (
                    jsonify({"message": "缺少上传文件字段 file 或 JSON file_b64"}),
                    400,
                )

            result = await self._run_guarded_runtime_file_operation(
                "恢复全量备份",
                import_runtime_backup,
                temp_zip_path,
                overwrite=overwrite,
            )
            self._reload_personas()
            return jsonify({"message": "全量备份导入成功", **result}), 200
        except RuntimeError as e:
            return jsonify({"message": str(e)}), 409
        except RequestEntityTooLarge:
            return jsonify({"message": "备份文件超过 1 GB，无法通过 WebUI 导入"}), 413
        except (FileNotFoundError, ValueError) as e:
            return jsonify({"message": str(e)}), 400
        except Exception as e:
            logger.error(f"导入全量备份失败: {e}", exc_info=True)
            return jsonify({"message": f"导入全量备份失败: {str(e)}"}), 500
        finally:
            if temp_zip_path and temp_zip_path.exists():
                try:
                    temp_zip_path.unlink()
                except Exception:
                    pass

    @staticmethod
    def _runtime_backup_import_session_dir() -> Path:
        session_dir = (TEMP_DIR / "runtime_backup_import_sessions").resolve()
        session_dir.mkdir(parents=True, exist_ok=True)
        return session_dir

    def _runtime_backup_import_session_paths(
        self, session_id: str
    ) -> tuple[Path, Path]:
        normalized = str(session_id or "").strip().lower()
        if not re.fullmatch(r"[0-9a-f]{32}", normalized):
            raise ValueError("无效的备份导入会话，请重新选择备份文件")
        session_dir = self._runtime_backup_import_session_dir()
        return (
            (session_dir / f"{normalized}.zip").resolve(),
            (session_dir / f"{normalized}.json").resolve(),
        )

    def _cleanup_runtime_backup_import_sessions(self) -> None:
        session_dir = self._runtime_backup_import_session_dir()
        now = time.time()
        for path in session_dir.iterdir():
            try:
                if path.is_file() and now - path.stat().st_mtime > 1800:
                    path.unlink(missing_ok=True)
            except OSError:
                continue

    async def _api_start_runtime_backup_import_session(self):
        """创建运行时全量备份分片导入会话，突破单次 JSON/请求体大小上限。"""
        try:
            self._cleanup_runtime_backup_import_sessions()
            data, error = await self._read_json_object()
            if error:
                return error
            session_id = secrets.token_hex(16)
            filename = str(data.get("filename") or "").strip()
            total_chunks = _parse_int(data.get("total_chunks"), 0)
            overwrite_raw = data.get("overwrite", False)
            overwrite = (
                overwrite_raw
                if isinstance(overwrite_raw, bool)
                else str(overwrite_raw).strip().lower() in {"1", "true", "yes", "on"}
            )
            if not filename or not filename.lower().endswith(".zip"):
                raise ValueError("仅支持 zip 备份文件")
            if not 1 <= total_chunks <= 2000:
                raise ValueError("分片数量无效")
            archive_path, metadata_path = self._runtime_backup_import_session_paths(
                session_id
            )
            archive_path.write_bytes(b"")
            metadata_path.write_text(
                json.dumps(
                    {
                        "filename": filename,
                        "total_chunks": total_chunks,
                        "received_chunks": 0,
                        "overwrite": overwrite,
                        "created_at": time.time(),
                        "state": "uploading",
                    },
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )
            return (
                jsonify(
                    {
                        "message": "备份导入会话已创建",
                        "session_id": session_id,
                        "total_chunks": total_chunks,
                    }
                ),
                200,
            )
        except ValueError as exc:
            return jsonify({"message": str(exc)}), 400
        except (OSError, RuntimeError, TypeError, KeyError) as exc:
            logger.error("创建运行时备份导入会话失败：%s", exc, exc_info=True)
            return jsonify({"message": "创建备份导入会话失败"}), 500

    async def _api_upload_runtime_backup_import_chunk(
        self, session_id, index, total_chunks
    ):
        """追加运行时全量备份分片，收齐后立即执行恢复并清理临时文件。"""
        archive_path = None
        metadata_path = None
        discard_session = False
        try:
            self._prepare_archive_upload_request()
            self._cleanup_runtime_backup_import_sessions()
            archive_path, metadata_path = self._runtime_backup_import_session_paths(
                session_id
            )
            files = await request.files
            if not files or "file" not in files:
                raise ValueError("缺少上传文件字段 file")
            uploaded_file = files["file"]
            read = getattr(uploaded_file, "read", None) or uploaded_file.stream.read
            if inspect.iscoroutinefunction(read):
                chunk = await read()
            else:
                chunk = await asyncio.to_thread(read)
                if inspect.isawaitable(chunk):
                    chunk = await chunk

            if not metadata_path.is_file():
                raise ValueError("备份导入会话已失效，请重新选择备份文件")
            session_data = json.loads(metadata_path.read_text(encoding="utf-8"))
            if not isinstance(session_data, dict):
                raise TypeError("备份导入会话已失效，请重新选择备份文件")
            if session_data.get("state") != "uploading":
                return jsonify({"message": "备份已上传完成，请勿重复上传分片"}), 409
            chunk_index = _parse_int(index)
            chunk_total = _parse_int(total_chunks)
            if chunk_total != int(session_data.get("total_chunks") or 0):
                raise ValueError("分片总数与会话不一致，请重新上传")
            if not 0 <= chunk_index < chunk_total:
                raise ValueError("分片序号无效")
            if chunk_index != session_data["received_chunks"]:
                return jsonify({"message": "分片重复或顺序错误，请按顺序上传"}), 409
            if archive_path.stat().st_size + len(chunk) > MAX_PACK_ARCHIVE_BYTES:
                raise RequestEntityTooLarge()
            discard_session = True
            with archive_path.open("ab") as handle:
                handle.write(chunk)
            session_data["received_chunks"] = chunk_index + 1
            if chunk_index + 1 == chunk_total:
                session_data["state"] = "importing"
            metadata_path.write_text(
                json.dumps(session_data, ensure_ascii=False), encoding="utf-8"
            )
            if chunk_index + 1 < chunk_total:
                discard_session = False
                return (
                    jsonify(
                        {
                            "message": "分片已接收",
                            "received": chunk_index + 1,
                            "total": chunk_total,
                        }
                    ),
                    200,
                )

            import_task = asyncio.create_task(
                self._run_guarded_runtime_file_operation(
                    "恢复全量备份",
                    import_runtime_backup,
                    archive_path,
                    overwrite=bool(session_data.get("overwrite", False)),
                )
            )
            try:
                result = await asyncio.shield(import_task)
            except asyncio.CancelledError:
                await asyncio.gather(import_task, return_exceptions=True)
                raise
            self._reload_personas()
            return jsonify({"message": "全量备份导入成功", **result}), 200
        except RuntimeError as exc:
            return jsonify({"message": str(exc)}), 409
        except RequestEntityTooLarge:
            return jsonify({"message": "备份文件超过 1 GB，无法通过 WebUI 导入"}), 413
        except (FileNotFoundError, TypeError, ValueError, zipfile.BadZipFile) as exc:
            return jsonify({"message": str(exc)}), 400
        except (OSError, KeyError) as exc:
            logger.error("分片导入运行时备份失败：%s", exc, exc_info=True)
            return jsonify({"message": "分片导入全量备份失败"}), 500
        finally:
            if discard_session:
                for path in (archive_path, metadata_path):
                    if path:
                        try:
                            path.unlink(missing_ok=True)
                        except OSError:
                            pass
