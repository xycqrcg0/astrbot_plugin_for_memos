from collections import OrderedDict
from typing import Any

from astrbot.api.event import filter, AstrMessageEvent
from astrbot.api.star import Context, Star, register
from astrbot.api import AstrBotConfig
import astrbot.api.message_components as Comp
from data.plugins.astrbot_plugin_for_memos.memos import MemosManager
from data.plugins.astrbot_plugin_for_memos.rich_content import MemoRichContentBuilder


@register("for_memos", "wumi", "memos交互", "0.0.1")
class MyPlugin(Star):
    def __init__(self, context: Context, config: AstrBotConfig):
        super().__init__(context)
        self.config = config
        memos_cfg = self.config.get("memos_config", {})

        self.addr = memos_cfg.get("addr")
        size = memos_cfg.get("size", 1)
        self.memo_map_size = size if isinstance(size, int) and size >= 1 else 1
        self.memo_map: OrderedDict[str, list[Any]] = OrderedDict()

        user_token = memos_cfg.get("user_token")
        bot_token = memos_cfg.get("bot_token")
        if not user_token or not bot_token:
            self.binding = False
        else:
            self.binding = True
            self.user_memos_manager = MemosManager(user_token)
            self.bot_memos_manager = MemosManager(bot_token)

        tag_tmpl = self.config.get("llm", {}).get("tag_prompt")
        self.tag_prompt = (
            tag_tmpl if isinstance(tag_tmpl, str) and tag_tmpl.strip() else ""
        )
        self.rich_content_builder = MemoRichContentBuilder(self.config.get("storage"))

    # 格式化
    def _normalize_key(self, message_str: str | None) -> str:
        return (message_str or "").strip()

    def _evict_if_needed(self) -> None:
        while len(self.memo_map) > self.memo_map_size:
            self.memo_map.popitem(last=False)

    def _set_memo_record(self, message_str: str, memos_id: str, memos: str) -> None:
        key = self._normalize_key(message_str)
        if not key:
            return
        self.memo_map[key] = [memos_id, memos]
        self.memo_map.move_to_end(key)
        self._evict_if_needed()

    def _append_comment_record(
        self,
        message_str: str,
        comment: str,
    ) -> bool:
        key = self._normalize_key(message_str)
        if not key or key not in self.memo_map:
            return False

        record = self.memo_map[key]
        record.append(comment)

        # 新追加的 comment 作为新 key
        new_key = self._normalize_key(comment)
        if new_key and new_key != key:
            self.memo_map.pop(key)
            self.memo_map[new_key] = record
            self.memo_map.move_to_end(new_key)
        else:
            self.memo_map.move_to_end(key)
        return True

    @filter.event_message_type(filter.EventMessageType.PRIVATE_MESSAGE)
    @filter.permission_type(filter.PermissionType.ADMIN)
    @filter.command("m")
    async def m_command(self, event: AstrMessageEvent):
        """发送memos, 如果同时有引用并且引用的是上一个memos(最后一条评论, 如果重复, 会覆盖), 视为上一个memos的评论; 评论在memos下会铺展开, 不会嵌套"""
        if not self.binding:
            yield event.plain_result("请先提供user_token和bot_token")
            return
        if not self.addr:
            yield event.plain_result("请先配置memos连接地址addr")
            return

        message_str = self._normalize_key(event.message_str)
        uploaded_image_urls = await self.rich_content_builder.upload_images(event)
        if not message_str and not uploaded_image_urls:
            yield event.plain_result("空白memos")
            return

        # 获取引用
        reply = next(
            (c for c in event.get_messages() if isinstance(c, Comp.Reply)), None
        )
        if reply:
            quoted_text = self._normalize_key(reply.message_str)
            # 仅当引用文本命中最近缓存的 memo 时，才作为评论处理
            if quoted_text and quoted_text in self.memo_map:
                target_memo_id = self.memo_map[quoted_text][0]
                comment_memo = self.user_memos_manager.commit_memo(
                    memo_name=target_memo_id,
                    content=message_str,
                )
                self._append_comment_record(
                    quoted_text,
                    comment_memo.content,
                )
                # TODO bot comment
                yield event.plain_result(f"xxx")
                return

        created_memo = self.user_memos_manager.create_memo(content=message_str)
        if not created_memo.name:
            yield event.plain_result("memo 创建失败：返回结果缺少 id")
            return
        self._set_memo_record(
            message_str=message_str,
            memos_id=created_memo.name,
            memos=created_memo.content,
        )
        # TODO bot comment
        yield event.plain_result(f"xxx")
