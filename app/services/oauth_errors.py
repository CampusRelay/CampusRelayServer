"""OAuth 错误类型。

单独成模块，避免 `oauth.py` 与 `oauth_signing.py` 相互引用时出现循环导入。
"""


class OAuthError(Exception):
    """按 RFC 6749 §5.2 的错误码抛出，路由层转成标准 JSON。"""

    def __init__(
        self,
        error: str,
        description: str = "",
        status_code: int = 400,
        *,
        keep_state: bool = False,
    ):
        super().__init__(description or error)
        self.error = error
        self.description = description
        self.status_code = status_code
        # 真时为 True 表示出错前已经写下需要保留的状态（如撤销整条令牌链），
        # 路由层不应把这次事务回滚掉。
        self.keep_state = keep_state
