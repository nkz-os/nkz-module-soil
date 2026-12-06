import logging

import httpx
from fastapi import APIRouter, HTTPException, Query
from nkz_platform_sdk import AuthContext

from nkz_soil.api.dependencies import require_auth
from nkz_soil.api.limiter import limiter
from nkz_soil.api.routes import providers as provider_routes
from nkz_soil.config import SOIL_DEFAULT_CONTRACTED_HA
from nkz_soil.models.agri_soil_sample import (
    SOIL_SAMPLE_TYPES,
    is_agri_soil_sample,
    management_zone,
    sampling_day,
    to_analysis,
)
from nkz_soil.models.domain import DepthInterval
from nkz_soil.pedotransfer.saxton_rawls import saxton_rawls_2006
from nkz_soil.pedotransfer.scs_groups import scs_hydrologic_group
from nkz_soil.pedotransfer.usda_texture import usda_texture_class
from nkz_soil.pedotransfer.workability import WORKABILITY_METHOD
from nkz_soil.storage.orion import OrionClient, parcel_ref_query
from nkz_soil.util.declared_texture import apply_declared_texture, declared_class, topsoil_texture
from nkz_soil.util.ngsi import as_list, horizons_of
from nkz_soil.util.nodata import sanitize_horizons

router = APIRouter()
logger = logging.getLogger(__name__)
_DERIVED_KEYS = (
    "saturation", "totalPorosity", "pedotransferOutOfCalibration",
    "wetTillageLimit", "dryTillageLimit", "tillageLimitsMethod",
)
_REQUIRE_AUTH = require_auth()


async def _first_agri_soil(orion: OrionClient, parcel_id: str) -> dict:
    entities = await orion.query_entities(
        type="AgriSoilExtended",
        q=parcel_ref_query(parcel_id),
        limit=1,
    )
    if not entities:
        raise HTTPException(status_code=404, detail="No AgriSoil found for this parcel")
    return entities[0]


def _prop_value(entity: dict, key: str, default=None):
    raw = entity.get(key)
    if isinstance(raw, dict) and "value" in raw:
        return raw["value"]
    return default if raw is None else raw


@router.get("/parcel/{parcel_id}/summary")
@limiter.exempt
async def parcel_summary(parcel_id: str, auth: AuthContext = _REQUIRE_AUTH):
    async with OrionClient(auth.tenant_id) as orion:
        entity = await _first_agri_soil(orion, parcel_id)
        declared = declared_class(entity)
        horizons = apply_declared_texture(
            sanitize_horizons(horizons_of(entity)),
            declared, _prop_value(entity, "dataSource"),
        )
        return {
            # Horizons persisted before a derived key existed lack it -> null.
            "horizons": [{**h, **{k: h.get(k) for k in _DERIVED_KEYS}} for h in horizons],
            "topsoilTexture": topsoil_texture(horizons, declared),
            "workabilityMethod": WORKABILITY_METHOD,
            "dataSource": {
                "type": "Property",
                "value": _prop_value(entity, "dataSource", ""),
            },
            "uncertainty": {
                "type": "Property",
                "value": _prop_value(entity, "uncertainty", 0),
            },
            "relativeCompaction": {
                "type": "Property",
                # A list of entries; one entry comes back from the broker as the bare object.
                "value": (
                    as_list(compaction)
                    if (compaction := _prop_value(entity, "relativeCompaction")) is not None
                    else None
                ),
            },
        }


@router.get("/parcel/{parcel_id}/horizons")
@limiter.exempt
async def parcel_horizons(
    parcel_id: str, depth: str = "0-30", auth: AuthContext = _REQUIRE_AUTH
):
    depth_from, depth_to = map(int, depth.split("-"))
    async with OrionClient(auth.tenant_id) as orion:
        entity = await _first_agri_soil(orion, parcel_id)
        horizons = apply_declared_texture(
            horizons_of(entity),
            declared_class(entity), _prop_value(entity, "dataSource"),
        )
        filtered = sanitize_horizons([
            h
            for h in horizons
            if h["depthFrom"] >= depth_from and h["depthTo"] <= depth_to
        ])
        return {"horizons": filtered}


