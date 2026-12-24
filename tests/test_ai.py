"""The assistant survives a retired model, and says why when it can't answer."""
from types import SimpleNamespace

import pytest
from google.genai import errors

import ai_service
from ai_service import AIService


@pytest.fixture()
def gemini(monkeypatch):
    calls, outcomes = [], {}

    def generate_content(model, contents):
        calls.append(model)
        result = outcomes.get(model, "Leave at 8:12.")
        if isinstance(result, Exception):
            raise result
        return SimpleNamespace(text=result)
    monkeypatch.setattr(ai_service, "_client",
                        lambda: SimpleNamespace(models=SimpleNamespace(generate_content=generate_content)))
    monkeypatch.setattr(ai_service, "MODELS", ("a", "b"))
    return SimpleNamespace(calls=calls, outcomes=outcomes)


def error(code, message="x"):
    return errors.APIError(code, {"error": {"code": code, "message": message, "status": "S"}})


def ask():
    return AIService.explain(None, "why?", [], "Mon")


@pytest.mark.parametrize("first", [error(404), error(429), error(503), ""])
def test_next_model_answers_when_the_first_cannot(gemini, first):
    gemini.outcomes["a"] = first
    assert ask().text == "Leave at 8:12." and gemini.calls == ["a", "b"]
    assert AIService.last_status == "ok"


@pytest.mark.parametrize("exc,problem,tries", [
    (error(400, "API key not valid. Please pass a valid API key."), "key", 1),
    (error(429), "limit", 2), (error(404), "model", 2), (TimeoutError(), "error", 2),
])
def test_reason_is_reported(gemini, exc, problem, tries):
    gemini.outcomes.update(a=exc, b=exc)
    answer = ask()
    assert (answer.text, answer.problem) == (None, problem) and len(gemini.calls) == tries
    assert AIService.last_status == problem


def test_retired_model_is_not_used():
    assert not any(m.startswith("gemini-2") for m in ai_service.MODELS)
