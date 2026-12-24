from address_entry import normalize_german_street, suggestion_matches
from capture_address_video import address_is_complete, extract_address_from_raw_json


def test_suggestion_matches_city_exact_trimmed():
    assert suggestion_matches("  Ebersbach  ", "ebersbach", is_street = False) is True
    assert suggestion_matches("Ebersbach an der Fils", "Ebersbach", is_street = False) is False


def test_suggestion_matches_german_street_variants():
    assert normalize_german_street("Diegelsbergerstr.") == "diegelsbergerstrasse"
    assert suggestion_matches("Diegelsbergerstraße", "Diegelsbergerstr.", is_street = True) is True
    assert suggestion_matches("Diegelsberger Str.", "Diegelsbergerstr.", is_street = True) is True
    assert suggestion_matches("Hauptstraße", "Hauptstrasse", is_street = True) is True
    assert suggestion_matches("Bahnhofstraße", "Hauptstraße", is_street = True) is False


def test_extract_address_from_raw_json():
    raw = {
        "postal_address": {
            "postcode": "73061",
            "city": "Ebersbach",
            "street": "Diegelsbergerstr.",
            "house_no": "24",
        }
    }
    parsed = extract_address_from_raw_json(raw)
    assert address_is_complete(parsed) is True
    assert parsed["postcode"] == "73061"
    assert parsed["house_no"] == "24"