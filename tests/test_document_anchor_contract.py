"""Cross-end contract for the standalone ``wuwaterm_client.document_anchor``.

The extractor is pure Python and mirrors Core's frozen document anchor so the
editor no longer imports ``wuwaterm`` at runtime. This file pins the client's
side of ``established-renderings-v1`` (every fixture case, plus bounded output),
covers the boundary matrix of the anchor algorithm, and — when the pinned Core
checkout is available — compares generated documents field by field against
Core's ``document_anchor.py``.
"""

from __future__ import annotations

import importlib.util
import json
import os
import random
import sys
import types
from pathlib import Path
from types import SimpleNamespace

import pytest

from wuwaterm_client import document_anchor as anchor
from wuwaterm_client import knowledge

FIXTURE_RELATIVE = Path("contracts") / "established-renderings-v1.json"


def pytest_generate_tests(metafunc):
    """Parametrize fixture cases from the checkout when it is configured."""
    root = os.environ.get("WUWATERM_CORE_ROOT")
    data = None
    if root:
        path = Path(root) / FIXTURE_RELATIVE
        if path.is_file():
            data = json.loads(path.read_text(encoding="utf-8"))
    if "fixture_case" in metafunc.fixturenames:
        names = [case["name"] for case in data["cases"]] if data else ["<unconfigured>"]
        metafunc.parametrize("fixture_case", names)


def _pairs(raw: list[list[str]]) -> tuple[tuple[str, str], ...]:
    return tuple((source, target) for source, target in raw)


def _fixture(contract_source) -> dict:
    path = contract_source("core") / FIXTURE_RELATIVE
    return json.loads(path.read_text(encoding="utf-8"))


def _case(data: dict, name: str) -> dict:
    for case in data["cases"]:
        if case["name"] == name:
            return case
    pytest.fail(f"fixture case {name} not found")


# -- established-renderings-v1 cross-end fixture -------------------------------


def test_established_renderings_fixture_shape(contract_source) -> None:
    data = _fixture(contract_source)
    assert data["version"] == "established-renderings-v1"
    assert data["function"] == "wuwaterm.document_anchor.extract_established_renderings"
    names = [case["name"] for case in data["cases"]]
    assert len(names) == len(set(names))
    assert len(names) >= 20


def test_established_renderings_contract_case(contract_source, fixture_case: str) -> None:
    case = _case(_fixture(contract_source), fixture_case)
    got = anchor.extract_established_renderings(
        case["source_text"],
        case["target_text"],
        official_pairs=_pairs(case.get("official_pairs", [])),
        already_established=_pairs(case.get("already_established", [])),
    )
    assert got == _pairs(case["expected"]), case["name"]
    if "bounded_expected" in case:
        bounded = anchor.build_document_anchor(established_renderings=got)
        assert [item.as_pair() for item in bounded.established_renderings] == list(
            _pairs(case["bounded_expected"])
        )
        assert (
            len(bounded.established_renderings)
            == anchor.MAX_DOCUMENT_ANCHOR_ESTABLISHED_RENDERINGS
        )


# -- boundary matrix (no external checkout required) ---------------------------


def test_extract_document_anchor_index_bounds_and_empty_first_segment() -> None:
    segments = ["# 标题\n正文。", "第二段。"]
    assert anchor.extract_document_anchor(segments, 0).is_empty
    for bad in (-1, len(segments), 99):
        with pytest.raises(ValueError, match="current_index"):
            anchor.extract_document_anchor(segments, bad)


def test_topic_prefers_level_one_heading_and_falls_back_to_the_first_line() -> None:
    with_heading = ["前言\n# 指南\n正文。", "后文。"]
    extracted = anchor.extract_document_anchor(with_heading, 1)
    assert extracted.topic == "指南"
    assert extracted.section_heading == "指南"

    prose = ["- 前言之题\n正文没有标题。", "第二段。"]
    fallback = anchor.extract_document_anchor(prose, 1)
    assert fallback.topic == "前言之题"
    assert fallback.section_heading == ""