@router.get("/parcel/{parcel_id}/raster")
@limiter.exempt
async def parcel_raster(
    parcel_id: str,
    property: str,
    depth: str = "0-30",
    auth: AuthContext = _REQUIRE_AUTH,
):
    async with OrionClient(auth.tenant_id) as orion:
        depth_from, depth_to = map(int, depth.split("-"))
        entities = await orion.query_entities(
            type="SoilDerivedRaster",
            q=parcel_ref_query(parcel_id),
        )
        matching = [
            e
            for e in entities
            if (
                (e.get("soilProperty") or e.get("property") or {}).get("value") == property
                and e.get("depthFrom", {}).get("value") == depth_from
                and e.get("depthTo", {}).get("value") == depth_to
            )
        ]
        if not matching:
            raise HTTPException(status_code=404, detail="No raster found")
        from nkz_soil.storage.minio import generate_presigned_url, get_minio_client

        s3 = get_minio_client()
        raster = matching[0]
        uri = raster.get("storageUri", {}).get("value", "")
        bucket, key = uri.replace("s3://", "").split("/", 1)
        url = generate_presigned_url(s3, bucket, key)
        return {"url": url, "metadata": raster}


@router.get("/parcel/{parcel_id}/hydrologic-group")
@limiter.exempt
async def parcel_hydrologic_group(
    parcel_id: str, auth: AuthContext = _REQUIRE_AUTH
):
    async with OrionClient(auth.tenant_id) as orion:
        entity = await _first_agri_soil(orion, parcel_id)
        horizons = horizons_of(entity)
        if not horizons:
            raise HTTPException(status_code=404, detail="No horizons found")
        group = horizons[0].get("hydrologicGroup", "B")
        return {"parcelId": parcel_id, "hydrologicGroup": group}


@router.get("/point")
@limiter.exempt
async def point_query(
    lat: float, lon: float, depth: str = "0-30", auth: AuthContext = _REQUIRE_AUTH
):
    depth_from, depth_to = map(int, depth.split("-"))
    geometry = {"type": "Point", "coordinates": [lon, lat]}
    async with OrionClient(auth.tenant_id) as orion:
        entities = await orion.query_entities(type="AgriSoilExtended", geometry=geometry)
        if not entities:
            raise HTTPException(status_code=404, detail="No soil data at this point")
        horizons = horizons_of(entities[0])
        filtered = [
            h
            for h in horizons
            if h["depthFrom"] >= depth_from and h["depthTo"] <= depth_to
        ]
        return {
            "horizons": filtered,
            "source": entities[0].get("dataSource", {}).get("value"),
        }


@router.get("/penetrometer/{parcel_id}")
@limiter.exempt
async def penetrometer_readings(
    parcel_id: str,
    auth: AuthContext = _REQUIRE_AUTH,
):
    """Soil samples (both types) with penetrationResistance for a parcel, in MPa."""
    async with OrionClient(auth.tenant_id) as orion:
        entities = await orion.query_entities(
            type=SOIL_SAMPLE_TYPES,
            q=parcel_ref_query(parcel_id),
        )

    points = []
    for e in entities:
        horizons = horizons_of(e)
        if not horizons:
            continue
        # Penetrometer readings use a single depth interval per sampling point.
        # Use the first horizon; higher-depth readings require a separate point.
        h = horizons[0]
        pr = h.get("penetrationResistance")
        if pr is None or not isinstance(pr, (int, float)):
            continue

        loc = e.get("location", {}).get("value", {})
        coords = loc.get("coordinates", [])
        if len(coords) < 2:
            continue
        lon, lat = coords[0], coords[1]

        date_str = sampling_day(e)

        points.append({
            "id": e.get("id"),
            "lat": lat,
            "lon": lon,
            "depthFrom": h.get("depthFrom"),
            "depthTo": h.get("depthTo"),
            "resistance": pr,
            "date": date_str,
        })

    return {"points": points}


_NON_LAB_KEYS = frozenset({"depthFrom", "depthTo", "penetrationResistance"})


