"""领域异常基类。

用户输入错误与内部实现错误必须可区分：只有 `UserInputError` 的文案可以透出给
MCP 客户端，普通 `ValueError`（第三方库/内部实现）一律走通用错误信息，避免
泄漏 SQL、DSN、内部路径等细节。
"""


class UserInputError(ValueError):
    """调用方输入不合法，文案可安全透出给 Agent。"""
