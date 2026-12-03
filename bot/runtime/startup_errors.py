"""Structured startup failures shared by the worker and desktop launcher."""

MESSAGE_CONTENT_INTENT_EXIT_CODES = {'music': 20, 'voice': 21}


class MissingMessageContentIntent(RuntimeError):
    def __init__(self, bot_role: str, display_name: str):
        self.exit_code = MESSAGE_CONTENT_INTENT_EXIT_CODES[bot_role]
        super().__init__(
            f"{display_name} 缺少 Discord 特權 Intent。請到 Discord Developer Portal 的 "
            "Bot 頁面開啟 Message Content Intent，再重新啟動。"
        )


def worker_startup_error(returncode: int) -> dict[str, str] | None:
    for role, code in MESSAGE_CONTENT_INTENT_EXIT_CODES.items():
        if returncode == code:
            return {'code': 'message_content_intent', 'bot': role}
    return None
