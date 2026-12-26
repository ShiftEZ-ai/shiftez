from pathlib import Path


SOURCE = Path(__file__).resolve().parents[1] / "apps/web/src/candidate_review.ts"


def test_candidate_review_avoids_a_second_full_candidate_scan_and_hidden_sessions():
    source = SOURCE.read_text(encoding="utf-8")

    assert "page.candidates.every(own)" not in source
    assert source.count("for(const candidate of page.candidates){") == 1
    assert "const pending:{candidate:Row;person:string;why:string|HTMLElement}[]=[];" in source
    assert "for(const previous of pending)rowsWithTime.push" in source
    assert "rowsWithTime.push([person,session(candidate),why]);" in source
    assert "rowsWithoutTime.push([person,why]);" in source
    assert "showTime?rowsWithTime:rowsWithoutTime" in source
