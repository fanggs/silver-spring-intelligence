"""Refresh the primary OSM inventory without rebuilding Census or partner data."""
from contextlib import closing
from datetime import datetime, timezone
import math
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory

from .build_database import assign_business_tracts, insert_rows
from .config import DATABASE_PATH
from .fetch_businesses import deduplicate_businesses, fetch_businesses
from .validate_database import validate_database


def refresh(db_path=DATABASE_PATH, *, payload=None):
    """Publish a validated candidate; suspicious losses require manual review.

    A complete response can still omit an area. Reject losses of more than
    20% of existing IDs, even if additions hide the drop in total row count.
    """
    db_path = Path(db_path).resolve()
    with TemporaryDirectory(prefix=".business-refresh-", dir=db_path.parent) as folder:
        candidate = Path(folder) / "inventory.db"
        with closing(sqlite3.connect(db_path)) as source, closing(sqlite3.connect(candidate)) as target:
            source.backup(target)
        with closing(sqlite3.connect(candidate)) as db, db:
            geometry = {geoid: {"geometry_geojson": shape} for geoid, shape in
                        db.execute("SELECT geoid, geometry_geojson FROM tract_data")}
            before = {row[0] for row in db.execute("SELECT business_id FROM businesses")}
            fetched = fetch_businesses(payload)
            if any(not math.isfinite(row[key]) for row in fetched for key in ("latitude", "longitude")):
                raise ValueError("OSM returned invalid coordinates")
            rows = deduplicate_businesses(assign_business_tracts(fetched, geometry))
            after = {row["business_id"] for row in rows}
            if not after or len(after) != len(rows):
                raise ValueError("OSM inventory is empty or has duplicate IDs")
            if before and len(before - after) / len(before) > .2:
                raise ValueError("OSM inventory lost more than 20% of existing IDs; review manually")
            db.execute("DELETE FROM businesses")
            insert_rows(db, "businesses", rows)
            now = datetime.now(timezone.utc).isoformat()
            cursor = db.execute(
                "UPDATE data_sources SET data_vintage=?, retrieved_at=? WHERE dataset_id='osm_businesses'",
                (now[:10], now))
            if cursor.rowcount != 1:
                raise ValueError("Missing OSM business source metadata")
        validate_database(candidate)
        candidate.replace(db_path)
    return {"before": len(before), "after": len(after), "added": len(after - before),
            "removed": len(before - after)}
