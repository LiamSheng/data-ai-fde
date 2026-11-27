"""What the assistant says without the LLM, and in which language.

Product rules: the UI is English; the assistant is called "Transit", never by
the agency's name; [2026-11-27] it answers in Chinese only when the user's
*first* message of the conversation is Chinese, otherwise in English, for the
whole conversation. The language is a computable rule, so code decides it and
tells the model, rather than leaving it to the model.
"""

import re

_CJK = re.compile(r"[㐀-䶿一-鿿豈-﫿]")


def language(message: str) -> str:
    """'zh' when the message contains Chinese characters, else 'en'."""
    return "zh" if _CJK.search(message) else "en"


def conversation_language(first_user_message: str) -> str:
    """The conversation's language, fixed by its first user message."""
    return language(first_user_message)


OUT_OF_SCOPE = {
    "en": (
        "I can only help with public transit in Metro Vancouver, such as route "
        "delays, cancellations, detours and how weather affects travel. Try asking, "
        "for example, how late the 99 usually runs on weekday afternoons."
    ),
    "zh": (
        "我只能回答大温地区公共交通相关的问题，比如线路延误、车次取消、绕行，"
        "以及天气对出行的影响。你可以试着问：99 路工作日下午一般晚多少？"
    ),
}

INTERRUPTED = {
    "en": "The answer was cut off. Please try again.",
    "zh": "回答中断了，请重试。",
}

UNAVAILABLE = {
    "en": "The assistant is unavailable right now. Please try again in a minute.",
    "zh": "助手暂时无法回答，请稍后再试。",
}
