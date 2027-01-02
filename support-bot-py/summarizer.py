import goose3
from openai import OpenAI

from settings import Settings

settings = Settings()


def extract_text(url):
    g = goose3.Goose()
    article = g.extract(url)
    return article.cleaned_text

def make_summary_single_call(text):
    prompt = f"""Write top 5 key ideas and a concise summary of the following:
    "{text}"
    TOP 5 KEY IDEAS:
    CONCISE SUMMARY:"""

    response = OpenAI(api_key=settings.openai_api_key).chat.completions.create(
        model=settings.model_summarizer,
        messages=[{"role": "user", "content": prompt}],
        reasoning_effort=settings.reasoning_effort,
    )
    return response.choices[0].message.content

def summary_url(url):
    text = extract_text(url)
    text_summary = make_summary_single_call(text)
    return text_summary
