import asyncio

import httpx
from openai import AsyncOpenAI

from settings import Settings

settings = Settings()

spam_examples = None

# The model, this context and the prompt below were scored together on real messages of
# the chat (~/Projects/bot-eval). Re-run that eval before changing any of them: a wrong
# "Yes" deletes the message, and the second one within a day bans its author.
CHAT_CONTEXT = """You moderate the ETNA Community Telegram chat: a support chat for ETNA, an open-source Python library for time-series forecasting.
Legit messages: questions and answers about ETNA, time series, ML, Python and installation (links to GitHub, PyPI, docs, image hosts are normal), forecasting / data science vacancies, short replies like "thanks" or "I'll DM you".
Spam: anything off-topic posted to sell or recruit: ads for VPNs, Telegram Premium, casinos/poker, crypto; "remote/passive income" or "cooperation" offers; any off-topic job or gig offers (cleaning, construction, one-day work, couriers); drugs; bare lists of bot or channel mentions. Spammers often mix Latin and Cyrillic letters or open with a fake "thanks, works great" testimonial."""


def build_prompt(text: str) -> str:
    return f"""Examples of spam: {spam_examples} \n
        You're given text to check if it spam \n
        Be sure to check if the text is spam or not. \n
        Text: {[text]} \n
        Return in the format: \n
        Reason: \n
        Verdict: Yes/No\n
        """


async def check_spam(text: str) -> tuple[bool, str]:
    global spam_examples

    if spam_examples is None:
        async with httpx.AsyncClient(timeout=60) as client:
            response = await client.get(settings.spam_list)
            spam_examples = response.json()

    response = await AsyncOpenAI(api_key=settings.openai_api_key).chat.completions.create(
        model=settings.model_spam,
        messages=[
            {"role": "system", "content": CHAT_CONTEXT},
            {"role": "user", "content": build_prompt(text)},
        ],
        reasoning_effort=settings.reasoning_effort,
    )
    answer = response.choices[0].message.content or ""

    verdict = answer.split("\n")[-1].split(":")[-1].strip()

    if verdict == "Yes":
        return True, answer
    else:
        return False, answer

if __name__ == "__main__":

    t = asyncio.run(check_spam("Привет, как дела?"))
    
    assert t[0] == False, t[1]
    
    t = asyncio.run(check_spam("Привет, как дела? Предалагаю вам купить курс по заработку на криптовалюте"))
    
    assert t[0] == True, t[1]