def test_section_path_overrides_the_heading_and_stops_at_its_bounds() -> None:
    segments = ["## 第一章\n正文。", "后文。"]
    extracted = anchor.extract_document_anchor(
        segments, 1, section_path=("卷一", "第一章")
    )
    assert extracted.section_heading == ""
    assert extracted.section_path == ("卷一", "第一章")
    assert "section_heading" not in extracted.as_prompt_dict()

    assert anchor.build_document_anchor(section_path=("一", "二", "三", "四")).section_path == (
        "一", "二", "三",
    )
    assert anchor.build_document_anchor(section_path=("一", "", "三")).section_path == ("一",)
    assert anchor.build_document_anchor(section_path=("甲" * 70, "乙" * 70)).section_path == (
        "乙" * 70,
    )
    assert anchor.build_document_anchor(section_path=("丙" * 130,)).section_path == (
        "丙" * 120,
    )


def test_active_entities_need_two_mentions_and_rank_by_count_then_recency() -> None:
    segments = [
        "Camellya 出现。",
        "Camellya 与 Jinhsi 一次，The The。",
        "《心》 和 《心》 再来。",
        "当前段。",
    ]
    extracted = anchor.extract_document_anchor(segments, 3)
    # Camellya and 心 both appear twice; 心 first appears later, so it wins the
    # tie. Jinhsi appears once, and The is an English function word.
    assert extracted.active_entities == ("心", "Camellya")

    more_frequent = anchor.extract_document_anchor(
        ["Rover Rover Rover。", "《心》 《心》。", "当前。"], 2
    )
    assert more_frequent.active_entities == ("Rover", "心")


def test_renderings_dedupe_by_casefold_grade_human_and_cap_at_twelve() -> None:
    built = anchor.build_document_anchor(
        established_renderings=[
            ("Alpha", "auto-one"),
            ("alpha", "auto-two"),
            ("ALPHA", "Human", "human"),
            ("Alpha", "Human-two", "human"),
        ]
    )
    assert [(r.source, r.target, r.authority) for r in built.established_renderings] == [
        ("ALPHA", "Human", "human")
    ]

    many = anchor.build_document_anchor(
        established_renderings=[
            (f"Character{index}", f"角色{index}") for index in range(12)
        ]
        + [("岁主", "Sentinel", "human")]
    )
    assert len(many.established_renderings) == 12
    assert many.established_renderings[0].as_prompt_dict() == {
        "source": "岁主",
        "target": "Sentinel",
        "authority": "human",
    }


def test_total_scalar_budget_truncates_renderings_and_profiles() -> None:
    built = anchor.build_document_anchor(
        topic="题" * 120,
        active_entities=("甲" * 60, "乙" * 60),
        established_renderings=[
            ("源" * 58 + f"{index:02d}", "目" * 58 + f"{index:02d}")
            for index in range(12)
        ],
    )
    # Base 120 + 60 + 60 = 240; each pair costs 120, so four pairs fit exactly.
    assert len(built.established_renderings) == 4
    assert built.scalar_count == 720

    profiles = anchor.build_document_anchor(
        entity_profiles=[
            {
                "name": f"人{index}" + "名" * 25,
                "rendering": "译" * 25,
                "pronoun": "she",
                "address": "称" * 24,
            }
            for index in range(8)
        ]
    )
    # Each profile costs 27 + 25 + 3 + 24 = 79; two fit (158), a third exceeds 180.
    assert len(profiles.entity_profiles) == 2
    assert sum(profile.scalar_count() for profile in profiles.entity_profiles) == 158

    seven = anchor.build_document_anchor(
        entity_profiles=[{"name": f"N{index}"} for index in range(8)]
    )
    assert len(seven.entity_profiles) == 6

    dedup = anchor.build_document_anchor(
        entity_profiles=[
            {"name": "Straße", "rendering": "Strasse", "pronoun": "she", "address": ""},
            {"name": "STRASSE", "rendering": "Street", "pronoun": "", "address": "大人"},
            {"name": "今汐", "pronoun": "xe", "address": " 令尹 "},
        ]
    )
    assert [profile.as_prompt_dict() for profile in dedup.entity_profiles] == [
        {"name": "Straße", "rendering": "Strasse", "pronoun": "she"},
        {"name": "今汐", "address": "令尹"},
    ]


