import json
import mimetypes
import re
import time
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import astrbot.api.message_components as Comp
from astrbot.api import AstrBotConfig, logger
from astrbot.api.event import AstrMessageEvent, filter
from astrbot.api.star import Context, Star, register
from data.plugins.astrbot_plugin_for_memos.memos import (
    AIMemosResponse,
    Memo,
    MemosManager,
)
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

        user_token = memos_cfg.get("user_token")
        bot_token = memos_cfg.get("bot_token")
        if not user_token or not bot_token or not self.addr:
            self.binding = False
            logger.warning(
                "memos plugin binding disabled: addr/user_token/bot_token missing"
            )
        else:
            self.binding = True
            self.user_memos_manager = MemosManager(user_token, self.addr)
            self.bot_memos_manager = MemosManager(bot_token, self.addr)
            logger.debug("memos plugin binding enabled: addr=%s", self.addr)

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

        ttl_days = self.config.get("memos_config", {}).get("record_ttl_days", 7)
        self._record_ttl: int = (
            int(ttl_days) if isinstance(ttl_days, (int, float)) and ttl_days > 0 else 7
        )

        kb_cfg = self.config.get("knowledge_base", {})
        self.kb_enabled: bool = bool(self.binding) and bool(kb_cfg.get("enable", False))
        self.kb_top_k: int = self._coerce_int(kb_cfg.get("top_k", 5), 5)
        self.kb_max_chars: int = self._coerce_int(kb_cfg.get("max_chars", 2000), 2000)
        self.kb_self_recent_limit: int = self._coerce_int(
            kb_cfg.get("self_recent_limit", 0), 0
        )
        self.kb_min_query_len: int = self._coerce_int(kb_cfg.get("min_query_len", 3), 3)
        if self.kb_enabled:
            logger.info(
                "memos knowledge base enabled: top_k=%s max_chars=%s",
                self.kb_top_k,
                self.kb_max_chars,
            )

    @staticmethod
    def _coerce_int(value: Any, default: int) -> int:
        """Coerce a config value to a positive int, falling back to default."""
        if isinstance(value, bool):
            return default
        if isinstance(value, (int, float)) and value > 0:
            return int(value)
        return default

    # --- KV helpers ---

    @staticmethod
    def _record_key(message_id: str | int) -> str:
        return f"memo_record:{str(message_id)}"

    @staticmethod
    def _ref_key(message_id: str | int) -> str:
        # 指向主记录 key 的索引，值为主记录的 message_id
        return f"memo_ref:{str(message_id)}"

    @staticmethod
    def _memo_id_key(message_id: str | int) -> str:
        """Permanent index: message_id -> memo_id (never expires)."""
        return f"memo_mid:{str(message_id)}"

    async def _resolve_record(
        self, message_id: str | int
    ) -> tuple[str | int, dict] | tuple[None, None]:
        """根据 message_id 查找记录，自动跟随 memo_ref 索引。
        返回 (主记录的 message_id, record)，找不到或已过期返回 (None, None)。
        """
        # 先尝试直接命中主记录
        record = await self.get_kv_data(self._record_key(message_id), None)
        primary_id = message_id

        # 没有主记录则尝试索引
        if record is None:
            primary_id = await self.get_kv_data(self._ref_key(message_id), None)
            if primary_id is None:
                return None, None
            record = await self.get_kv_data(self._record_key(primary_id), None)
            if record is None:
                return None, None

        expires_at = record.get("expires_at")
        if expires_at is not None and time.time() > expires_at:
            await self.delete_kv_data(self._record_key(primary_id))
            logger.debug("memo record expired and deleted: primary_id=%s", primary_id)
            return None, None

        return primary_id, record

    async def _save_record(
        self, message_id: str | int, memo_id: str, content: str
    ) -> None:
        record = {
            "memo_id": memo_id,
            "content": content,
            "user_comments": [],
            "bot_comments": [],
            "expires_at": time.time() + self._record_ttl * 86400,
        }
        await self.put_kv_data(self._record_key(message_id), record)
        logger.debug("saved memo record: message_id=%s memo_id=%s", message_id, memo_id)

    async def _register_ref(self, alias_id: str | int, primary_id: str | int) -> None:
        """Register alias_id as an index pointing to the primary record."""
        if str(alias_id) == str(primary_id):
            return
        await self.put_kv_data(self._ref_key(alias_id), str(primary_id))
        logger.debug(
            "registered ref: alias_id=%s -> primary_id=%s", alias_id, primary_id
        )

    async def _append_comment(
        self,
        primary_id: str | int,
        record: dict,
        comment: str,
        is_bot: bool = False,
    ) -> None:
        """Append a comment to the record, distinguishing user vs bot.

        Args:
            primary_id: The primary message_id key.
            record: The record dict (mutated in place).
            comment: The comment text to append.
            is_bot: True if this is a bot-generated comment.
        """
        key = "bot_comments" if is_bot else "user_comments"
        # Migrate legacy records that only had "comments".
        if "user_comments" not in record:
            record["user_comments"] = record.pop("comments", [])
        if "bot_comments" not in record:
            record["bot_comments"] = []
        record[key].append(comment)
        await self.put_kv_data(self._record_key(primary_id), record)
        logger.debug(
            "appended %s comment: primary_id=%s total=%s",
            "bot" if is_bot else "user",
            primary_id,
            len(record[key]),
        )

    # --- prompt helpers ---

    @staticmethod
    def _strip_m_command_prefix(message_str: str) -> str:
        text = (message_str or "").strip()
        if not text:
            return ""
        parts = text.split(maxsplit=1)
        command = parts[0].lower()
        if command in {"m", "/m"}:
            return parts[1].strip() if len(parts) > 1 else ""
        return text

    @staticmethod
    def _normalize_memo_id(raw: str) -> str | None:
        """Normalize user input into a Memos resource name (memos/xxx).

        Accepts: memos/123, 123, memo_id: memos/123
        Returns: memos/123 or None if unrecognizable.
        """
        if not raw:
            return None
        s = raw.strip()
        # 去掉复制时常见的 "memo_id:" 前缀
        if s.lower().startswith("memo_id:"):
            s = s[len("memo_id:"):].strip()
        if "/" in s:
            # 已是 memos/xxx 形式，保留最后两段（memos + id）
            segs = [seg for seg in s.split("/") if seg]
            if len(segs) >= 2 and segs[-2] == "memos":
                return f"memos/{segs[-1]}"
            if len(segs) == 1:
                return f"memos/{segs[0]}"
            return None
        if s:
            return f"memos/{s}"
        return None

    def _inject_image_markdown(self, message_str: str, image_urls: list[str]) -> str:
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

    async def _fetch_record_from_api(self, memo_id: str) -> dict | None:
        """Fetch memo content and comments from Memos API as a fallback.

        Used when the KV record has expired or is missing but the memo
        still exists on the Memos instance.

        Args:
            memo_id: The memo resource name (memos/xxx).

        Returns:
            A record dict mirroring the KV structure, or None on failure.
        """
        try:
            memo = self.user_memos_manager.get_memo(memo_id)
        except Exception:
            logger.exception("fetch memo from API failed: memo_id=%s", memo_id)
            return None

        user_comments: list[str] = []
        bot_comments: list[str] = []
        try:
            comments = self.user_memos_manager.list_memo_comments(memo_id)
        except Exception:
            logger.exception("list memo comments from API failed: memo_id=%s", memo_id)
            comments = []

        for c in comments:
            text = (c.content or "").strip()
            if not text:
                continue
            # Bot vs user comments can't be reliably distinguished from the
            # API alone (creator IDs differ by token). Store all as
            # user_comments; the KV path is authoritative for role tracking.
            user_comments.append(text)

        return {
            "memo_id": memo_id,
            "content": memo.content or "",
            "user_comments": user_comments,
            "bot_comments": bot_comments,
            "expires_at": time.time() + self._record_ttl * 86400,
        }

    @staticmethod
    def _build_context_from_record(record: dict) -> str:
        """Build context string from a memo record dict.

        Shared by KV-backed and API-backed paths.
        """
        lines: list[str] = []
        memo_content = str(record.get("content", "")).strip()
        if memo_content:
            lines.append(f"Memo: {memo_content}")

        # Migrate legacy records.
        user_comments = record.get("user_comments")
        if user_comments is None:
            user_comments = record.get("comments", [])
        bot_comments = record.get("bot_comments", [])

        for c in user_comments:
            c = str(c).strip()
            if c:
                lines.append(f"User: {c}")
        for c in bot_comments:
            c = str(c).strip()
            if c:
                lines.append(f"Bot: {c}")

        return "\n".join(lines)

    async def _build_memo_comment_context(self, message_id: str | int | None) -> str:
        """Build context string for the bot comment LLM prompt.

        Reads from KV first; if the KV record is expired or missing,
        falls back to fetching from the Memos API.
        """
        if message_id is None:
            return ""
        _, record = await self._resolve_record(message_id)

        if not record:
            return ""
        return self._build_context_from_record(record)

    # --- LLM helpers ---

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
        memo_context_key: str | int | None = None,
        memo_context: str | None = None,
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
        if memo_context is None:
            memo_context = await self._build_memo_comment_context(memo_context_key)
        prompt = self._build_bot_comment_prompt(content, memo_context)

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
        except Exception as exc:
            logger.warning("解析 bot 评论 JSON 失败，将按纯文本处理: %s", exc)

        return AIMemosResponse(content=completion_text, reaction=None)

    # --- image helpers ---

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
            except Exception as exc:
                logger.exception(
                    "upload image attachment failed: memo_name=%s index=%s error=%s",
                    memo_name,
                    idx,
                    exc,
                )
                failed += 1
        return success, failed

    # --- knowledge base (memos context injection) ---

    @staticmethod
    def _strip_markdown_images(content: str) -> str:
        """Remove markdown image syntax so it does not bloat LLM context."""
        return re.sub(r"!\[[^\]]*\]\([^)]+\)", "", content)

    def _format_memo_for_kb(self, memo: Memo) -> str:
        """Format a single memo into a concise knowledge-base snippet.

        Args:
            memo: The Memo object to format.

        Returns:
            A formatted string with creation time and content.
        """
        ts = ""
        if memo.created_time:
            try:
                ts = memo.created_time.strftime("%Y-%m-%d")
            except Exception:
                ts = str(memo.created_time)[:10]
        body = self._strip_markdown_images(memo.content or "").strip()
        if not body:
            return ""
        if ts:
            return f"[{ts}] {body}"
        return body

    def _build_kb_context(self, memos: list[Memo], max_chars: int) -> str:
        """Build a knowledge-base context block from a list of memos.

        Args:
            memos: List of Memo objects to include.
            max_chars: Approximate character budget for the context block.

        Returns:
            Formatted context string, possibly empty.
        """
        lines: list[str] = []
        total = 0
        for memo in memos:
            line = self._format_memo_for_kb(memo)
            if not line:
                continue
            if total + len(line) > max_chars and lines:
                break
            lines.append(line)
            total += len(line)
        if not lines:
            return ""
        return "\n".join(lines)

    async def _retrieve_memos_kb(self, query: str) -> str:
        """Retrieve relevant memos as knowledge-base context for a query.

        Searches memos by content keyword via the Memos API, then supplements
        with recent memos when results are thin.

        Args:
            query: The user's message text to search against.

        Returns:
            Formatted context string to inject into the LLM request, or "".
        """
        if not self.kb_enabled:
            return ""
        query = (query or "").strip()
        if len(query) < self.kb_min_query_len:
            return ""

        collected: list[Memo] = []
        seen_names: set[str] = set()

        # Keyword search via Memos content filter.
        try:
            for token in query.split():
                token = token.strip("，。、！？.,!?;:\"'()[]")
                if len(token) < 2:
                    continue
                results = self.user_memos_manager.search_memos(
                    token, page_size=self.kb_top_k
                )
                for m in results:
                    if m.name and m.name not in seen_names:
                        seen_names.add(m.name)
                        collected.append(m)
                if len(collected) >= self.kb_top_k:
                    break
        except Exception:
            logger.exception("memos kb: keyword search failed")

        # Supplement with recent memos if results are thin.
        if len(collected) < self.kb_top_k and self.kb_self_recent_limit > 0:
            try:
                recent, _ = self.user_memos_manager.list_memos(
                    page_size=self.kb_self_recent_limit
                )
                for m in recent:
                    if m.name and m.name not in seen_names:
                        seen_names.add(m.name)
                        collected.append(m)
                    if len(collected) >= self.kb_top_k * 2:
                        break
            except Exception:
                logger.exception("memos kb: recent fallback failed")

        # Sort by creation time descending (newest first).
        def _sort_key(m: Memo) -> float:
            ct = m.created_time
            if ct is None:
                return 0.0
            return ct.timestamp()

        collected.sort(key=_sort_key, reverse=True)
        collected = collected[: self.kb_top_k]

        context_text = self._build_kb_context(collected, self.kb_max_chars)
        logger.debug(
            "memos kb: query=%s collected=%s context_len=%s",
            query[:50],
            len(collected),
            len(context_text),
        )
        return context_text

    @filter.on_llm_request()
    async def inject_memos_kb(self, event: AstrMessageEvent, req: Any) -> None:
        """Inject relevant past memos as knowledge context before LLM reply.

        This is a memos-level knowledge source: it searches the user's Memos
        instance for notes related to the current conversation and appends them
        as temporary context. It does not use AstrBot's vector knowledge base.
        """
        if not self.kb_enabled:
            return
        prompt = req.prompt
        if not isinstance(prompt, str) or not prompt.strip():
            return
        try:
            context_text = await self._retrieve_memos_kb(prompt)
        except Exception:
            logger.exception("memos knowledge base injection failed")
            return
        if not context_text:
            return
        from astrbot.core.agent.message import TextPart

        req.extra_user_content_parts.append(
            TextPart(
                text=(f"[Related Memos Notes]:\n{context_text}\n[End of Memos Notes]")
            ).mark_as_temp()
        )

    # --- commands ---

    @filter.event_message_type(filter.EventMessageType.PRIVATE_MESSAGE)
    @filter.permission_type(filter.PermissionType.ADMIN)
    @filter.command("m")
    async def m_command(self, event: AstrMessageEvent):
        """发送memos；引用自己的 /m 命令消息可追加评论（评论在memos下铺展，不嵌套）"""
        logger.debug("m command received: origin=%s", event.unified_msg_origin)
        if not self.binding:
            logger.warning("m command rejected: plugin not bound")
            yield event.plain_result("请先提供user_token和bot_token")
            return
        if not self.addr:
            logger.warning("m command rejected: memos addr missing")
            yield event.plain_result("请先配置memos连接地址addr")
            return

        logger.info("m command processing started")

        message_str = (event.message_str or "").strip()
        images = self._extract_images(event)
        use_storage = self._has_valid_storage_config()

        uploaded_image_urls: list[str] = []
        if use_storage:
            try:
                uploaded_image_urls = await self.rich_content_builder.upload_images(
                    event
                )
            except Exception as exc:
                logger.exception("rich content image upload failed: %s", exc)
                yield event.plain_result(f"图片上传失败：{exc}")
                return

        if not message_str and not images:
            yield event.plain_result("空白memos")
            return

        content_for_memo = self._strip_m_command_prefix(message_str)

        if not content_for_memo and not images:
            yield event.plain_result("空白memos")
            return

        if use_storage:
            content_for_memo = self._inject_image_markdown(
                content_for_memo, uploaded_image_urls
            )

        # 检查是否引用了之前的 /m 命令消息
        reply = next(
            (c for c in event.get_messages() if isinstance(c, Comp.Reply)), None
        )
        if reply:
            reply_id = reply.id
            logger.info("m command has reply: reply_id=%s", reply_id)
            primary_id, record = await self._resolve_record(reply_id)
            if record is None or primary_id is None:
                # KV record expired — try permanent memo_id index + API fallback.
                memo_id = await self.get_kv_data(self._memo_id_key(reply_id), None)
                if memo_id:
                    logger.info(
                        "KV record expired, fetching from API: memo_id=%s",
                        memo_id,
                    )
                    record = await self._fetch_record_from_api(memo_id)
                    if record is not None:
                        primary_id = reply_id
                        await self._save_record(
                            reply_id, memo_id, record.get("content", "")
                        )
                        # Re-apply the saved comments.
                        for c in record.get("user_comments", []):
                            await self._append_comment(reply_id, record, c)

                if record is None:
                    yield event.plain_result(
                        "未找到对应的 memo 记录（可能已过期），如需新建请直接发送"
                    )
                    return

            target_memo_id = record["memo_id"]
            logger.debug("creating comment memo: target_memo_id=%s", target_memo_id)
            try:
                comment_memo = self.user_memos_manager.commit_memo(
                    memo_name=target_memo_id,
                    content=content_for_memo,
                    visibility="PROTECTED",
                )
            except Exception as exc:
                logger.exception("create comment memo failed: %s", exc)
                yield event.plain_result(f"评论创建失败：{exc}")
                return

            await self._append_comment(primary_id, record, content_for_memo)
            # 将本次命令消息 ID 注册为索引，下次可直接引用本条消息
            await self._register_ref(event.message_obj.message_id, primary_id)
            await self.put_kv_data(
                self._memo_id_key(event.message_obj.message_id), target_memo_id
            )

            if not use_storage and images:
                comment_id = getattr(comment_memo, "name", None)
                if isinstance(comment_id, str) and comment_id.strip():
                    success, failed = await self._upload_image_attachments(
                        images, comment_id.strip()
                    )
                    if failed:
                        yield event.plain_result(f"memo_id: {target_memo_id}")
                        yield event.plain_result(
                            f"评论已创建，附件上传成功 {success} 张，失败 {failed} 张"
                        )
                        return

            try:
                bot_comment_result = await self._generate_bot_comment(
                    event,
                    content_for_memo,
                    image_urls=self._collect_image_urls_for_llm(
                        images, uploaded_image_urls
                    ),
                    memo_context_key=primary_id,
                )
            except Exception as exc:
                logger.exception("生成 bot 评论失败: %s", exc)
                bot_comment_text = ""
            else:
                bot_comment_text = (bot_comment_result.content or "").strip()

            if bot_comment_text:
                try:
                    self.bot_memos_manager.commit_memo(
                        memo_name=target_memo_id,
                        content=bot_comment_text,
                        visibility="PROTECTED",
                    )
                except Exception as exc:
                    logger.exception("create bot comment failed: %s", exc)

                await self._append_comment(
                    primary_id, record, bot_comment_text, is_bot=True
                )

            yield event.plain_result(f"memo_id: {target_memo_id}")
            if bot_comment_text:
                yield event.plain_result(bot_comment_text)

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
        except Exception as exc:
            logger.exception("生成 tags 失败: %s", exc)
            tags = None

        try:
            created_memo = self.user_memos_manager.create_memo(
                content=content_for_memo,
                tags=tags,
                visibility="PROTECTED",
            )
        except Exception as exc:
            logger.exception("create memo failed: %s", exc)
            yield event.plain_result(f"memo 创建失败：{exc}")
            return

        if not created_memo.name:
            yield event.plain_result("memo 创建失败：返回结果缺少 id")
            return

        # 用用户命令消息 ID 作为 key 持久化
        cmd_message_id = event.message_obj.message_id
        await self._save_record(cmd_message_id, created_memo.name, content_for_memo)
        await self.put_kv_data(self._memo_id_key(cmd_message_id), created_memo.name)

        if not use_storage and images:
            success, failed = await self._upload_image_attachments(
                images, created_memo.name
            )
            if failed:
                yield event.plain_result(f"memo_id: {created_memo.name}")
                yield event.plain_result(
                    f"memo 已创建，附件上传成功 {success} 张，失败 {failed} 张"
                )
                return

        try:
            bot_comment_result = await self._generate_bot_comment(
                event,
                content_for_memo,
                image_urls=self._collect_image_urls_for_llm(
                    images, uploaded_image_urls
                ),
                memo_context_key=cmd_message_id,
            )
            logger.debug(
                "bot comment generated: content=%s reaction=%s",
                bot_comment_result.content,
                bot_comment_result.reaction,
            )
        except Exception as exc:
            logger.exception("生成 bot 评论失败: %s", exc)
            bot_comment_text = ""
            bot_comment_reaction = ""
        else:
            bot_comment_text = (bot_comment_result.content or "").strip()
            bot_comment_reaction = (bot_comment_result.reaction or "").strip()

        if bot_comment_text:
            try:
                self.bot_memos_manager.commit_memo(
                    memo_name=created_memo.name,
                    content=bot_comment_text,
                    visibility="PROTECTED",
                )
            except Exception as exc:
                logger.exception("create bot comment for memo failed: %s", exc)

            _, saved_record = await self._resolve_record(cmd_message_id)
            if saved_record is not None:
                await self._append_comment(
                    cmd_message_id, saved_record, bot_comment_text, is_bot=True
                )

        if bot_comment_reaction:
            try:
                self.bot_memos_manager.add_reaction(
                    memo_name=created_memo.name,
                    reaction_type=bot_comment_reaction,
                )
            except Exception as exc:
                logger.exception("add bot reaction for memo failed: %s", exc)

        yield event.plain_result(f"memo_id: {created_memo.name}")

        if bot_comment_text:
            yield event.plain_result(bot_comment_text)

        if tags:
            yield event.plain_result(f"tags: {', '.join(tags)}")
        else:
            yield event.plain_result("tags: ")

    @filter.event_message_type(filter.EventMessageType.PRIVATE_MESSAGE)
    @filter.permission_type(filter.PermissionType.ADMIN)
    @filter.command("mm")
    async def mm_command(self, event: AstrMessageEvent):
        """通过 memo_id 对指定笔记追加评论：/mm memo_id 内容"""
        logger.debug("mm command received: origin=%s", event.unified_msg_origin)
        if not self.binding:
            logger.warning("mm command rejected: plugin not bound")
            yield event.plain_result("请先提供user_token和bot_token")
            return
        if not self.addr:
            logger.warning("mm command rejected: memos addr missing")
            yield event.plain_result("请先配置memos连接地址addr")
            return

        message_str = (event.message_str or "").strip()
        parts = message_str.split(maxsplit=2)
        # parts[0] 是命令本身（mm 或 /mm），去除前缀
        if len(parts) < 3:
            yield event.plain_result(
                "用法：/mm <memo_id> <内容>\n"
                "示例：/mm memos/123 这条笔记很有意思"
            )
            return

        raw_id = parts[1].strip()
        content_for_memo = parts[2].strip()
        if not content_for_memo:
            yield event.plain_result("评论内容不能为空")
            return

        # 规范化 memo_id：支持 memos/xxx、纯 id、以及带"memo_id:"前缀的复制格式
        memo_id = self._normalize_memo_id(raw_id)
        if not memo_id:
            yield event.plain_result(f"无法识别的 memo_id：{raw_id}")
            return

        logger.info("mm command: memo_id=%s content_len=%s", memo_id, len(content_for_memo))

        # 验证 memo 存在并拉取上下文
        try:
            memo = self.user_memos_manager.get_memo(memo_id)
        except Exception as exc:
            logger.exception("mm command: get memo failed: %s", exc)
            yield event.plain_result(f"获取笔记失败：{exc}")
            return

        if not memo.name:
            yield event.plain_result(f"未找到对应的笔记：{memo_id}")
            return

        # 构建评论上下文（原内容 + 历史评论）
        record = await self._fetch_record_from_api(memo_id)
        memo_context = self._build_context_from_record(record) if record else ""

        # 提交用户评论
        try:
            self.user_memos_manager.commit_memo(
                memo_name=memo_id,
                content=content_for_memo,
                visibility="PROTECTED",
            )
        except Exception as exc:
            logger.exception("mm command: create comment failed: %s", exc)
            yield event.plain_result(f"评论创建失败：{exc}")
            return

        # 生成 bot 回复
        bot_comment_text = ""
        bot_comment_reaction = ""
        try:
            bot_comment_result = await self._generate_bot_comment(
                event,
                content_for_memo,
                memo_context=memo_context,
            )
            logger.debug(
                "mm bot comment generated: content=%s reaction=%s",
                bot_comment_result.content,
                bot_comment_result.reaction,
            )
        except Exception as exc:
            logger.exception("mm command: 生成 bot 评论失败: %s", exc)
        else:
            bot_comment_text = (bot_comment_result.content or "").strip()
            bot_comment_reaction = (bot_comment_result.reaction or "").strip()

        if bot_comment_text:
            try:
                self.bot_memos_manager.commit_memo(
                    memo_name=memo_id,
                    content=bot_comment_text,
                    visibility="PROTECTED",
                )
            except Exception as exc:
                logger.exception("mm command: create bot comment failed: %s", exc)

        if bot_comment_reaction:
            try:
                self.bot_memos_manager.add_reaction(
                    memo_name=memo_id,
                    reaction_type=bot_comment_reaction,
                )
            except Exception as exc:
                logger.exception("mm command: add bot reaction failed: %s", exc)

        yield event.plain_result(f"memo_id: {memo_id}")
        if bot_comment_text:
            yield event.plain_result(bot_comment_text)
