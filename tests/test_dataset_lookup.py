"""Lookup of one dataset by the `_id` of its search hit (`GET /dataset`).

OpenSearch is faked, and nothing here needs the database.
"""

from typing import Any

import pytest
from fastapi.testclient import TestClient

from data_commons_search import main, mcp_server, zenodo
from data_commons_search.models import SearchHit

INDEXED_ID = "https://doi.org/10.17026/DANS-2B8-ZGY2"
INDEXED_HIT: dict[str, Any] = {
    "_id": INDEXED_ID,
    "_score": 1.0,
    "_source": {
        "doi": "10.17026/DANS-2B8-ZGY2",
        "titles": [{"title": "Data to Monitor Soil Aggregate Breakdown", "lang": "en"}],
        "descriptions": [
            {"description": "Beschreibung", "lang": "de"},
            {"description": "Soil aggregate breakdown measurements.", "lang": "en"},
        ],
    },
}

# The `_id` of a federated Zenodo hit, which is not in our index
ZENODO_ID = "https://doi.org/10.5281/zenodo.123"


class FakeOpenSearch:
    """Answers every search with the given hits and records the request bodies."""

    def __init__(self, hits: list[dict[str, Any]] | None = None, error: Exception | None = None) -> None:
        self.hits = hits or []
        self.error = error
        self.bodies: list[dict[str, Any]] = []

    def search(self, index: str, body: dict[str, Any]) -> dict[str, Any]:
        self.bodies.append(body)
        if self.error:
            raise self.error
        return {"hits": {"hits": self.hits}}


@pytest.fixture
def no_zenodo_calls(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fail the test if anything opens a Zenodo client: they asked us not to call their API for lookups."""
    monkeypatch.setattr(mcp_server.settings, "zenodo_search_enabled", True)

    def refuse(**kwargs: Any) -> None:
        raise AssertionError("Zenodo must not be called")

    monkeypatch.setattr(zenodo.httpx, "AsyncClient", refuse)


async def test_reads_an_indexed_dataset_by_id(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = FakeOpenSearch([INDEXED_HIT])
    monkeypatch.setattr(mcp_server, "opensearch_client", fake)

    hit = await mcp_server.get_dataset_by_id(INDEXED_ID)

    assert hit is not None
    assert hit.id == INDEXED_ID
    # The same English-first pick as in search results
    assert hit.description == "Soil aggregate breakdown measurements."
    assert fake.bodies[0]["query"] == {"ids": {"values": [INDEXED_ID]}}
    assert fake.bodies[0]["_source"] == mcp_server.DATASET_SOURCE_FIELDS


@pytest.mark.usefixtures("no_zenodo_calls")
async def test_federated_zenodo_hit_is_not_found(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(mcp_server, "opensearch_client", FakeOpenSearch([]))

    assert await mcp_server.get_dataset_by_id(ZENODO_ID) is None


@pytest.mark.usefixtures("no_zenodo_calls")
@pytest.mark.parametrize("dataset_id", [INDEXED_ID, ZENODO_ID])
async def test_opensearch_failure_raises(monkeypatch: pytest.MonkeyPatch, dataset_id: str) -> None:
    monkeypatch.setattr(mcp_server, "opensearch_client", FakeOpenSearch(error=ConnectionError("down")))

    with pytest.raises(ConnectionError):
        await mcp_server.get_dataset_by_id(dataset_id)


def test_endpoint_returns_the_dataset(monkeypatch: pytest.MonkeyPatch) -> None:
    async def lookup(dataset_id: str) -> SearchHit | None:
        return SearchHit(**INDEXED_HIT) if dataset_id == INDEXED_ID else None

    monkeypatch.setattr(main, "get_dataset_by_id", lookup)
    client = TestClient(main.app)

    found = client.get("/dataset", params={"id": INDEXED_ID})
    assert found.status_code == 200
    assert found.json()["_id"] == INDEXED_ID
    assert found.json()["description"] == "Soil aggregate breakdown measurements."

    assert client.get("/dataset", params={"id": "https://example.org/unknown"}).status_code == 404
    assert client.get("/dataset").status_code == 422


def test_endpoint_reports_an_unavailable_index(monkeypatch: pytest.MonkeyPatch) -> None:
    async def lookup(dataset_id: str) -> SearchHit | None:
        raise ConnectionError("down")

    monkeypatch.setattr(main, "get_dataset_by_id", lookup)

    response = TestClient(main.app).get("/dataset", params={"id": INDEXED_ID})
    assert response.status_code == 503
