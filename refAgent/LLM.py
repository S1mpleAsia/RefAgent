import time

import openai

from settings import Settings

_config = Settings()


class LLMError(RuntimeError):
    pass


class OpenAILLM:
    """Chat client for any OpenAI-compatible endpoint; keeps the conversation history."""

    def __init__(self, api_key, prompt=None):
        openai.api_key = api_key
        self.message_history = []
        self.calls = self.prompt_tokens = self.completion_tokens = 0
        if prompt is not None:
            self.message_history.append({"role": "system", "content": prompt})

    def query_llm(self, prompt, query, model="gpt-4", max_tokens=4096):
        if prompt is not None and not any(m["role"] == "system" for m in self.message_history):
            self.message_history.insert(0, {"role": "system", "content": prompt})
        for q in ([query] if isinstance(query, str) else query or []):
            self.message_history.append({"role": "user", "content": q})

        extra = {"reasoning_effort": _config.REASONING_EFFORT} if _config.REASONING_EFFORT else {}
        response, error = None, None
        for attempt in range(3):
            try:
                response = openai.ChatCompletion.create(
                    model=model, messages=self.message_history, max_tokens=max_tokens,
                    temperature=0.7, request_timeout=1800, **extra)
                break
            except Exception as e:
                error = e
                if "context length" in str(e).lower():
                    break
                time.sleep(10 * (attempt + 1))
        if response is None:
            raise LLMError(str(error))

        usage = response.get("usage") or {}
        self.calls += 1
        self.prompt_tokens += usage.get("prompt_tokens") or 0
        self.completion_tokens += usage.get("completion_tokens") or 0
        reply = (response["choices"][0]["message"]["content"] or "").strip()
        self.message_history.append({"role": "assistant", "content": reply})
        return reply
