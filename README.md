# hermes-easel-bridge

从 Hermes 个人微信会话使用本机 Easel Web。在微信里选择新闻、委托创作、查看进度和要求修改，网页里仍能打开同一条共享对话。

## 用法

- “列一下 Easel 的画像。”
- “用通用画像写 A7-2，面向普通读者。”
- “用科技号写 A7-2，重点谈使用成本。” A7-2 指第 7 期简报中的第二项。
- “这篇写到哪了？” “在原会话把开头缩短一半。”
- “看一下上期简报。”

实际画像、简报编号和来源取决于你的实例。多条会话并行时，请指明标题。涉及授权、模型选择或无法识别的问题请回 Easel Web 确认。

## 环境和范围

支持 macOS / Linux、Python 3.11+、带 Weixin 插件的 Hermes Gateway 及支持共享对话、任务账本和 SSE 回放的 Easel Web。验证基线为 Hermes Agent `bfc3c81caa2` 和 [Easel fork](https://github.com/muzhi1991/Easel/tree/dev) 的 `c499ae2`。使用 Hermes 进程内插件模式，依赖当前版本的 session_context 和插件管理器，升级后请先复测。插件没有公网监听端口。

只面向**一个受信的个人微信私聊**。在对应 profile 启用 Weixin、限制私聊白名单、设置该私聊为 Home Channel，并先从微信发送一条消息建立会话。插件读取 Easel 的回环 HTTP 接口，操作底层执行器的权限由 Easel 决定。用户可以明确要求 Easel 上传草稿或发布。能否执行取决于 Easel 的发布模式、账号和授权。需要在网页确认的授权仍由用户在 Easel Web 完成。

## 安装原生插件

1. 下载仓库，在目标 Hermes profile 的 `plugins/hermes-easel-bridge/` 内放入根目录的 `plugin.yaml`、`__init__.py` 和整个 `easel_bridge/`。确保 Hermes 的 Python 环境可导入 httpx。
2. 从目标 profile 已建立的微信会话中取得稳定的 session_key。在该 profile 的 config.yaml 中合并以下设置。保留原有插件、平台和工具列表。session_key 必须取自本机已核对的私聊，不能用模型提供的收件人替换。

~~~yaml
plugins:
  enabled:
    - hermes-easel-bridge
  entries:
    hermes-easel-bridge:
      allow_gateway_injection: true
      settings:
        session_key: "<your existing private Weixin session key>"
        url: "http://127.0.0.1:7860"
platform_toolsets:
  weixin:
    - easel_chat
~~~

3. 用 Hermes 加载插件，或在 Gateway 空闲时正常重启。确认 `hermes -p <profile> plugins list` 已启用。先从微信询问有哪些画像，再试一轮写作。运行实例的配置、会话标识与数据库应留在私有目录。
4. 可选的通知测试会向已绑定会话发送一条真实消息。在该 profile 的 `plugin-data/hermes-easel-bridge/` 建立空文件 `notify-test.once`。监督线程取走标记、验证画像读取，然后调用一次原会话注入。无自动重试。

停用时，在对应 profile 禁用插件并停用关联 Cron。停用只中止订阅，已提交的 Easel 工作仍会在 Easel 端运行。升级前请备份自己的配置和数据库。

## 新闻简报

使用 [提示词示例](examples/digest.zh.txt) 创建 Hermes Cron 作业。推荐设置如下。

| 参数 | 值 |
| --- | --- |
| schedule / timezone | `30 8,18 * * *` / `Asia/Shanghai` |
| enabled_toolsets | `["easel_news","no_mcp"]` |
| deliver / attach_to_session | `weixin` / `true` |
| context_from / continuity | 留空 / 关闭 |
| wrap_response / catch_up | `false` / `false` |

每次运行使用独立 session。作业仅需热点查询和快照保存两个工具。Hermes 仍可能加载基础身份和长期记忆。投递时镜像本期简报有助于用户直接回复编号。所有可用来源从 Easel 动态发现，单个来源不可用时跳过。保留 7 天的推荐指纹和近期标题用于去重，批次快照供后续选题。快照生成先于微信投递，因此不能作为送达凭据。普通新闻只作外部资料。

## 运行机制

| 操作 | 工具 |
| --- | --- |
| 画像、关联对话、近期消息 | easel_personas、easel_conversations、easel_history |
| 新建或继续原对话 | easel_send |
| 指定轮次状态和回复、回答有效选项 | easel_turn、easel_answer |
| 热点和推荐快照 | easel_topics、easel_digest、easel_recall |

工具用法写在工具定义中。插件不修改 Kiwi 的系统提示词，也不向普通对话追加固定提示。easel_send 原样转交工具收到的 text，仅指定 topic_ref 时附加对应的外部选题资料。后台事件只能触发读取和通知，提交或答题需要用户直接发来消息。

首次发送创建真实共享会话。用户明确选择通用画像时，工具传 `persona="通用模式"`，桥接与 Web 一样在创建请求中省略画像字段。遗漏画像或拼错名称时不会自动切换账号。续聊带最新 revision，避免覆盖网页修改。根据原消息及目标标识去重，提交超时后只核对原 turn ID。若创建会话时连接中断，可能留下空对话或 creating 记录，需要核对网页后再决定是否重新发起。不会自动换 ID 重写。

只有 Gateway 的注入接口就绪并持有本地文件锁时才启动监听。每轮使用独立 SSE 游标，问题及终态事件和游标保存在 profile 私有 SQLite。Web 手动追加的其他轮次不会主动通知。通常从带 turn_id 的快照取完整回复，快照被覆盖时回放本轮事件。成功状态不保证产生了稿件文件。没有结构化类型的 ACP 授权卡片不支持微信代答。

新事件通过 [Hermes 插件接口](https://hermesagent.com/docs/user-guide/features/plugins#injecting-messages)进入原会话，模型调用 easel_turn 读取结果并正常回复。尚未读取时最多调度三次，超过 72 小时的事件在下次交互仅汇总数量。重置原会话后，旧轮次停止通知。微信实际发送和恢复由 Hermes 自身管理，无法保证严格一次送达、已读或覆盖平台的重试期限。Gateway 需在线，微信登录和对话有效期由渠道控制。

## 可选 stdio MCP

其他本机客户端可以使用独立的 MCP 入口，Hermes 原生部署不需要再加载一遍。它使用独立目录、没有微信注入与 Cron。只适合受信的本机客户端。需要异步提问提醒和原位答题请使用原生插件，单独的 stdio 进程没有常驻问题监听器。

~~~sh
python3 -m venv .venv
.venv/bin/python -m pip install -r requirements-mcp.txt
.venv/bin/python mcp_server.py
~~~

客户端填入解释器和脚本的绝对路径。可用 EASEL_URL 指定本机地址、EASEL_BRIDGE_DATA 指定私有目录。调用 send 时为每条用户操作提供唯一 request_id，重试复用同一个值。使用 turn 获取结果。

## 本地验证

~~~sh
.venv/bin/python -m pip install -r requirements-dev.txt
.venv/bin/python -m pytest -q
.venv/bin/ruff check --select E4,E7,E9,F .
~~~

单元测试使用临时 SQLite、模拟 HTTP 和模拟注入，不调用模型或消息平台。
