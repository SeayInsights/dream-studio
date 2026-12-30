"""fixture_schema_parity (gate fixture-schema-parity): an invented column makes main() return 1.

Rule a-fixture-may-not-invent-a-column. A temporary ``tests`` tree holds a fixture whose
``CREATE TABLE`` gives a real authority table a column a fresh database does not have. The
gate builds the real schema through the migration chain, and ``main()`` is what the push
reads. The planted DDL is a deliberate defect of this test, so it carries the gate's own
sanctioned exemption in THIS file only; the planted file in the temporary tree has none.
"""

from __future__ import annotations

from pathlib import Path

from core.gates import fixture_schema_parity

# fixture-schema-parity: allow business_projects.invented_column -- planted to prove refusal
_PLANTED = 'DDL = "CREATE TABLE business_projects (project_id TEXT, invented_column TEXT)"\n'


def test_a_fixture_giving_business_projects_an_invented_column_makes_main_return_1(
    tmp_path: Path, capsys
):
    planted = tmp_path / "tests" / "unit" / "test_planted_fixture.py"
    planted.parent.mkdir(parents=True)
    planted.write_text(_PLANTED, encoding="utf-8")

    assert fixture_schema_parity.main(["--repo-root", str(tmp_path)]) == 1

    captured = capsys.readouterr()
    assert "invented_column" in captured.out
    assert "business_projects" in captured.out
    assert "FAILED" in captured.err
