"""T4.5 part 2 (review g4 engine W2): the GeofenceProcessor Flink app is removed, so the pipeline configuration
script must not try to map, configure or start it."""
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[1] / "complete_integration.py"


def test_complete_integration_names_no_geofence_processor():
    text = SCRIPT.read_text(encoding="utf-8").lower()
    assert "geofence-processor" not in text
    assert "geofenceprocessor" not in text
