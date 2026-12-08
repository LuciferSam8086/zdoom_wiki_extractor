from __future__ import annotations

import io
import json
import os
import re
import threading
import xml.sax.saxutils as sax
from pathlib import Path

import pytest
import rich.live

import extract_wiki as ew


def attr(value: str) -> str:
    return sax.escape(value, {'"': "&quot;"})


def revision_xml(
    rid: int,
    timestamp: str,
    text: str,
    model: str = "wikitext",
    sha1: str | None = None,
) -> str:
    if sha1 is None:
        sha1 = ew.sha1_base36(text)
    return (
        "  <revision>\n"
        f"    <id>{rid}</id>\n"
        f"    <timestamp>{timestamp}</timestamp>\n"
        f"    <model>{model}</model>\n"
        "    <format>text/x-wiki</format>\n"
        f'    <text xml:space="preserve">{sax.escape(text)}</text>\n'
        f"    <sha1>{sha1}</sha1>\n"
        "  </revision>\n"
    )


def page_xml(
    title: str,
    pid: int,
    ns: int = 0,
    redirect: str | None = None,
    revisions: list[str] | None = None,
) -> str:
    redirect_part = f'\n  <redirect title="{attr(redirect)}" />' if redirect else ""
    revisions = revisions or []
    body = "".join(revisions)
    return (
        " <page>\n"
        f"  <title>{sax.escape(title)}</title>\n"
        f"  <ns>{ns}</ns>\n"
        f"  <id>{pid}</id>\n"
        f"{redirect_part}\n"
        f"{body}"
        " </page>\n"
    )


def dump_xml(pages: str) -> str:
    return (
        '<mediawiki xmlns="http://www.mediawiki.org/xml/export-0.11/" '
        'version="0.11">\n'
        f"{pages}"
        "</mediawiki>\n"
    )


def write_dump(tmp_path, pages: str):
    dump = tmp_path / "dump.xml"
    dump.write_bytes(dump_xml(pages).encode("utf-8"))
    return dump


def run(tmp_path, pages: str, front_matter: bool = True):
    dump = write_dump(tmp_path, pages)
    page_list, mismatches = ew.read_dump(dump)
    names, collisions = ew.assign_filenames(page_list)
    exact, ci = ew.build_indexes(page_list, names)
    out = tmp_path / "pages"
    out.mkdir()
    ctx = ew.Context(names, exact, ci, out, front_matter)
    results = [ew.convert_page(page, ctx) for page in page_list]
    return page_list, mismatches, names, collisions, out, results


TS = "2022-01-01T00:00:00Z"
MANIFEST = ".extract-manifest.json"


def extract(tmp_path, capsys, pages: str, *options: str) -> tuple[int, str, Path]:
    dump = tmp_path / "dump.xml"
    dump.write_bytes(dump_xml(pages).encode("utf-8"))
    out = tmp_path / "pages"
    code = ew.main(["--backup", str(dump), "--out", str(out), *options])
    return code, capsys.readouterr().out, out


def extract_capture(
    tmp_path, capsys, pages: str, *options: str
) -> tuple[int, str, str, Path]:
    dump = tmp_path / "dump.xml"
    dump.write_bytes(dump_xml(pages).encode("utf-8"))
    out = tmp_path / "pages"
    code = ew.main(["--backup", str(dump), "--out", str(out), *options])
    captured = capsys.readouterr()
    return code, captured.out, captured.err, out


def simple_pages() -> str:
    return "".join(
        page_xml(title, pid, revisions=[revision_xml(pid, TS, f"{title} body")])
        for pid, title in enumerate(("Alpha", "Beta", "Gamma"), 1)
    )


def track_conversions(monkeypatch) -> list[str]:
    converted: list[str] = []
    original = ew.convert_page

    def convert(page, ctx):
        converted.append(page.title)
        return original(page, ctx)

    monkeypatch.setattr(ew, "convert_page", convert)
    return converted


def snapshot(out: Path) -> dict[str, tuple[int, bytes]]:
    snap = {}
    for path in sorted(out.glob("*.md")):
        os.utime(path, ns=(1_000_000_000_000, 1_000_000_000_000))
        snap[path.name] = (path.stat().st_mtime_ns, path.read_bytes())
    return snap


def current(out: Path) -> dict[str, tuple[int, bytes]]:
    return {
        path.name: (path.stat().st_mtime_ns, path.read_bytes())
        for path in sorted(out.glob("*.md"))
    }


def read_manifest(out: Path) -> dict:
    return json.loads((out / MANIFEST).read_bytes())


class RecordingProgress(ew.ConversionProgress):
    instances: list["RecordingProgress"] = []

    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self.advanced_results: list[ew.PageResult] = []
        self.advanced_titles: list[str] = []
        self.completed_counts: list[int] = []
        RecordingProgress.instances.append(self)

    def advance(self, result: ew.PageResult) -> None:
        self.advanced_results.append(result)
        self.advanced_titles.append(result.title)
        super().advance(result)
        self.completed_counts.append(self._completed)


def install_recording_progress(monkeypatch) -> list[RecordingProgress]:
    RecordingProgress.instances = []
    monkeypatch.setattr(ew, "ConversionProgress", RecordingProgress)
    return RecordingProgress.instances


def last_progress_line(stderr: str) -> str:
    lines = [line for line in stderr.splitlines() if line.startswith("Progress:")]
    assert lines
    return lines[-1]


def progress_fields(line: str) -> dict[str, int]:
    match = re.search(r"Progress: (\d+)/(\d+) pages", line)
    assert match is not None
    fields = {
        "completed": int(match.group(1)),
        "total": int(match.group(2)),
    }
    for key, value in re.findall(
        r"(converted|cache hits|written|unchanged|failed) (\d+)", line
    ):
        fields[key] = int(value)
    return fields


def test_sha1_base36_empty_string():
    assert ew.sha1_base36("") == "phoiac9h4m842xq45sp7s6u21eteeq1"


