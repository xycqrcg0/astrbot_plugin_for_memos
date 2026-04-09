import json
import mimetypes
import re
from collections import OrderedDict
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import astrbot.api.message_components as Comp
from astrbot.api import AstrBotConfig
from astrbot.api.event import AstrMessageEvent, filter
from astrbot.api.star import Context, Star, register
from data.plugins.astrbot_plugin_for_memos.memos import AIMemosResponse, MemosManager
from data.plugins.astrbot_plugin_for_memos.prompt import (
    bot_comment_prompt_template,
    tag_prompt_template,
)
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
        if not user_token or not bot_token or not self.addr:
            self.binding = False
        else:
            self.binding = True
            self.user_memos_manager = MemosManager(user_token, self.addr)
            self.bot_memos_manager = MemosManager(bot_token, self.addr)

        tag_tmpl = self.config.get("llm", {}).get("tag_prompt")
        self.tag_prompt = (
            tag_tmpl
            if isinstance(tag_tmpl, str) and tag_tmpl.strip()
            else tag_prompt_template
        )
        llm_cfg = self.config.get("llm", {})
        self.bot_comment_persona_id = (
            llm_cfg.get("bot_comment_persona_id") if isinstance(llm_cfg, dict) else None
        )
        self.bot_comment_model = (
            llm_cfg.get("bot_comment_model") if isinstance(llm_cfg, dict) else None
        )
        self.rich_content_builder = MemoRichContentBuilder(self.config.get("storage"))

    # 格式化
    def _normalize_key(self, message_str: str | None) -> str:
        return (message_str or "").strip()

    def _inject_image_markdown(self, message_str: str, image_urls: list[str]) -> str:
        """将图片 URL 注入到 message_str 中，使用 Markdown 格式 ![](url)"""
        if not image_urls:
            return message_str

        if not message_str:
            return "\n".join(f"![]({url})" for url in image_urls)

        result = message_str
        used = 0
        for url in image_urls:
            if "[图片]" not in result:
                break
            result = result.replace("[图片]", f"![]({url})", 1)
            used += 1

        if used < len(image_urls):
            remaining = "\n".join(f"![]({url})" for url in image_urls[used:])
            result = f"{result}\n{remaining}" if result else remaining
        return result

    def _build_tag_prompt(self, content: str) -> str:
        if "{content}" in self.tag_prompt:
            return self.tag_prompt.replace("{content}", content)
        return f"{self.tag_prompt}\n\n{content}"

    def _build_bot_comment_prompt(
        self,
        content: str,
        memo_comment_context: str | None = None,
    ) -> str:
        if "{content}" in bot_comment_prompt_template:
            base_prompt = bot_comment_prompt_template.replace("{content}", content)
        else:
            base_prompt = f"{bot_comment_prompt_template}\n\n{content}"

        if not memo_comment_context:
            return base_prompt

        context_prefix = f"context: \n\n{memo_comment_context}\n\n"
        return f"{context_prefix}{base_prompt}"

    @staticmethod
    def _parse_tags(text: str) -> list[str]:
        raw_parts = re.split(r"[,，、\n\t ]+", text.strip())
        tags: list[str] = []
        seen: set[str] = set()
        for item in raw_parts:
            cleaned = item.strip().strip("#").strip("[](){}\"'`")
            if not cleaned:
                continue
            if cleaned in seen:
                continue
            seen.add(cleaned)
            tags.append(cleaned)
            if len(tags) >= 5:
                break
        return tags

    @staticmethod
    def _collect_image_urls_for_llm(
        images: list[Comp.Image], uploaded_image_urls: list[str]
    ) -> list[str]:
        if uploaded_image_urls:
            return uploaded_image_urls

        urls: list[str] = []
        for image in images:
            source = (image.url or image.file or image.path or "").strip()
            if source:
                urls.append(source)
        return urls

    def _build_memo_comment_context(self, preferred_key: str | None = None) -> str:
        if not self.memo_map:
            return ""

        normalized_preferred = self._normalize_key(preferred_key)
        if not normalized_preferred or normalized_preferred not in self.memo_map:
            return ""

        record = self.memo_map[normalized_preferred]

        lines: list[str] = []
        memo_content = str(record[1]).strip() if len(record) > 1 else ""
        if memo_content:
            lines.append(f"Memo: {memo_content}")

        comments = [str(c).strip() for c in record[2:] if str(c).strip()]
        if comments:
            for cidx, comment in enumerate(comments, start=1):
                lines.append(f"{cidx}: {comment}")

        return "\n".join(lines)

    async def _generate_tags(
        self,
        event: AstrMessageEvent,
        content: str,
        image_urls: list[str] | None = None,
    ) -> list[str]:
        if not content:
            return []

        context_api: Any = self.context

        llm_cfg = self.config.get("llm", {})
        model_hint = llm_cfg.get("model") if isinstance(llm_cfg, dict) else None
        prompt = self._build_tag_prompt(content)

        provider_id = await context_api.get_current_chat_provider_id(
            event.unified_msg_origin
        )
        llm_kwargs: dict[str, Any] = {}
        if isinstance(model_hint, str) and model_hint.strip():
            model_hint = model_hint.strip()
            if context_api.get_provider_by_id(model_hint):
                provider_id = model_hint
            else:
                llm_kwargs["model"] = model_hint

        try:
            response = await context_api.llm_generate(
                chat_provider_id=provider_id,
                prompt=prompt,
                image_urls=image_urls or None,
                **llm_kwargs,
            )
        except Exception:
            if not image_urls:
                raise
            response = await context_api.llm_generate(
                chat_provider_id=provider_id,
                prompt=prompt,
                **llm_kwargs,
            )
        return self._parse_tags(response.completion_text)

    async def _generate_bot_comment(
        self,
        event: AstrMessageEvent,
        content: str,
        image_urls: list[str] | None = None,
        memo_context_key: str | None = None,
    ) -> AIMemosResponse:
        if not content:
            return AIMemosResponse(content="", reaction=None)

        context_api: Any = self.context
        provider_id = await context_api.get_current_chat_provider_id(
            event.unified_msg_origin
        )
        llm_kwargs: dict[str, Any] = {}

        model_hint = self.bot_comment_model
        if isinstance(model_hint, str) and model_hint.strip():
            model_hint = model_hint.strip()
            if context_api.get_provider_by_id(model_hint):
                provider_id = model_hint
            else:
                llm_kwargs["model"] = model_hint

        persona_prompt = ""
        persona_id = self.bot_comment_persona_id
        if isinstance(persona_id, str) and persona_id.strip():
            persona = context_api.persona_manager.get_persona_v3_by_id(
                persona_id.strip()
            )
            if isinstance(persona, dict):
                persona_prompt = str(persona.get("prompt", "")).strip()

        system_prompt = persona_prompt or None
        memo_comment_context = self._build_memo_comment_context(memo_context_key)
        prompt = self._build_bot_comment_prompt(content, memo_comment_context)

        try:
            response = await context_api.llm_generate(
                chat_provider_id=provider_id,
                prompt=prompt,
                image_urls=image_urls or None,
                system_prompt=system_prompt,
                **llm_kwargs,
            )
        except Exception:
            if not image_urls:
                raise
            response = await context_api.llm_generate(
                chat_provider_id=provider_id,
                prompt=prompt,
                system_prompt=system_prompt,
                **llm_kwargs,
            )
        completion_text = response.completion_text.strip()
        if not completion_text:
            return AIMemosResponse(content="", reaction=None)

        json_text = completion_text
        fenced_match = re.search(r"```(?:json)?\s*(\{[\s\S]*?\})\s*```", json_text)
        if fenced_match:
            json_text = fenced_match.group(1).strip()

        try:
            payload = json.loads(json_text)
            if isinstance(payload, dict):
                parsed = AIMemosResponse.model_validate(payload)
                return AIMemosResponse(
                    content=(parsed.content or "").strip(),
                    reaction=(parsed.reaction or "").strip() or None,
                )
        except Exception:
            pass

        return AIMemosResponse(content=completion_text, reaction=None)

    def _extract_images(self, event: AstrMessageEvent) -> list[Comp.Image]:
        return [c for c in event.get_messages() if isinstance(c, Comp.Image)]

    def _has_valid_storage_config(self) -> bool:
        storage = self.config.get("storage")
        if not isinstance(storage, dict):
            return False
        required = ("endpoint", "access_key", "secret_key", "bucket")
        return all(str(storage.get(key, "")).strip() for key in required)

    @staticmethod
    def _guess_image_ext(image: Comp.Image) -> str:
        source = (image.url or image.file or image.path or "").strip()
        if source.startswith("base64://"):
            return ".jpg"
        path = urlparse(source).path or source
        suffix = Path(path).suffix.lower()
        return suffix if suffix else ".jpg"

    async def _upload_image_attachments(
        self, images: list[Comp.Image], memo_name: str | None
    ) -> tuple[int, int]:
        success = 0
        failed = 0
        for idx, image in enumerate(images, start=1):
            try:
                ext = self._guess_image_ext(image)
                mime_type = mimetypes.types_map.get(ext, "image/jpeg")
                self.user_memos_manager.commit_attachment(
                    filename=f"image_{idx}{ext}",
                    mime_type=mime_type,
                    content=await image.convert_to_base64(),
                    memo_name=memo_name,
                )
                success += 1
            except Exception:
                failed += 1
        return success, failed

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
        new_key: str,
    ) -> bool:
        key = self._normalize_key(message_str)
        if not key or key not in self.memo_map:
            return False

        record = self.memo_map[key]
        record.append(comment)

        # 新追加的 comment 作为新 key, 传入的new_key是未替换过的message_str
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
        images = self._extract_images(event)
        use_storage = self._has_valid_storage_config()

        uploaded_image_urls: list[str] = []
        if use_storage:
            try:
                uploaded_image_urls = await self.rich_content_builder.upload_images(
                    event
                )
            except Exception as exc:
                yield event.plain_result(f"图片上传失败：{exc}")
                return

        if not message_str and not images:
            yield event.plain_result("空白memos")
            return

        content_for_memo = message_str
        if use_storage:
            content_for_memo = self._inject_image_markdown(
                message_str, uploaded_image_urls
            )

        # 获取引用
        reply = next(
            (c for c in event.get_messages() if isinstance(c, Comp.Reply)), None
        )
        if reply:
            quoted_text = self._normalize_key(reply.message_str)
            # 仅当引用文本命中最近缓存的 memo 时，才作为评论处理
            if quoted_text and quoted_text in self.memo_map:
                target_memo_id = self.memo_map[quoted_text][0]
                try:
                    comment_memo = self.user_memos_manager.commit_memo(
                        memo_name=target_memo_id,
                        content=content_for_memo,
                    )
                except Exception as exc:
                    yield event.plain_result(f"评论创建失败：{exc}")
                    return
                self._append_comment_record(
                    quoted_text,
                    comment_memo.content,
                    message_str,
                )
                yield event.plain_result(f"{comment_memo.content}")
                if not use_storage and images:
                    comment_id = getattr(comment_memo, "name", None)
                    if isinstance(comment_id, str) and comment_id.strip():
                        success, failed = await self._upload_image_attachments(
                            images, comment_id.strip()
                        )
                        if failed:
                            yield event.plain_result(
                                f"评论已创建，附件上传成功 {success} 张，失败 {failed} 张"
                            )
                            return

                bot_comment_result = AIMemosResponse(content="", reaction=None)
                try:
                    bot_comment_result = await self._generate_bot_comment(
                        event,
                        content_for_memo,
                        image_urls=self._collect_image_urls_for_llm(
                            images, uploaded_image_urls
                        ),
                        memo_context_key=quoted_text,
                    )
                except Exception:
                    bot_comment_result = AIMemosResponse(content="", reaction=None)

                bot_comment_text = (bot_comment_result.content or "").strip()
                bot_comment_reaction = (bot_comment_result.reaction or "").strip()

                if bot_comment_text:
                    try:
                        self.bot_memos_manager.commit_memo(
                            memo_name=target_memo_id,
                            content=bot_comment_text,
                        )
                    except Exception:
                        pass

                    current_key = self._normalize_key(message_str) or quoted_text
                    self._append_comment_record(
                        current_key,
                        bot_comment_text,
                        bot_comment_text,
                    )
                    yield event.plain_result(bot_comment_text)

                if bot_comment_reaction:
                    try:
                        self.bot_memos_manager.add_reaction(
                            memo_name=target_memo_id,
                            reaction_type=bot_comment_reaction,
                        )
                    except Exception:
                        pass

                if bot_comment_text:
                    return

                return

        tags: list[str] | None = None
        try:
            tag_image_urls = self._collect_image_urls_for_llm(
                images, uploaded_image_urls
            )
            generated_tags = await self._generate_tags(
                event,
                content_for_memo,
                image_urls=tag_image_urls,
            )
            tags = generated_tags or None
        except Exception:
            tags = None

        try:
            created_memo = self.user_memos_manager.create_memo(
                content=content_for_memo,
                tags=tags,
            )
        except Exception as exc:
            yield event.plain_result(f"memo 创建失败：{exc}")
            return

        if not created_memo.name:
            yield event.plain_result("memo 创建失败：返回结果缺少 id")
            return

        record_key = message_str
        self._set_memo_record(
            message_str=record_key,
            memos_id=created_memo.name,
            memos=created_memo.content,
        )

        if not use_storage and images:
            success, failed = await self._upload_image_attachments(
                images, created_memo.name
            )
            if failed:
                yield event.plain_result(
                    f"memo 已创建，附件上传成功 {success} 张，失败 {failed} 张"
                )
                return

        bot_comment_result = AIMemosResponse(content="", reaction=None)
        try:
            bot_comment_result = await self._generate_bot_comment(
                event,
                content_for_memo,
                image_urls=self._collect_image_urls_for_llm(
                    images, uploaded_image_urls
                ),
                memo_context_key=record_key,
            )
        except Exception:
            bot_comment_result = AIMemosResponse(content="", reaction=None)

        bot_comment_text = (bot_comment_result.content or "").strip()
        bot_comment_reaction = (bot_comment_result.reaction or "").strip()

        if bot_comment_text:
            try:
                self.bot_memos_manager.commit_memo(
                    memo_name=created_memo.name,
                    content=bot_comment_text,
                )
            except Exception:
                pass

            self._append_comment_record(
                record_key,
                bot_comment_text,
                bot_comment_text,
            )

        if bot_comment_reaction:
            try:
                self.bot_memos_manager.add_reaction(
                    memo_name=created_memo.name,
                    reaction_type=bot_comment_reaction,
                )
            except Exception:
                pass

        if bot_comment_text:
            yield event.plain_result(bot_comment_text)

        if tags:
            yield event.plain_result(f"tags: {', '.join(tags)}")
        else:
            yield event.plain_result("tags: ")
