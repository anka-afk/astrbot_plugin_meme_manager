# 开发指南

本文面向插件开发者与联动插件作者。安装和日常使用请阅读 [README](README.md)。

## 项目结构

| 路径                   | 职责                                       |
| ---------------------- | ------------------------------------------ |
| `main.py`              | 插件初始化、配置读取与 AstrBot 事件注册    |
| `mixins/`              | 消息处理、命令和 WebUI API                 |
| `backend/`             | 业务模块入口、自动收集与插件设置           |
| `backend/packs/`       | 表情包协议、选包、导入导出、分类与图片管理 |
| `backend/semantic/`    | 图片描述、向量索引、检索、元数据与任务执行 |
| `backend/meme_parser/` | 独立的完整回复与流式标签解析器             |
| `image_host/`          | 图床服务与同步                             |
| `pages/`               | 表情管理、资源广场、语义化、设置中心       |
| `pages/app/shared/`    | 四个页面共用的样式与交互源文件             |
| `tests/`               | Python 回归测试与前端预览工具              |

后端按业务职责归组，包内文件名省略重复前缀：

```text
backend/
├── packs/
│   ├── protocol.py       # Resource pack validation
│   ├── resolver.py       # Session and persona selection
│   ├── storage.py        # Installation, import, export and backup
│   ├── categories.py     # Category management
│   └── images.py         # Image operations
├── semantic/
│   ├── models.py
│   ├── caption.py
│   ├── index.py
│   ├── query.py
│   ├── storage.py
│   └── task.py
├── meme_parser/
│   ├── parser.py
│   ├── context.py
│   ├── types.py
│   └── text_safety.py
├── auto_collect.py
└── plugin_settings.py
```

测试对应放在 `tests/packs/`、`tests/semantic/`、`tests/parsing/` 和 `tests/image_host/`；跨模块的运行时与集成测试保留在 `tests/`。例如只检查解析器时，可运行 `python -m pytest tests/parsing -q`。

`main.py`、`config.py` 和 `_conf_schema.json` 保留在插件根目录。`pages/app/` 是 AstrBot 注册的统一页面入口，四个功能页作为其子目录，共享 `shared/` 中的样式、脚本和图标字体。模块位置调整不改变运行数据目录或配置文件位置。

## 配置与资源

插件参数保存在 AstrBot 的 `data/config/astrbot_plugin_meme_manager_config.json`。插件设置中心与 AstrBot 的配置页读写同一份配置；设置中心保存后通过 AstrBot 重载插件。配置字段定义在 `_conf_schema.json`，设置中心的分类与控件逻辑在 `pages/app/settings/config.js`。

当前只读取分组配置，不保留旧的平铺字段和别名。增加配置时，同时检查 schema、运行时读取、设置中心分组与配置接口测试。

辅助选图后端用 `generation.emotion.llm.backend`（默认 chat），检索词配置用 `semantic.query`（默认 generated），收集判断用 `auto_collect.judgment_backend`（默认 vision）；共享服务参数在 `decision_service`。决策请求不自动重试，失败或不确定的收集结果强制人工复核；独立图片理解只存为语义草稿。资源权限与候选复验由调用方负责，历史只记录成功发送。

设置弹窗复用原控件和唯一草稿，使用规则单独保存；`#config-group-<group.id>` 直达参数并兼容旧链接。模型目录仅读取草稿地址，不保存、不推理、不转发密钥；失败保留手填，迟到结果不得覆盖草稿。

运行数据位于 `data/plugin_data/meme_manager/`。启动时不再探测或迁移旧的全局表情目录，也不维护固定的默认表情目录别名；资源路径由 `backend/packs/resolver.py` 按当前规则动态解析。已有目录不会因移除旧机制而被删除。

主要文件：

- `registry.json`：已安装表情包。
- `selection_rules.json`：默认、会话和人格选包规则。
- `packs/<pack_id>/manifest.json`：表情包元信息。
- `packs/<pack_id>/memes_data.json`：分类与描述。
- `packs/<pack_id>/memes/`：按分类存放的图片。

