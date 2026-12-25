"""What scripts/screen_words.py counts, and that it only reports. No browser."""
import json

from scripts import screen_words as tool

LONG = "Nothing changes until you propose it and someone approves."


def folder(path, screens):
    path.mkdir()
    rows = [{"screen": name, "viewport": "desktop", "state": "populated", "images": {}, "findings": [], "reason": None, "kind": "form",
             "texts": [{"words": words, "data": data} for words, data in texts]} for name, texts in screens.items()]
    rows.append({"screen": "rules", "viewport": "phone", "state": "populated", "images": {}, "findings": [], "reason": "desktop only"})
    (path / "words-1-of-1.json").write_text(json.dumps({"wanted": list(screens), "captures": rows}))
    return path


def test_words_sentences_repeats_and_paragraphs_are_counted():
    assert tool.count("≥ 11 h · 2–3") == 3
    texts = [(LONG, False), ("Clinic 1", True), ("Clinic 1", True), ("Clinic 1", True), ("Open", False), ("word " * 26, False)]
    row = tool.measure([{"words": words, "data": data} for words, data in texts])
    assert row["numbers"] == (9 + 1 + 26, 6, 2, 1, 1)
    assert row["long"] == ["word " * 26, LONG]


def test_the_screen_with_most_sentence_words_comes_first_and_a_comparison_shows_only_changes(tmp_path, capsys):
    base = folder(tmp_path / "base", {"home": [("Home", False)], "people": [(LONG, False)]})
    head = folder(tmp_path / "head", {"home": [("Home", False)], "people": [("Draft", False)]})
    tool.main(["table", str(base)])
    said = capsys.readouterr().out
    assert said.index("| people |") < said.index("| home |") and f"- 9: {LONG}" in said
    tool.main(["table", str(head), "--base", str(base)])
    said = capsys.readouterr().out
    assert "1 (-8)" in said and "0 (-1)" in said and "| home |" not in said
