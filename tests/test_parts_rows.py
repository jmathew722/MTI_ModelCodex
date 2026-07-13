from __future__ import annotations

from server.routes.parts import _table_rows


def test_feature_rows_expose_nested_candidates_and_linked_source_region() -> None:
    extraction = {
        "features": [
            {
                "feature_id": "B1",
                "feature_type": "boss",
                "source_view_ids": [],
                "dimension_ids": ["D1"],
                "size": {
                    "width": {
                        "value": 2.0,
                        "possible_values": [2.5],
                        "units": "in",
                        "candidate_evidence": [{"value": 2.25}],
                    }
                },
            }
        ],
        "dimensions": [
            {
                "dimension_id": "D1",
                "kind": "linear",
                "value": 2.0,
                "possible_values": [2.5],
                "units": "in",
                "source_view_id": "front",
                "region": {"x_min": 0.1, "y_min": 0.2, "x_max": 0.3, "y_max": 0.4},
            }
        ],
    }

    rows = _table_rows(extraction, {}, [])
    feature = rows[0]

    assert feature["source_view_ids"] == ["front"]
    assert feature["region"] == extraction["dimensions"][0]["region"]
    assert feature["candidates"] == [
        {"field": "size.width", "values": [2.0, 2.5, 2.25], "units": "in"}
    ]
