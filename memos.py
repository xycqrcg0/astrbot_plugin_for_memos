import threading
from datetime import datetime
from typing import Any

import httpx
from pydantic import BaseModel, ConfigDict, Field

from astrbot.api import logger


class AIMemosResponse(BaseModel):
    """AI生成的 Memo 回复格式"""

    content: str | None = None
    reaction: str | None = None  # (👍👎❤️🎉😄😕😢😡👀🤡等)


class MemoReaction(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    name: str | None = None
    reaction_type: str = Field(
        ..., validation_alias="reactionType", serialization_alias="reactionType"
    )
    content_id: str = Field(
        ..., validation_alias="contentId", serialization_alias="contentId"
    )
    creator: str | None = None
    create_time: str | None = Field(
        default=None, validation_alias="createTime", serialization_alias="createTime"
    )


class Memo(BaseModel):
    """创建 memo 的请求体"""

    model_config = ConfigDict(populate_by_name=True)

    content: str
    state: str = "STATE_UNSPECIFIED"  # "STATE_UNSPECIFIED" | "NORMAL" | "ARCHIVED"
    visibility: str = "PRIVATE"  # PRIVATE, PROTECTED, PUBLIC
    tags: list[str] | None = None
    attachments: list[dict] | None = None

    name: str | None = None  # the user defined id or uuid
    creator: str | None = None
    created_time: datetime | None = Field(
        default=None, validation_alias="createdTime", serialization_alias="createdTime"
    )
    updated_time: datetime | None = Field(
        default=None, validation_alias="updatedTime", serialization_alias="updatedTime"
    )
    relations: list[dict] | None = None
    reactions: list[MemoReaction] | None = None
    memo: str | None = None
    parent: str | None = None
    # ...


class ReactionRequest(BaseModel):
    name: str
    reaction: MemoReaction


class MemosManager:
    _pool: dict[str, "MemosManager"] = {}
    _lock = threading.Lock()
    _request_timeout = httpx.Timeout(15.0, connect=5.0)

    def __new__(cls, token: str, base_url: str, *args, **kwargs):
        with cls._lock:
            pool_key = f"{token}::{base_url}"
            if pool_key not in cls._pool:
                instance = super().__new__(cls)
                cls._pool[pool_key] = instance
            return cls._pool[pool_key]

    def __init__(self, token: str, base_url: str):
        if getattr(self, "_initialized", False):
            return
        self.token = token
        self.client = httpx.Client(
            base_url=base_url,
            headers={"Authorization": f"Bearer {self.token}"},
            timeout=self._request_timeout,
        )
        self._initialized = True
        logger.info("MemosManager initialized: base_url=%s", base_url)

    def close(self) -> None:
        self.client.close()

    def _raise_for_response(self, response: httpx.Response, action: str) -> None:
        if response.is_success:
            return
        snippet = (response.text or "")[:500]
        logger.error(
            "memos request failed: action=%s status=%s body=%s",
            action,
            response.status_code,
            snippet,
        )
        raise RuntimeError(
            f"{action} failed: status={response.status_code}, body={snippet}"
        )

    def _parse_memo_response(self, response: httpx.Response, action: str) -> Memo:
        self._raise_for_response(response, action)
        try:
            payload: dict[str, Any] = response.json()
        except ValueError as exc:
            raise ValueError(f"{action} failed: invalid JSON response") from exc

        res = Memo.model_validate(payload)
        if res.name is None:
            raise ValueError(f"{action} failed: missing 'name' field in response")
        return res

    def _parse_memo_list_response(
        self, response: httpx.Response, action: str
    ) -> list[Memo]:
        """Parse a list-memos API response into a list of Memo objects.

        Args:
            response: The httpx response from a list/search endpoint.
            action: Human-readable action label for error messages.

        Returns:
            List of Memo objects (may be empty).
        """
        self._raise_for_response(response, action)
        try:
            payload: Any = response.json()
        except ValueError as exc:
            raise ValueError(f"{action} failed: invalid JSON response") from exc

        if isinstance(payload, list):
            items = payload
        elif isinstance(payload, dict):
            items = payload.get("memos", [])
        else:
            items = []
        return [Memo.model_validate(item) for item in items if isinstance(item, dict)]

    def create_memo(
        self,
        content: str,
        state: str = "STATE_UNSPECIFIED",
        visibility: str = "PRIVATE",
        tags: list[str] | None = None,
        attachments: list[dict] | None = None,
        **kwargs,  # 其他可选字段
    ) -> Memo:
        """
        创建 memo，在response没有name字段时会抛出异常

        Args:
            content: memo 内容
            state: memo 状态
            visibility: 可见性
            tags: 标签列表
            attachments: 附件列表
            **kwargs: 其他字段

        Returns:
            创建的 memo 数据
        """

        # 神了，传参tags无效
        content += "\n"
        for t in tags or []:
            content += f"#{t} "

        memo_data = Memo(
            content=content,
            state=state,
            visibility=visibility,
            tags=tags,
            attachments=attachments,
            **kwargs,
        ).model_dump(exclude_none=True)
        logger.info("create memo request: %s", memo_data)
        response = self.client.post("/memos", json=memo_data)
        res = self._parse_memo_response(response, "create memo")
        return res

    def commit_memo(
        self,
        memo_name: str,
        content: str,
        state: str = "STATE_UNSPECIFIED",
        visibility: str = "PRIVATE",
        tags: list[str] | None = None,
        attachments: list[dict] | None = None,
        **kwargs,  # 其他可选字段
    ) -> Memo:
        """
        提交评论 memo，在response没有name字段时会抛出异常

        Args:
            memo_name: memo id (memos/xxx)
            content: memo 内容
            state: memo 状态
            visibility: 可见性
            tags: 标签列表
            attachments: 附件列表
            **kwargs: 其他字段

        Returns:
            memo 数据
        """

        memo_data = Memo(
            content=content,
            state=state,
            visibility=visibility,
            tags=tags,
            attachments=attachments,
            **kwargs,
        ).model_dump(exclude_none=True)
        logger.info("commit memo request: memo_name=%s", memo_name)
        response = self.client.post(f"/{memo_name}/comments", json=memo_data)
        return self._parse_memo_response(response, "commit memo")

    def del_memo(self, memo_name: str, force: bool = False) -> None:
        """
        删除 memo

        Args:
            memo_name: memo id (memos/xxx)
            force: if set to true, the memo will be deleted even if it has associated data.
        """

        response = self.client.delete(f"/{memo_name}?force={str(force).lower()}")
        self._raise_for_response(response, "delete memo")

    def get_memo(self, memo_name: str) -> Memo:
        """Get a single memo by its resource name.

        Args:
            memo_name: memo resource name (memos/xxx)

        Returns:
            The Memo object.
        """
        response = self.client.get(f"/{memo_name}")
        return self._parse_memo_response(response, "get memo")

    def list_memo_comments(self, memo_name: str, page_size: int = 50) -> list[Memo]:
        """List comments (child memos) under a parent memo.

        Args:
            memo_name: Parent memo resource name (memos/xxx).
            page_size: Maximum number of comments to return.

        Returns:
            List of comment Memo objects.
        """
        params = {"pageSize": str(max(1, min(page_size, 1000)))}
        response = self.client.get(f"/{memo_name}/comments", params=params)
        comments = self._parse_memo_list_response(response, "list memo comments")
        logger.debug(
            "list memo comments: memo_name=%s count=%s", memo_name, len(comments)
        )
        return comments

    def list_memos(
        self,
        page_size: int = 50,
        page_token: str | None = None,
        state: str = "NORMAL",
        order_by: str = "create_time desc",
        filter: str | None = None,
    ) -> tuple[list[Memo], str | None]:
        """List memos with pagination and optional CEL filter.

        Args:
            page_size: Maximum number of memos to return (1-1000).
            page_token: Token from a previous list response for pagination.
            state: Memo state filter (NORMAL, ARCHIVED, STATE_UNSPECIFIED).
            order_by: Sort order (e.g. "create_time desc").
            filter: Optional CEL filter expression, e.g.
                ``content.contains("keyword")`` or ``"work" in tags``.

        Returns:
            A tuple of (list of Memo objects, next page token or None).
        """
        params: dict[str, Any] = {
            "pageSize": str(max(1, min(page_size, 1000))),
            "state": state,
            "orderBy": order_by,
        }
        if page_token:
            params["pageToken"] = page_token
        if filter:
            params["filter"] = filter
        response = self.client.get("/memos", params=params)
        memos = self._parse_memo_list_response(response, "list memos")
        next_token: str | None = None
        try:
            payload: Any = response.json()
            if isinstance(payload, dict):
                next_token = payload.get("nextPageToken") or None
        except ValueError:
            pass
        logger.debug("list memos: count=%s next_token=%s", len(memos), next_token)
        return memos, next_token

    def search_memos(self, keyword: str, page_size: int = 20) -> list[Memo]:
        """Search memos by content keyword using the Memos CEL filter.

        Args:
            keyword: Content substring to search for.
            page_size: Maximum number of results to return.

        Returns:
            List of matching Memo objects (may be empty).
        """
        keyword = (keyword or "").strip()
        if not keyword:
            return []
        # Escape double quotes inside the keyword for CEL string literal.
        escaped = keyword.replace("\\", "\\\\").replace('"', '\\"')
        filter_expr = f'content.contains("{escaped}")'
        memos, _ = self.list_memos(page_size=page_size, filter=filter_expr)
        logger.debug("search memos: keyword=%s count=%s", keyword, len(memos))
        return memos

    def add_reaction(self, memo_name: str, reaction_type: str) -> None:
        """
        为 memo 添加 reaction

        Args:
            memo_name: memo id (memos/xxx)
            reaction: reaction 内容 (👍👎❤️🎉😄😕😢😡👀🤡等)
        """

        reaction = ReactionRequest(
            name=memo_name,
            reaction=MemoReaction(
                content_id=memo_name,
                reaction_type=reaction_type,
            ),
        ).model_dump(exclude_none=True)
        logger.info("add reaction request: memo_name=%s", memo_name)

        response = self.client.post(
            f"/{memo_name}/reactions",
            json=reaction,
        )
        self._raise_for_response(response, "add reaction")

    def del_reaction(self, memo, reaction: str) -> None:
        """
        删除 memo 的 reaction

        Args:
            reaction: reaction id
        """

        response = self.client.delete(
            f"/{memo}/reactions/{reaction}",
        )
        self._raise_for_response(response, "delete reaction")

    def commit_attachment(
        self,
        filename: str,
        mime_type: str,
        content: str,
        externalLink: str | None = None,
        memo_name: str | None = None,
        **kwargs,
    ) -> None:
        """
        上传附件

        Args:
            filename: 附件文件名
            mime_type: 附件类型 (MIME type)
            content: 附件内容, base64编码(神秘)
            externalLink: 外部链接
            memo_name: memo id (memos/xxx)
        """

        if not mime_type:
            mime_type = kwargs.pop("type", None)
        if not isinstance(mime_type, str) or not mime_type.strip():
            raise ValueError("commit attachment failed: missing MIME type")

        attachment_data = {
            "filename": filename,
            "type": mime_type,
            "content": content,
            "memo": memo_name,
            "externalLink": externalLink,
        }
        logger.info(
            "commit attachment request: memo_name=%s filename=%s",
            memo_name,
            filename,
        )
        response = self.client.post(
            "/attachments",
            json=attachment_data,
        )
        self._raise_for_response(response, "commit attachment")