def test_latest_revision_wins(tmp_path):
    pages = page_xml(
        "T",
        1,
        revisions=[
            revision_xml(3, "2020-01-01T00:00:00Z", "old"),
            revision_xml(5, "2022-01-01T00:00:00Z", "tie-low"),
            revision_xml(9, "2022-01-01T00:00:00Z", "tie-high"),
            revision_xml(1, "2019-01-01T00:00:00Z", "oldest"),
        ],
    )
    page_list, mismatches, *_ = run(tmp_path, pages)
    assert page_list[0].revision.text == "tie-high"
    assert page_list[0].revision.id == 9
    assert mismatches == []


def test_crlf_becomes_lf_and_sha1_flagged(tmp_path):
    raw = "line one\r\nline two"
    sha1_raw = ew.sha1_base36(raw)
    pages = page_xml("T", 1, revisions=[revision_xml(1, "2022-01-01T00:00:00Z", raw, sha1=sha1_raw)])
    page_list, mismatches, *_ = run(tmp_path, pages)
    assert page_list[0].revision.text == "line one\nline two"
    assert mismatches == [("T", True)]


def test_special_title_filenames(tmp_path):
    pages = (
        page_xml("Classes:Demon", 1)
        + page_xml("MAPINFO/Map definition", 2)
        + page_xml('"The Empty Museum"', 3)
        + page_xml("CON", 4)
    )
    _, _, names, *_ = run(tmp_path, pages)
    assert names == {
        1: "Classes_Demon.md",
        2: "MAPINFO_Map definition.md",
        3: "_The Empty Museum_.md",
        4: "CON_.md",
    }


def test_collision_disambiguation(tmp_path):
    pages = (
        page_xml("A:B", 1)
        + page_xml("A/B", 2)
        + page_xml("Foo", 3)
        + page_xml("FOO", 4)
    )
    _, _, names, collisions, *_ = run(tmp_path, pages)
    assert names == {
        1: "A_B.md",
        2: "A_B_2.md",
        3: "Foo.md",
        4: "FOO_4.md",
    }
    assert len(collisions) == 2
    assert [[p.title for p in group] for group in collisions] == [
        ["A:B", "A/B"],
        ["Foo", "FOO"],
    ]


def test_conversion_link_forms(tmp_path):
    target_wikitext = "\n".join(
        [
            "[[Existing]]",
            "[[Missing]]",
            "[[Existing#Frag|label]]",
            "[[existing]]",
            "[[File:X.png|thumb|100px|Cap]]",
            "[[File:Y (shot).png]]",
            "[[Category:Demo Cat]]",
            "[http://example.com ext]",
            "{{note|tmpl text}}",
            '<syntaxhighlight lang="php">[[Fenced]]</syntaxhighlight>',
            "See [[Existing|''em'' label]]",
        ]
    )
    pages = (
        page_xml("Existing", 1)
        + page_xml("Existing Page", 2)
        + page_xml("Test Page", 3, revisions=[revision_xml(10, "2022-01-01T00:00:00Z", target_wikitext)])
    )
    _, _, _, _, out, results = run(tmp_path, pages)
    content = (out / "Test Page.md").read_text(encoding="utf-8")
    assert content.startswith("---\n")
    assert 'title: "Test Page"' in content
    assert "page_id: 3" in content
    assert "revision_id: 10" in content
    assert 'revision_timestamp: "2022-01-01T00:00:00Z"' in content
    assert 'content_model: "wikitext"' in content
    assert 'wiki_url: "https://zdoom.org/wiki/Test_Page"' in content
    assert "# Test Page" in content
    assert "[Existing](<Existing.md>)" in content
    assert "[Missing](https://zdoom.org/wiki/Missing)" in content
    assert "[label](<Existing.md#Frag>)" in content
    assert "[existing](<Existing.md>)" in content
    assert "[Cap](https://zdoom.org/wiki/File:X.png)" in content
    assert "[Y_(shot).png](https://zdoom.org/wiki/File:Y_%28shot%29.png)" in content
    assert 'categories: ["Demo Cat"]' in content
    assert "[[Category:" not in content
    assert "[ext](http://example.com)" in content
    assert "[[Fenced]]" in content
    assert "{{note|tmpl text}}" in content
    assert "[*em* label](<Existing.md>)" in content
    result = results[2]
    assert result.fallback_links == 1
    assert result.categories == ["Demo Cat"]
    existing = (out / "Existing.md").read_text(encoding="utf-8")
    assert "[[Missing]]" not in existing
    assert existing.count("[Missing](https://zdoom.org/wiki/Missing)") == 0


def test_link_to_space_title_uses_angle_brackets(tmp_path):
    pages = (
        page_xml("Existing Page", 1)
        + page_xml(
            "S",
            2,
            revisions=[revision_xml(1, "2022-01-01T00:00:00Z", "[[Existing Page]]")],
        )
    )
    _, _, _, _, out, _ = run(tmp_path, pages)
    content = (out / "S.md").read_text(encoding="utf-8")
    assert "[Existing Page](<Existing Page.md>)" in content


def test_link_target_with_entities_resolves(tmp_path):
    pages = (
        page_xml('A & "B"', 1)
        + page_xml(
            "S",
            2,
            revisions=[
                revision_xml(1, "2022-01-01T00:00:00Z", "[[A & \"B\"|label]]")
            ],
        )
    )
    _, _, _, _, out, results = run(tmp_path, pages)
    content = (out / "S.md").read_text(encoding="utf-8")
    assert "[label](<A & _B_.md>)" in content
    assert results[1].fallback_links == 0


def test_case_insensitive_ambiguous_falls_back(tmp_path):
    pages = (
        page_xml("FooBar", 1)
        + page_xml("Foobar", 2)
        + page_xml(
            "S",
            3,
            revisions=[revision_xml(1, "2022-01-01T00:00:00Z", "[[FOOBAR]]")],
        )
    )
    _, _, _, _, out, results = run(tmp_path, pages)
    content = (out / "S.md").read_text(encoding="utf-8")
    assert "[FOOBAR](https://zdoom.org/wiki/FOOBAR)" in content
    assert results[2].fallback_links == 1


