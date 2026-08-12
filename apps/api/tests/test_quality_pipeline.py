from __future__ import annotations

import json
import uuid
from pathlib import Path

import pytest

from amodeling.database import db, now
from amodeling.schemas import WorkflowCreate
from amodeling.services.deterministic import preprocess_latex
from amodeling.services.editor_ai import apply_editor_proposal, content_hash, undo_editor_change
from amodeling.services.workflow_engine import WorkflowControl, engine


def _workflow(title: str = "quality") -> dict:
    return engine.create(
        WorkflowCreate(
            template="comp_cumcm",
            title=title,
            params={"skip_improvement_loop": True, "validation_mode": "fast"},
            enable_checkpoints=True,
        )
    )


def test_latex_preprocessor_repairs_wide_long_graphics_and_tikz(tmp_path: Path):
    paper = tmp_path / "paper"
    paper.mkdir()
    wide = " & ".join(str(index) for index in range(11)) + r" \\"
    long_rows = "\n".join(f"{index} & x & y \\\\" for index in range(21))
    source = paper / "main.tex"
    source.write_text(
        "\n".join(
            [
                r"\documentclass{article}",
                r"\begin{document}",
                r"\includegraphics[width=1.4\textwidth]{missing.png}",
                r"\begin{table}\begin{tabular}{lllllllllll}" + wide + r"\end{tabular}\end{table}",
                r"\begin{tabular}{lll}" + long_rows + r"\end{tabular}",
                r"\begin{tikzpicture}[node distance=2cm]\node (a) {A};\node[below=of a] {B};\end{tikzpicture}",
                r"\end{document}",
            ]
        ),
        encoding="utf-8",
    )

    stats = preprocess_latex(tmp_path)
    repaired = source.read_text(encoding="utf-8")

    assert stats["graphics"] == 1
    assert stats["wide_tables"] == 1
    assert stats["long_tables"] == 1
    assert stats["tikz"] == 1
    assert r"width=\linewidth" in repaired
    # width-only figures no longer get a hard forced height box (that shrank wide
    # flow diagrams); aspect ratio + soft max-height guard cover overflow instead.
    opts = repaired.split("includegraphics", 1)[1].split("]", 1)[0]
    assert ",height=" not in opts and not opts.strip("[").startswith("height=")
    assert r"keepaspectratio" in repaired
    assert r"max totalheight=0.9\textheight" in repaired
    assert r"\begin{longtable}{lll}" in repaired
    assert r"\begin{adjustbox}{max width=\linewidth,center}" in repaired
    assert r"\usetikzlibrary{positioning}" in repaired

    second = preprocess_latex(tmp_path)
    assert {key: second[key] for key in ("graphics", "tikz", "wide_tables", "long_tables", "wide_long_tables")} == {
        "graphics": 0,
        "tikz": 0,
        "wide_tables": 0,
        "long_tables": 0,
        "wide_long_tables": 0,
    }
    assert second["fonts"]["chinese_body"]["source"] in {"system", "bundled_noto_fallback"}


def test_latex_preprocessor_escapes_plaintext_doi_underscores(tmp_path: Path):
    paper = tmp_path / "paper"
    paper.mkdir()
    source = paper / "main.tex"
    source.write_text(
        "\n".join(
            [
                r"\documentclass{article}",
                r"\begin{document}",
                r"DOI: 10.1007/978-1-4757-3762-2_6.",
                r"\url{https://doi.org/10.1007/978-1-4757-3762-2_6}",
                r"\end{document}",
            ]
        ),
        encoding="utf-8",
    )

    stats = preprocess_latex(tmp_path)
    repaired = source.read_text(encoding="utf-8")

    assert stats["doi_underscores"] == 1
    assert r"DOI: 10.1007/978-1-4757-3762-2\_6." in repaired
    assert r"\url{https://doi.org/10.1007/978-1-4757-3762-2_6}" in repaired


def test_latex_preprocessor_makes_long_literal_paths_breakable(tmp_path: Path):
    paper = tmp_path / "paper"
    paper.mkdir()
    source = paper / "main.tex"
    source.write_text(
        "\n".join(
            [
                r"\documentclass{article}",
                r"\begin{document}",
                r"来源为 \texttt{figures/all_results.json:/models/main/cost_coefficients_yuan_per_km}。",
                r"保留 \texttt{short_identifier}。",
                r"\end{document}",
            ]
        ),
        encoding="utf-8",
    )

    stats = preprocess_latex(tmp_path)
    repaired = source.read_text(encoding="utf-8")

    assert stats["inline_paths"] == 1
    assert r"\path{figures/all_results.json:/models/main/cost_coefficients_yuan_per_km}" in repaired
    assert r"\texttt{short_identifier}" in repaired
    assert r"\usepackage{xurl}" in repaired


def test_editor_proposal_rejects_stale_content_and_supports_undo():
    workflow = _workflow("editor")
    root = Path(workflow["workspace_dir"])
    target = root / "code" / "main.py"
    original = "value = 1\n"
    target.write_text(original, encoding="utf-8")
    proposal_id = uuid.uuid4().hex
    db.execute(
        """INSERT INTO editor_proposals(id,workflow_id,file_path,mode,instruction,original_hash,
           original_content,proposed_content,explanation,status,created_at)
           VALUES(?,?,?,?,?,?,?,?,?,'pending',?)""",
        (proposal_id, workflow["id"], "code/main.py", "rewrite", "change", content_hash(original), original, "value = 2\n", "changed", now()),
    )

    target.write_text("value = 3\n", encoding="utf-8")
    with pytest.raises(RuntimeError, match="file changed"):
        apply_editor_proposal(workflow["id"], root, proposal_id)

    target.write_text(original, encoding="utf-8")
    apply_editor_proposal(workflow["id"], root, proposal_id)
    assert target.read_text(encoding="utf-8") == "value = 2\n"
    undo_editor_change(workflow["id"], root, "code/main.py")
    assert target.read_text(encoding="utf-8") == original


