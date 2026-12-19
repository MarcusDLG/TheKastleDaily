from datetime import UTC, date, datetime, timedelta
from uuid import UUID

from app.selection import Candidate, allocate_slots, select_stories

CUTOFF = datetime(2026, 11, 25, 5, tzinfo=UTC)
WEIGHTS = {
    "motorsport": 15,
    "sim_racing": 10,
    "technology_ai": 13,
    "software_engineering": 10,
    "maker_fabrication": 12,
    "radio_comms": 6,
    "space": 6,
    "culinary": 5,
    "visual_craft": 4,
    "homelab": 5,
    "life_systems": 4,
    "sports": 10,
}


def candidate(number, category, *, age=0, article=None):
    return Candidate(
        UUID(int=article or number),
        UUID(int=number),
        f"Headline {number}",
        f"https://example.invalid/{number}",
        "Fixture",
        category,
        CUTOFF - timedelta(days=age),
    )


def test_editorial_weights_round_to_fifteen():
    assert allocate_slots(15, WEIGHTS) == dict(
        zip(WEIGHTS, (2, 1, 2, 1, 2, 1, 1, 1, 1, 1, 1, 1))
    )


def test_reserve_can_use_recent_archive_and_deduplicates_across_sections():
    plan = select_stories(
        [
            candidate(1, "motorsport"),
            candidate(2, "maker_fabrication", age=5, article=1),
            candidate(3, "motorsport", age=3),
            candidate(4, "technology_ai"),
            candidate(5, "other"),
        ],
        15,
        WEIGHTS,
        CUTOFF,
    )
    assert plan["coverage_floor_met"]
    assert plan["shortfall"] == 13
    assert [row["category"] for row in plan["stories"]] == [
        "technology_ai",
        "maker_fabrication",
    ]
    assert plan["stories"][1]["reserved"] and plan["stories"][1]["archived"]


def test_fresh_sim_story_takes_precedence_over_archived_maker():
    plan = select_stories(
        [candidate(2, "maker_fabrication", age=4), candidate(1, "sim_racing")],
        15,
        WEIGHTS,
        CUTOFF,
    )
    assert len(plan["stories"]) == 1
    assert plan["stories"][0]["category"] == "sim_racing"
    assert plan["stories"][0]["reserved"] and not plan["stories"][0]["archived"]


def test_tiny_edition_transfers_the_slot_to_preserve_coverage():
    plan = select_stories(
        [candidate(2, "maker_fabrication"), candidate(1, "technology_ai")], 1, WEIGHTS, CUTOFF
    )
    assert plan["coverage_floor_met"]
    assert plan["shortfall"] == 0
    assert plan["stories"][0]["category"] == "maker_fabrication"


def test_missing_reserve_reports_shortfall_and_ignores_future_or_stale_candidates():
    plan = select_stories(
        [
            candidate(1, "sim_racing", age=31),
            candidate(2, "maker_fabrication", age=-1),
            candidate(3, "motorsport"),
        ],
        15,
        WEIGHTS,
        CUTOFF,
    )
    assert not plan["coverage_floor_met"]
    assert plan["shortfall"] == 14
    assert [row["category"] for row in plan["stories"]] == ["motorsport"]


def test_pinned_candidates_lead_and_yield_slots():
    plan = select_stories(
        [
            candidate(1, "pinned"),
            candidate(2, "pinned", age=1),
            candidate(3, "motorsport"),
            candidate(4, "technology_ai"),
        ],
        4,
        WEIGHTS,
        CUTOFF,
    )
    assert plan["pinned"] == 2
    assert [row["category"] for row in plan["stories"]] == [
        "pinned",
        "pinned",
        "technology_ai",
        "motorsport",
    ]
    assert all(row["pinned"] for row in plan["stories"][:2])
    # the quota fill was allocated against the reduced target
    assert sum(row["target"] for row in plan["coverage"].values()) == 2