def test_redirect_empty_and_code_pages(tmp_path):
    pages = (
        page_xml("Target", 1, revisions=[revision_xml(1, "2022-01-01T00:00:00Z", "target body")])
        + page_xml(
            "Red",
            2,
            redirect="Target",
            revisions=[revision_xml(2, "2022-01-01T00:00:00Z", "#REDIRECT [[Target]]")],
        )
        + page_xml("Empty", 3, revisions=[revision_xml(3, "2022-01-01T00:00:00Z", "")])
        + page_xml(
            "MediaWiki:Common.js",
            4,
            ns=8,
            revisions=[
                revision_xml(4, "2022-01-01T00:00:00Z", "var a = `x`;", model="javascript")
            ],
        )
        + page_xml(
            "User:Sam/monobook.css",
            5,
            ns=2,
            revisions=[revision_xml(5, "2022-01-01T00:00:00Z", "body { color: red; }", model="css")],
        )
        + page_xml(
            "Ticks",
            6,
            revisions=[revision_xml(6, "2022-01-01T00:00:00Z", "`` backticks ``", model="javascript")],
        )
    )
    page_list, _, names, _, out, results = run(tmp_path, pages)
    redirect = (out / "Red.md").read_text(encoding="utf-8")
    assert 'redirect: "Target"' in redirect
    assert "[Target](<Target.md>)" in redirect
    empty = (out / "Empty.md").read_text(encoding="utf-8")
    assert empty.endswith("# Empty\n")
    assert "# Empty" in empty
    assert "categories: []" in empty
    js = (out / "MediaWiki_Common.js.md").read_text(encoding="utf-8")
    assert "```javascript\nvar a = `x`;\n```" in js
    assert 'content_model: "javascript"' in js
    css = (out / "User_Sam_monobook.css.md").read_text(encoding="utf-8")
    assert "```css\nbody { color: red; }\n```" in css
    ticks = (out / "Ticks.md").read_text(encoding="utf-8")
    assert "```javascript\n`` backticks ``\n```" in ticks
    assert [r.non_wikitext for r in results] == [
        False,
        False,
        False,
        True,
        True,
        True,
    ]
    assert [r.empty for r in results] == [False, False, True, False, False, False]


def test_front_matter_quoting(tmp_path):
    pages = page_xml(
        'He said "hi": A',
        1,
        revisions=[revision_xml(1, "2022-01-01T00:00:00Z", "Body text")],
    )
    _, _, _, _, out, _ = run(tmp_path, pages)
    content = (out / "He said _hi__ A.md").read_text(encoding="utf-8")
    assert 'title: "He said \\"hi\\": A"' in content


def test_no_front_matter_keeps_categories_in_body(tmp_path):
    pages = (
        page_xml("Category:Demo Cat", 1, ns=14)
        + page_xml(
            "S",
            2,
            revisions=[
                revision_xml(1, "2022-01-01T00:00:00Z", "[[Category:Demo Cat]]")
            ],
        )
    )
    _, _, _, _, out, results = run(tmp_path, pages, front_matter=False)
    content = (out / "S.md").read_text(encoding="utf-8")
    assert content.startswith("# S\n")
    assert "---" not in content
    assert "[Category:Demo Cat](<Category_Demo Cat.md>)" in content
    assert results[1].categories == []


def test_image_and_figure_rewrites(tmp_path):
    wikitext = "\n\n".join(
        [
            "[[File:X.png|thumb|Caption]]",
            "[[File:X.png|thumb|100px|Wide]]",
            "Inline [[File:X.png]] embed",
        ]
    )
    pages = page_xml("P", 1, revisions=[revision_xml(1, "2022-01-01T00:00:00Z", wikitext)])
    _, _, _, _, out, _ = run(tmp_path, pages)
    content = (out / "P.md").read_text(encoding="utf-8")
    assert "[Caption](https://zdoom.org/wiki/File:X.png)" in content
    assert "[Wide](https://zdoom.org/wiki/File:X.png)" in content
    assert "[X.png](https://zdoom.org/wiki/File:X.png)" in content
    assert "<figure>" not in content
    assert "<img" not in content
    assert "![" not in content


def test_templates_preserved_and_tokenized(tmp_path):
    wikitext = (
        "{{note|simple}} and {{a|{{b}}}} "
        "and {{{param}}} and unbalanced {{ open"
    )
    pages = page_xml("P", 1, revisions=[revision_xml(1, "2022-01-01T00:00:00Z", wikitext)])
    _, _, _, _, out, _ = run(tmp_path, pages)
    content = (out / "P.md").read_text(encoding="utf-8")
    assert "{{note|simple}}" in content
    assert "{{a|{{b}}}}" in content
    assert "{{{param}}}" in content
    assert "{{ open" in content


def test_many_templates_restored_in_correct_order(tmp_path):
    templates = [f"{{{{c|prop {i}}}}}" for i in range(35)]
    wikitext = "text " + " ".join(templates) + " end"
    pages = page_xml("P", 1, revisions=[revision_xml(1, "2022-01-01T00:00:00Z", wikitext)])
    _, _, _, _, out, _ = run(tmp_path, pages)
    content = (out / "P.md").read_text(encoding="utf-8")
    assert "text " + " ".join(templates) + " end" in content
    assert "zzwikitemplate" not in content


def test_table_attribute_template_and_unclosed_quote(tmp_path):
    wikitext = "\n".join(
        [
            'First paragraph.',
            '{| {{prettytable}}',
            '!A!!B',
            '|-',
            '|1||2',
            '|}',
            '{|class="wikitable',
            '!C',
            '|-{{rowstyle}}',
            '|3',
            '|}',
            'After.',
        ]
    )
    pages = page_xml("P", 1, revisions=[revision_xml(1, "2022-01-01T00:00:00Z", wikitext)])
    _, _, _, _, out, results = run(tmp_path, pages)
    content = (out / "P.md").read_text(encoding="utf-8")
    assert results[0].pandoc_error is None
    assert "{{prettytable}}" not in content
    assert "{{rowstyle}}" not in content
    assert "| A" in content
    assert "| C" in content
    assert "| 1" in content
    assert "| 3" in content


