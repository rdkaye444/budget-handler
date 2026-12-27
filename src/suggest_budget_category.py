"""Request a suggestion for one transaction during interactive review."""

import json
import os
from urllib.error import HTTPError
from urllib.request import Request, urlopen


from budget_env import PROJECT_ROOT, load_env


DEFAULT_MODEL = "gpt-5.4-mini"
ENV_KEYS = {"OPENAI_API_KEY", "OPENAI_MODEL"}
PROMPT_PATH = PROJECT_ROOT / "category_prompt.txt"


def agent_category(row, categories, model, api_key, prompt):
    transaction = {
        "description": row[3],
        "source": row[0],
        "date": row[1],
        "original_category": row[4],
    }
    payload = {
        "model": model,
        "store": False,
        "tools": [{"type": "web_search"}],
        "max_tool_calls": 2,
        "include": ["web_search_call.action.sources"],
        "instructions": prompt,
        "input": json.dumps(transaction, ensure_ascii=False),
        "text": {
            "format": {
                "type": "json_schema",
                "name": "transaction_category",
                "strict": True,
                "schema": {
                    "type": "object",
                    "properties": {
                        "agent-category": {"type": "string", "enum": list(categories)},
                        "explanation": {"type": "string"},
                        "source_url": {"type": ["string", "null"]},
                        "suggested_rule": {
                            "anyOf": [
                                {"type": "null"},
                                {
                                    "type": "object",
                                    "properties": {
                                        "description": {"type": "string"},
                                        "source": {"type": ["string", "null"], "enum": ["Discover", "PSECU", None]},
                                        "original_category": {"type": ["string", "null"]},
                                    },
                                    "required": ["description", "source", "original_category"],
                                    "additionalProperties": False,
                                },
                            ],
                        },
                    },
                    "required": ["agent-category", "explanation", "source_url", "suggested_rule"],
                    "additionalProperties": False,
                },
            },
        },
    }
    request = Request(
        "https://api.openai.com/v1/responses",
        data=json.dumps(payload).encode("utf-8"),
        headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
    )
    try:
        with urlopen(request, timeout=60) as response:
            result = json.load(response)
    except HTTPError as error:
        raise ValueError(f"OpenAI categorization failed (HTTP {error.code})") from error
    if result.get("status") != "completed":
        raise ValueError("OpenAI categorization did not complete")
    searches = [item for item in result["output"]
                if item["type"] == "web_search_call" and item.get("status") == "completed"]
    sources = {source.get("url") for search in searches
               for source in search.get("action", {}).get("sources", [])}
    for item in result["output"]:
        if item["type"] != "message":
            continue
        for content in item["content"]:
            if content["type"] == "output_text":
                decision = json.loads(content["text"])
                category = decision.get("agent-category")
                explanation = decision.get("explanation")
                if category not in categories or not isinstance(explanation, str) or not explanation.strip():
                    raise ValueError("OpenAI returned an invalid category or explanation")
                if "suggested_rule" not in decision:
                    raise ValueError("OpenAI response omitted suggested_rule")
                url = decision.get("source_url")
                if isinstance(url, str) and url.startswith(("https://", "http://")) and url in sources:
                    note = f"Source: {url}"
                elif searches:
                    note = "Search returned no verifiable supporting link."
                else:
                    note = "No web search completed. Based on transaction details only."
                rule = None if category == "Uncategorized" else decision["suggested_rule"]
                return category, f"{explanation.strip()}\n{note}", rule
    raise ValueError("OpenAI returned no category decision")


def suggest_category(row, categories, model_override=None):
    settings = load_env(PROMPT_PATH.with_name(".env"), ENV_KEYS)
    api_key = os.environ.get("OPENAI_API_KEY", settings.get("OPENAI_API_KEY"))
    if not api_key:
        raise ValueError("set OPENAI_API_KEY in the project .env before asking the agent")
    model = model_override or os.environ.get("OPENAI_MODEL", settings.get("OPENAI_MODEL")) or DEFAULT_MODEL
    prompt = PROMPT_PATH.read_text(encoding="utf-8").strip()
    if not prompt:
        raise ValueError(f"{PROMPT_PATH}: agent prompt is empty")
    return agent_category(row, categories, model, api_key, prompt)
