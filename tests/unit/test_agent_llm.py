"""configure_llm must speak the openai SDK's own httpx dialect.

openai 3.x migrated from httpx to httpx2; handing AsyncOpenAI an httpx 0.x
Timeout/AsyncClient dies with "Invalid timeout ... got <class 'httpx.Timeout'>".
Both client modes must construct under whichever SDK is installed.
"""

import logging

from openai import DefaultAsyncHttpxClient

from crow_cli.agent.llm import configure_llm
from crow_cli.config import LLMProvider


def _provider() -> LLMProvider:
    return LLMProvider(name="t", api_key="x", base_url="http://127.0.0.1:9/v1")


def test_configure_llm_constructs_with_sdk_accepted_timeout():
    client = configure_llm(_provider(), logger=logging.getLogger("test"))
    assert client.timeout is not None


def test_configure_llm_debug_client_is_the_sdk_httpx_client():
    client = configure_llm(_provider(), debug=True, logger=logging.getLogger("test"))
    assert isinstance(client._client, DefaultAsyncHttpxClient)