def test_second_run_reuses_cache_without_writes(tmp_path, capsys, monkeypatch):
    code, first, out = extract(tmp_path, capsys, simple_pages())
    assert code == 0
    assert "Pages converted: 3 (cache hits: 0)" in first
    assert "Files written: 3 (unchanged: 0)" in first
    assert sorted(p.name for p in out.iterdir()) == [
        MANIFEST,
        "Alpha.md",
        "Beta.md",
        "Gamma.md",
    ]
    snap = snapshot(out)
    converted = track_conversions(monkeypatch)
    code, second, out = extract(tmp_path, capsys, simple_pages())
    assert code == 0
    assert converted == []
    assert "Pages converted: 0 (cache hits: 3)" in second
    assert "Files written: 0 (unchanged: 3)" in second
    assert current(out) == snap


def test_changed_text_regenerates_only_that_page(tmp_path, capsys, monkeypatch):
    _, _, out = extract(tmp_path, capsys, simple_pages())
    snap = snapshot(out)
    converted = track_conversions(monkeypatch)
    _, report, out = extract(tmp_path, capsys, simple_pages().replace("Beta body", "Beta edited"))
    assert converted == ["Beta"]
    assert "Pages converted: 1 (cache hits: 2)" in report
    assert "Files written: 1 (unchanged: 2)" in report
    after = current(out)
    assert after["Alpha.md"] == snap["Alpha.md"]
    assert after["Gamma.md"] == snap["Gamma.md"]
    assert after["Beta.md"][1] != snap["Beta.md"][1]
    assert b"Beta edited" in after["Beta.md"][1]


def test_revision_metadata_change_regenerates_front_matter(tmp_path, capsys, monkeypatch):
    extract(tmp_path, capsys, page_xml("P", 1, revisions=[revision_xml(1, TS, "Body")]))
    converted = track_conversions(monkeypatch)
    _, report, out = extract(
        tmp_path,
        capsys,
        page_xml("P", 1, revisions=[revision_xml(2, "2023-01-01T00:00:00Z", "Body")]),
    )
    assert converted == ["P"]
    assert "Pages converted: 1 (cache hits: 0)" in report
    content = (out / "P.md").read_text(encoding="utf-8")
    assert "revision_id: 2" in content
    assert 'revision_timestamp: "2023-01-01T00:00:00Z"' in content


def test_added_link_target_rebuilds_fallback_links(tmp_path, capsys, monkeypatch):
    source = page_xml("S", 1, revisions=[revision_xml(1, TS, "[[Existing]] and [[Missing]]")])
    pages = source + page_xml("Existing", 2, revisions=[revision_xml(2, TS, "Target")])
    _, first, out = extract(tmp_path, capsys, pages)
    assert "https://zdoom.org/wiki/Missing" in (out / "S.md").read_text(encoding="utf-8")
    assert "Links fallen back to wiki URL: 1" in first
    converted = track_conversions(monkeypatch)
    added = page_xml("Missing", 3, revisions=[revision_xml(3, TS, "Added")])
    _, second, out = extract(tmp_path, capsys, pages + added)
    assert sorted(converted) == ["Existing", "Missing", "S"]
    content = (out / "S.md").read_text(encoding="utf-8")
    assert "[Missing](<Missing.md>)" in content
    assert "https://zdoom.org/wiki/Missing" not in content
    assert "Links fallen back to wiki URL: 0" in second


def test_renamed_link_targets_rebuild_links_and_keep_orphans(tmp_path, capsys, monkeypatch):
    source = page_xml(
        "S",
        1,
        revisions=[revision_xml(1, TS, "[[Target Page|label]] and [[Existing]]")],
    )
    targets = page_xml("Target Page", 2, revisions=[revision_xml(2, TS, "Target")])
    targets += page_xml("Existing", 3, revisions=[revision_xml(3, TS, "Target")])
    _, first, out = extract(tmp_path, capsys, source + targets)
    assert "[label](<Target Page.md>)" in (out / "S.md").read_text(encoding="utf-8")
    converted = track_conversions(monkeypatch)
    renamed = page_xml("Target page", 2, revisions=[revision_xml(2, TS, "Target")])
    renamed += page_xml("Renamed", 3, revisions=[revision_xml(3, TS, "Target")])
    _, second, out = extract(tmp_path, capsys, source + renamed)
    assert sorted(converted) == ["Renamed", "S", "Target page"]
    content = (out / "S.md").read_text(encoding="utf-8")
    assert "[label](<Target page.md>)" in content
    assert "[Existing](https://zdoom.org/wiki/Existing)" in content
    assert "Existing.md" not in content
    assert "Links fallen back to wiki URL: 1" in second
    assert "Links fallen back to wiki URL: 0" in first
    assert (out / "Existing.md").exists()


def test_front_matter_toggle_invalidates_cache(tmp_path, capsys, monkeypatch):
    extract(tmp_path, capsys, simple_pages())
    converted = track_conversions(monkeypatch)
    _, report, out = extract(tmp_path, capsys, simple_pages(), "--no-front-matter")
    assert sorted(converted) == ["Alpha", "Beta", "Gamma"]
    assert "Pages converted: 3 (cache hits: 0)" in report
    assert "---" not in (out / "Beta.md").read_text(encoding="utf-8")
    converted.clear()
    _, report, out = extract(tmp_path, capsys, simple_pages())
    assert sorted(converted) == ["Alpha", "Beta", "Gamma"]
    assert (out / "Beta.md").read_text(encoding="utf-8").startswith("---\n")


def test_pandoc_version_change_invalidates_cache(tmp_path, capsys, monkeypatch):
    extract(tmp_path, capsys, simple_pages())
    converted = track_conversions(monkeypatch)
    monkeypatch.setattr(ew.pypandoc, "get_pandoc_version", lambda: "99.0")
    _, report, _ = extract(tmp_path, capsys, simple_pages())
    assert sorted(converted) == ["Alpha", "Beta", "Gamma"]
    assert "Files written: 0 (unchanged: 3)" in report


