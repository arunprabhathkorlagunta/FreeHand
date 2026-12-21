"""The published API examples double as offline inputs to the shipping project catalog client."""
from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import patch

from freehand import catalog, project_endpoint, project_mcp, project_service


SPEC = Path(__file__).resolve().parents[1] / "docs" / "project-catalog.openapi.json"


def test_project_api_examples_match_catalog_and_keep_personal_login_out_of_preview():
    spec = json.loads(SPEC.read_text(encoding="utf-8"), object_pairs_hook=project_mcp._unique)
    assert spec["openapi"] == "3.1.0" and spec["security"] == [{"BearerAuth": []}]
    assert set(spec["paths"]) == {"/v1/projects", "/v1/projects/{id}/config"}
    assert spec["components"]["schemas"]["Identifier"]["pattern"] == f"^{project_service.IDENTIFIER}$"
    base = "https://catalog.example.org"
    fixtures = {}
    for path, operations in spec["paths"].items():
        assert set(operations) == {"get"}
        responses = operations["get"]["responses"]
        assert set(responses) == {"200", "401", "404", "503"}
        sample = responses["200"]["content"]["application/json"]["example"]
        fixtures[base + path.format(id=sample.get("id"))] = sample

    with (patch.object(project_endpoint, "URL", base),
          patch.object(project_endpoint, "DEV_ORIGINS", ("https://dev.example.org",)),
          patch.object(catalog, "_fetch", side_effect=fixtures.__getitem__)):
        listing = catalog.projects()
        selection = listing["projects"][0]
        project_id = selection["id"]
        config = fixtures[f"{base}/v1/projects/{project_id}/config"]
        assert config["subject"] == listing["subject"]
        assert catalog._config(project_id)[-1] == config["dev"]["login"]
        review = catalog.preview(project_id)
        assert review["dev_login"] is True
        assert review["name"] == selection["name"]
        assert review["repositories"] == config["repositories"]
        assert review["servers"] == sorted(config["mcpServers"])
        assert review["environment"] == sorted(config["dev"]["env"])
        for key in ("username", "url"):
            assert config["dev"]["login"][key] not in json.dumps(review)
