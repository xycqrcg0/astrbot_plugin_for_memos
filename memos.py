import logging
import threading
from config.loader import ConfigManager
import httpx
from typing import Optional, List
from pydantic import BaseModel, Field, ConfigDict
from datetime import datetime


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
        )
        self._initialized = True
        self.logger = logging.getLogger(__name__)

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
        if response.status_code != 200:
            self.logger.error(
                f"Failed to create memo: {response.status_code} {response.text}"
            )
            response.raise_for_status()
        res = Memo.model_validate(response.json())
        self.logger.info(f"Create memo response: {response.text}")
        if res.name is None:
            self.logger.error(f"Invalid response data: {response.text}")
            raise ValueError("Invalid response data: missing 'name' field")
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
    ):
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
        if response.status_code != 200:
            self.logger.error(
                f"Failed to commit memo: {response.status_code} {response.text}"
            )
            response.raise_for_status()
        res = Memo.model_validate(response.json())
        if res.name is None:
            self.logger.error(f"Invalid response data: {response.text}")
            raise ValueError("Invalid response data: missing 'name' field")
        return res

    def del_memo(self, memo_name: str, force: bool = False):
        """
        删除 memo

        Args:
            memo_name: memo id (memos/xxx)
            force: if set to true, the memo will be deleted even if it has associated data.
        """

        response = self.client.delete(f"/{memo_name}?force={str(force).lower()}")
        if response.status_code != 200:
            self.logger.error(
                f"Failed to delete memo: {response.status_code} {response.text}"
            )
            response.raise_for_status()

    def add_reaction(self, memo_name: str, reaction_type: str):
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
        if response.status_code != 200:
            self.logger.error(
                f"Failed to add reaction: {response.status_code} {response.text}"
            )
            response.raise_for_status()

    def del_reaction(self, reaction: str):
        """
        删除 memo 的 reaction

        Args:
            reaction: reaction id
        """

        response = self.client.delete(
            f"/reactions/{reaction}",
        )
        if response.status_code != 200:
            self.logger.error(
                f"Failed to delete reaction: {response.status_code} {response.text}"
            )
            response.raise_for_status()