def test_conversion_version_change_reconverts_without_rewriting(tmp_path, capsys, monkeypatch):
    _, _, out = extract(tmp_path, capsys, simple_pages())
    snap = snapshot(out)
    converted = track_conversions(monkeypatch)
    monkeypatch.setattr(ew, "CONVERSION_VERSION", 99)
    _, report, out = extract(tmp_path, capsys, simple_pages())
    assert sorted(converted) == ["Alpha", "Beta", "Gamma"]
    assert "Pages converted: 3 (cache hits: 0)" in report
    assert "Files written: 0 (unchanged: 3)" in report
    assert current(out) == snap
    assert read_manifest(out)["conversion_version"] == 99


@pytest.mark.parametrize(
    "damage", ["delete", "garbage", "incompatible", "malformed_entry"]
)
def test_unusable_manifest_means_cold_cache(tmp_path, capsys, monkeypatch, damage):
    _, _, out = extract(tmp_path, capsys, simple_pages())
    manifest = out / MANIFEST
    if damage == "delete":
        manifest.unlink()
    elif damage == "garbage":
        manifest.write_text("{not json")
    elif damage == "incompatible":
        data = read_manifest(out)
        data["schema_version"] = 999
        manifest.write_text(json.dumps(data))
    else:
        data = read_manifest(out)
        data["pages"]["2"] = {"filename": 5}
        manifest.write_text(json.dumps(data))
    converted = track_conversions(monkeypatch)
    code, report, _ = extract(tmp_path, capsys, simple_pages())
    assert code == 0
    assert sorted(converted) == ["Alpha", "Beta", "Gamma"]
    assert "Pages converted: 3 (cache hits: 0)" in report


def test_missing_or_edited_markdown_is_regenerated(tmp_path, capsys, monkeypatch):
    _, _, out = extract(tmp_path, capsys, simple_pages())
    generated = (out / "Beta.md").read_bytes()
    (out / "Alpha.md").unlink()
    (out / "Beta.md").write_bytes(b"manual edit\n")
    converted = track_conversions(monkeypatch)
    _, report, out = extract(tmp_path, capsys, simple_pages())
    assert sorted(converted) == ["Alpha", "Beta"]
    assert "Files written: 2 (unchanged: 1)" in report
    assert (out / "Alpha.md").exists()
    assert (out / "Beta.md").read_bytes() == generated


def test_manifest_filename_is_never_used_as_output_path(tmp_path, capsys, monkeypatch):
    _, _, out = extract(tmp_path, capsys, simple_pages())
    data = read_manifest(out)
    data["pages"]["2"]["filename"] = "Elsewhere.md"
    (out / MANIFEST).write_text(json.dumps(data))
    converted = track_conversions(monkeypatch)
    extract(tmp_path, capsys, simple_pages())
    assert converted == ["Beta"]
    assert not (out / "Elsewhere.md").exists()
    assert read_manifest(out)["pages"]["2"]["filename"] == "Beta.md"


def test_pandoc_failure_is_retried_and_not_cached(tmp_path, capsys, monkeypatch):
    real_convert = ew.pypandoc.convert_text

    def failing_convert(text, *args, **kwargs):
        if "explode" in text:
            raise RuntimeError("pandoc exploded")
        return real_convert(text, *args, **kwargs)

    monkeypatch.setattr(ew.pypandoc, "convert_text", failing_convert)
    pages = simple_pages().replace("Beta body", "Beta explode")
    code, first, out = extract(tmp_path, capsys, pages)
    assert code == 1
    assert "Pandoc failures: 1" in first
    assert "Beta: RuntimeError: pandoc exploded" in first
    assert "```\nBeta explode\n```" in (out / "Beta.md").read_text(encoding="utf-8")
    assert sorted(read_manifest(out)["pages"]) == ["1", "3"]
    monkeypatch.setattr(ew.pypandoc, "convert_text", real_convert)
    converted = track_conversions(monkeypatch)
    code, second, out = extract(tmp_path, capsys, pages)
    assert code == 0
    assert converted == ["Beta"]
    assert "Pages converted: 1 (cache hits: 2)" in second
    assert "Pandoc failures: 0" in second
    content = (out / "Beta.md").read_text(encoding="utf-8")
    assert "Beta explode" in content
    assert "```\nBeta explode" not in content
    assert sorted(read_manifest(out)["pages"]) == ["1", "2", "3"]


def test_cached_run_preserves_summary_totals(tmp_path, capsys, monkeypatch):
    pages = (
        page_xml(
            "Demo",
            1,
            revisions=[revision_xml(1, TS, "[[Missing]]\n\n[[Category:Demo Cat]]")],
        )
        + page_xml("Empty", 2, revisions=[revision_xml(2, TS, "")])
        + page_xml(
            "MediaWiki:Common.js",
            3,
            ns=8,
            revisions=[revision_xml(3, TS, "var a;", model="javascript")],
        )
        + page_xml("Red", 4, redirect="Demo", revisions=[revision_xml(4, TS, "#REDIRECT [[Demo]]")])
        + page_xml("Foo", 5, revisions=[revision_xml(5, TS, "foo")])
        + page_xml("FOO", 6, revisions=[revision_xml(6, TS, "FOO")])
    )
    code, first, out = extract(tmp_path, capsys, pages)
    assert code == 0
    converted = track_conversions(monkeypatch)
    code, second, out = extract(tmp_path, capsys, pages)
    assert code == 0
    assert converted == []
    assert "Pages converted: 0 (cache hits: 6)" in second
    volatile = ("Pages converted:", "Files written:", "Elapsed:")
    assert [line for line in first.splitlines() if not line.startswith(volatile)] == [
        line for line in second.splitlines() if not line.startswith(volatile)
    ]
    assert "Redirects: 1" in second
    assert "Empty pages: 1" in second
    assert "Non-wikitext pages: 1 (1 javascript)" in second
    assert "Name collisions: 1" in second
    assert "Links fallen back to wiki URL: 1" in second
    assert read_manifest(out)["pages"]["1"]["categories"] == ["Demo Cat"]


