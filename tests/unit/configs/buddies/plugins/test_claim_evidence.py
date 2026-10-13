"""Judge evidence readers normalize legacy and source-aware records."""

from __future__ import annotations

from roundtable.configs.buddies.plugins.claims import evidence_items


def test_legacy_file_evidence_remains_readable() -> None:
    item = evidence_items(
        [
            {
                "file": "src/a.py",
                "start_line": 4,
                "observation": "the old artifact remains readable",
                "role": "verification",
            }
        ]
    )[0]
    assert item.source == "repository"
    assert item.file == "src/a.py"
    assert item.reference == "src/a.py"
    assert item.start_line == 4
    assert item.role == "verification"


def test_source_aware_external_and_execution_evidence_render_safely() -> None:
    items = evidence_items(
        [
            {
                "source": "work_item",
                "reference": "AB#41207",
                "observation": "sets the latency budget",
                "role": "verification",
            },
            {
                "source": "execution",
                "reference": "tests/test_auth.py::test_expired",
                "execution_ref": "call-002",
                "operation": "test",
                "tool": "powershell",
                "status": "succeeded",
                "exit_code": 0,
                "observation": "the existing target passed",
                "role": "verification",
            },
        ]
    )
    assert items[0].source == "work_item"
    assert items[0].reference == "AB#41207"
    assert items[0].file == ""
    assert items[1].source == "execution"
    assert items[1].execution_ref == "call-002"
    assert items[1].operation == "test"
    assert items[1].tool == "powershell"
    assert items[1].exit_code == 0
