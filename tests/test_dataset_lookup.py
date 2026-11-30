"""Lookup of one dataset by the `_id` of its search hit (`GET /dataset`).

OpenSearch and Zenodo are faked, and nothing here needs the database.
"""

from typing import Any

import httpx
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

ZENODO_ID = "https://doi.org/10.5281/zenodo.123"
ZENODO_RECORD: dict[str, Any] = {
    "doi_url": ZENODO_ID,
    "links": {"self_html": "https://zenodo.org/records/123"},
    "metadata": {
        "doi": "10.5281/zenodo.123",
        "title": "Argo float profiles",
        "description": "<p>Temperature &amp; salinity <b>profiles</b></p>",
        "publication_date": "2020-05-01",
    },
}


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


def fake_zenodo(monkeypatch: pytest.MonkeyPatch, handler: Any) -> list[httpx.Request]:
    """Route the Zenodo client through `handler`, returning the requests it received."""
    requests: list[httpx.Request] = []
    real_client = httpx.AsyncClient

    def record(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return handler(request)

    monkeypatch.setattr(
        zenodo.httpx, "AsyncClient", lambda **kw: real_client(transport=httpx.MockTransport(record), **kw)
    )
    return requests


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


async def test_falls_back_to_zenodo_for_an_id_we_do_not_index(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(mcp_server, "opensearch_client", FakeOpenSearch([]))
    monkeypatch.setattr(mcp_server.settings, "zenodo_search_enabled", True)
    asked: list[str] = []

    async def zenodo_lookup(dataset_id: str) -> SearchHit | None:
        asked.append(dataset_id)
        return None

    monkeypatch.setattr(mcp_server, "get_zenodo_dataset", zenodo_lookup)

    assert await mcp_server.get_dataset_by_id(ZENODO_ID) is None
    assert asked == [ZENODO_ID]


async def test_no_zenodo_fallback_when_federation_is_off(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(mcp_server, "opensearch_client", FakeOpenSearch([]))
    monkeypatch.setattr(mcp_server.settings, "zenodo_search_enabled", False)

    async def zenodo_lookup(dataset_id: str) -> SearchHit | None:
        raise AssertionError("Zenodo must not be asked")

    monkeypatch.setattr(mcp_server, "get_zenodo_dataset", zenodo_lookup)

    assert await mcp_server.get_dataset_by_id(ZENODO_ID) is None


async def test_opensearch_failure_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(mcp_server, "opensearch_client", FakeOpenSearch(error=ConnectionError("down")))

    with pytest.raises(ConnectionError):
        await mcp_server.get_dataset_by_id(INDEXED_ID)


async def test_zenodo_id_resolves_when_opensearch_fails(monkeypatch: pytest.MonkeyPatch) -> None:
    # Search shows Zenodo's hits even with our index down, so Play on one of them must still work.
    monkeypatch.setattr(mcp_server, "opensearch_client", FakeOpenSearch(error=ConnectionError("down")))
    monkeypatch.setattr(mcp_server.settings, "zenodo_search_enabled", True)
    zenodo_hit = SearchHit(_id=ZENODO_ID, _score=0.0, _source={"titles": [{"title": "Argo float profiles"}]})

    async def zenodo_lookup(dataset_id: str) -> SearchHit | None:
        return zenodo_hit

    monkeypatch.setattr(mcp_server, "get_zenodo_dataset", zenodo_lookup)

    assert await mcp_server.get_dataset_by_id(ZENODO_ID) is zenodo_hit


async def test_opensearch_failure_raises_when_zenodo_has_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    # "Not found" would hide the outage, since the dataset may well be in our index.
    monkeypatch.setattr(mcp_server, "opensearch_client", FakeOpenSearch(error=ConnectionError("down")))
    monkeypatch.setattr(mcp_server.settings, "zenodo_search_enabled", True)

    async def zenodo_lookup(dataset_id: str) -> SearchHit | None:
        return None

    monkeypatch.setattr(mcp_server, "get_zenodo_dataset", zenodo_lookup)

    with pytest.raises(ConnectionError):
        await mcp_server.get_dataset_by_id(ZENODO_ID)


async def test_opensearch_failure_skips_zenodo_when_federation_is_off(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(mcp_server, "opensearch_client", FakeOpenSearch(error=ConnectionError("down")))
    monkeypatch.setattr(mcp_server.settings, "zenodo_search_enabled", False)

    async def zenodo_lookup(dataset_id: str) -> SearchHit | None:
        raise AssertionError("Zenodo must not be asked")

    monkeypatch.setattr(mcp_server, "get_zenodo_dataset", zenodo_lookup)

    with pytest.raises(ConnectionError):
        await mcp_server.get_dataset_by_id(ZENODO_ID)


@pytest.mark.parametrize("dataset_id", [ZENODO_ID, "https://zenodo.org/records/123", "https://zenodo.org/records/123/"])
async def test_zenodo_record_lookup(monkeypatch: pytest.MonkeyPatch, dataset_id: str) -> None:
    requests = fake_zenodo(monkeypatch, lambda request: httpx.Response(200, json=ZENODO_RECORD))

    hit = await zenodo.get_zenodo_dataset(dataset_id)

    assert hit is not None
    assert hit.id == ZENODO_ID
    assert hit.title == "Argo float profiles"
    assert hit.description == "Temperature & salinity profiles"
    assert str(requests[0].url) == "https://zenodo.org/api/records/123"


async def test_zenodo_lookup_ignores_ids_that_are_not_zenodo(monkeypatch: pytest.MonkeyPatch) -> None:
    requests = fake_zenodo(monkeypatch, lambda request: httpx.Response(200, json=ZENODO_RECORD))

    assert await zenodo.get_zenodo_dataset(INDEXED_ID) is None
    assert requests == []


@pytest.mark.parametrize("status", [404, 410, 429, 500])
async def test_zenodo_lookup_failures_return_none(monkeypatch: pytest.MonkeyPatch, status: int) -> None:
    fake_zenodo(monkeypatch, lambda request: httpx.Response(status))

    assert await zenodo.get_zenodo_dataset(ZENODO_ID) is None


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
