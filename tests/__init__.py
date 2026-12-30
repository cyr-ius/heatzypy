from collections.abc import Generator
import json
from pathlib import Path
from unittest.mock import AsyncMock, Mock

from multidict import CIMultiDict


def load_fixture(filename: str) -> str:
    """Load a fixture."""
    path = Path(__package__) / "fixtures" / filename
    return json.loads(path.read_text(encoding="utf-8"))


def mock_response(
    resp_data=None, status_code=200, wrap: bool = True
) -> Generator[AsyncMock]:
    """Mock aiohttp session request; wrap=False returns resp_data as the body."""
    mock = AsyncMock()
    mock.return_value.headers = CIMultiDict({("Content-Type", "application/json")})
    mock.return_value.status = status_code
    # aiohttp calls raise_for_status() synchronously.
    mock.return_value.raise_for_status = Mock()
    mock.return_value.json = AsyncMock(
        return_value={"data": resp_data} if wrap else resp_data
    )
    return mock
