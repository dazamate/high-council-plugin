"""Static schema portability checks (strict Claude + Gemini intersection)."""
from __future__ import annotations

import json
from pathlib import Path

FORBIDDEN_KEYWORDS = {"oneOf", "if", "then", "else", "pattern"}
SCHEMAS_DIR = Path(__file__).resolve().parent.parent / "schemas"


def _walk_schema(obj: object, path: str = "$") -> list[str]:
    violations: list[str] = []
    if isinstance(obj, dict):
        for key, value in obj.items():
            if key in FORBIDDEN_KEYWORDS:
                violations.append(f"{path}.{key}")
            violations.extend(_walk_schema(value, f"{path}.{key}"))
    elif isinstance(obj, list):
        for idx, item in enumerate(obj):
            violations.extend(_walk_schema(item, f"{path}[{idx}]"))
    return violations


def test_schemas_forbid_non_portable_keywords() -> None:
    schema_files = sorted(SCHEMAS_DIR.glob("*.schema.json"))
    assert len(schema_files) == 2, f"Expected 2 schema files, found: {schema_files}"
    for schema_path in schema_files:
        data = json.loads(schema_path.read_text(encoding="utf-8"))
        violations = _walk_schema(data)
        assert not violations, f"{schema_path.name} contains forbidden keywords: {violations}"


def test_re_review_schema_prior_finding_verdicts_allows_empty() -> None:
    data = json.loads((SCHEMAS_DIR / "re_review_output.schema.json").read_text(encoding="utf-8"))
    assert "prior_finding_verdicts" in data["required"]
    pfv = data["properties"]["prior_finding_verdicts"]
    assert pfv["type"] == "array"
    assert pfv.get("minItems", 0) == 0


def test_schema_category_enums_match_evidence_valid_categories() -> None:
    from high_council.server.evidence import VALID_CATEGORIES

    assert "contradiction" in VALID_CATEGORIES
    for fname in ("reviewer_output.schema.json", "re_review_output.schema.json"):
        data = json.loads((SCHEMAS_DIR / fname).read_text(encoding="utf-8"))
        cat_enum = set(data["properties"]["findings"]["items"]["properties"]["category"]["enum"])
        assert cat_enum == VALID_CATEGORIES, f"{fname} category enum drift: {cat_enum ^ VALID_CATEGORIES}"