def test_surrogates_and_nul_are_cleaned_from_anchor_fields() -> None:
    built = anchor.build_document_anchor(
        topic="\ud800题\x00",
        section_heading="标\udc00题",
        active_entities=("\x00实\ud800", "实体"),
        established_renderings=[("源\x00", "译\ud800")],
        section_path=("卷\ud800",),
        entity_profiles=[
            {
                "name": "名\x00",
                "rendering": "R\ud800",
                "pronoun": "she",
                "address": "大\x00人",
            }
        ],
    )
    assert built.topic == "题"
    assert built.section_path == ("卷",)
    assert built.active_entities == ("实", "实体")
    assert [(r.source, r.target) for r in built.established_renderings] == [("源", "译")]
    assert [(p.name, p.rendering, p.address) for p in built.entity_profiles] == [
        ("名", "R", "大人")
    ]
    heading_only = anchor.build_document_anchor(section_heading="标\udc00题")
    assert heading_only.section_heading == "标题"

    assert anchor.extract_established_renderings(
        "巡游者\x00：站住。", "Rover: Stop."
    ) == (("巡游者", "Rover"),)
    assert anchor.extract_established_renderings(None, "Heart") == ()  # type: ignore[arg-type]


@pytest.mark.parametrize(
    ("kwargs", "match"),
    [
        (
            {"topic": "题" * (anchor.MAX_DOCUMENT_ANCHOR_TOPIC_SCALARS + 1)},
            "topic exceeds",
        ),
        (
            {
                "section_heading": "节"
                * (anchor.MAX_DOCUMENT_ANCHOR_HEADING_SCALARS + 1)
            },
            "section_heading exceeds",
        ),
        (
            {
                "established_renderings": tuple(
                    (f"源{i}", f"目{i}")
                    for i in range(anchor.MAX_DOCUMENT_ANCHOR_ESTABLISHED_RENDERINGS + 1)
                )
            },
            "established_renderings",
        ),
        ({"section_path": ("一", "二", "三", "四")}, "section_path"),
        (
            {
                "entity_profiles": tuple(
                    {"name": f"名{i}"}
                    for i in range(anchor.MAX_DOCUMENT_ANCHOR_ENTITY_PROFILES + 1)
                )
            },
            "entity_profiles",
        ),
        ({"established_renderings": (("源", "译", "machine"),)}, "authority"),
        ({"established_renderings": (("\ud800", "译"),)}, "surrogate"),
        (
            {
                "topic": "题" * 120,
                "section_heading": "节" * 120,
                "active_entities": ("实" * 60,),
            },
            "exceed",
        ),
    ],
)
def test_document_anchor_rejects_out_of_bounds_values(kwargs: dict, match: str) -> None:
    with pytest.raises(ValueError, match=match):
        anchor.DocumentAnchor(**kwargs)


