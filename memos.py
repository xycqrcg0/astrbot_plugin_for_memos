import threading
from datetime import datetime
from typing import Any, List, Optional

import httpx
from config.loader import ConfigManager
from pydantic import BaseModel, ConfigDict, Field


class AIMemosResponse(BaseModel):
    """AI生成的 Memo 回复格式"""

    content: Optional[str] = None
    reaction: Optional[str] = None  # (👍👎❤️🎉😄😕😢😡👀🤡等)


class MemoReaction(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    name: Optional[str] = None
    reaction_type: str = Field(
        ..., validation_alias="reactionType", serialization_alias="reactionType"
    )
    content_id: str = Field(
        ..., validation_alias="contentId", serialization_alias="contentId"
    )
    creator: Optional[str] = None
    create_time: Optional[str] = Field(
        default=None, validation_alias="createTime", serialization_alias="createTime"
    )


class Memo(BaseModel):
    """创建 memo 的请求体"""

    model_config = ConfigDict(populate_by_name=True)

    content: str
    state: str = "STATE_UNSPECIFIED"  # "STATE_UNSPECIFIED" | "NORMAL" | "ARCHIVED"
    visibility: str = "PRIVATE"  # PRIVATE, PROTECTED, PUBLIC
    tags: Optional[List[str]] = None
    attachments: Optional[List[dict]] = None

    name: Optional[str] = None  # the user defined id or uuid
    creator: Optional[str] = None
    created_time: Optional[datetime] = Field(
        default=None, validation_alias="createdTime", serialization_alias="createdTime"
    )
    updated_time: Optional[datetime] = Field(
        default=None, validation_alias="updatedTime", serialization_alias="updatedTime"
    )
    relations: Optional[list[dict]] = None
    reactions: Optional[list[MemoReaction]] = None
    parent: Optional[str] = None
    # ...


class ReactionRequest(BaseModel):
    name: str
    reaction: MemoReaction


class MemosManager:
    _pool: dict[str, "MemosManager"] = {}
    _lock = threading.Lock()
    _config_manager = ConfigManager()
    _request_timeout = httpx.Timeout(15.0, connect=5.0)

    def __new__(cls, token: str, *args, **kwargs):
        with cls._lock:
            if token not in cls._pool:
                instance = super(MemosManager, cls).__new__(cls)
                cls._pool[token] = instance
            return cls._pool[token]

    def __init__(self, token: str):
        if getattr(self, "_initialized", False):
            return
        self.token = token
        self.client = httpx.Client(
            base_url=self._config_manager.get_config().memos.base_url,
            headers={"Authorization": f"Bearer {self.token}"},
            timeout=self._request_timeout,
        )
        self._initialized = True

    def close(self) -> None:
        self.client.close()

    def _raise_for_response(self, response: httpx.Response, action: str) -> None:
        if response.is_success:
            return
        snippet = (response.text or "")[:500]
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

    def create_memo(
        self,
        content: str,
        state: str = "STATE_UNSPECIFIED",
        visibility: str = "PRIVATE",
        tags: Optional[List[str]] = None,
        attachments: Optional[List[dict]] = None,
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

        memo_data = Memo(
            content=content,
            state=state,
            visibility=visibility,
            tags=tags,
            attachments=attachments,
            **kwargs,
        ).model_dump(exclude_none=True)
        response = self.client.post("/memos", json=memo_data)
        res = self._parse_memo_response(response, "create memo")
        return res

    def commit_memo(
        self,
        memo_name: str,
        content: str,
        state: str = "STATE_UNSPECIFIED",
        visibility: str = "PRIVATE",
        tags: Optional[List[str]] = None,
        attachments: Optional[List[dict]] = None,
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

        response = self.client.post(
            f"/{memo_name}/reactions",
            json=reaction,
        )
        self._raise_for_response(response, "add reaction")

    def del_reaction(self, reaction: str) -> None:
        """
        删除 memo 的 reaction

        Args:
            reaction: reaction id
        """

        response = self.client.delete(
            f"/reactions/{reaction}",
        )
        self._raise_for_response(response, "delete reaction")

    def commit_attachment(
        self,
        filename: str,
        mime_type: str,
        content: str,
        externalLink: Optional[str] = None,
        memo_name: Optional[str] = None,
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
        response = self.client.post(
            f"/attachments",
            json=attachment_data,
        )
        self._raise_for_response(response, "commit attachment")
