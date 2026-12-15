"""Snowflake Cortex ``AI_COMPLETE`` as an LLM provider.

With this provider the prompts, the SQL results they contain and the model's replies stay inside
Snowflake: the model runs as a SQL function in the account, billed in Snowflake credits, and no
third-party API key is involved. Pair it with ``--warehouse snowflake`` and nothing about an
investigation leaves the warehouse.

Each ``complete`` call runs one statement through a DB-API connection::

    SELECT AI_COMPLETE(
        model => %s,
        prompt => %s,
        model_parameters => {'temperature': 0, 'max_tokens': 2000},
        show_details => TRUE
    )

The model name and the prompt are bound parameters, never formatted into the SQL text, so a
prompt full of quotes or SQL cannot change the statement. ``show_details => TRUE`` makes Cortex
return JSON with the reply in ``choices[0].messages`` and token counts in ``usage``, which go into
``last_usage`` the same way the HTTP providers report them.

``AI_COMPLETE`` takes a single prompt string, so the system prompt and the JSON payload are sent
as one prompt with the system instructions first. The connection comes from the same
``SNOWFLAKE_*`` variables as the warehouse backend (``SNOWFLAKE_CORTEX_ROLE`` overrides the role);
the role needs the ``SNOWFLAKE.CORTEX_USER`` database role and the model must be available in the
account's region (or cross-region inference enabled). Tests pass a fake connection, so nothing
here needs Snowflake to be tested.
"""

from __future__ import annotations

import json
import os
from typing import Any

from .llm import Usage, _user_message

DEFAULT_MODEL = "claude-sonnet-4-5"
REQUIRED_ENVS = ("SNOWFLAKE_ACCOUNT", "SNOWFLAKE_USER")

SQL = (
    "SELECT AI_COMPLETE(model => %s, prompt => %s, "
    "model_parameters => {{'temperature': {temperature}, 'max_tokens': {max_tokens}}}, "
    "show_details => TRUE) AS response"
)


def missing_env() -> str | None:
    """The ``SNOWFLAKE_*`` variables the provider needs but doesn't have, or None."""
    missing = [e for e in REQUIRED_ENVS if not os.environ.get(e)]
    return " and ".join(missing) if missing else None


def build_prompt(system: str, payload: dict[str, Any]) -> str:
    """System instructions first, then the same JSON user message the HTTP providers send."""
    return f"{system}\n\n<input>\n{_user_message(payload)}\n</input>"


def parse_response(value: Any) -> tuple[str, Usage]:
    """Reply text and token usage from an ``AI_COMPLETE(..., show_details => TRUE)`` result.

    The VARIANT comes back from the connector as a JSON string (or already parsed). A result that
    isn't the details object is treated as the plain reply, with no usage.
    """
    data: Any = value
    if isinstance(value, str):
        try:
            data = json.loads(value)
        except json.JSONDecodeError:
            return value, Usage()
    if not isinstance(data, dict) or "choices" not in data:
        return (data if isinstance(data, str) else json.dumps(data)), Usage()
    choice = data["choices"][0] if data["choices"] else {}
    text = choice.get("messages")
    if text is None:  # tolerate the chat-style shape too
        text = (choice.get("message") or {}).get("content", "")
    u = data.get("usage") or {}
    return str(text), Usage(int(u.get("prompt_tokens") or 0), int(u.get("completion_tokens") or 0))


class CortexLLM:
    """``complete(task, system, payload)`` answered by ``AI_COMPLETE`` inside Snowflake."""

    provider = "cortex"

    def __init__(
        self,
        model: str | None = None,
        connection: Any = None,
        temperature: float = 0.0,
        max_tokens: int = 2000,
    ) -> None:
        self.model = model or os.environ.get("CORTEX_MODEL") or DEFAULT_MODEL
        self.name = f"{self.provider}:{self.model}"
        # Numbers only: these two are the only values formatted into the SQL text.
        self._sql = SQL.format(temperature=float(temperature), max_tokens=int(max_tokens))
        if connection is None:
            if missing := missing_env():
                raise RuntimeError(f"cortex: set {missing} (and the other SNOWFLAKE_* variables)")
            connection = _connect()
        self._con = connection
        self.last_usage = Usage()

    @property
    def sql(self) -> str:
        return self._sql

    def complete(self, task: str, system: str, payload: dict[str, Any]) -> str:
        self.last_usage = Usage()
        cur = self._con.cursor()
        try:
            try:
                cur.execute(self._sql, (self.model, build_prompt(system, payload)))
                row = cur.fetchone()
            except Exception as exc:  # connector errors (auth, model not in region, quota) vary by version
                raise RuntimeError(f"cortex AI_COMPLETE failed for {self.model}: {exc}") from exc
        finally:
            cur.close()
        if not row:
            raise RuntimeError(f"cortex AI_COMPLETE returned no row for {self.model}")
        text, self.last_usage = parse_response(row[0])
        return text


def _connect() -> Any:
    from .warehouse import connect_snowflake

    try:
        return connect_snowflake(role=os.environ.get("SNOWFLAKE_CORTEX_ROLE"))
    except ImportError as exc:
        raise RuntimeError("cortex: pip install '.[snowflake]' for snowflake-connector-python") from exc