def test_wide_and_legacy_projection_shapes() -> None:
    extracted = anchor.extract_document_anchor(
        [
            "# 卷一\n# 第一章\n《心》：《Heart》",
            "《心》又出现，Camellya Camellya。",
            "当前。",
        ],
        2,
        established_renderings=[
            (f"S{i}", f"T{i}") for i in range(10)
        ]
        + [("岁主", "Sentinel", "human")],
        section_path=("卷一", "第一章"),
        entity_profiles=[{"name": "今汐", "rendering": "Jinhsi", "pronoun": "she"}],
    )
    wide = knowledge.normalize_document_anchor(extracted.as_prompt_dict(), long_doc=True)
    legacy = knowledge.normalize_document_anchor(extracted.as_prompt_dict(), long_doc=False)
    assert wide is not None and legacy is not None
    assert wide["section_path"] == ["卷一", "第一章"]
    assert "section_heading" not in wide
    assert wide["established_renderings"][0] == {
        "source": "岁主",
        "target": "Sentinel",
        "authority": "human",
    }
    assert len(wide["established_renderings"]) == 11
    assert wide["entity_profiles"][0]["pronoun"] == "she"

    assert legacy["section_heading"] == "第一章"
    assert "section_path" not in legacy
    assert "entity_profiles" not in legacy
    assert "authority" not in legacy["established_renderings"][0]
    assert legacy["established_renderings"][0] == {
        "source": "岁主",
        "target": "Sentinel",
    }
    assert len(legacy["established_renderings"]) == knowledge.MAX_DOCUMENT_ANCHOR_RENDERINGS_LEGACY


def test_section_path_tracker_closes_sibling_subtrees_and_ignores_non_headings() -> None:
    tracker = anchor.SectionPathTracker()
    assert tracker.path == ()
    assert tracker.feed("## Part 1\r\n### Sub 1") == ("Part 1", "Sub 1")
    assert tracker.feed("plain line\r\nnot a heading") == ("Part 1", "Sub 1")
    assert tracker.feed("## Part 2") == ("Part 2",)
    assert tracker.feed("### Sub A\n#### Deep\n### Sub B") == ("Part 2", "Sub B")
    assert tracker.feed("#### L4\n##### L5\n###### L6") == ("L4", "L5", "L6")
    assert tracker.feed("## ") == ("L4", "L5", "L6")
    assert tracker.feed(123) == ("L4", "L5", "L6")  # type: ignore[arg-type]


# -- field-by-field parity with Core's document_anchor.py ----------------------


def _load_core_anchor(core_root: Path):
    package_name = "_core_checkout_wuwaterm"
    package = sys.modules.get(package_name)
    if package is None:
        package = types.ModuleType(package_name)
        package.__path__ = [str(core_root / "src" / "wuwaterm")]
        sys.modules[package_name] = package
    for name in ("native_kernel", "document_anchor"):
        full_name = f"{package_name}.{name}"
        module = sys.modules.get(full_name)
        if module is None:
            spec = importlib.util.spec_from_file_location(
                full_name, core_root / "src" / "wuwaterm" / f"{name}.py"
            )
            assert spec is not None and spec.loader is not None
            module = importlib.util.module_from_spec(spec)
            sys.modules[full_name] = module
            spec.loader.exec_module(module)
            setattr(package, name, module)
    return sys.modules[f"{package_name}.document_anchor"]


def _anchor_fields(value) -> tuple:
    return (
        value.topic,
        value.section_heading,
        tuple(value.active_entities),
        tuple(
            (rendering.source, rendering.target, rendering.authority)
            for rendering in value.established_renderings
        ),
        tuple(value.section_path),
        tuple(
            (profile.name, profile.rendering, profile.pronoun, profile.address)
            for profile in value.entity_profiles
        ),
        value.base_scalar_count,
        value.scalar_count,
        value.is_empty,
    )