def test_pin_cap_and_recency_order():
    pins = [candidate(10 + i, "pinned", age=i) for i in range(6)]
    plan = select_stories(pins, 15, WEIGHTS, CUTOFF)
    assert plan["pinned"] == 3
    ages = [row["title"] for row in plan["stories"]]
    # freshest three pins, most recent first
    assert ages == ["Headline 10", "Headline 11", "Headline 12"]
    assert plan["pinned"] == 3


def test_pins_never_break_zero_target_fill():
    pins = [candidate(10 + i, "pinned") for i in range(3)]
    plan = select_stories(pins, 3, WEIGHTS, CUTOFF)
    assert plan["pinned"] == 3
    assert len(plan["stories"]) == 3
    assert all(row["target"] == 0 for row in plan["coverage"].values())


def test_expired_pins_are_not_selected():
    plan = select_stories([candidate(1, "pinned", age=40)], 15, WEIGHTS, CUTOFF)
    assert plan["pinned"] == 0
    assert plan["stories"] == []


def one_per_section():
    return [candidate(100 + index, category) for index, category in enumerate(WEIGHTS)]


def test_rotation_cycles_each_section_through_the_lead():
    leads = set()
    for seed in range(len(WEIGHTS)):
        plan = select_stories(one_per_section(), 15, WEIGHTS, CUTOFF, rotation_seed=seed)
        leads.add(plan["stories"][0]["category"])
    assert leads == set(WEIGHTS)


def test_consecutive_days_rotate_the_lead_by_one_section():
    seed = date(2026, 12, 9).toordinal()
    today = select_stories(one_per_section(), 15, WEIGHTS, CUTOFF, rotation_seed=seed)
    tomorrow = select_stories(
        one_per_section(), 15, WEIGHTS, CUTOFF, rotation_seed=seed + 1
    )
    categories = list(WEIGHTS)
    assert categories.index(tomorrow["stories"][0]["category"]) == (
        categories.index(today["stories"][0]["category"]) + 1
    ) % len(categories)


def test_rotation_is_deterministic_for_the_same_seed():
    first = select_stories(one_per_section(), 15, WEIGHTS, CUTOFF, rotation_seed=7)
    second = select_stories(one_per_section(), 15, WEIGHTS, CUTOFF, rotation_seed=7)
    assert first["stories"] == second["stories"]


def test_rotation_changes_order_not_content():
    base = select_stories(one_per_section(), 15, WEIGHTS, CUTOFF, rotation_seed=0)
    rotated = select_stories(one_per_section(), 15, WEIGHTS, CUTOFF, rotation_seed=5)
    assert sorted(base["stories"], key=lambda row: row["article_id"]) == sorted(
        rotated["stories"], key=lambda row: row["article_id"]
    )
    assert [row["article_id"] for row in base["stories"]] != [
        row["article_id"] for row in rotated["stories"]
    ]
    assert base["coverage"] == rotated["coverage"]


def test_pins_lead_at_any_rotation():
    candidates = [candidate(1, "pinned")] + one_per_section()
    for seed in range(len(WEIGHTS)):
        plan = select_stories(candidates, 15, WEIGHTS, CUTOFF, rotation_seed=seed)
        assert plan["stories"][0]["category"] == "pinned"


def test_rotation_seed_defaults_to_the_cutoff_date():
    implicit = select_stories(one_per_section(), 15, WEIGHTS, CUTOFF)
    explicit = select_stories(
        one_per_section(), 15, WEIGHTS, CUTOFF, rotation_seed=CUTOFF.date().toordinal()
    )
    assert implicit["stories"] == explicit["stories"]


def test_rotation_preserves_recency_order_within_sections():
    candidates = [
        candidate(1, "motorsport", age=1),
        candidate(2, "motorsport"),
        candidate(3, "technology_ai"),
    ]
    for seed in range(len(WEIGHTS)):
        plan = select_stories(candidates, 15, WEIGHTS, CUTOFF, rotation_seed=seed)
        titles = [row["title"] for row in plan["stories"]]
        assert titles.index("Headline 2") < titles.index("Headline 1")
