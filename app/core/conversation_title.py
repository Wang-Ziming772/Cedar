"""Default and first-message titles for conversations."""

DEFAULT_CONVERSATION_TITLE = "新会话"
AUTO_TITLE_LENGTH = 48


def title_from_message(content: str) -> str:
    title = " ".join(content.split())
    if len(title) <= AUTO_TITLE_LENGTH:
        return title
    return title[:AUTO_TITLE_LENGTH - 1].rstrip() + "…"