分类提示词、主动发图工具和辅助选图共用非空分类缓存。缓存按图包目录和分类名集合区分，最多保留 64 项。扫描和根目录修改时间检查在线程池执行。插件内增删图片或重载人格会清理缓存。手动替换已有分类中的文件时，根目录修改时间可能不变，最多约 30 秒后刷新。发图时仍重新检查实际文件。

## 解析与消息发送

`backend/meme_parser/context.py` 维护代码、链接、注释与推理区状态；`parser.py` 识别标签并按原文位置编辑；`types.py` 定义不可变结果。完整文本调用 `MemeParser.parse()`，增量文本使用每条回复独立的 `feed()` / `finish()`，不要在会话之间共享解析器实例。

解析结果包含原文偏移、被消费的标记和资源限制诊断。分类和图片 ID 由发送层根据当前请求绑定的表情包校验。解析模块不调用模型、不读取图片，也不承担发送职责。

紧邻已识别 `&&…&&` 标记的未转义字面 `\n` 或 `\r\n` 归一为 LF。语义 ID 必须能在目标会话的图包中解析到图片，否则只移除标记，保留原始转义字符。代码等受保护文本及可识别的 Windows 路径（含双引号内带空格的路径）保持原样。工具和联动接口对组件文本和虚拟换行应用标记编辑，再执行自定义清理，不移动媒体组件。

流式装饰钩子在平台消费消息流前过滤文本；最终响应钩子确定选图，平台正常消费完消息流并完成发送后补发图片。补发不依赖 `STREAMING_FINISH` 装饰阶段，兼容插件通过 `event.request_llm()` 发起的流式回复；失败、取消或未消费完的流不补发，后续结束钩子也不会重复发送已处理的选择。普通歧义片段可能缓冲到行尾；待确认的行内反引号片段暂存至闭合或回复结束，未闭合时按普通文本重新解析。待确认片段累计超过 16,384 字符时停止推测并记录 `inline_code_limit_exceeded`，常规模式保留该片段及后续原文，最终标签过滤模式继续清理标记。解析器不是完整 CommonMark 渲染器，不回溯修改已发送内容；单行超过 16,384 字符或推理嵌套超过 64 层时，当前行及后续内容原样通过并记录诊断。

## 后台选图与发图

