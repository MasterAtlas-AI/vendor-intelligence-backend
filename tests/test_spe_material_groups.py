"""SPE SAP material groups matched to MEL equipment names (no database)."""

import pytest

from app.modules.equipment.spe_material_groups import GROUPS, match_group


@pytest.mark.parametrize(
    ("name", "code"),
    [
        ("No.1 Sea Water Lift Pump", "SLP"),
        ("No.1  Seawater Lift Pump", "SLP"),
        ("No.2  Firewater Jockey Pump", "FWP"),
        ("Emergency Fire Pump", "FWP"),
        ("Emergency Diesel Generator Package", "EDG"),
        ("Slop Water Treatment Unit", "SWT"),
        ("No.2 Fresh Water Generator (Evaporator Type)", "FWG"),
        ("No. 1 H.F.O Purifier", "DOP"),
        ("Firewater Deluge Valve Cabinet - Flare Knock-Out Drum", "DV"),
        ("Instrument Air Compressor Package", "IAC"),
        ("MGPS (Reaction Tank Type)", "MGP"),
        ("Butterfly Valve", "VLV"),
        ("No.1 Gas Detector", "DETECTOR"),
        # the item is something else; the group word only describes it
        ("No.1  Main Engine L.O. Purifier Heater", None),
        ("Air Compressor Cooling Water Package (Closed)", None),
        ("No.1  Solenoid Valve Cabinet", None),
        ("Air Reservoir for Emergency Shut-off Valve", None),
        ("Fire Water Pump Diesel Engine", None),
        ("No.1 Oxygen Analyzer", None),
        ("Main L.O. Purifier", None),
    ],
)
def test_match_group(name: str, code: str | None) -> None:
    g = match_group(name)
    assert (g.code if g else None) == code


def test_groups_point_at_real_categories_and_are_unique() -> None:
    from app.modules.taxonomy.seed import flatten
    from app.modules.taxonomy.seed_data import EQUIPMENT

    known = {code for code, *_ in flatten(EQUIPMENT)}
    assert len({g.code for g in GROUPS}) == len(GROUPS)
    assert {g.category for g in GROUPS} <= known
