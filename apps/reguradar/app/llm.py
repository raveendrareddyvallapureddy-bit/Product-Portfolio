"""The one place that calls a language model. Everything else goes through complete()."""
from __future__ import annotations


class LLMError(Exception):
    pass


class AnthropicLLM:
    def __init__(self, api_key: str, model: str):
        import anthropic

        self._anthropic = anthropic
        self.client = anthropic.Anthropic(api_key=api_key, max_retries=2, timeout=75)
        self.model = model

    def complete(self, system: str, prompt: str, max_tokens: int = 1200) -> str:
        a = self._anthropic
        try:
            r = self.client.messages.create(model=self.model, max_tokens=max_tokens, system=system,
                                            messages=[{"role": "user", "content": prompt}])
        except a.AuthenticationError as e:
            raise LLMError("The Anthropic API key was refused. Check ANTHROPIC_API_KEY on the server.") from e
        except a.RateLimitError as e:
            raise LLMError("The model service is busy or the account's limit was reached. Try again in a minute.") from e
        except a.APIStatusError as e:
            raise LLMError(f"The model service answered {e.status_code}. Try again shortly.") from e
        except a.APIConnectionError as e:
            raise LLMError("Couldn't reach the model service.") from e
        return "".join(getattr(b, "text", "") for b in r.content if getattr(b, "type", "") == "text")
