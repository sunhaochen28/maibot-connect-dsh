"""DSH 桥接（MaiBot 端插件）。

在 MaiBot 进程里开一个只监听 127.0.0.1 的小型 HTTP 服务，供 DSH 端插件：

* ``GET  /maibot-bridge/ping``    连通性测试，返回 MaiBot 昵称和版本；
* ``GET  /maibot-bridge/profile`` 返回人格、学习内容（黑话/表达方式）与长期记忆；
* ``POST /maibot-bridge/chat``    把消息以主人身份送进 MaiBot 内部聊天并等待回复；
* ``POST /maibot-bridge/send``    通过 MaiBot 的会话与出站链路，向指定 QQ 用户/群发送文本消息。

同时，在 MaiBot 的插件配置页提供 DSH 端口设置与「测试 DSH 连接」按钮。
本插件对 MaiBot 的知识库只做只读查询，不会写入或修改知识库、配置或数据库。
"""

from __future__ import annotations

import asyncio
import json
import re
import sqlite3
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple

from aiohttp import web

from maibot_sdk import ConfigWidget, ConfigWidgetState, Field, HookHandler, MaiBotPlugin, PluginConfigBase
from maibot_sdk.types import HookMode

PLUGIN_VERSION = "1.1.0"
PREFIX = "/maibot-bridge"
QUIET_SECONDS = 1.6
PROFILE_CACHE_SECONDS = 10.0

# SQLite 的只读 URI 需要把特殊字符转义；本地路径用 percent-encoding 即可。
def _sqlite_ro(path: Path) -> sqlite3.Connection:
    uri = "file:" + str(path).replace("?", "%3f").replace("#", "%23") + "?mode=ro"
    conn = sqlite3.connect(uri, uri=True, timeout=2.0)
    conn.row_factory = sqlite3.Row
    return conn


def _clean(value: Any, limit: int) -> str:
    text = str(value or "").replace("\r\n", "\n")
    text = re.sub(r"[ \t]+\n", "\n", text).strip()
    return text[:limit]


def _one_line(value: Any, limit: int) -> str:
    return re.sub(r"\s+", " ", str(value or "")).strip()[:limit]


def _sentence(value: Any, limit: int = 300) -> str:
    text = _clean(value, limit)
    return re.sub(r"\s+", " ", text).strip()


def _text_from_message(message: Dict[str, Any]) -> str:
    """从 Hook 序列化后的消息里取纯文本。"""

    processed = message.get("processed_plain_text")
    if isinstance(processed, str) and processed.strip():
        return processed.strip()
    raw = message.get("raw_message")
    if not isinstance(raw, dict):
        return ""
    parts: List[str] = []
    for component in raw.get("components") or []:
        if not isinstance(component, dict) or component.get("type") not in ("text", "plain_text"):
            continue
        data = component.get("data")
        if isinstance(data, str):
            parts.append(data)
        elif isinstance(data, dict):
            for key in ("text", "content", "value"):
                if isinstance(data.get(key), str):
                    parts.append(data[key])
                    break
        elif isinstance(component.get("text"), str):
            parts.append(component["text"])
    return "".join(parts).strip()


class BridgeSectionConfig(PluginConfigBase):
    """DSH 访问 MaiBot 的入口设置。"""

    __ui_label__ = "MaiBot 桥接服务"
    __ui_icon__ = "server"
    __ui_order__ = 0

    port: int = Field(
        default=8799,
        ge=1,
        le=65535,
        description="MaiBot 向 DSH 开放的端口（只监听 127.0.0.1）；DSH 端设置页填入同一个端口",
    )
    token: str = Field(
        default="",
        description="可选访问令牌；填写后 DSH 端的令牌必须与此一致。留空则仅依靠本机回环地址限制访问",
    )


class PluginSectionConfig(PluginConfigBase):
    """插件基础配置（宿主用于启停和配置版本迁移）。"""

    __ui_label__ = "插件"
    __ui_icon__ = "package"
    __ui_order__ = 0

    enabled: bool = Field(
        default=True,
        description="是否启用插件；关闭后桥接服务不会启动",
    )
    config_version: str = Field(
        default=PLUGIN_VERSION,
        description="配置版本",
    )