支持 [AstrBot 插件间服务](https://github.com/AstrBotDevs/AstrBot/blob/master/docs/zh/dev/star/guides/plugin-services.md) 的宿主会在插件初始化后提供 `anka/meme_manager:meme-send`。旧版宿主可继续使用下方的事件接口。协议和类型存根分别见 [service_protocol.py](service_protocol.py) 和 [contract/meme-send](contract/meme-send/__init__.pyi)。

在设置中心的「模式」页选择「额外辅助」，配置聊天模型或决策服务。后台任务发完正文后，可用同一个目标会话的 `umo` 为摘要配图。服务只发送图片，正文由调用方负责。

```python
from astrbot.api.star import ServiceUnavailableError


async def append_meme(context, umo: str, summary: str):
    try:
        service = await context.service.require(
            "anka/meme_manager", "meme-send", timeout=0
        )
        return await service.send_meme(umo=umo, text=summary)
    except ServiceUnavailableError:
        return None
```

- `umo` 使用 AstrBot 的完整会话标识，例如 `bot:GroupMessage:123`。可传入 `persona_id` 指定目标人格，省略时由宿主解析。选包沿用会话、人格和默认规则。不需要构造 `AstrMessageEvent`。
- 只想拿到原图时调用 `await service.pick_meme(umo=umo, text=summary)`。`paths` 中的本地原图归图包所有，请按只读方式使用。选图不会写入发送历史。两个方法分别独立选图，每次调用都会单独判定概率，按需调用其中一个即可。
- 显式调用服务不依赖 LLM 请求钩子的触发范围。分类和语义选图都遵守自动配图概率、数量上限及「仅通过工具发送表情」设置。服务发送依赖平台支持 `context.send_message`。

两个方法均返回包含 `status`、`reason`、`paths`、`sent` 的字典。仅 `picked` 返回路径，`sent` 字段始终为成功发送张数。部分发送失败时先检查计数，避免重复发送。

| status | 含义 | reason |
| --- | --- | --- |
| `picked` / `sent` | 已选图 / 已发送 | 空字符串 |
| `skipped` | 未启用辅助选图、选图器不可用或没有匹配项 | `selector_disabled`、`selector_unavailable`、`no_match` |
| `skipped` | 仅工具模式、数量上限为零或未命中概率 | `tool_only`、`limit`、`probability` |
| `error` | 参数、选图或发送失败 | `invalid_request`、`selection_failed`、`send_failed` |

## 插件联动接口

- `backend/message_tool.py` 仅包装当前请求的 AstrBot 内置 `send_message_to_user`，在原工具校验后复用 `_prepare_outgoing_message()`。每次调用隔离选图与临时文件，保留媒体组件；跨会话解析目标人格和图包。
- 自动概率与数量由整轮共享，按目标去重；成功后才记录发送，部分失败保留已发正文记录，取消时清理临时文件。`send_meme` 与自动补图互斥。
- 为了兼容「其他插件自己请求 LLM 并发送消息」的场景，本插件提供了公开接口。
- 其他插件在发送前可主动调用本插件接口，自动清理 `&&happy&&` 等标记并按本插件规则发送表情包。

LLM 请求钩子收到未携带来源标记的请求时，保守按插件请求处理，并补装已有的发送监听；不会因缺少 `provider_request` 将其视为普通聊天。触发范围设为“仅普通聊天”时仍跳过，允许插件请求时才继续处理。已有来源标记保持不变；仅触发响应钩子、未经过请求钩子的无来源响应仍不处理。

来源兜底会记录中文 INFO 日志；请求和响应因触发范围被跳过时记录中文 DEBUG 日志，包含来源及触发范围。排查第三方插件联动时，可将插件日志级别调为 DEBUG。完全绕过 AstrBot 请求与响应钩子的调用，仍需使用下方联动接口。

示例：

```python
from astrbot.api.message_components import Plain
from astrbot.core.message.message_event_result import MessageChain


async def send_with_meme_manager(context, event, text: str):
    # 获取已注册的插件实例。
    md = context.get_registered_star("meme_manager")
    plugin = md.star_cls if md and md.star_cls else None

    if not plugin:
        # 插件不可用时正常发送。
        await event.send(MessageChain([Plain(text)]))
        return

    # 解析并发送文本及所选图片。
    await plugin.compat_send_message(event, text)
```

如果你希望自己控制发送时机，也可以使用两段式接口：

```python
async def send_in_two_steps(context, event, chain: MessageChain):
    md = context.get_registered_star("meme_manager")
    plugin = md.star_cls if md and md.star_cls else None
    if not plugin:
        await event.send(chain)
        return

    prepared = await plugin.compat_prepare_message(event, chain)

    # 发送准备好的文本与组件。
    cleaned_chain = prepared["cleaned_chain"]
    if cleaned_chain.chain:
        await event.send(cleaned_chain)

    # 通过公开 API 发送准备好的图片。
    await plugin.compat_send_prepared_message(
        event,
        prepared,
        send_text=False,
        send_images=True,
    )
```

接口说明：

- `compat_prepare_message(event, message)`：仅做处理，不发送，返回清理后的消息链与待发送图片。
- `compat_send_message(event, message, send_images=True)`：直接完成处理与发送。
- `compat_send_prepared_message(event, prepared, send_text=True, send_images=True)`：发送预处理结果（适合两段式流程）。
- `message` 支持 `str` / `list` / `MessageChain`。

图包管理还提供两个异步接口：`await plugin.get_pack_status(pack_id)` 查询本地图包状态（`missing` / `ready` / `error`），`await plugin.install_pack(source, expected_pack_id=None)` 从调用方提供的 GitHub 来源安装。`source` 使用 `{"type": "github", "repo": "owner/repo", "ref": "v1.0.0", "subpath": "."}` 格式。安装返回实际图包 ID 等存储结果，不覆盖已有图包、不修改使用规则、不清理空图包；来源、安装时机及选包策略由调用方负责。指定 `expected_pack_id` 时，清单不符或同 ID 已存在会在写入前抛出异常；未指定时沿用现有导入器的重名编号规则。取消调用会等待现有安装线程收尾。

## 前端开发与检查

页面使用原生 HTML、CSS 和 JavaScript。AstrBot 将静态资源限制在注册页面的目录内，因此四个功能页统一位于 `pages/app/` 下，通过 `../shared/` 引用同一份公共资源。直接修改 `pages/app/shared/` 即可，无需复制或构建。新增资源也应放在 `app/` 内，避免越过页面目录边界。

图床教程位于 `pages/app/settings/index.html`，交互入口在 `storage-guide.js`；更新教程时核对实际配置字段及服务商官方说明，避免写死套餐额度。

主题颜色统一定义在 `pages/app/shared/ui.css`，各页使用语义变量设置背景、文字、边框和状态色。AstrBot 在加载页面和切换主题时更新根元素的 `data-theme="light/dark"`；没有该属性时才跟随系统的深浅色偏好。实心主按钮使用 `--primary` / `--on-primary`，链接使用 `--link`，成功、警告和错误使用各自独立的状态变量。修改颜色时同时检查普通、悬停、禁用和弹窗状态，图片资源保持原色。

公共层同时维护间距、圆角、字号和控件尺寸：间距使用 `--space-4` 至 `--space-32` 的既有档位；常规控件 40px、紧凑控件 32px、触控目标至少 44px。页面主标题、分区标题和卡片标题分别使用 `--font-title`、`--font-subtitle` 和 `--font-section`。按钮外观优先使用公共主按钮及 `secondary`、`ghost`、`danger`，紧凑尺寸使用 `compact`，图标按钮使用 `icon-button`。页面样式只补充业务布局和确有必要的状态，不再通过全局 `button` 或末尾覆盖块重定义公共外观。

原生弹窗使用 `ui-dialog`，标题使用 `ui-dialog-title`。包含独立头部和底部的弹窗额外使用 `ui-dialog-sectioned`，头部和底部使用 `ui-dialog-heading`、`ui-dialog-actions`；页面特例应限定在对应弹窗内。清理旧样式时同时核对 HTML、脚本生成的 DOM 和动态状态类，保留加载、审核、拖拽及移动端抽屉行为。

本地界面预览：

```sh
node tests/frontend/preview.mjs
```

预览使用模拟接口，仅用于布局和交互检查，不能代替真实 AstrBot 联调。URL 可添加 `?theme=light` 或 `?theme=dark` 模拟宿主的初始主题，预览工具中的按钮可以实时切换深浅色；这些控件仅存在于模拟预览中。

## Python 验证

代码注释、文档字符串和面向开发者的日志统一使用中文。文档字符串保留 Google 风格的 `Args:`、`Returns:`、`Raises:` 等结构标签；配置键、协议字段、工具参数名、日志占位符、检查器指令和第三方许可声明保留原文。

开发和测试环境需要 Python 3.12 或更新版本，以及 AstrBot 4.28.2 或更新版本。

在安装了 AstrBot 与插件依赖的环境中，从插件根目录运行：

```sh
python -m pytest tests -q
ruff format .
ruff check .
```

测试目录若被 Ruff 配置排除，还需显式检查本次修改的测试文件。涉及 AstrBot 初始化的测试应使用隔离的数据目录，避免影响正在运行的实例配置。流式改动应覆盖任意切块、源流取消和异常、重复钩子及非文本组件；模型选图效果需要另行用真实对话验证。

自动收集的完整模拟流程可单独运行：

```sh
python -m pytest tests/test_auto_collect_flow.py -q
node --test tests/frontend/collection-review.test.mjs
```

流程测试使用临时 PNG/GIF 文件、真实后台队列、审核 API、表情包写入及语义存储，覆盖消息临时文件释放、处理中去重、改分类接收、拒收后重启、两种模式自动接收及模型失败恢复。仅外部视觉模型返回值使用可控替身，不会调用真实模型或写入运行中的图库；模型识别质量和平台实际消息格式仍需真实环境验证。
