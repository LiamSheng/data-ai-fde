"""What the assistant says without the LLM, and in which language.

Product rules: the UI is English; the assistant is called "Transit", never by
the agency's name; [2026-12-01] it answers in the language of the user's
current message, even when the conversation switched languages (it was the
first message's language until then: an English question in a conversation
begun in Chinese got a Chinese answer). The language is a computable rule, so
code decides it and tells the model, rather than leaving it to the model.

Intentionally not protected: any Chinese character makes a message Chinese, so
an English sentence naming a place in Chinese gets a Chinese answer. Place names
here are almost always English, and a Chinese sentence naming them must stay
Chinese, which a share-of-characters rule would get wrong ("从 Commercial-Broadway
怎么去 UBC"). Change it if users write English with Chinese place names.
"""

import re

_CJK = re.compile(r"[㐀-䶿一-鿿豈-﫿]")


def language(message: str) -> str:
    """'zh' when the message contains Chinese characters, else 'en'."""
    return "zh" if _CJK.search(message) else "en"


# [2026-12-01] The example is a question the assistant can answer: it used to
# suggest "how late is the 99", which plan_trip cannot answer without two places.
OUT_OF_SCOPE = {
    "en": (
        "I can only help with getting around Metro Vancouver by public transit. "
        "Try asking, for example, how to get from Metrotown to UBC."
    ),
    "zh": ("我只能回答大温地区公共交通出行相关的问题。你可以试着问：从 Metrotown 到 UBC 怎么走？"),
}

INTERRUPTED = {
    "en": "The answer was cut off. Please try again.",
    "zh": "回答中断了，请重试。",
}

UNAVAILABLE = {
    "en": "The assistant is unavailable right now. Please try again in a minute.",
    "zh": "助手暂时无法回答，请稍后再试。",
}