def _value(entity: dict, key: str):
    raw = entity.get(key)
    return raw.get("value") if isinstance(raw, dict) else raw


def _linked_parcel(entity: dict) -> str | None:
    # Orion may compact hasAgriParcel back as refAgriParcel (same IRI in the context).
    rel = entity.get("hasAgriParcel") or entity.get("refAgriParcel")
    return rel.get("object") if isinstance(rel, dict) else rel


def _lab_entry(entity: dict, linked_by: str) -> dict | None:
    horizons = [
        {k: v for k, v in h.items() if v is not None} for h in horizons_of(entity)
    ]
    if not any(k not in _NON_LAB_KEYS for h in horizons for k in h):
        return None
    loc = _value(entity, "location") or {}
    coords = loc.get("coordinates") if isinstance(loc, dict) else None
    location = (
        {"lat": coords[1], "lon": coords[0]}
        if isinstance(coords, list) and len(coords) >= 2 else None
    )
    entry = {
        "id": entity.get("id"),
        "samplingDate": _value(entity, "samplingDate"),
        "laboratoryReference": _value(entity, "laboratoryReference"),
        "operator": _value(entity, "operator"),
        "location": location,
        "linkedBy": linked_by,
        "dataSource": "lab_analysis",
        "horizons": horizons,
    }
    zone = management_zone(entity)
    if zone:
        entry["hasAgriManagementZone"] = zone
    return entry


@router.get("/parcel/{parcel_id}/lab-analyses")
@limiter.exempt
async def parcel_lab_analyses(parcel_id: str, auth: AuthContext = _REQUIRE_AUTH):
    """Laboratory analyses of a parcel: points linked by hasAgriParcel plus legacy points
    that lie inside the parcel geometry. Newest first; penetrometer-only points excluded."""
    parcel_urn = (
        parcel_id if parcel_id.startswith("urn:") else f"urn:ngsi-ld:AgriParcel:{parcel_id}"
    )
    async with OrionClient(auth.tenant_id) as orion:
        linked = await orion.query_entities(
            type=SOIL_SAMPLE_TYPES, q=parcel_ref_query(parcel_urn),
        )
        parcel = await orion.get_entity(parcel_urn)
        geometry = _value(parcel, "location") if parcel else None
        by_geometry: list[dict] = []
        if isinstance(geometry, dict) and geometry.get("coordinates"):
            try:
                by_geometry = await orion.query_entities(
                    type=SOIL_SAMPLE_TYPES, geometry=geometry,
                )
            except httpx.HTTPError as exc:
                # Legacy points are a fallback: keep the linked analyses on a geo-query failure.
                logger.warning(
                    "lab-analyses geo-query failed tenant=%s parcel=%s: %s",
                    auth.tenant_id, parcel_urn, exc,
                )
    if parcel is None and not linked:
        raise HTTPException(status_code=404, detail="Parcel not found")

    entries: dict[str, dict] = {}
    seen: set[str] = set()
    samples: dict[str, list[dict]] = {"hasAgriParcel": [], "geometry": []}
    for entity, how in [(e, "hasAgriParcel") for e in linked] + \
                       [(e, "geometry") for e in by_geometry]:
        if entity.get("id") in seen:
            continue
        seen.add(entity.get("id"))
        linked_to = _linked_parcel(entity)
        if how == "geometry" and linked_to and linked_to != parcel_urn:
            continue  # inside the polygon but declared for another parcel
        if is_agri_soil_sample(entity):
            # One entity per depth, regrouped below. Penetrometer-only depths are not lab
            # analyses and must not join a lab core (FaST would lose its topsoil values).
            if any(k not in _NON_LAB_KEYS for h in horizons_of(entity) for k in h):
                samples[how].append(entity)
            continue
        entry = _lab_entry(entity, how)
        if entry:
            entries[entry["id"]] = entry
    for how, group in samples.items():
        for entry in to_analysis(group, linked_by=how):
            if any(k not in _NON_LAB_KEYS for h in entry["horizons"] for k in h):
                entries[entry["id"]] = entry
    analyses = sorted(entries.values(), key=lambda a: a["samplingDate"] or "", reverse=True)
    return {"parcelId": parcel_urn, "analyses": analyses}


