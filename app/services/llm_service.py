import json
import re
import httpx

from app.services.settings_service import get_setting


class LLMError(RuntimeError):
    """Raised when the configured LLM provider fails or is misconfigured."""


class LLMNotConfiguredError(LLMError):
    """Raised when no API key is configured for the active LLM provider."""


def is_llm_configured() -> bool:
    provider = get_setting("llm_provider", "gemini").strip().lower()
    if provider == "openai":
        return bool(get_setting("openai_api_key").strip())
    return bool(get_setting("gemini_api_key").strip())


def _extract_json_object(raw_text: str) -> dict:
    text = (raw_text or "").strip()
    if not text:
        raise LLMError("Empty response received from LLM.")

    # Strip markdown code fences if present
    fenced = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", text, flags=re.S | re.I)
    if fenced:
        text = fenced.group(1).strip()

    try:
        parsed = json.loads(text)
        if isinstance(parsed, dict):
            return parsed
    except json.JSONDecodeError:
        pass

    # Fallback: locate outermost braces
    start = text.find("{")
    end = text.rfind("}")
    if start != -1 and end > start:
        try:
            parsed = json.loads(text[start : end + 1])
            if isinstance(parsed, dict):
                return parsed
        except json.JSONDecodeError as exc:
            raise LLMError(f"Failed to parse LLM JSON output: {exc}") from exc

    raise LLMError("LLM response did not contain a valid JSON object.")


class LLMService:
    @staticmethod
    def generate_json(
        system_prompt: str,
        user_prompt: str,
        temperature: float = 0.5,
    ) -> dict:
        provider = get_setting("llm_provider", "gemini").strip().lower()
        if provider == "openai":
            return LLMService._call_openai(system_prompt, user_prompt, temperature)
        return LLMService._call_gemini(system_prompt, user_prompt, temperature)

    @staticmethod
    def _post_gemini_once(
        api_key: str, model: str, payload: dict
    ) -> tuple[int, dict, str]:
        url = (
            f"https://generativelanguage.googleapis.com/v1beta/models/"
            f"{model}:generateContent?key={api_key}"
        )
        try:
            with httpx.Client(timeout=15.0) as client:
                resp = client.post(url, json=payload)
        except httpx.HTTPError as exc:
            raise LLMError(f"Gemini request failed ({model}): {exc}") from exc

        if resp.status_code >= 400:
            return resp.status_code, {}, resp.text[:300]
        try:
            return resp.status_code, resp.json(), ""
        except ValueError as exc:
            raise LLMError(f"Gemini returned invalid JSON ({model}): {exc}") from exc

    @staticmethod
    def _call_gemini(
        system_prompt: str, user_prompt: str, temperature: float
    ) -> dict:
        api_key = get_setting("gemini_api_key").strip()
        model = (
            get_setting("gemini_model", "gemini-3.5-flash-lite").strip()
            or "gemini-3.5-flash-lite"
        )
        if not api_key:
            raise LLMNotConfiguredError(
                "Gemini API key is not configured. Add it in Settings."
            )

        payload = {
            "systemInstruction": {"parts": [{"text": system_prompt}]},
            "contents": [{"role": "user", "parts": [{"text": user_prompt}]}],
            "generationConfig": {
                "temperature": temperature,
                "responseMimeType": "application/json",
            },
        }
        model_chain: list[str] = []
        for cand_model in (
            model,
            "gemini-3.5-flash-lite",
            "gemini-3-flash-preview",
            "gemini-3.1-flash-lite-preview",
            "gemini-flash-lite-latest",
            "gemma-4-26b-a4b-it",
        ):
            if cand_model and cand_model not in model_chain:
                model_chain.append(cand_model)

        status_code = 0
        data: dict = {}
        err_text = ""
        last_exc: LLMError | None = None

        for idx, cand_model in enumerate(model_chain):
            try:
                status_code, data, err_text = LLMService._post_gemini_once(
                    api_key, cand_model, payload
                )
                last_exc = None
            except LLMError as exc:
                last_exc = exc
                if idx < len(model_chain) - 1:
                    continue
                raise

            if status_code < 400:
                break
            if status_code not in (404, 429, 500, 502, 503):
                break

        if last_exc is not None and not data:
            raise last_exc
        if status_code >= 400:
            raise LLMError(f"Gemini API HTTP {status_code}: {err_text}")

        candidates = data.get("candidates") or []
        if not candidates:
            raise LLMError("Gemini returned no candidates.")
        parts = candidates[0].get("content", {}).get("parts") or []
        answer_parts = [p.get("text", "") for p in parts if not p.get("thought")]
        raw_text = "".join(answer_parts or [p.get("text", "") for p in parts])
        return _extract_json_object(raw_text)

    @staticmethod
    def _call_openai(
        system_prompt: str, user_prompt: str, temperature: float
    ) -> dict:
        api_key = get_setting("openai_api_key").strip()
        model = get_setting("openai_model", "gpt-4o-mini").strip() or "gpt-4o-mini"
        if not api_key:
            raise LLMNotConfiguredError(
                "OpenAI API key is not configured. Add it in Settings."
            )

        url = "https://api.openai.com/v1/chat/completions"
        payload = {
            "model": model,
            "temperature": temperature,
            "response_format": {"type": "json_object"},
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_prompt},
            ],
        }
        try:
            with httpx.Client(timeout=20.0) as client:
                resp = client.post(
                    url,
                    headers={
                        "Authorization": f"Bearer {api_key}",
                        "Content-Type": "application/json",
                    },
                    json=payload,
                )
        except httpx.HTTPError as exc:
            raise LLMError(f"OpenAI request failed ({model}): {exc}") from exc

        if resp.status_code >= 400:
            raise LLMError(f"OpenAI API HTTP {resp.status_code}: {resp.text[:300]}")

        data = resp.json()
        choices = data.get("choices") or []
        if not choices:
            raise LLMError("OpenAI returned no choices.")
        raw_text = choices[0].get("message", {}).get("content", "")
        return _extract_json_object(raw_text)