def test_no_cache_converts_all_without_touching_manifest(tmp_path, capsys, monkeypatch):
    _, _, out = extract(tmp_path, capsys, simple_pages())
    manifest = out / MANIFEST
    before = (manifest.stat().st_mtime_ns, manifest.read_bytes())
    snap = snapshot(out)
    converted = track_conversions(monkeypatch)
    code, report, out = extract(tmp_path, capsys, simple_pages(), "--no-cache")
    assert code == 0
    assert sorted(converted) == ["Alpha", "Beta", "Gamma"]
    assert "Pages converted: 3 (cache hits: 0)" in report
    assert "Files written: 0 (unchanged: 3)" in report
    assert current(out) == snap
    assert (manifest.stat().st_mtime_ns, manifest.read_bytes()) == before
    fresh = tmp_path / "fresh"
    ew.main(["--backup", str(tmp_path / "dump.xml"), "--out", str(fresh), "--no-cache"])
    capsys.readouterr()
    assert sorted(p.name for p in fresh.iterdir()) == ["Alpha.md", "Beta.md", "Gamma.md"]


def test_manifest_is_deterministic(tmp_path, capsys):
    pages = simple_pages()
    _, _, out = extract(tmp_path, capsys, pages)
    original = (out / MANIFEST).read_bytes()
    extract(tmp_path, capsys, pages.replace("Beta body", "Beta changed"))
    assert (out / MANIFEST).read_bytes() != original
    extract(tmp_path, capsys, pages)
    assert (out / MANIFEST).read_bytes() == original


class ProgressClock:
    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


class FakeTTYStream(io.TextIOWrapper):
    def __init__(self) -> None:
        super().__init__(io.BytesIO(), encoding="utf-8")

    def isatty(self) -> bool:
        return True

    def text(self) -> str:
        self.flush()
        return self.buffer.getvalue().decode("utf-8")


def progress_result(
    pandoc_error: str | None = None,
    cache_hit: bool = False,
    written: bool = False,
) -> ew.PageResult:
    return ew.PageResult(
        "P",
        [],
        0,
        False,
        False,
        pandoc_error,
        cache_hit=cache_hit,
        written=written,
    )


def prepare_interactive_env(monkeypatch) -> None:
    monkeypatch.setenv("TERM", "xterm")
    monkeypatch.setenv("COLUMNS", "240")
    monkeypatch.delenv("TTY_COMPATIBLE", raising=False)
    monkeypatch.delenv("FORCE_COLOR", raising=False)
    monkeypatch.delenv("NO_COLOR", raising=False)


def test_conversion_progress_counts_non_tty():
    stream = io.StringIO()
    clock = ProgressClock()
    progress = ew.ConversionProgress(5, stream=stream, clock=clock)
    results = [
        progress_result(written=True),
        progress_result(),
        progress_result(cache_hit=True),
        progress_result(cache_hit=True),
        progress_result(pandoc_error="RuntimeError: boom", written=True),
    ]
    for result in results:
        clock.advance(2.0)
        progress.advance(result)
    progress.close()
    assert stream.getvalue().splitlines()[-1] == (
        "Progress: 5/5 pages (100%) | elapsed 0:00:10 | 0.5 pages/s"
        " | eta 0:00:00 | converted 3 | cache hits 2 | written 2"
        " | unchanged 3 | failed 1"
    )


def test_conversion_progress_throttles_non_tty():
    stream = io.StringIO()
    clock = ProgressClock()
    progress = ew.ConversionProgress(6, stream=stream, clock=clock)
    assert len(stream.getvalue().splitlines()) == 1
    clock.advance(0.5)
    progress.advance(progress_result(written=True))
    clock.advance(1.0)
    progress.advance(progress_result(written=True))
    assert len(stream.getvalue().splitlines()) == 1
    clock.advance(0.5)
    progress.advance(progress_result(written=True))
    lines = stream.getvalue().splitlines()
    assert len(lines) == 2
    assert "3/6 pages (50%)" in lines[1]
    clock.advance(0.1)
    progress.advance(progress_result(written=True))
    assert len(stream.getvalue().splitlines()) == 2
    progress.close()
    assert len(stream.getvalue().splitlines()) == 3


def test_conversion_progress_non_tty_has_no_control_characters(capsys):
    stream = io.StringIO()
    clock = ProgressClock()
    progress = ew.ConversionProgress(2, stream=stream, clock=clock)
    clock.advance(1.0)
    progress.advance(progress_result(written=True))
    clock.advance(2.0)
    progress.advance(progress_result())
    progress.close()
    output = stream.getvalue()
    assert "\x1b" not in output
    assert "\r" not in output
    assert capsys.readouterr().out == ""


def test_conversion_progress_zero_pages(monkeypatch):
    stream = io.StringIO()
    clock = ProgressClock()
    progress = ew.ConversionProgress(0, stream=stream, clock=clock)
    progress.close()
    lines = stream.getvalue().splitlines()
    assert lines[0].startswith("Progress: 0/0 pages (0%)")
    assert lines[-1].startswith("Progress: 0/0 pages (100%)")
    prepare_interactive_env(monkeypatch)
    tty = FakeTTYStream()
    progress = ew.ConversionProgress(0, stream=tty)
    progress.close()
    assert "0/0 pages" in tty.text()


def test_conversion_progress_disabled_writes_nothing(capsys):
    stream = io.StringIO()
    clock = ProgressClock()
    progress = ew.ConversionProgress(
        3, enabled=False, stream=stream, clock=clock
    )
    clock.advance(10.0)
    progress.advance(progress_result(written=True))
    progress.close()
    progress.advance(progress_result())
    progress.close()
    assert stream.getvalue() == ""
    assert capsys.readouterr().out == ""


def test_conversion_progress_interrupted_non_tty():
    stream = io.StringIO()
    clock = ProgressClock()
    progress = ew.ConversionProgress(5, stream=stream, clock=clock)
    clock.advance(0.5)
    progress.advance(progress_result(written=True))
    clock.advance(1.0)
    progress.advance(progress_result(cache_hit=True))
    assert len(stream.getvalue().splitlines()) == 1
    progress.close(complete=False)
    lines = stream.getvalue().splitlines()
    assert len(lines) == 2
    assert lines[-1].endswith(" | interrupted")
    assert "2/5 pages (40%)" in lines[-1]
    assert "converted 1" in lines[-1]
    assert "cache hits 1" in lines[-1]
    assert "written 1" in lines[-1]
    assert "unchanged 1" in lines[-1]
    assert "100%" not in lines[-1]


