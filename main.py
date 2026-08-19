import json
import mimetypes
import re
import time
import uuid
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import astrbot.api.message_components as Comp
from astrbot.api import AstrBotConfig, logger
from astrbot.api.event import AstrMessageEvent, MessageChain, filter
from astrbot.api.star import Context, Star, register
from data.plugins.astrbot_plugin_for_memos.memos import (
    AIMemosResponse,
    Memo,
    MemosManager,
    RelatedMemo,
)
from data.plugins.astrbot_plugin_for_memos.prompt import (
    bot_comment_prompt_template,
    related_memos_context_header,
    tag_prompt_template,
)


@register("for_memos", "wumi", "memos交互", "0.0.1")
class MyPlugin(Star):
    def __init__(self, context: Context, config: AstrBotConfig):
        super().__init__(context)
        self.config = config
        memos_cfg = self.config.get("memos_config", {})

        self.addr = memos_cfg.get("addr")
        # Root URL for file serving (strip /api/v1 suffix).
        self.memos_base_url = self.addr.rsplit("/api/v1", 1)[0] if self.addr else ""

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
        related_limit_raw = (
            llm_cfg.get("related_memos_limit", 3) if isinstance(llm_cfg, dict) else 3
        )
        self.related_memos_limit: int = (
            int(related_limit_raw)
            if isinstance(related_limit_raw, (int, float)) and related_limit_raw > 0
            else 0
        )
        debug_related = (
            llm_cfg.get("debug_related_memos", False)
            if isinstance(llm_cfg, dict)
            else False
        )
        self.debug_related_memos: bool = bool(debug_related)
        self.image_caption_provider_id = (
            llm_cfg.get("image_caption_provider_id")
            if isinstance(llm_cfg, dict)
            else None
        )

        ttl_days = self.config.get("memos_config", {}).get("record_ttl_days", 7)
        self._record_ttl: int = (
            int(ttl_days) if isinstance(ttl_days, (int, float)) and ttl_days > 0 else 7
        )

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
            s = s[len("memo_id:") :].strip()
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

    def _build_tag_prompt(
        self, content: str, existing_tags: list[str] | None = None
    ) -> str:
        prompt = self.tag_prompt
        if "{existing_tags}" in prompt:
            tags_str = "、".join(existing_tags) if existing_tags else "（暂无）"
            prompt = prompt.replace("{existing_tags}", tags_str)
        if "{content}" in prompt:
            return prompt.replace("{content}", content)
        return f"{prompt}\n\n{content}"

    def _build_bot_comment_prompt(
        self,
        content: str,
        memo_comment_context: str | None = None,
        related_context: str | None = None,
    ) -> str:
        if "{content}" in bot_comment_prompt_template:
            base_prompt = bot_comment_prompt_template.replace("{content}", content)
        else:
            base_prompt = f"{bot_comment_prompt_template}\n\n{content}"

        context_parts: list[str] = []
        if memo_comment_context:
            context_parts.append(memo_comment_context)
        if related_context:
            context_parts.append(related_context)
        if not context_parts:
            return base_prompt

        joined = "\n\n".join(context_parts)
        context_prefix = f"context: \n\n{joined}\n\n"
        return f"{context_prefix}{base_prompt}"

    @staticmethod
    def _parse_tags(text: str) -> list[str]:
        """Parse LLM tag output into a clean list.

        Tries JSON array first; falls back to splitting on common delimiters.
        Each tag is cleaned: stripped of #/quotes/brackets, length capped at
        12 chars, deduplicated case-insensitively.
        """
        items: list[str] = []
        raw = (text or "").strip()

        # Try JSON array parse first.
        if raw.startswith("[") or raw.startswith("```"):
            json_text = raw
            fenced = re.search(r"```(?:json)?\s*(\[[\s\S]*?\])\s*```", json_text)
            if fenced:
                json_text = fenced.group(1).strip()
            try:
                parsed = json.loads(json_text)
                if isinstance(parsed, list):
                    items = [str(x) for x in parsed if isinstance(x, str | int | float)]
            except (ValueError, TypeError):
                pass

        # Fallback: split on common delimiters including space and #.
        if not items:
            items = re.split(r"[,，、\n\t #]+", raw)

        tags: list[str] = []
        seen: set[str] = set()
        for item in items:
            cleaned = item.strip().strip("[](){}\"'`").strip()
            if not cleaned or len(cleaned) > 12:
                continue
            key = cleaned.lower()
            if key in seen:
                continue
            seen.add(key)
            tags.append(cleaned)
            if len(tags) >= 5:
                break
        return tags

    @staticmethod
    def _collect_image_urls_for_llm(images: list[Comp.Image]) -> list[str]:
        urls: list[str] = []
        for image in images:
            source = (image.url or image.file or image.path or "").strip()
            if source:
                urls.append(source)
        return urls

    async def _fetch_record_from_api(self, memo_id: str) -> dict | None:
        """Fetch memo content and comments from Memos API.

        Uses the user manager for the memo + all comments, and the bot manager
        to identify which comments are the bot's. Falls back to treating all
        comments as user comments if the bot manager is unavailable or the
        comment lists can't be compared.
        """
        try:
            memo = await self.user_memos_manager.get_memo(memo_id)
        except Exception:
            logger.exception("fetch memo from API failed: memo_id=%s", memo_id)
            return None

        # Fetch all comments via user manager.
        try:
            all_comments = await self.user_memos_manager.list_memo_comments(memo_id)
        except Exception:
            logger.exception("list memo comments from API failed: memo_id=%s", memo_id)
            all_comments = []

        # Fetch bot's comments via bot manager to distinguish roles.
        bot_comment_texts: set[str] = set()
        if self.binding:
            try:
                bot_comments = await self.bot_memos_manager.list_memo_comments(memo_id)
                for c in bot_comments:
                    text = (c.content or "").strip()
                    if text:
                        bot_comment_texts.add(text)
            except Exception:
                logger.debug("list bot comments failed, treating all as user")

        user_comments: list[str] = []
        bot_comments_list: list[str] = []
        for c in all_comments:
            text = (c.content or "").strip()
            if not text:
                continue
            if text in bot_comment_texts:
                bot_comments_list.append(text)
            else:
                user_comments.append(text)

        return {
            "memo_id": memo_id,
            "content": memo.content or "",
            "user_comments": user_comments,
            "bot_comments": bot_comments_list,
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

    async def _fetch_related_memo_comments(
        self, memo_name: str | None
    ) -> list[tuple[str, str]]:
        """Fetch comments for a related memo, with their creator.

        Best-effort: returns [] on any error.

        Args:
            memo_name: The memo resource name (memos/xxx).

        Returns:
            List of (creator, content) tuples, content stripped and non-empty.
        """
        if not memo_name or not self.binding:
            return []
        try:
            comments = await self.user_memos_manager.list_memo_comments(memo_name)
        except Exception:
            logger.debug("fetch related memo comments failed: memo_name=%s", memo_name)
            return []
        result: list[tuple[str, str]] = []
        for c in comments:
            t = (c.content or "").strip()
            if t:
                creator = (c.creator or "").strip()
                result.append((creator, t))
        return result

    async def _fetch_related_memo_attachments(self, memo_name: str | None) -> list[str]:
        """Fetch image attachment URLs for a related memo.

        Calls ListMemoAttachments and builds accessible image URLs.
        Only returns attachments whose MIME type starts with ``image/``.

        For LOCAL/S3 storage, the URL is constructed as
        ``{memos_base_url}/file/attachments/{uid}/{filename}``.
        For EXTERNAL storage, the attachment's ``external_link`` is used
        directly.

        Best-effort: returns [] on any error.

        Args:
            memo_name: The memo resource name (memos/xxx).

        Returns:
            List of image URLs (may be empty).
        """
        if not memo_name or not self.binding:
            return []
        try:
            attachments = await self.user_memos_manager.list_memo_attachments(memo_name)
        except Exception:
            logger.debug(
                "fetch related memo attachments failed: memo_name=%s", memo_name
            )
            return []
        urls: list[str] = []
        for att in attachments:
            if not att.type.startswith("image/"):
                continue
            if att.external_link:
                urls.append(att.external_link)
                continue
            # Build file URL: {base}/file/attachments/{uid}/{filename}
            att_uid = ""
            if att.name and "/" in att.name:
                att_uid = att.name.rsplit("/", 1)[-1]
            if att_uid and att.filename:
                url = f"{self.memos_base_url}/file/attachments/{att_uid}/{att.filename}"
                urls.append(url)
        return urls

    async def _fetch_related_memos_context(
        self, memo_id: str | None
    ) -> tuple[str, list[RelatedMemo], list[str]]:
        """Fetch semantically related memos and format them as context.

        Calls the Memos ListRelatedMemos API (vector semantic search) to find
        diary entries similar to the given memo, then formats them as a
        context string for the bot comment LLM prompt.

        Best-effort: returns ("", []) on any error or when vector search is
        disabled (UNIMPLEMENTED) on the Memos server.

        Args:
            memo_id: The memo resource name (memos/xxx), or None.

        Returns:
            (context_string, related_list, image_urls) — context for the
            LLM prompt, the raw RelatedMemo list for debugging, and image
            URLs from related memo attachments for multimodal input.
        """
        if not memo_id or self.related_memos_limit <= 0 or not self.binding:
            return "", [], []
        try:
            related = await self.user_memos_manager.list_related_memos(
                memo_id, limit=self.related_memos_limit
            )
        except Exception:
            logger.debug("fetch related memos failed: memo_id=%s", memo_id)
            return "", [], []
        if not related:
            return "", [], []
        lines: list[str] = [related_memos_context_header]
        all_image_urls: list[str] = []
        for rm in related:
            text = (rm.memo.content or "").strip()
            if not text:
                continue
            score_pct = f"{rm.score * 100:.0f}%" if rm.score > 0 else "N/A"
            date_str = (
                rm.memo.created_time.strftime("%Y-%m-%d")
                if rm.memo.created_time
                else ""
            )
            date_prefix = f"[{date_str}] " if date_str else ""
            tag_str = ""
            tags = rm.memo.tags or []
            if tags:
                tag_str = f" [#{' #'.join(tags)}]"
            entry = f"- {date_prefix}[{score_pct}]{tag_str} {text}"
            # Fetch image attachments and add URL markers to context.
            image_urls = await self._fetch_related_memo_attachments(rm.memo.name)
            if image_urls:
                all_image_urls.extend(image_urls)
                img_markers = " ".join(f"[图片: {u}]" for u in image_urls)
                entry += f"\n  {img_markers}"
            # Fetch comments to enrich context with discussion history.
            # Format matches the runner's embedding format: [username] content
            comments = await self._fetch_related_memo_comments(rm.memo.name)
            if comments:
                comment_lines = [
                    f"  [{creator}] {content}" if creator else f"  {content}"
                    for creator, content in comments
                ]
                entry += "\n" + "\n".join(comment_lines)
            lines.append(entry)
        if len(lines) <= 1:
            return "", related, all_image_urls
        return "\n".join(lines), related, all_image_urls

    async def _send_related_memos_debug(
        self, event: AstrMessageEvent, related: list[RelatedMemo]
    ) -> None:
        """Send related memos as a forwarded message for debugging.

        Each related memo becomes a node in a forwarded message, showing
        the similarity score and content. Only fires when
        ``debug_related_memos`` is enabled in config.
        """
        nodes: list[Comp.Node] = []
        bot_id = event.get_self_id() or "0"
        for rm in related:
            text = (rm.memo.content or "").strip()
            if not text:
                continue
            score_pct = f"{rm.score * 100:.0f}%" if rm.score > 0 else "N/A"
            parts = [f"[相似度 {score_pct}]"]
            date_str = (
                rm.memo.created_time.strftime("%Y-%m-%d %H:%M")
                if rm.memo.created_time
                else ""
            )
            if date_str:
                parts.append(f"[{date_str}]")
            creator = rm.memo.creator or ""
            if creator:
                parts.append(creator)
            tags = rm.memo.tags or []
            if tags:
                parts.append(f"#{' #'.join(tags)}")
            header = " ".join(parts)
            body_parts = [f"{header}\n{text}"]
            comments = await self._fetch_related_memo_comments(rm.memo.name)
            if comments:
                comment_text = "\n".join(
                    f"  [{creator}] {content}" if creator else f"  {content}"
                    for creator, content in comments
                )
                body_parts.append(comment_text)
            # Build node content: text + images
            node_content: list[Comp.Plain | Comp.Image] = [
                Comp.Plain(text="\n".join(body_parts))
            ]
            image_urls = await self._fetch_related_memo_attachments(rm.memo.name)
            for url in image_urls:
                node_content.append(Comp.Image(url=url))
            node = Comp.Node(
                uin=bot_id,
                name="Memos Debug",
                content=node_content,
            )
            nodes.append(node)
        if not nodes:
            return
        try:
            await event.send(MessageChain(chain=[Comp.Nodes(nodes=nodes)]))
        except Exception:
            logger.debug("send related memos debug forward failed")

    async def _fetch_recent_tags(self, limit: int = 30) -> list[str]:
        """Fetch tags from recent memos to build a tag word bank.

        Pulls recent memos via the API and aggregates their tags field,
        returning deduplicated tags ordered by frequency (most used first).
        """
        try:
            memos, _ = await self.user_memos_manager.list_memos(page_size=limit)
        except Exception:
            logger.exception("fetch recent tags failed")
            return []

        freq: dict[str, int] = {}
        for memo in memos:
            for tag in memo.tags or []:
                t = tag.strip()
                if t:
                    freq[t] = freq.get(t, 0) + 1

        # Sort by frequency descending, then alphabetically for stability.
        sorted_tags = sorted(freq.keys(), key=lambda t: (-freq[t], t))
        logger.debug("fetched recent tags: count=%s", len(sorted_tags))
        return sorted_tags[:limit]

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
        existing_tags = await self._fetch_recent_tags()
        prompt = self._build_tag_prompt(content, existing_tags)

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

    @staticmethod
    def _provider_supports_image(provider: Any) -> bool:
        """Check if a provider supports image input.

        Uses the same logic as astrbot.core: if ``modalities`` is unset or
        empty (backward compat), assume image support. Otherwise check if
        ``"image"`` is in the modalities list.
        """
        if provider is None:
            return False
        modalities = provider.provider_config.get("modalities", None)
        if modalities == [] or modalities is None:
            return True
        return isinstance(modalities, list) and "image" in modalities

    async def _generate_image_captions(
        self, image_urls: list[str], caption_provider_id: str
    ) -> list[str]:
        """Generate text descriptions for images using a caption provider.

        Uses the configured caption provider to describe each image, so
        non-multimodal bot comment providers can still "see" image content.
        Best-effort: returns [] on any error.
        """
        context_api: Any = self.context
        provider = context_api.get_provider_by_id(caption_provider_id)
        if not provider:
            logger.warning("image caption provider not found: %s", caption_provider_id)
            return []
        prompt = "Please describe the image using Chinese."
        captions: list[str] = []
        for url in image_urls:
            try:
                response = await provider.text_chat(
                    prompt=prompt,
                    session_id=uuid.uuid4().hex,
                    image_urls=[url],
                    persist=False,
                )
                text = (response.completion_text or "").strip()
                if text:
                    captions.append(text)
            except Exception:
                logger.debug("image caption failed for url=%s", url)
        return captions

    async def _generate_bot_comment(
        self,
        event: AstrMessageEvent,
        content: str,
        image_urls: list[str] | None = None,
        memo_context_key: str | int | None = None,
        memo_context: str | None = None,
        memo_id: str | None = None,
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
        (
            related_context,
            related_list,
            related_image_urls,
        ) = await self._fetch_related_memos_context(memo_id)
        if self.debug_related_memos and related_list:
            await self._send_related_memos_debug(event, related_list)

        # Collect all image URLs: user-provided + related memo attachments.
        all_image_urls = list(image_urls or [])
        all_image_urls.extend(related_image_urls)

        # Determine multimodal capability of the bot comment provider.
        provider = context_api.get_provider_by_id(provider_id)
        provider_supports_image = self._provider_supports_image(provider)

        if all_image_urls and not provider_supports_image:
            # Provider can't handle images — use caption provider if configured.
            caption_provider_id = self.image_caption_provider_id
            if caption_provider_id:
                captions = await self._generate_image_captions(
                    all_image_urls, caption_provider_id
                )
                if captions:
                    caption_text = "\n".join(f"[图片描述: {c}]" for c in captions)
                    related_context = related_context + "\n" + caption_text
                all_image_urls = []  # consumed via captions
            else:
                # No caption provider — drop images, text-only.
                logger.debug(
                    "bot comment provider does not support images and no "
                    "image_caption_provider_id configured; dropping %s images",
                    len(all_image_urls),
                )
                all_image_urls = []

        prompt = self._build_bot_comment_prompt(content, memo_context, related_context)

        try:
            response = await context_api.llm_generate(
                chat_provider_id=provider_id,
                prompt=prompt,
                image_urls=all_image_urls or None,
                system_prompt=system_prompt,
                **llm_kwargs,
            )
        except Exception:
            if not all_image_urls:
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
                await self.user_memos_manager.commit_attachment(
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

        if not message_str and not images:
            yield event.plain_result("空白memos")
            return

        content_for_memo = self._strip_m_command_prefix(message_str)

        if not content_for_memo and not images:
            yield event.plain_result("空白memos")
            return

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
                        # Re-apply the saved comments (user + bot).
                        for c in record.get("user_comments", []):
                            await self._append_comment(reply_id, record, c)
                        for c in record.get("bot_comments", []):
                            await self._append_comment(reply_id, record, c, is_bot=True)

                if record is None:
                    yield event.plain_result(
                        "未找到对应的 memo 记录（可能已过期），如需新建请直接发送"
                    )
                    return

            target_memo_id = record["memo_id"]
            logger.debug("creating comment memo: target_memo_id=%s", target_memo_id)
            try:
                comment_memo = await self.user_memos_manager.commit_memo(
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

            if images:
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
                    image_urls=self._collect_image_urls_for_llm(images),
                    memo_context_key=primary_id,
                    memo_id=target_memo_id,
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
                    await self.bot_memos_manager.commit_memo(
                        memo_name=target_memo_id,
                        content=bot_comment_text,
                        visibility="PROTECTED",
                    )
                except Exception as exc:
                    logger.exception("create bot comment failed: %s", exc)

                await self._append_comment(
                    primary_id, record, bot_comment_text, is_bot=True
                )

            if bot_comment_reaction:
                try:
                    await self.bot_memos_manager.add_reaction(
                        memo_name=target_memo_id,
                        reaction_type=bot_comment_reaction,
                    )
                except Exception as exc:
                    logger.exception("add bot reaction for reply failed: %s", exc)

            yield event.plain_result(f"memo_id: {target_memo_id}")
            if bot_comment_text:
                yield event.plain_result(bot_comment_text)

            return

        tags: list[str] | None = None
        try:
            tag_image_urls = self._collect_image_urls_for_llm(images)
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
            created_memo = await self.user_memos_manager.create_memo(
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

        if images:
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
                image_urls=self._collect_image_urls_for_llm(images),
                memo_context_key=cmd_message_id,
                memo_id=created_memo.name,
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
                await self.bot_memos_manager.commit_memo(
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
                await self.bot_memos_manager.add_reaction(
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
        images = self._extract_images(event)

        parts = message_str.split(maxsplit=2)
        if len(parts) < 3 and not images:
            yield event.plain_result(
                "用法：/mm <memo_id> <内容>\n示例：/mm memos/123 这条笔记很有意思"
            )
            return

        # 有图片但无文本时，memo_id 至少要存在
        if len(parts) < 2:
            yield event.plain_result(
                "用法：/mm <memo_id> <内容>\n示例：/mm memos/123 这条笔记很有意思"
            )
            return

        raw_id = parts[1].strip() if len(parts) >= 2 else ""
        content_for_memo = parts[2].strip() if len(parts) >= 3 else ""

        # 规范化 memo_id
        memo_id = self._normalize_memo_id(raw_id)
        if not memo_id:
            yield event.plain_result(f"无法识别的 memo_id：{raw_id}")
            return

        if not content_for_memo and not images:
            yield event.plain_result("评论内容不能为空")
            return

        logger.info(
            "mm command: memo_id=%s content_len=%s images=%s",
            memo_id,
            len(content_for_memo),
            len(images),
        )

        # 拉取 memo + 评论上下文（一次 API 调用）
        record = await self._fetch_record_from_api(memo_id)
        if record is None:
            yield event.plain_result(f"未找到对应的笔记：{memo_id}")
            return
        memo_context = self._build_context_from_record(record)

        # 提交用户评论
        comment_memo = None
        try:
            comment_memo = await self.user_memos_manager.commit_memo(
                memo_name=memo_id,
                content=content_for_memo,
                visibility="PROTECTED",
            )
        except Exception as exc:
            logger.exception("mm command: create comment failed: %s", exc)
            yield event.plain_result(f"评论创建失败：{exc}")
            return

        # 上传图片附件到 memos（非 storage 模式），关联到评论
        if images:
            comment_id = getattr(comment_memo, "name", None) if comment_memo else None
            target_attachment_id = (
                comment_id.strip()
                if isinstance(comment_id, str) and comment_id.strip()
                else memo_id
            )
            try:
                success, failed = await self._upload_image_attachments(
                    images, target_attachment_id
                )
                if failed:
                    logger.warning(
                        "mm command: image upload partial fail: ok=%s fail=%s",
                        success,
                        failed,
                    )
            except Exception as exc:
                logger.exception("mm command: image upload failed: %s", exc)

        # 生成 bot 回复
        bot_comment_text = ""
        bot_comment_reaction = ""
        image_urls_for_llm = self._collect_image_urls_for_llm(images)
        try:
            bot_comment_result = await self._generate_bot_comment(
                event,
                content_for_memo,
                image_urls=image_urls_for_llm,
                memo_context=memo_context,
                memo_id=memo_id,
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
                await self.bot_memos_manager.commit_memo(
                    memo_name=memo_id,
                    content=bot_comment_text,
                    visibility="PROTECTED",
                )
            except Exception as exc:
                logger.exception("mm command: create bot comment failed: %s", exc)

        if bot_comment_reaction:
            try:
                await self.bot_memos_manager.add_reaction(
                    memo_name=memo_id,
                    reaction_type=bot_comment_reaction,
                )
            except Exception as exc:
                logger.exception("mm command: add bot reaction failed: %s", exc)

        yield event.plain_result(f"memo_id: {memo_id}")
        if bot_comment_text:
            yield event.plain_result(bot_comment_text)