@router.get("/tenant/quota")
@limiter.exempt
async def tenant_quota(auth: AuthContext = _REQUIRE_AUTH):
    """Calculate evaluated hectares from AgriSoil entities in Orion-LD."""
    import pyproj
    from shapely.geometry import shape
    from shapely.ops import transform

    async with OrionClient(auth.tenant_id) as orion:
        entities = await orion.query_entities(type="AgriSoilExtended")

    total_area_m2 = 0.0
    for entity in entities:
        geometry = entity.get("location", {}).get("value")
        if not geometry:
            continue
        try:
            geom = shape(geometry)
            # Transform to area-preserving projection for accurate calculation
            geom_proj = transform(
                pyproj.Transformer.from_crs("EPSG:4326", "EPSG:3857", always_xy=True).transform,
                geom,
            )
            total_area_m2 += geom_proj.area
        except Exception:  # noqa: BLE001, S112 — skip geometry that cannot be projected
            continue

    evaluated_ha = round(total_area_m2 / 10_000, 2)

    return {
        "tenantId": auth.tenant_id,
        "evaluatedHectares": evaluated_ha,
        "contractedHectares": SOIL_DEFAULT_CONTRACTED_HA,
        # NOTE: This is a bridge until integrated with admin_platform.tenant_limits + tier_quotas.py
        "soilEntities": len(entities),
    }


# ---------------------------------------------------------------------------
# On-the-fly texture resolution — canonical endpoint for other platform
# services (weather-api, risk-worker, crop-health) to obtain soil texture
# at any point without requiring a pre-existing AgriSoilExtended entity.
# ---------------------------------------------------------------------------

_DEFAULT_DEPTH = "0-5"

# LUCAS-supported depth intervals (the only ones the KNN provider returns)
_LUCAS_DEPTHS = [(0, 5), (5, 15), (15, 30)]


def _split_depth(depth_from: int, depth_to: int) -> list[tuple[int, int]]:
    """Split a requested depth range into LUCAS-compatible sub-intervals."""
    intervals = []
    for ld_from, ld_to in _LUCAS_DEPTHS:
        if ld_to <= depth_from:
            continue
        if ld_from >= depth_to:
            break
        intervals.append((max(ld_from, depth_from), min(ld_to, depth_to)))
    return intervals or [(depth_from, depth_to)]