class DshSectionConfig(PluginConfigBase):
    """DSH 一侧的端口设置（供测试）。"""

    __ui_label__ = "DSH 连接"
    __ui_icon__ = "plug"
    __ui_order__ = 1

    port: int = Field(
        default=3080,
        ge=1,
        le=65535,
        description="DeepSeek Harness 的开放端口（本机默认 3080）；保存配置后会自动测试连通性",
    )
    token: str = Field(
        default="",
        description="DSH 端插件设置的访问令牌（可选，需与 DSH 端一致）",
    )
    timeout_seconds: float = Field(
        default=90.0,
        ge=5.0,
        le=170.0,
        description="等待 MaiBot 回复的最长秒数（DSH 端自身的等待上限是 180 秒）",
    )


class MaibotBridgeConfig(PluginConfigBase):
    """MaiBot 端插件配置。"""

    plugin: PluginSectionConfig = Field(default_factory=PluginSectionConfig)
    bridge: BridgeSectionConfig = Field(default_factory=BridgeSectionConfig)
    dsh: DshSectionConfig = Field(default_factory=DshSectionConfig)


@dataclass
class _PendingChat:
    """一次等待 MaiBot 回复的聊天请求。"""

    messages: List[str] = field(default_factory=list)
    sent_ids: Set[str] = field(default_factory=set)
    seen_ids: Set[str] = field(default_factory=set)
    done: asyncio.Event = field(default_factory=asyncio.Event)
    timer: Optional[asyncio.Task] = None

    def cancel_timer(self) -> None:
        if self.timer is not None and not self.timer.done():
            self.timer.cancel()
        self.timer = None


