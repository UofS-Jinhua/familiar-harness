"""Real manuscripts and CLI calls for the model-free prose measurements."""

import json
import math
from pathlib import Path

import pytest
import yaml

from familiar.cli.main import main
from familiar.prose import ProseError, analyze_chapter, analyze_work, dice, word_count


def write(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


@pytest.fixture
def work(tmp_path):
    root = tmp_path / "book"
    write(root / "outline.md", "每章约 100 字。\n\n## 第 1 章\n目标 20 字。\n## 第2章\n目标 40 字。\n"
          "## Chapter 3\nTarget: 10 words.\n## 4、远行\n目标 80 字。\n")
    write(root / "characters.md", "# 人物\n## 林舟\n- **阿青**：船工\n* 老周: 店主\n")
    texts = [("# 起航\n\n雨水沿着旧窗慢慢落下。他深吸一口气。\n他没说话。他没说话。他没说话。他没说话。\n"
             "窗下已经没有人了。窗下已经没有人了。窗下已经没有人了。\n（待续）\n"),
             "# 码头\n雨水沿着旧窗慢慢落下。林舟走到河边。\n",
             "# The river\nRain fell. A TESTAMENT TO the past. She said nothing.\n",
             "# 归来\n雨水沿着旧窗慢慢落下。夜色里灯火晃动。\n"]
    for n, text in enumerate(texts, 1):
        write(root / f"{n:02}-chapter.md", text)
    write(root / "summary.md", "不是正文。")
    write(root / "style.md", "不是正文。")
    return root


@pytest.mark.parametrize(("text", "expected"), [
    ("中文 English 2026，ABC123！", 5), ("hello, world! 123 4.5", 5),
    ("中A文B12", 4), ("一二\n三！", 3), ("école café", 2), ("，。 -_", 0),
    ("漢字かな한국", 6), ("𠀀 test", 2), ("・゠，。", 0),
])
def test_word_count(text, expected):
    assert word_count(text) == expected


def test_work_layout_targets_and_weighted_totals(work):
    found = analyze_work(work)
    chapters = found["chapters"]
    assert [c["number"] for c in chapters] == [1, 2, 3, 4]
    assert [c["target"] for c in chapters] == [20, 40, 10, 80]
    assert chapters[0]["deviation_pct"] == pytest.approx((chapters[0]["words"] - 20) / 20 * 100)
    total = found["summary"]
    assert total["words"] == sum(c["words"] for c in chapters)
    assert total["stock_per_1000"] == pytest.approx(total["stock_hits"] / total["words"] * 1000)


def test_target_fallback_and_absence(tmp_path):
    chapter = write(tmp_path / "7-chapter.md", "# title\n一二三四五。")
    write(tmp_path / "outline.md", "设定\n每章建议 10 words。\n7. 标题\n没有单章目标。\n")
    [found] = analyze_work(chapter)["chapters"]
    assert (found["target"], found["deviation_pct"]) == (10, -50)
    (tmp_path / "outline.md").unlink()
    assert analyze_work(chapter)["chapters"][0]["deviation_pct"] is None


def test_target_subheadings_and_number_only_marker(tmp_path):
    write(tmp_path / "1.md", "正文。")
    write(tmp_path / "2.md", "正文。")
    write(tmp_path / "3.md", "正文。")
    write(tmp_path / "outline.md", "## 第1章\n### 目标\n20字。\n## 附录\n999字。\n2.\n30 words。\n3、2026年的船，40字。")
    assert [ch["target"] for ch in analyze_work(tmp_path)["chapters"]] == [20, 30, 40]


def test_stock_ids_file_line_and_complete_sentence(work):
    first, _, english, _ = analyze_work(work)["chapters"]
    assert first["stock_hits"] == [{"id": "deep-breath", "line": 3, "sentence": "他深吸一口气。"}]
    assert first["stock_per_1000"] == pytest.approx(1000 / first["words"])
    assert english["stock_hits"] == [{"id": "testament", "line": 2, "sentence": "A TESTAMENT TO the past."}]
    assert "title" not in first["first_sentence"]


def test_default_lint_covers_examples_removed_from_craft(tmp_path):
    examples = ("嘴角勾起一抹弧度", "眼中闪过一丝", "心中五味杂陈", "不禁", "仿佛时间静止了",
                "空气仿佛凝固", "a testament to", "little did they know", "a chill ran down their spine")
    path = write(tmp_path / "1.md", "。\n".join(examples) + "。")
    assert {hit["sentence"].removesuffix("。") for hit in analyze_chapter(path, [])["stock_hits"]} == set(examples)
    write(path, "他没说话。她没说话。没再问。She said nothing。" * 4)
    limits = analyze_chapter(path, [])["phrase_limits"]
    assert {item["phrase"] for item in limits if item["exceeded"]} == {"他没说话", "她没说话", "没再问", "said nothing"}


@pytest.mark.parametrize("prefix", ["", "\n"])
def test_body_anchored_regex_and_original_line_numbers(tmp_path, prefix):
    path = write(tmp_path / "1.md", prefix + "# 标题\n河水流过旧码头。他推开门。\n")
    write(tmp_path / ".familiar/prose-lint.yaml", "patterns: [{id: opening, re: '^河水.*门'}]\n")
    assert analyze_chapter(path, [])["stock_hits"] == [
        {"id": "opening", "line": 2 + prefix.count("\n"), "sentence": "河水流过旧码头。他推开门。"}]


def test_duplicate_limits_and_unlisted_short_sentences(work):
    first = analyze_work(work)["chapters"][0]
    assert first["duplicate_sentences"] == [
        {"sentence": "窗下已经没有人了。", "count": 3, "lines": [5, 5, 5]}]
    [limit] = [p for p in first["phrase_limits"] if p["phrase"] == "他没说话"]
    assert (limit["count"], limit["limit"], limit["exceeded"]) == (4, 3, True)
    assert [hit["line"] for hit in limit["hits"]] == [4] * 4
    assert first["short_sentences"] == first["duplicate_sentences"]


def test_unlisted_short_sentence_containing_a_limited_phrase(tmp_path):
    path = write(tmp_path / "1.md", "他没说话，只望着门。" * 3)
    [short] = analyze_chapter(path, [])["short_sentences"]
    assert short == {"sentence": "他没说话，只望着门。", "count": 3, "lines": [1, 1, 1]}


def test_cross_chapter_longest_names_whitelist_and_two_chapters(tmp_path):
    write(tmp_path / "characters.md", "# 人物\n## 林舟\n- **阿青**：船工\n* 老周: 店主\n"
          "+ 123456789: too long\n")
    write(tmp_path / ".familiar/prose-lint.yaml", "whitelist: [白名单]\n")
    common = "旧窗外雨水慢慢落下。林舟点亮灯笼。阿青推开木门。老周收起钥匙。白名单长句子。"
    for n in range(1, 5):
        write(tmp_path / f"{n}.md", f"# 标题\n{common if n <= 3 else '没有相同的话。'}\n"
              + ("只在两章出现的话语。" if n <= 2 else ""))
    found = analyze_work(tmp_path)
    fragments = found["cross_chapter"]
    assert [f["fragment"] for f in fragments] == ["旧窗外雨水慢慢落下"]
    assert fragments[0]["chapters"] == [1, 2, 3]
    assert fragments[0]["chapter_count"] == 3
    assert [(hit["chapter"], hit["line"]) for hit in fragments[0]["hits"]] == [(1, 2), (2, 2), (3, 2)]
    single = analyze_chapter(tmp_path / "3.md", [tmp_path / "1.md", tmp_path / "2.md"])
    assert single["cross_chapter"] == fragments
    assert single["number"] == 3


def test_english_cross_fragments_word_windows_and_punctuation(tmp_path):
    for n in range(1, 4):
        write(tmp_path / f"{n}.md", '# Heading\n"The old boat drifted downstream", stop here.\n')
    cross = analyze_work(tmp_path)["cross_chapter"]
    assert [(f["fragment"], f["words"]) for f in cross] == [("The old boat drifted downstream", 5)]


def test_english_containment_measures_length_in_words(tmp_path):
    for n in range(1, 4):
        write(tmp_path / f"{n}.md", "ear is red. bear is red.")
    cross = analyze_work(tmp_path)["cross_chapter"]
    assert {f["fragment"] for f in cross} == {"ear is red", "bear is red"}


def test_opening_ending_dice_and_means(tmp_path):
    write(tmp_path / "1.md", '# First\n“甲乙丙。”\n「春风又起。」')
    write(tmp_path / "2.md", '# Second\n“甲乙丁！”\n「春风又来？」')
    found = analyze_work(tmp_path)
    edges = found["openings_endings"]
    assert (edges[0]["first"], edges[0]["last"]) == ("甲乙丙", "春风又起")
    assert edges[0]["opening_similarity"] is None
    assert edges[1]["opening_similarity"] == 0.5  # {甲乙,乙丙} / {甲乙,乙丁}
    assert edges[1]["ending_similarity"] == pytest.approx(2 / 3)
    assert found["summary"]["opening_similarity"] == 0.5
    assert found["summary"]["ending_similarity"] == pytest.approx(2 / 3)
    assert dice("a", "b") == 0


def test_openings_remove_quotes_inside_the_sentence(tmp_path):
    path = write(tmp_path / "story.md", '她喊：“快走！”\nHe said "go".')
    ch = analyze_chapter(path, [])
    assert ch["first_sentence"] == "她喊：快走"
    assert ch["last_sentence"] == "He said go"


def test_rhythm_manual_numbers_and_character_names(tmp_path):
    write(tmp_path / "characters.md", "## 小舟\n")
    path = write(tmp_path / "1.md", '# Title\n“他来。”\n他慢慢走来。\n他去。\n小舟来。\n小舟走。\n')
    ch = analyze_chapter(path, [])
    assert ch["sentence_lengths"] == [2, 5, 2, 3, 3]
    assert ch["sentence_length_cv"] == pytest.approx(math.sqrt(6 / 5) / 3)
    assert ch["dialogue_ratio"] == pytest.approx(2 / 15)
    assert ch["longest_same_start"] == 3


def test_dialogue_all_quote_styles_and_english_pronoun_boundaries(tmp_path):
    path = write(tmp_path / "story.md", '“一二”「三四」"five\nsix"。\nHe came. He left. Hero returned. They waited.\n')
    ch = analyze_chapter(path, [])
    assert ch["dialogue_ratio"] == pytest.approx(6 / ch["words"])
    assert ch["longest_same_start"] == 2


def test_placeholder_regex_and_list_lines(work):
    path = write(work / "5.md", "# 标题\n（此处省略一段）\n……（略）\n（待续）\n[...] TODO 待补\n"
                 "- 走出去\n* 关上门\n1. 归来\n")
    hits = analyze_chapter(path, [])["placeholders"]
    assert [h["line"] for h in hits] == [2, 3, 4, 5, 5, 5, 6, 7, 8]
    assert hits[0]["text"] == "（此处省略一段）"
    assert [h["pattern"] for h in hits[-3:]] == ["list-item"] * 3


def test_nearest_project_lint_append_override_remove(tmp_path):
    write(tmp_path / ".familiar/prose-lint.yaml", "patterns: [{id: outer, re: 船}]\n")
    root = tmp_path / "nested" / "book"
    override = {"patterns": [{"id": "custom", "re": "船"}], "limits": {"他没说话": 1},
                "remove": ["deep-breath"], "whitelist": ["所有旧灯笼都熄灭了"], "placeholders": ["未写完"]}
    write(root.parent / ".familiar/prose-lint.yaml", yaml.safe_dump(override, allow_unicode=True))
    for n in range(1, 4):
        write(root / f"{n}.md", "# 标题\n他深吸一口气。不禁走上船。他没说话。他没说话。所有旧灯笼都熄灭了。未写完。")
    found = analyze_work(root)
    first = found["chapters"][0]
    assert {h["id"] for h in first["stock_hits"]} == {"custom", "cannot-help"}
    assert next(p for p in first["phrase_limits"] if p["phrase"] == "他没说话")["exceeded"]
    assert len(first["phrase_limits"]) == 4
    assert first["placeholders"][0]["text"].endswith("未写完。")
    assert not any("所有旧灯笼都熄灭了" in f["fragment"] for f in found["cross_chapter"])


@pytest.mark.parametrize(("text", "item"), [
    ("patterns: [{id: broken, re: '['}]", "patterns[1] (broken)"),
    ("unexpected: []", "unknown keys: unexpected"), ("patterns: wrong", "patterns"),
    ("patterns: [{id: a, re: x, typo: y}]", "patterns[1]"),
    ("limits: {phrase: -1}", "limits"), ("whitelist: [12]", "whitelist[1]"),
    ("placeholders: ['[']", "placeholders[1]"), ("remove: [null]", "remove[1]"),
    ("patterns: [", "YAML"), ("[]", "mapping"),
    ("patterns: [{id: a, re: x}, {id: a, re: y}]", "duplicate id"),
])
def test_invalid_lint_reports_file_and_item(tmp_path, capsys, text, item):
    write(tmp_path / "1.md", "正文。")
    lint = write(tmp_path / ".familiar/prose-lint.yaml", text)
    with pytest.raises(ProseError) as error:
        analyze_work(tmp_path)
    assert str(lint) in str(error.value) and item in str(error.value)
    assert main(["prose", str(tmp_path)]) == 1
    assert item in capsys.readouterr().out


def test_single_file_empty_body_and_missing_chapters(tmp_path, capsys):
    path = write(tmp_path / "story.md", "# 标题\n")
    found = analyze_work(path)
    assert len(found["chapters"]) == 1
    assert found["chapters"][0]["words"] == 0
    assert found["cross_chapter"] == []
    assert found["summary"]["opening_similarity"] is None
    assert main(["prose", str(tmp_path)]) == 1
    assert "no numbered Markdown chapter files" in capsys.readouterr().out


def test_cli_json_is_complete_and_text_tables(work, capsys):
    assert main(["prose", str(work), "--json"]) == 0
    found = json.loads(capsys.readouterr().out)
    assert set(found) == {"path", "chapters", "summary", "cross_chapter", "openings_endings", "notice"}
    assert found["chapters"][0]["stock_hits"][0]["line"] == 3
    assert main(["prose", str(work)]) == 0
    text = capsys.readouterr().out
    assert "Prose chapters" in text and "Openings and endings" in text and "Cross-chapter repeats" in text
    assert "mechanically detectable problems" in text


def test_cli_details_limited_json_unlimited(tmp_path, capsys):
    path = write(tmp_path / "story.md", "# 标题\n" + "他深吸一口气。\n" * 15)
    assert main(["prose", str(path), "--json"]) == 0
    found = json.loads(capsys.readouterr().out)
    assert len(found["chapters"][0]["stock_hits"]) == 15
    assert len(found["chapters"][0]["duplicate_sentences"][0]["lines"]) == 15
    assert main(["prose", str(path)]) == 0
    assert capsys.readouterr().out.count("stock: deep-breath") == 10


def test_blind_files_key_and_reveal(tmp_path, capsys):
    a = write(tmp_path / "a.md", "# A title\n\n甲版正文。\n")
    b = write(tmp_path / "b.md", "# B title\n乙版正文。\n")
    out = tmp_path / "reading"
    assert main(["prose", "--blind", str(a), str(b), "--out", str(out)]) == 0
    capsys.readouterr()
    key = json.loads((out / "key.json").read_text(encoding="utf-8"))
    assert set(key) == {"1"}
    assert {v["source"] for v in key["1"].values()} == {"A", "B"}
    for label, entry in key["1"].items():
        body = (out / "1" / f"{label}.md").read_text(encoding="utf-8")
        assert body == ("甲版正文。\n" if entry["source"] == "A" else "乙版正文。\n")
        assert entry["path"] == str(a if entry["source"] == "A" else b)
    assert main(["prose", "--reveal", str(out)]) == 0
    text = capsys.readouterr().out
    assert "X = " in text and "Y = " in text
    before = {p: p.read_bytes() for p in out.rglob("*") if p.is_file()}
    assert main(["prose", "--blind", str(a), str(b), "--out", str(out)]) == 1
    assert "empty folder" in capsys.readouterr().out
    assert all(p.read_bytes() == content for p, content in before.items())


def test_blind_folders_selected_chapters_and_empty_out(tmp_path):
    for book in ("a", "b"):
        for number in (3, 9, 10):
            write(tmp_path / book / f"{number}-title.md", f"# {book}\n{book} {number} 正文。")
    out = tmp_path / "out"
    out.mkdir()
    assert main(["prose", "--blind", str(tmp_path / "a"), str(tmp_path / "b"),
                 "--chapters", "3,9", "--out", str(out)]) == 0
    assert set(json.loads((out / "key.json").read_text(encoding="utf-8"))) == {"3", "9"}
    assert not (out / "10").exists()


@pytest.mark.parametrize("args", [[], ["--out", "out"], ["--blind", "a", "b"],
                                 ["--blind", "a", "b", "--chapters", "3,no", "--out", "out"],
                                 ["--reveal", "out", "--json"]])
def test_cli_invalid_options_return_one(args, capsys):
    assert main(["prose", *args]) == 1
    assert capsys.readouterr().out


def test_blind_missing_chapter_and_reveal_without_key(tmp_path, capsys):
    for name in ("a", "b"):
        write(tmp_path / name / "1.md", "# Title\n正文。")
    out = tmp_path / "out"
    assert main(["prose", "--blind", str(tmp_path / "a"), str(tmp_path / "b"),
                 "--chapters", "1,3", "--out", str(out)]) == 1
    assert "missing in A or B: 3" in capsys.readouterr().out
    assert not out.exists()
    out.mkdir()
    assert main(["prose", "--reveal", str(out)]) == 1
    assert "no key.json" in capsys.readouterr().out


def test_a_repeat_longer_than_the_window_is_one_entry(tmp_path):
    long = "她把那只缺了口的白瓷碗放回橱柜最上层再也没有拿下来过"
    for n in range(1, 4):
        write(tmp_path / f"{n}.md", f"# 第{n}章\n第{n}天早上。{long}。\n")
    [entry] = analyze_work(tmp_path)["cross_chapter"]
    assert (entry["fragment"], entry["words"], entry["chapters"]) == (long, len(long), [1, 2, 3])
    assert [hit["sentence"] for hit in entry["hits"]] == [long + "。"] * 3