@router.get("/point/texture")
@limiter.exempt
async def point_texture(
    lat: float = Query(..., ge=-90, le=90),
    lon: float = Query(..., ge=-180, le=180),
    depth: str = Query(_DEFAULT_DEPTH, pattern=r"^\d+-\d+$"),
    auth: AuthContext = _REQUIRE_AUTH,
):
    """Resolve soil texture on-the-fly for any geographic point.

    Triggers the full provider chain (LUCAS → SoilGrids → ESDB → …) but does
    NOT persist the result to Orion-LD.  This is a read-only query — use
    POST /parcel/{id}/ingest when you need the result stored as AgriSoilExtended.

    Returns sand, clay, silt, organicCarbon (all %), plus Saxton-Rawls (2006)
    derived properties: fieldCapacity, wiltingPoint, saturatedHydraulicConductivity,
    hydrologicGroup (SCS), and usdaTextureClass.

    This is the canonical endpoint for any platform service that needs soil
    texture data at a specific point (e.g. weather-api agro-status, risk-worker
    workability models, crop-health water balance).
    """
    depth_from, depth_to = map(int, depth.split("-"))
    geometry = {"type": "Point", "coordinates": [lon, lat]}
    sub_intervals = _split_depth(depth_from, depth_to)
    depth_intervals = [
        DepthInterval(depth_from=df, depth_to=dt) for df, dt in sub_intervals
    ]

    if not provider_routes._registry:
        raise HTTPException(
            status_code=503,
            detail="Soil provider registry not initialized",
        )

    # Try each provider in priority order until one returns actual texture data.
    # A provider may return non-empty horizons with sand/clay/silt all None
    # (e.g. LUCAS 2018 topsoil which lacks texture columns). Keep trying
    # lower-priority providers until we get real sand/clay/silt values.
    providers = provider_routes._registry.get_all()
    result = None
    for provider in providers:
        if not provider.covers(geometry):
            continue
        try:
            result = await provider.fetch(geometry, [], depth_intervals)
            if result and result.horizons:
                # Only accept if the provider returned actual texture values
                h = result.horizons[0]
                if h.sand is not None or h.clay is not None or h.silt is not None:
                    break
        except Exception:  # noqa: BLE001, S112 — fallback to next provider on any error
            continue

    if not result or not result.horizons:
        raise HTTPException(
            status_code=404,
            detail="No soil data available at this location from any provider",
        )

    # Use top horizon for texture properties (most relevant for agriculture)
    h = result.horizons[0]
    sand = h.sand or 0.0
    clay = h.clay or 0.0
    silt = h.silt or max(0.0, 100.0 - sand - clay)
    oc = h.organic_carbon or 0.5

    # USDA texture class
    tc = usda_texture_class(sand, silt, clay)

    # Saxton-Rawls 2006 pedotransfer
    ptf = saxton_rawls_2006(sand, clay, oc)

    # SCS hydrologic group
    hg = scs_hydrologic_group(ptf["ksat"])

    # License boundary (mirrors workers/ingest.py::_emit_raw): when the winning
    # provider is non-redistributable (e.g. JRC LUCAS texture raster), the RAW
    # fractions are withheld even though they were used for the pedotransfer.
    # Derived products (usdaTextureClass, Saxton-Rawls hydraulics, SCS group)
    # are new works under the license and remain served.
    redistributable = getattr(result, "redistributable", True)

    return {
        "point": {"lat": lat, "lon": lon},
        "depth": {"from": depth_from, "to": depth_to},
        "texture": {
            "sand": sand if redistributable else None,
            "clay": clay if redistributable else None,
            "silt": silt if redistributable else None,
            "organicCarbon": oc if redistributable else None,
            "usdaTextureClass": tc,
        },
        "hydraulic": {
            "fieldCapacity": ptf["field_capacity"],
            "wiltingPoint": ptf["wilting_point"],
            "saturatedHydraulicConductivity": ptf["ksat"],
            "hydrologicGroup": hg,
        },
        "source": {
            "provider": result.provider,
            "attribution": result.attribution,
            "license": result.license,
            "uncertainty": result.uncertainty,
        },
    }


@router.get("/parcel/{parcel_id}/compaction-susceptibility")
@limiter.exempt
async def parcel_compaction_susceptibility(
    parcel_id: str, auth: AuthContext = _REQUIRE_AUTH
):
    """Return compaction susceptibility for a parcel from its AgriSoil entity.

    Returns per-horizon susceptibility scores + overall aggregation.
    Cross-module endpoint for crop-health and other consumers.
    """
    async with OrionClient(auth.tenant_id) as orion:
        entity = await _first_agri_soil(orion, parcel_id)
        horizons = horizons_of(entity)

        # Extract per-horizon susceptibility
        by_horizon = []
        for h in horizons:
            cs = h.get("compactionSusceptibility")
            if cs:
                by_horizon.append({
                    "depthFrom": h.get("depthFrom"),
                    "depthTo": h.get("depthTo"),
                    "score": cs.get("score"),
                    "class": cs.get("class"),
                    "texturalScore": cs.get("texturalScore"),
                    "modifiersApplied": as_list(cs.get("modifiersApplied")),
                    "indicativeElevatedBd": cs.get("indicativeElevatedBd", False),
                })

        # Top-level aggregation from entity property
        overall = entity.get("compactionSusceptibility", {}).get("value", {})

        return {
            "parcelId": parcel_id,
            "overall": {
                "score": overall.get("overallScore"),
                "class": overall.get("overallClass"),
                "worstHorizonScore": overall.get("worstHorizonScore"),
                "worstHorizonClass": overall.get("worstHorizonClass"),
            },
            "byHorizon": by_horizon,
        }