class MaibotBridgePlugin(MaiBotPlugin):
    """MaiBot 与 DSH 之间的本地桥接。"""

    config_model = MaibotBridgeConfig

    config_widgets = [
        ConfigWidget(id="bridge_status", kind="status", label="MaiBot 桥接服务状态"),
        ConfigWidget(id="test_dsh", kind="action", label="测试 DSH 连接"),
    ]

    def __init__(self) -> None:
        """初始化。"""

        super().__init__()
        self._runner: Optional[web.AppRunner] = None
        self._serving: Tuple[str, str] = ("", "")
        self._pending: Optional[_PendingChat] = None
        self._chat_lock = asyncio.Lock()
        self._identity: Dict[str, str] = {"platform": "internal", "user_id": "owner"}
        self._widgets: Dict[str, ConfigWidgetState] = {
            widget.id: ConfigWidgetState(text="尚未测试", tone="neutral")
            for widget in self.config_widgets
        }
        self._widgets["bridge_status"].text = "正在启动"
        self._profile_cache: Tuple[float, Dict[str, Any]] = (0.0, {})
        self._test_task: Optional[asyncio.Task] = None

    # ------------------------------------------------------------------
    # 生命周期
    # ------------------------------------------------------------------
    async def on_load(self) -> None:
        """启动本地 HTTP 服务。"""

        try:
            identity = await self.ctx.internal_chat.identity()
            if isinstance(identity, dict):
                self._identity = {
                    "platform": str(identity.get("platform") or "internal"),
                    "user_id": str(identity.get("user_id") or "owner"),
                }
        except Exception as exc:
            self.ctx.logger.warning(f"读取内部聊天身份失败，使用默认值: {exc}")

        await self._start_server()
        self.ctx.logger.info(
            f"DSH 桥接已就绪：监听 127.0.0.1:{self.config.bridge.port}，"
            f"DSH 端口 {self.config.dsh.port}"
        )

    async def on_unload(self) -> None:
        """卸载时停止 HTTP 服务并结束未完成的等待。"""

        await self._stop_server()
        await self._fail_pending("插件已卸载")
        if self._test_task is not None and not self._test_task.done():
            self._test_task.cancel()
        self._test_task = None

    async def on_config_update(self, scope: str, config_data: dict[str, Any], version: str) -> None:
        """配置热更新：端口或令牌变化时重启服务，并在保存后自动测试 DSH。"""

        del config_data, version
        if scope != "self":
            return
        target = (str(self.config.bridge.port), str(self.config.bridge.token))
        if target != self._serving:
            self.ctx.logger.info(f"桥接配置变化，重启 HTTP 服务: {self._serving} -> {target}")
            await self._stop_server()
            await self._start_server()
        # 保存配置后自动测一次 DSH，满足“设置完成后测试能否联通”。
        self._schedule_dsh_test(announce=True)

    # ------------------------------------------------------------------
    # 设置页运行时控件
    # ------------------------------------------------------------------
    async def get_config_widget_state(self) -> dict[str, ConfigWidgetState]:
        """返回设置页状态控件；只读内存，不执行耗时 I/O。"""

        return {key: value.model_copy(deep=True) for key, value in self._widgets.items()}

    async def on_config_widget_action(self, action_id: str) -> None:
        """处理“测试 DSH 连接”按钮。"""

        if action_id != "test_dsh":
            raise ValueError(f"未知控件操作: {action_id}")
        await self._run_dsh_test(announce=True)

    def _set_widget(self, widget_id: str, text: str, tone: str = "neutral") -> None:
        if widget_id in self._widgets:
            self._widgets[widget_id] = ConfigWidgetState(text=_clean(text, 2000), tone=tone)

    # ------------------------------------------------------------------
    # HTTP 服务
    # ------------------------------------------------------------------
    def _build_app(self) -> web.Application:
        @web.middleware
        async def authenticate(request: web.Request, handler: Any) -> web.StreamResponse:
            token = str(self.config.bridge.token or "")
            if token and request.headers.get("X-Maibot-Bridge-Token", "") != token:
                return web.json_response({"ok": False, "error": "unauthorized"}, status=401)
            return await handler(request)

        app = web.Application(middlewares=[authenticate], client_max_size=32 * 1024)
        app.router.add_get(f"{PREFIX}/ping", self._handle_ping)
        app.router.add_get(f"{PREFIX}/profile", self._handle_profile)
        app.router.add_post(f"{PREFIX}/chat", self._handle_chat)
        app.router.add_post(f"{PREFIX}/send", self._handle_send)
        return app

    async def _start_server(self) -> None:
        """启动（或忽略失败的）HTTP 服务。"""

        port = int(self.config.bridge.port)
        try:
            runner = web.AppRunner(self._build_app(), access_log=None)
            await runner.setup()
            site = web.TCPSite(runner, "127.0.0.1", port)
            await site.start()
        except Exception as exc:
            self._set_widget("bridge_status", f"启动失败：{exc}", "error")
            self.ctx.logger.error(f"DSH 桥接启动失败（端口 {port}）: {exc}")
            return
        self._runner = runner
        self._serving = (str(self.config.bridge.port), str(self.config.bridge.token))
        self._set_widget("bridge_status", f"正在监听 127.0.0.1:{port}", "success")

    async def _stop_server(self) -> None:
        """停止 HTTP 服务；不会触碰 MaiBot 主程序。"""

        runner = self._runner
        self._runner = None
        self._serving = ("", "")
        if runner is not None:
            try:
                await runner.cleanup()
            except Exception as exc:
                self.ctx.logger.warning(f"关闭桥接服务时出错: {exc}")
        self._set_widget("bridge_status", "已停止", "warning")

    async def _handle_ping(self, request: web.Request) -> web.Response:
        del request
        nickname = ""
        try:
            nickname = _one_line(await self.ctx.config.get("bot.nickname", ""), 120)
        except Exception:
            pass
        return web.json_response({
            "ok": True,
            "app": "maibot",
            "version": PLUGIN_VERSION,
            "nickname": nickname or "MaiBot",
        })

    async def _handle_profile(self, request: web.Request) -> web.Response:
        del request
        try:
            profile = await self.build_profile()
            return web.json_response({"ok": True, **profile})
        except Exception as exc:
            self.ctx.logger.error(f"读取 MaiBot 人格/记忆失败: {exc}", exc_info=True)
            return web.json_response({"ok": False, "error": str(exc)}, status=500)

    async def _handle_chat(self, request: web.Request) -> web.Response:
        try:
            body = await request.json()
        except Exception:
            return web.json_response({"ok": False, "error": "请求体不是合法 JSON"}, status=400)
        text = str((body or {}).get("text") or "").strip()
        if not text:
            return web.json_response({"ok": False, "error": "消息不能为空"}, status=400)
        if len(text) > 2000:
            return web.json_response({"ok": False, "error": "消息过长（最多 2000 字）"}, status=400)
        try:
            reply = await self.chat(text)
        except asyncio.TimeoutError:
            return web.json_response({"ok": False, "error": "等待 MaiBot 回复超时"}, status=504)
        except Exception as exc:
            self.ctx.logger.error(f"MaiBot 内部聊天失败: {exc}", exc_info=True)
            return web.json_response({"ok": False, "error": str(exc)}, status=502)
        return web.json_response({"ok": True, "reply": reply})

    async def _handle_send(self, request: web.Request) -> web.Response:
        """通过 MaiBot 向指定 QQ 用户/群发送文本消息。"""

        try:
            body = await request.json()
        except Exception:
            return web.json_response({"ok": False, "error": "请求体不是合法 JSON"}, status=400)
        if not isinstance(body, dict):
            return web.json_response({"ok": False, "error": "请求体必须是 JSON 对象"}, status=400)
        user_id = str(body.get("user_id") or body.get("userId") or "").strip()
        group_id = str(body.get("group_id") or body.get("groupId") or "").strip()
        text = str(body.get("message") or body.get("text") or "").strip()
        if user_id and group_id:
            return web.json_response({"ok": False, "error": "user_id 与 group_id 只能填一个"}, status=400)
        if not user_id and not group_id:
            return web.json_response({"ok": False, "error": "需要 user_id（私聊）或 group_id（群聊）"}, status=400)
        target = group_id or user_id
        if not target.isdigit():
            return web.json_response({"ok": False, "error": "user_id/group_id 必须是数字"}, status=400)
        if not text:
            return web.json_response({"ok": False, "error": "消息不能为空"}, status=400)
        if len(text) > 2000:
            return web.json_response({"ok": False, "error": "消息过长（最多 2000 字）"}, status=400)
        try:
            result = await self.send_to_qq(user_id=user_id, group_id=group_id, text=text)
        except Exception as exc:
            self.ctx.logger.error(f"通过 MaiBot 发送 QQ 消息失败: {exc}", exc_info=True)
            return web.json_response({"ok": False, "error": str(exc)}, status=502)
        return web.json_response(result)

    async def send_to_qq(self, *, user_id: str = "", group_id: str = "", text: str) -> Dict[str, Any]:
        """在 MaiBot 中打开目标会话，并通过 ``ctx.send`` 投递文本。"""

        kind = "group" if group_id else "private"
        target = group_id or user_id
        open_result = await self.ctx.chat.open_session(
            platform="qq",
            chat_type=kind,
            user_id=user_id if kind == "private" else "",
            group_id=group_id if kind == "group" else "",
        )
        if not isinstance(open_result, dict) or open_result.get("success") is not True:
            error = str(open_result.get("error") or "") if isinstance(open_result, dict) else ""
            raise RuntimeError(error or "在 MaiBot 中打开目标会话失败")
        stream_id = str(open_result.get("stream_id") or open_result.get("session_id") or "").strip()
        if not stream_id:
            stream = open_result.get("stream") or {}
            stream_id = str(stream.get("stream_id") or stream.get("session_id") or "").strip()
        if not stream_id:
            raise RuntimeError("MaiBot 未返回目标会话的 stream_id")

        sent = await self.ctx.send.text(text, stream_id, return_details=True)
        if isinstance(sent, dict):
            ok = bool(sent.get("success") or sent.get("sent"))
            message_id = str(sent.get("message_id") or "").strip()
            error = str(sent.get("error") or "").strip()
        else:
            ok = bool(sent)
            message_id = ""
            error = ""
        if not ok:
            raise RuntimeError(error or "MaiBot 未能发送消息")

        self.ctx.logger.info(
            f"DSH 请求通过 MaiBot 发送 QQ {'群' if kind == 'group' else '私聊'} "
            f"{target}：message_id={message_id or '<unknown>'}"
        )
        return {
            "ok": True,
            "kind": kind,
            "target": target,
            "stream_id": stream_id,
            "message_id": message_id,
        }

    # ------------------------------------------------------------------
    # DSH 连通性测试
    # ------------------------------------------------------------------
    def _schedule_dsh_test(self, *, announce: bool) -> None:
        if self._test_task is not None and not self._test_task.done():
            self._test_task.cancel()
        self._test_task = asyncio.create_task(self._run_dsh_test(announce=announce))

    async def _run_dsh_test(self, *, announce: bool) -> None:
        """GET DSH 的 /maibot-bridge/api/ping。"""

        port = int(self.config.dsh.port)
        token = str(self.config.dsh.token or "")
        if announce:
            self._set_widget("test_dsh", "正在测试…", "neutral")
        import aiohttp

        started = time.monotonic()
        headers = {"accept": "application/json"}
        if token:
            headers["X-Maibot-Bridge-Token"] = token
        url = f"http://127.0.0.1:{port}/maibot-bridge/api/ping"
        try:
            timeout = aiohttp.ClientTimeout(total=5)
            async with aiohttp.ClientSession(timeout=timeout) as session:
                async with session.get(url, headers=headers) as response:
                    payload = await response.json(content_type=None)
                    if response.status != 200 or not isinstance(payload, dict) or payload.get("ok") is not True:
                        raise RuntimeError(
                            f"HTTP {response.status}: {(payload or {}).get('error', '响应异常') if isinstance(payload, dict) else '响应异常'}"
                        )
        except Exception as exc:
            self._set_widget("test_dsh", f"连接失败：{exc}", "error")
            self.ctx.logger.warning(f"DSH 连接测试失败（127.0.0.1:{port}）: {exc}")
            return
        latency = int((time.monotonic() - started) * 1000)
        enabled = "已启用" if payload.get("enabled") else "未启用"
        self._set_widget("test_dsh", f"已连通 DSH（{latency} ms，DSH 端{enabled}）", "success")
        self.ctx.logger.info(f"DSH 连接测试成功：127.0.0.1:{port}，{latency} ms")

    # ------------------------------------------------------------------
    # 人格 / 学习内容 / 长期记忆（只读）
    # ------------------------------------------------------------------
    def _project_root(self) -> Path:
        """从插件数据目录推导 MaiBot 项目根目录。"""

        data_dir = Path(str(self.ctx.paths.data_dir)).resolve()
        # data/plugins/<plugin_id> -> MaiBot-main
        if data_dir.parent.name == "plugins" and len(data_dir.parents) >= 2:
            return data_dir.parents[2]
        cwd = Path.cwd().resolve()
        if (cwd / "data" / "MaiBot.db").is_file():
            return cwd
        return data_dir.parents[2] if len(data_dir.parents) >= 2 else cwd

    async def build_profile(self) -> Dict[str, Any]:
        """读取当前人格、学习内容和长期记忆，返回给 DSH 端。"""

        now = time.monotonic()
        cached_at, cached = self._profile_cache
        if cached and now - cached_at < PROFILE_CACHE_SECONDS:
            return cached

        nickname = ""
        personality = ""
        reply_style = ""
        try:
            nickname = _one_line(await self.ctx.config.get("bot.nickname", ""), 120)
            personality = _clean(await self.ctx.config.get("personality.personality", ""), 8000)
            reply_style = _clean(await self.ctx.config.get("personality.reply_style", ""), 4000)
        except Exception as exc:
            self.ctx.logger.warning(f"读取 MaiBot 人格配置失败: {exc}")
        if reply_style:
            personality = (personality + "\n\n【回复风格】\n" + reply_style).strip()

        root = self._project_root()
        memory = await asyncio.to_thread(self._read_memory, root)
        user_name = ""
        try:
            profile_file = root / "data" / "internal_chat_profile.json"
            if profile_file.is_file():
                user_name = _one_line(json.loads(profile_file.read_text(encoding="utf-8")).get("user_name", ""), 120)
        except Exception:
            user_name = ""

        profile: Dict[str, Any] = {
            "nickname": nickname or "MaiBot",
            "user_name": user_name,
            "personality": personality,
            "learnings": memory["learnings"],
            "long_term": memory["long_term"],
            "stats": {
                "learnings": len(memory["learnings"]),
                "long_term": len(memory["long_term"]),
                "jargons": memory["counts"].get("jargons", 0),
                "expressions": memory["counts"].get("expressions", 0),
                "episodes": memory["counts"].get("episodes", 0),
                "facts": memory["counts"].get("facts", 0),
            },
        }
        self._profile_cache = (now, profile)
        return profile

    def _read_memory(self, root: Path) -> Dict[str, Any]:
        """只读查询 MaiBot.db 与 a-memorix 元数据库。"""

        learnings: List[str] = []
        long_term: List[str] = []
        counts: Dict[str, int] = {}

        main_db = root / "data" / "MaiBot.db"
        if main_db.is_file():
            try:
                with _sqlite_ro(main_db) as conn:
                    counts["jargons"] = int(
                        conn.execute(
                            "SELECT count(*) FROM jargons WHERE trim(coalesce(content,'')) <> ''"
                        ).fetchone()[0]
                    )
                    counts["expressions"] = int(
                        conn.execute(
                            "SELECT count(*) FROM expressions WHERE trim(coalesce(style,'')) <> ''"
                        ).fetchone()[0]
                    )
                    for row in conn.execute(
                        "SELECT content, meaning, count FROM jargons "
                        "WHERE trim(coalesce(content,'')) <> '' AND trim(coalesce(meaning,'')) <> '' "
                        "ORDER BY count DESC, updated_timestamp DESC LIMIT 24"
                    ):
                        content = _one_line(row["content"], 80)
                        meaning = _sentence(row["meaning"], 220)
                        if content:
                            learnings.append(
                                f"黑话「{content}」：{meaning}" if meaning else f"黑话「{content}」"
                            )
                    for row in conn.execute(
                        "SELECT situation, style, count FROM expressions "
                        "WHERE trim(coalesce(style,'')) <> '' "
                        "ORDER BY count DESC, last_active_time DESC LIMIT 24"
                    ):
                        style = _sentence(row["style"], 220)
                        situation = _sentence(row["situation"], 80)
                        if style:
                            learnings.append(
                                f"表达方式（情境：{situation}）：{style}" if situation else f"表达方式：{style}"
                            )
            except Exception as exc:
                self.ctx.logger.warning(f"读取 MaiBot.db 学习内容失败: {exc}")

        memory_db = root / "data" / "a-memorix" / "metadata" / "metadata.db"
        if memory_db.is_file():
            try:
                with _sqlite_ro(memory_db) as conn:
                    counts["episodes"] = int(conn.execute("SELECT count(*) FROM episodes").fetchone()[0])
                    counts["facts"] = int(
                        conn.execute(
                            "SELECT count(*) FROM fact_claims WHERE status = 'active'"
                        ).fetchone()[0]
                    )
                    for row in conn.execute(
                        "SELECT title, summary FROM episodes "
                        "WHERE trim(coalesce(title,'')) <> '' OR trim(coalesce(summary,'')) <> '' "
                        "ORDER BY coalesce(event_time_start, created_at) DESC LIMIT 18"
                    ):
                        title = _one_line(row["title"], 100)
                        summary = _sentence(row["summary"], 260)
                        if title or summary:
                            long_term.append(f"事件「{title}」：{summary}" if title else f"事件：{summary}")
                    seen: Set[str] = set()
                    for row in conn.execute(
                        "SELECT value_text FROM fact_claims "
                        "WHERE status = 'active' AND confidence >= 0.8 "
                        "AND trim(coalesce(value_text,'')) <> '' "
                        "AND length(value_text) <= 180 "
                        "AND value_text NOT LIKE '目标人物%' "
                        "AND value_text NOT LIKE '他%' "
                        "ORDER BY confidence DESC, last_confirmed_at DESC LIMIT 60"
                    ):
                        value = _sentence(row["value_text"], 220)
                        if value and value not in seen:
                            seen.add(value)
                            long_term.append(f"事实：{value}")
                        if len(seen) >= 24:
                            break
            except Exception as exc:
                self.ctx.logger.warning(f"读取 a-memorix 长期记忆失败: {exc}")

        # 去重并限制体积（DSH 端每条最多 400 字、最多 80 条）。
        learnings = list(dict.fromkeys(learnings))[:48]
        long_term = list(dict.fromkeys(long_term))[:48]
        return {"learnings": learnings, "long_term": long_term, "counts": counts}

    # ------------------------------------------------------------------
    # 内部聊天桥接
    # ------------------------------------------------------------------
    async def chat(self, text: str) -> str:
        """把 DSH 消息送进 MaiBot 内部聊天，等待它发回给主人的文本。"""

        async with self._chat_lock:
            await self._fail_pending("新的消息已到达")
            pending = _PendingChat()
            self._pending = pending
            try:
                sent = await self.ctx.internal_chat.send(text)
                sent_id = str((sent or {}).get("message_id") or "") if isinstance(sent, dict) else ""
                if sent_id:
                    pending.sent_ids.add(sent_id)
                try:
                    await asyncio.wait_for(pending.done.wait(), timeout=float(self.config.dsh.timeout_seconds))
                except asyncio.TimeoutError:
                    if pending.messages:
                        return "\n".join(pending.messages)
                    raise TimeoutError("等待 MaiBot 回复超时")
                return "\n".join(pending.messages) if pending.messages else "（MaiBot 没有返回文本消息）"
            finally:
                pending.cancel_timer()
                if self._pending is pending:
                    self._pending = None

    async def _fail_pending(self, reason: str) -> None:
        pending = self._pending
        if pending is not None:
            pending.cancel_timer()
            pending.done.set()
            self._pending = None
            self.ctx.logger.debug(f"取消等待中的桥接聊天: {reason}")

    def _arm_settle(self, pending: _PendingChat) -> None:
        if pending.timer is not None and not pending.timer.done():
            pending.timer.cancel()

        async def settle() -> None:
            try:
                await asyncio.sleep(QUIET_SECONDS)
            except asyncio.CancelledError:
                return
            pending.done.set()

        pending.timer = asyncio.create_task(settle())

    @HookHandler("send_service.after_send", mode=HookMode.OBSERVE)
    async def on_after_send(self, **kwargs: Any) -> None:
        """捕获 MaiBot 发回内部聊天主人的文本消息。"""

        pending = self._pending
        if pending is None or not bool(kwargs.get("sent", False)):
            return
        message = kwargs.get("message")
        if not isinstance(message, dict):
            return
        if str(message.get("platform") or "") != self._identity.get("platform", "internal"):
            return
        info = message.get("message_info")
        if not isinstance(info, dict):
            return
        additional = info.get("additional_config")
        if not isinstance(additional, dict):
            return
        target = str(additional.get("platform_io_target_user_id") or "")
        if target != self._identity.get("user_id", "owner"):
            return
        user_info = info.get("user_info")
        sender_id = ""
        if isinstance(user_info, dict):
            sender_id = str(user_info.get("user_id") or "")
        # 主人 (owner) 的消息不是 MaiBot 的回复；插件代发的消息也按 id 排除。
        if sender_id and sender_id == self._identity.get("user_id", "owner"):
            return
        message_id = str(message.get("message_id") or "")
        if message_id and (message_id in pending.sent_ids or message_id in pending.seen_ids):
            return
        if message_id:
            pending.seen_ids.add(message_id)
        text = _text_from_message(message)
        pending.messages.append(text if text else "（MaiBot 发送了一条非文本消息）")
        pending.done.clear()
        self._arm_settle(pending)


def create_plugin() -> MaibotBridgePlugin:
    """插件工厂函数。"""

    return MaibotBridgePlugin()