def test_conversion_progress_interactive(monkeypatch, capsys):
    prepare_interactive_env(monkeypatch)
    stream = FakeTTYStream()
    progress = ew.ConversionProgress(3, stream=stream)
    threads = [
        thread
        for thread in threading.enumerate()
        if isinstance(thread, rich.live._RefreshThread)
    ]
    assert threads
    for _ in range(3):
        progress.advance(progress_result(written=True))
    progress.close()
    output = stream.text()
    assert "\x1b[" in output
    assert "3/3" in output
    assert "converted 3" in output
    assert "cache hits 0" in output
    assert "written 3" in output
    assert "unchanged 0" in output
    assert "failed 0" in output
    assert output.endswith("\n")
    assert capsys.readouterr().out == ""
    assert all(not thread.is_alive() for thread in threads)
    assert not any(
        isinstance(thread, rich.live._RefreshThread)
        for thread in threading.enumerate()
    )


def test_conversion_progress_survives_broken_stream():
    class BrokenStream:
        def isatty(self) -> bool:
            return False

        def write(self, text: str) -> int:
            raise OSError("broken")

        def flush(self) -> None:
            raise OSError("broken")

    clock = ProgressClock()
    progress = ew.ConversionProgress(3, stream=BrokenStream(), clock=clock)
    progress.advance(progress_result(written=True))
    clock.advance(3.0)
    progress.advance(progress_result(written=True))
    progress.close()
    progress.advance(progress_result(written=True))
    progress.close()


def test_out_of_order_completion_keeps_page_association(
    tmp_path, capsys, monkeypatch
):
    pages = "".join(
        page_xml(title, pid, revisions=[revision_xml(pid, TS, f"{title} body")])
        for pid, title in enumerate(("Alpha", "Beta", "Gamma", "Delta"), 1)
    )
    original = ew.convert_page
    release = threading.Event()
    lock = threading.Lock()
    others_done = 0

    def convert(page, ctx):
        nonlocal others_done
        if page.title == "Alpha":
            release.wait(timeout=10)
        result = original(page, ctx)
        if page.title != "Alpha":
            with lock:
                others_done += 1
                if others_done == 3:
                    release.set()
        return result

    monkeypatch.setattr(ew, "convert_page", convert)
    recorder = install_recording_progress(monkeypatch)
    code, stdout, stderr, out = extract_capture(
        tmp_path, capsys, pages, "--jobs", "3"
    )
    assert code == 0
    progress = recorder[0]
    assert len(progress.advanced_titles) == 4
    assert progress.advanced_titles[-1] == "Alpha"
    assert sorted(progress.advanced_titles) == ["Alpha", "Beta", "Delta", "Gamma"]
    assert progress.completed_counts == [1, 2, 3, 4]
    line = last_progress_line(stderr)
    assert line.startswith("Progress: 4/4 pages (100%)")
    assert "Pages converted: 4 (cache hits: 0)" in stdout
    assert "Files written: 4 (unchanged: 0)" in stdout
    manifest = read_manifest(out)
    expected = {"Alpha": 1, "Beta": 2, "Gamma": 3, "Delta": 4}
    for title, pid in expected.items():
        entry = manifest["pages"][str(pid)]
        name = f"{title}.md"
        assert entry["filename"] == name
        assert entry["sha256"] == ew.sha256_hex((out / name).read_bytes())
        assert title in (out / name).read_text(encoding="utf-8")
    monkeypatch.setattr(ew, "convert_page", original)
    converted = track_conversions(monkeypatch)
    code, stdout, stderr, out = extract_capture(
        tmp_path, capsys, pages, "--jobs", "3"
    )
    assert code == 0
    assert converted == []
    assert "Pages converted: 0 (cache hits: 4)" in stdout
    cached_line = last_progress_line(stderr)
    assert cached_line.startswith("Progress: 4/4 pages (100%)")
    assert "cache hits 4" in cached_line


def test_mixed_run_final_progress_counters(tmp_path, capsys, monkeypatch):
    titles = ("Alpha", "Beta", "Gamma", "Delta", "Epsilon")
    cold = "".join(
        page_xml(title, pid, revisions=[revision_xml(pid, TS, f"{title} body")])
        for pid, title in enumerate(titles, 1)
    )
    extract(tmp_path, capsys, cold)
    out = tmp_path / "pages"
    data = read_manifest(out)
    data["pages"]["2"]["filename"] = "Elsewhere.md"
    (out / MANIFEST).write_text(json.dumps(data))
    real_convert = ew.pypandoc.convert_text

    def failing_convert(text, *args, **kwargs):
        if "explode" in text:
            raise RuntimeError("pandoc exploded")
        return real_convert(text, *args, **kwargs)

    monkeypatch.setattr(ew.pypandoc, "convert_text", failing_convert)
    mixed = cold.replace("Gamma body", "Gamma edited").replace(
        "Delta body", "Delta explode"
    )
    recorder = install_recording_progress(monkeypatch)
    code, stdout, stderr, out = extract_capture(tmp_path, capsys, mixed)
    assert code == 1
    results = recorder[0].advanced_results
    completed = len(results)
    cache_hits = sum(1 for result in results if result.cache_hit)
    converted = sum(1 for result in results if not result.cache_hit)
    written = sum(1 for result in results if result.written)
    unchanged = completed - written
    failed = sum(1 for result in results if result.pandoc_error is not None)
    assert (completed, cache_hits, converted, written, unchanged, failed) == (
        5,
        2,
        3,
        2,
        3,
        1,
    )
    fields = progress_fields(last_progress_line(stderr))
    assert fields == {
        "completed": completed,
        "total": 5,
        "converted": converted,
        "cache hits": cache_hits,
        "written": written,
        "unchanged": unchanged,
        "failed": failed,
    }
    assert "Pandoc failures: 1" in stdout
    assert "Delta: RuntimeError: pandoc exploded" in stdout