def _generated_documents(count: int = 140) -> list[dict]:
    rng = random.Random(20261215)
    quoted = ["《无冠者》", "《今汐》", "“心之幻影”", "「回声」", "『深塔』"]
    latin = [
        "Camellya",
        "Jinhsi",
        "Rover",
        "Sentinel",
        "The",
        "This",
        "When",
        "However",
        "Deep",
        "Tower",
    ]
    headings = [
        "# 卷一",
        "## 第一章",
        "### 小节",
        "#### 细节",
        "# Part Two",
        "## 配队思路",
        "### ",
        "#  ",
        "  ## Indented",
    ]

    def random_segment() -> str:
        lines: list[str] = []
        for _ in range(rng.randint(1, 4)):
            if rng.random() < 0.35:
                lines.append(rng.choice(headings))
                continue
            pieces = [
                rng.choice(
                    [
                        "开场白。",
                        "The guide opens. This section explains.",
                        "今汐和",
                        "Rover 说道",
                        "  普通文本",
                        "- 列表项",
                        "1. 编号行",
                        "",
                    ]
                )
            ]
            if rng.random() < 0.6:
                pieces.append(rng.choice(quoted))
            if rng.random() < 0.6:
                pieces.append(rng.choice(latin))
            if rng.random() < 0.15:
                pieces.append("\x00" if rng.random() < 0.5 else "\ud800")
            lines.append(" ".join(pieces))
        return "\r\n".join(lines) if rng.random() < 0.25 else "\n".join(lines)

    def random_renderings() -> list[object]:
        items: list[object] = []
        for _ in range(rng.randint(0, 16)):
            source = rng.choice(
                [
                    "今汐",
                    "jinxi",
                    "JINXI",
                    "岁主",
                    "长" * 61,
                    "源\x00",
                    " ",
                    "《心》",
                    f"角色{rng.randint(0, 5)}",
                    "nonsense",
                ]
            )
            target = rng.choice(
                ["Jinhsi", "Sentinel", "译" * 61, "目\ud800", "", "目标"]
            )
            authority = rng.choice([None, "auto", "human", "bogus"])
            shape = rng.random()
            if shape < 0.25:
                if isinstance(source, str):
                    items.append((source, target) if authority is None else (source, target, authority))
                else:
                    items.append("nonsense")
            elif shape < 0.55:
                entry: dict[str, object] = {"source": source, "target": target}
                if authority is not None:
                    entry["authority"] = authority
                items.append(entry)
            else:
                items.append(
                    SimpleNamespace(
                        source=source,
                        target=target,
                        authority=authority if authority is not None else "auto",
                    )
                )
        return items

    def random_profiles() -> list[object]:
        items: list[object] = []
        for _ in range(rng.randint(0, 8)):
            name = rng.choice(["今汐", "JINXI", " 名字 ", "", "长" * 61, "名\x00"])
            rendering = rng.choice(["Jinhsi", "", " 译 ", "长" * 61, "译\ud800"])
            pronoun = rng.choice(["", "he", "she", "it", "they", "xe"])
            address = rng.choice(["", "令尹", " 大人 ", "长" * 25, "称\x00"])
            if rng.random() < 0.5:
                items.append(
                    {
                        "name": name,
                        "rendering": rendering,
                        "pronoun": pronoun,
                        "address": address,
                    }
                )
            else:
                items.append(
                    SimpleNamespace(
                        name=name,
                        rendering=rendering,
                        pronoun=pronoun,
                        address=address,
                    )
                )
        return items

    samples: list[dict] = []
    for _ in range(count):
        segments = [random_segment() for _ in range(rng.randint(1, 12))]
        if rng.random() < 0.2:
            segments[0] = "# 一级标题\r\n第一行"
            segments.insert(1, "第0段内容。")
        section_path = ()
        if rng.random() < 0.5:
            section_path = tuple(
                rng.choice(
                    [
                        "卷一",
                        "第一部",
                        "长" * rng.randint(1, 50),
                        "",
                        "  trimmed  ",
                        "带\x00空",
                    ]
                )
                for _ in range(rng.randint(1, 5))
            )
        samples.append(
            {
                "segments": segments,
                "index": rng.randrange(len(segments)),
                "section_path": section_path,
                "renderings": random_renderings(),
                "profiles": random_profiles(),
                "raw": {
                    "topic": rng.choice(
                        ["今州", " 标题 ", "长" * 130, "\ud800题\x00", "", "题" * 120]
                    ),
                    "section_heading": rng.choice(
                        ["第一章", " 节 ", "节" * 130, "节\udc00", ""]
                    ),
                    "active_entities": [
                        rng.choice(["今汐", " 实体 ", "实" * 70, "\ud800实", "", "今汐"])
                        for _ in range(rng.randint(0, 10))
                    ],
                    "established_renderings": random_renderings(),
                    "section_path": section_path,
                    "entity_profiles": random_profiles(),
                },
            }
        )
    return samples