@pytest.mark.asyncio
async def test_human_checkpoint_uses_600_second_auto_approval(monkeypatch):
    workflow = _workflow("timeout")
    step = db.one("SELECT * FROM workflow_steps WHERE workflow_id=? ORDER BY step_order LIMIT 1", (workflow["id"],))
    assert step
    await engine._create_checkpoint(workflow["id"], step)

    async def immediate_timeout(awaitable, timeout):
        assert timeout == 600
        awaitable.close()
        raise TimeoutError

    monkeypatch.setattr("amodeling.services.workflow_engine.asyncio.wait_for", immediate_timeout)
    await engine._wait_checkpoint(workflow["id"], step, WorkflowControl())
    checkpoint = db.one("SELECT * FROM checkpoints WHERE workflow_id=?", (workflow["id"],))
    assert checkpoint and checkpoint["status"] == "resolved"
    response = json.loads(checkpoint["response"])
    assert response["action"] == "approve"
    assert response["data"]["automatic"] is True


@pytest.mark.asyncio
async def test_citation_checkpoint_cannot_be_skipped():
    workflow = _workflow("citation")
    db.execute(
        """INSERT INTO checkpoints(workflow_id,step_name,checkpoint_type,data,status,created_at)
           VALUES(?,?,'citation_verification','{}','pending',?)""",
        (workflow["id"], "comp-compile-zh", now()),
    )
    db.execute(
        """INSERT INTO citation_records(id,workflow_id,citation_key,title,status,created_at)
           VALUES(?,?,?,?,?,?)""",
        (uuid.uuid4().hex, workflow["id"], "missing", "Unverified", "unverified", now()),
    )

    with pytest.raises(RuntimeError, match="Unverified citations"):
        await engine.resolve_checkpoint(workflow["id"], "skip", {})


@pytest.mark.asyncio
async def test_resolved_citation_checkpoint_rechecks_without_feedback_revision():
    workflow = _workflow("citation-recheck")
    compile_step = db.one(
        "SELECT * FROM workflow_steps WHERE workflow_id=? AND skill_name='comp-compile-zh'",
        (workflow["id"],),
    )
    assert compile_step
    db.execute(
        "UPDATE workflow_steps SET status='waiting_checkpoint' WHERE id=?",
        (compile_step["id"],),
    )
    db.execute(
        """INSERT INTO checkpoints(workflow_id,step_name,checkpoint_type,data,status,created_at)
           VALUES(?,?,'citation_verification','{}','pending',?)""",
        (workflow["id"], "comp-compile-zh", now()),
    )
    db.execute(
        """INSERT INTO citation_records(id,workflow_id,citation_key,title,status,created_at)
           VALUES(?,?,?,?,?,?)""",
        (uuid.uuid4().hex, workflow["id"], "confirmed", "Confirmed", "verified", now()),
    )

    await engine.resolve_checkpoint(workflow["id"], "approve", {})

    checkpoint = db.one(
        "SELECT * FROM checkpoints WHERE workflow_id=? ORDER BY id DESC LIMIT 1",
        (workflow["id"],),
    )
    assert checkpoint
    response = json.loads(checkpoint["response"])
    assert response["action"] == "retry"
    assert response["data"]["citation_recheck"] is True
    assert db.one(
        "SELECT COUNT(*) AS count FROM step_revisions WHERE checkpoint_id=?",
        (checkpoint["id"],),
    )["count"] == 0


def test_clean_prose_check_flags_metadata_caption_and_paths_but_not_includes(tmp_path):
    from amodeling.services.quality import _clean_prose_check

    paper = tmp_path / "paper"
    paper.mkdir()
    # legitimate include commands must NOT be flagged; dirty caption + prose path must be
    (paper / "main.tex").write_text(
        "\n".join(
            [
                r"\includegraphics[width=\linewidth]{figures/fig01.pdf}",
                r"\caption{候选方案造价分布}",
                r"\lstinputlisting{code/main.py}",
                r"\caption{总体路线（图件编号：F06；来源：图形清单；可编辑源：figures/html/f.html）}",
                r"本图详见 figures/fig06.pdf 与 http://example.com/x。",
            ]
        ),
        encoding="utf-8",
    )
    findings: list = []
    _clean_prose_check(tmp_path, {"skill_name": "comp-paper-zh"}, findings)
    checks = [f.check for f in findings]
    levels = {f.level for f in findings}
    # dirty caption + prose metadata + prose path all caught
    assert "clean_caption" in checks
    assert "clean_prose" in checks
    # advisory only — never an error (must not hard-block the gate)
    assert levels == {"warning"}
    # the clean caption / legit includes did not create spurious errors
    assert all(f.level == "warning" for f in findings)


def test_clean_prose_check_passes_a_clean_paper(tmp_path):
    from amodeling.services.quality import _clean_prose_check

    paper = tmp_path / "paper"
    paper.mkdir()
    (paper / "main.tex").write_text(
        "\n".join(
            [
                r"\includegraphics[width=\linewidth]{figures/fig01.pdf}",
                r"\caption{候选方案造价分布}",
                r"如图~\ref{fig:candidate}~所示，方案造价随规模上升。",
                r"\lstinputlisting{code/main.py}",
            ]
        ),
        encoding="utf-8",
    )
    findings: list = []
    _clean_prose_check(tmp_path, {"skill_name": "comp-paper-zh"}, findings)
    assert findings == []
