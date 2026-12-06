"""Readers of AgriSoilExtended.horizons as the broker returns them.

The context broker answers a one-element JSON array as the bare element, and a
one-element array nested in a value the same way, so a soil entity with one
horizon (or one compaction modifier) arrives without the list around it.
"""
from unittest.mock import AsyncMock, patch

import pytest
from fastapi.testclient import TestClient
from nkz_soil.api.geojson import build_parcel_featurecollection
from nkz_soil.api.main import create_app

H = {"X-Tenant-ID": "acme", "X-User-ID": "u1", "X-User-Roles": "GestorAgricola"}
SQ = {"type": "Polygon", "coordinates": [[[0, 0], [1, 0], [1, 1], [0, 1], [0, 0]]]}
TOP = {
    "depthFrom": 0, "depthTo": 5, "sand": 40, "silt": 40, "clay": 20,
    "hydrologicGroup": "C", "usdaTextureClass": "loam",
    "compactionSusceptibility": {"score": 0.6, "class": "moderate", "texturalScore": 0.5,
                                 "modifiersApplied": "high organic carbon"},
}


def _soil(horizons):
    return {
        "id": "urn:ngsi-ld:AgriSoilExtended:p1",
        "type": "AgriSoilExtended",
        "hasAgriParcel": {"type": "Relationship", "object": "urn:ngsi-ld:AgriParcel:p1"},
        "location": {"type": "GeoProperty", "value": SQ},
        "horizons": {"type": "Property", "value": horizons},
        "dataSource": {"type": "Property", "value": "soilgrids"},
    }


@pytest.fixture
def client():
    with TestClient(create_app()) as c:
        yield c


@pytest.fixture
def orion():
    m = AsyncMock()
    m.__aenter__ = AsyncMock(return_value=m)
    m.__aexit__ = AsyncMock(return_value=None)
    m.query_entities = AsyncMock(return_value=[_soil(TOP)])
    with (
        patch("nkz_soil.api.routes.reading.OrionClient", return_value=m),
        patch("nkz_soil.api.routes.zonal.OrionClient", return_value=m),
    ):
        yield m


@pytest.mark.parametrize("horizons", [TOP, [TOP]], ids=["unwrapped", "list"])
def test_summary_reads_one_horizon(client, orion, horizons):
    orion.query_entities.return_value = [_soil(horizons)]
    r = client.get("/v1/soil/parcel/p1/summary", headers=H)
    assert r.status_code == 200
    assert [h["depthTo"] for h in r.json()["horizons"]] == [5]


@pytest.mark.parametrize("horizons", [TOP, [TOP]], ids=["unwrapped", "list"])
def test_horizons_endpoint_reads_one_horizon(client, orion, horizons):
    orion.query_entities.return_value = [_soil(horizons)]
    r = client.get("/v1/soil/parcel/p1/horizons?depth=0-30", headers=H)
    assert r.status_code == 200
    assert [h["depthTo"] for h in r.json()["horizons"]] == [5]


@pytest.mark.parametrize("horizons", [TOP, [TOP]], ids=["unwrapped", "list"])
def test_hydrologic_group_reads_one_horizon(client, orion, horizons):
    orion.query_entities.return_value = [_soil(horizons)]
    r = client.get("/v1/soil/parcel/p1/hydrologic-group", headers=H)
    assert r.status_code == 200
    assert r.json()["hydrologicGroup"] == "C"


@pytest.mark.parametrize("horizons", [TOP, [TOP]], ids=["unwrapped", "list"])
def test_point_query_reads_one_horizon(client, orion, horizons):
    orion.query_entities.return_value = [_soil(horizons)]
    r = client.get("/v1/soil/point?lat=0.5&lon=0.5&depth=0-30", headers=H)
    assert r.status_code == 200
    assert [h["depthTo"] for h in r.json()["horizons"]] == [5]


@pytest.mark.parametrize("horizons", [TOP, [TOP]], ids=["unwrapped", "list"])
def test_compaction_susceptibility_reads_one_horizon_and_one_modifier(client, orion, horizons):
    orion.query_entities.return_value = [_soil(horizons)]
    r = client.get("/v1/soil/parcel/p1/compaction-susceptibility", headers=H)
    assert r.status_code == 200
    (h,) = r.json()["byHorizon"]
    assert h["modifiersApplied"] == ["high organic carbon"]


def test_compaction_susceptibility_without_modifiers_answers_an_empty_list(client, orion):
    top = {**TOP, "compactionSusceptibility": {
        k: v for k, v in TOP["compactionSusceptibility"].items() if k != "modifiersApplied"}}
    orion.query_entities.return_value = [_soil(top)]
    r = client.get("/v1/soil/parcel/p1/compaction-susceptibility", headers=H)
    assert r.json()["byHorizon"][0]["modifiersApplied"] == []


@pytest.mark.parametrize("horizons", [TOP, [TOP]], ids=["unwrapped", "list"])
def test_zonal_reads_one_horizon(client, orion, horizons):
    orion.query_entities.return_value = [_soil(horizons)]
    seen = {}

    async def fake(tenant, parcel, summary, zone, depth, ctx):
        seen["horizons"] = summary["horizons"]
        return {"zoneId": zone["zoneId"], "zoneVersion": "v1", "fidelity": "parcel_inherited",
                "provider": "soilgrids", "horizon": {}}

    body = {"parcel_id": "p1", "depth": "0-60",
            "zones": [{"zoneId": "z0", "zoneVersion": "v1", "geometry": SQ}]}
    with patch("nkz_soil.api.routes.zonal.resolve_zone_soil_cached", side_effect=fake):
        r = client.post("/v1/soil/zonal", json=body, headers=H)
    assert r.status_code == 200
    assert [h["depthTo"] for h in seen["horizons"]] == [5]


@pytest.mark.parametrize("horizons", [TOP, [TOP]], ids=["unwrapped", "list"])
def test_geojson_layer_reads_one_horizon(horizons):
    fc = build_parcel_featurecollection([_soil(horizons)], "usdaTextureClass")
    assert [f["properties"]["value"] for f in fc["features"]] == ["loam"]


@pytest.mark.parametrize("stored", [
    {"depthFrom": 0, "depthTo": 5, "value": 92.0, "classification": "moderate"},
    [{"depthFrom": 0, "depthTo": 5, "value": 92.0, "classification": "moderate"}],
], ids=["unwrapped", "list"])
def test_summary_answers_relative_compaction_as_a_list(client, orion, stored):
    soil = _soil([TOP])
    soil["relativeCompaction"] = {"type": "Property", "value": stored}
    orion.query_entities.return_value = [soil]
    r = client.get("/v1/soil/parcel/p1/summary", headers=H)
    (entry,) = r.json()["relativeCompaction"]["value"]
    assert entry["classification"] == "moderate"