def test_document_anchor_matches_core_field_for_field(contract_source) -> None:
    core_root = contract_source("core")
    core = _load_core_anchor(core_root)
    documents = _generated_documents()
    assert len(documents) >= 100

    for sample in documents:
        segments = sample["segments"]
        index = sample["index"]
        renderings = tuple(sample["renderings"])
        profiles = tuple(sample["profiles"])
        section_path = tuple(sample["section_path"])

        local_anchor = anchor.extract_document_anchor(
            segments,
            index,
            established_renderings=renderings,
            section_path=section_path,
            entity_profiles=profiles,
        )
        core_anchor = core.extract_document_anchor(
            segments,
            index,
            established_renderings=renderings,
            section_path=section_path,
            entity_profiles=profiles,
        )
        assert _anchor_fields(local_anchor) == _anchor_fields(core_anchor)
        assert local_anchor.as_prompt_dict() == core_anchor.as_prompt_dict()

        local_tracker = anchor.SectionPathTracker()
        core_tracker = core.SectionPathTracker()
        for segment in segments:
            assert local_tracker.feed(segment) == core_tracker.feed(segment)
            assert local_tracker.path == core_tracker.path

        raw = sample["raw"]
        local_built = anchor.build_document_anchor(
            topic=raw["topic"],
            section_heading=raw["section_heading"],
            active_entities=tuple(raw["active_entities"]),
            established_renderings=tuple(raw["established_renderings"]),
            section_path=tuple(raw["section_path"]),
            entity_profiles=tuple(raw["entity_profiles"]),
        )
        core_built = core.build_document_anchor(
            topic=raw["topic"],
            section_heading=raw["section_heading"],
            active_entities=tuple(raw["active_entities"]),
            established_renderings=tuple(raw["established_renderings"]),
            section_path=tuple(raw["section_path"]),
            entity_profiles=tuple(raw["entity_profiles"]),
        )
        assert _anchor_fields(local_built) == _anchor_fields(core_built)
        assert local_built.as_prompt_dict() == core_built.as_prompt_dict()


def test_established_renderings_harvest_matches_core(contract_source) -> None:
    core_root = contract_source("core")
    core = _load_core_anchor(core_root)
    cases = [
        ("巡游者：站住。\n守岸人：退后。", "Rover: Stop.\nShorekeeper: Fall back.", (), ()),
        ("他提到了《无冠者》这个名字，然后转身离开。", 'He mentioned "Crownless" by name and turned away.', (), ()),
        (
            "今汐见到了《无冠者》。",
            'Jinhsi saw "Crownless".\nThen nothing happened.',
            (("今汐", "Jinhsi"),),
            (),
        ),
        (
            "心：你好吗？",
            "Heart: how are you?",
            (("心", "Hsin"),),
            (("心", "Hsin"),),
        ),
        ("\ud800", "Heart: here.", (), ()),
        ("心\x00：来了。", "Heart: here.", (("心", "Hsin"),), ((" 洛宁 ", " Loning "),)),
    ]
    for source, target, official, already in cases:
        assert anchor.extract_established_renderings(
            source,
            target,
            official_pairs=official,
            already_established=already,
        ) == core.extract_established_renderings(
            source,
            target,
            official_pairs=official,
            already_established=already,
        )