def test_immediate_cached_run_reports_all_cache_hits(
    tmp_path, capsys, monkeypatch
):
    pages = simple_pages()
    code, stdout, stderr, out = extract_capture(tmp_path, capsys, pages)
    assert code == 0
    snap = snapshot(out)
    converted = track_conversions(monkeypatch)
    recorder = install_recording_progress(monkeypatch)
    code, stdout, stderr, out = extract_capture(tmp_path, capsys, pages)
    assert code == 0
    assert converted == []
    assert current(out) == snap
    line = last_progress_line(stderr)
    assert line.startswith("Progress: 3/3 pages (100%)")
    fields = progress_fields(line)
    assert fields["completed"] == 3
    assert fields["total"] == 3
    assert fields["converted"] == 0
    assert fields["cache hits"] == 3
    assert recorder[0].completed_counts == [1, 2, 3]


def test_pandoc_failure_progress_reports_failed(tmp_path, capsys, monkeypatch):
    real_convert = ew.pypandoc.convert_text

    def failing_convert(text, *args, **kwargs):
        if "explode" in text:
            raise RuntimeError("pandoc exploded")
        return real_convert(text, *args, **kwargs)

    monkeypatch.setattr(ew.pypandoc, "convert_text", failing_convert)
    pages = simple_pages().replace("Beta body", "Beta explode")
    recorder = install_recording_progress(monkeypatch)
    code, stdout, stderr, out = extract_capture(tmp_path, capsys, pages)
    assert code == 1
    assert "Pandoc failures: 1" in stdout
    assert "Beta: RuntimeError: pandoc exploded" in stdout
    assert sorted(read_manifest(out)["pages"]) == ["1", "3"]
    results = recorder[0].advanced_results
    written = sum(1 for result in results if result.written)
    line = last_progress_line(stderr)
    assert line.startswith("Progress: 3/3 pages (100%)")
    assert progress_fields(line) == {
        "completed": 3,
        "total": 3,
        "converted": 3,
        "cache hits": 0,
        "written": written,
        "unchanged": 3 - written,
        "failed": 1,
    }


def test_captured_progress_writes_stderr_only(tmp_path, capsys):
    pages = simple_pages()
    dump = tmp_path / "dump.xml"
    code, stdout, stderr, out = extract_capture(tmp_path, capsys, pages)
    assert code == 0
    read_line = f"Read 3 pages from {dump}"
    assert stdout.splitlines()[0] == read_line
    assert stdout.splitlines().count(read_line) == 1
    assert "Progress:" not in stdout
    assert "Progress:" in stderr
    assert "\x1b" not in stderr
    assert "\r" not in stderr
    assert last_progress_line(stderr).startswith("Progress: 3/3 pages (100%)")
    code, quiet_stdout, quiet_stderr, out = extract_capture(
        tmp_path, capsys, pages, "--no-progress"
    )
    assert code == 0
    assert quiet_stderr == ""
    assert quiet_stdout.splitlines()[0] == read_line
    assert quiet_stdout.splitlines().count(read_line) == 1
    assert "Progress:" not in quiet_stdout
    volatile = ("Pages converted:", "Files written:", "Elapsed:")
    assert [
        line for line in stdout.splitlines() if not line.startswith(volatile)
    ] == [
        line for line in quiet_stdout.splitlines() if not line.startswith(volatile)
    ]


def test_zero_page_dump_progress(tmp_path, capsys):
    code, stdout, stderr, out = extract_capture(tmp_path, capsys, "")
    assert code == 0
    assert stdout.splitlines()[0].startswith("Read 0 pages from ")
    lines = stderr.splitlines()
    assert lines[-1].startswith("Progress: 0/0 pages (100%)")
    code, quiet_stdout, quiet_stderr, out = extract_capture(
        tmp_path, capsys, "", "--no-progress"
    )
    assert code == 0
    assert quiet_stderr == ""


@pytest.mark.parametrize("exc_type", [RuntimeError, KeyboardInterrupt])
def test_abnormal_exit_reports_interrupted(
    tmp_path, capsys, monkeypatch, exc_type
):
    pages = simple_pages()
    dump = tmp_path / "dump.xml"
    dump.write_bytes(dump_xml(pages).encode("utf-8"))
    out = tmp_path / "pages"
    original = ew.process_page

    def failing_process(page, ctx, cache):
        if page.title == "Beta":
            raise exc_type("boom")
        return original(page, ctx, cache)

    monkeypatch.setattr(ew, "process_page", failing_process)
    with pytest.raises(exc_type):
        ew.main(["--backup", str(dump), "--out", str(out)])
    stderr = capsys.readouterr().err
    assert last_progress_line(stderr).endswith(" | interrupted")
    assert not (out / MANIFEST).exists()


def test_manifest_write_ignores_planted_temp_symlink(tmp_path, capsys):
    victim = tmp_path / "victim.txt"
    victim.write_bytes(b"original")
    out = tmp_path / "pages"
    out.mkdir()
    link = out / (MANIFEST + ".tmp")
    try:
        link.symlink_to(victim)
    except (OSError, NotImplementedError):
        pytest.skip("symlinks are not supported here")
    code, report, out = extract(tmp_path, capsys, simple_pages())
    assert code == 0
    assert victim.read_bytes() == b"original"
    assert link.is_symlink()
    assert not (out / MANIFEST).is_symlink()
    assert sorted(read_manifest(out)["pages"]) == ["1", "2", "3"]
    mask = os.umask(0)
    os.umask(mask)
    assert (out / MANIFEST).stat().st_mode & 0o777 == 0o666 & ~mask


def test_manifest_temp_file_is_removed_when_replace_fails(tmp_path):
    target = tmp_path / "pages"
    target.mkdir()
    with pytest.raises(OSError):
        ew.write_manifest(target, {"pages": {}})
    assert list(tmp_path.glob("*.tmp")) == []

