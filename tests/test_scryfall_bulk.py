import json
import tempfile
from datetime import date, timedelta
from pathlib import Path

import responses as resp_lib

from manabot.api.scryfall_bulk import ScryfallBulk, download_oracle_cards

_BULK_META_URL = "https://api.scryfall.com/bulk-data"
_DOWNLOAD_URL = "https://data.scryfall.io/oracle-cards/oracle-cards-20260101.json"

_BULK_RESPONSE = {
    "data": [
        {
            "type": "oracle_cards",
            "updated_at": "2026-01-01T12:00:00+00:00",
            "download_uri": _DOWNLOAD_URL,
            "size": 1024,
        }
    ]
}

_CARDS_PAYLOAD = json.dumps([
    {
        "id": "abc",
        "name": "Lightning Bolt",
        "prices": {"usd": "1.25", "usd_foil": "3.00"},
        "legalities": {"vintage": "legal", "legacy": "legal", "modern": "legal",
                       "commander": "legal", "pioneer": "not_legal", "standard": "not_legal"},
    }
]).encode()


@resp_lib.activate
def test_download_oracle_cards_new_file():
    resp_lib.add(resp_lib.GET, _BULK_META_URL, json=_BULK_RESPONSE)
    resp_lib.add(resp_lib.GET, _DOWNLOAD_URL, body=_CARDS_PAYLOAD, content_type="application/json")

    with tempfile.TemporaryDirectory() as d:
        path = Path(d) / "oracle.json"
        result = download_oracle_cards(path)

    assert result is True


@resp_lib.activate
def test_download_oracle_cards_writes_data():
    resp_lib.add(resp_lib.GET, _BULK_META_URL, json=_BULK_RESPONSE)
    resp_lib.add(resp_lib.GET, _DOWNLOAD_URL, body=_CARDS_PAYLOAD, content_type="application/json")

    with tempfile.TemporaryDirectory() as d:
        path = Path(d) / "oracle.json"
        download_oracle_cards(path)
        cards = json.loads(path.read_text(encoding="utf-8"))

    assert cards[0]["name"] == "Lightning Bolt"


@resp_lib.activate
def test_download_oracle_cards_writes_meta_sidecar():
    resp_lib.add(resp_lib.GET, _BULK_META_URL, json=_BULK_RESPONSE)
    resp_lib.add(resp_lib.GET, _DOWNLOAD_URL, body=_CARDS_PAYLOAD, content_type="application/json")

    with tempfile.TemporaryDirectory() as d:
        path = Path(d) / "oracle.json"
        download_oracle_cards(path)
        meta = json.loads((path.with_name("oracle.meta.json")).read_text(encoding="utf-8"))

    assert meta["updated_at"] == "2026-01-01T12:00:00+00:00"


@resp_lib.activate
def test_download_oracle_cards_skips_when_current():
    """Should not re-download when the stored updated_at matches Scryfall's."""
    resp_lib.add(resp_lib.GET, _BULK_META_URL, json=_BULK_RESPONSE)

    with tempfile.TemporaryDirectory() as d:
        path = Path(d) / "oracle.json"
        path.write_bytes(_CARDS_PAYLOAD)
        meta_path = path.with_name("oracle.meta.json")
        meta_path.write_text(
            json.dumps({"updated_at": "2026-01-01T12:00:00+00:00"}),
            encoding="utf-8",
        )
        result = download_oracle_cards(path)

    assert result is False
    assert len(resp_lib.calls) == 1  # only the metadata request, no download


@resp_lib.activate
def test_download_oracle_cards_force_re_downloads():
    """force=True should re-download even if updated_at matches."""
    resp_lib.add(resp_lib.GET, _BULK_META_URL, json=_BULK_RESPONSE)
    resp_lib.add(resp_lib.GET, _DOWNLOAD_URL, body=_CARDS_PAYLOAD, content_type="application/json")

    with tempfile.TemporaryDirectory() as d:
        path = Path(d) / "oracle.json"
        path.write_bytes(_CARDS_PAYLOAD)
        meta_path = path.with_name("oracle.meta.json")
        meta_path.write_text(
            json.dumps({"updated_at": "2026-01-01T12:00:00+00:00"}),
            encoding="utf-8",
        )
        result = download_oracle_cards(path, force=True)

    assert result is True


def _write_bulk(cards: list[dict], tmp_dir: str) -> Path:
    path = Path(tmp_dir) / "oracle.json"
    path.write_text(json.dumps(cards), encoding="utf-8")
    return path


_BOLT = {
    "id": "abc",
    "name": "Lightning Bolt",
    "prices": {"usd": "1.25", "usd_foil": "3.00"},
    "legalities": {"vintage": "legal", "legacy": "legal", "modern": "legal",
                   "commander": "legal", "pioneer": "not_legal", "standard": "not_legal"},
}

_PLANEQUAKE = {
    "id": "def",
    "name": "Planequake",
    "prices": {"usd": "11.99", "usd_foil": None},
    "legalities": {"vintage": "not_legal", "legacy": "not_legal", "modern": "not_legal",
                   "commander": "not_legal", "pioneer": "not_legal", "standard": "not_legal"},
}

_DFC = {
    "id": "ghi",
    "name": "Bala Ged Recovery // Bala Ged Sanctuary",
    "layout": "modal_dfc",
    "prices": {"usd": "2.50", "usd_foil": None},
    "legalities": {"commander": "legal", "vintage": "legal", "legacy": "legal",
                   "modern": "legal", "pioneer": "not_legal", "standard": "not_legal"},
}

# Token card stored under the front-face name only (as in oracle_cards).
# ManaPool may append the token face: "Stoneforged Blade // Germ".
_TOKEN_STONEFORGED = {
    "id": "jkl",
    "name": "Stoneforged Blade",
    "layout": "token",
    "prices": {"usd": "0.25", "usd_foil": None},
    "legalities": {},
}


def test_is_sanctioned_legal_card():
    with tempfile.TemporaryDirectory() as d:
        bulk = ScryfallBulk(_write_bulk([_BOLT], d))
        assert bulk.is_sanctioned("Lightning Bolt") is True


def test_is_sanctioned_case_insensitive():
    with tempfile.TemporaryDirectory() as d:
        bulk = ScryfallBulk(_write_bulk([_BOLT], d))
        assert bulk.is_sanctioned("lightning bolt") is True


def test_is_not_sanctioned_playtest_card():
    with tempfile.TemporaryDirectory() as d:
        bulk = ScryfallBulk(_write_bulk([_PLANEQUAKE], d))
        assert bulk.is_sanctioned("Planequake") is False


def test_unknown_card_assumed_sanctioned():
    with tempfile.TemporaryDirectory() as d:
        bulk = ScryfallBulk(_write_bulk([], d))
        assert bulk.is_sanctioned("Totally Unknown Card") is True


def test_get_market_price_nonfoil():
    with tempfile.TemporaryDirectory() as d:
        bulk = ScryfallBulk(_write_bulk([_BOLT], d))
        assert bulk.get_market_price("Lightning Bolt") == 1.25


def test_get_market_price_foil():
    with tempfile.TemporaryDirectory() as d:
        bulk = ScryfallBulk(_write_bulk([_BOLT], d))
        assert bulk.get_market_price("Lightning Bolt", foil=True) == 3.00


def test_get_market_price_unknown_returns_none():
    with tempfile.TemporaryDirectory() as d:
        bulk = ScryfallBulk(_write_bulk([], d))
        assert bulk.get_market_price("Unknown Card") is None


def test_dfc_front_face_lookup():
    with tempfile.TemporaryDirectory() as d:
        bulk = ScryfallBulk(_write_bulk([_DFC], d))
        assert bulk.get_market_price("Bala Ged Recovery") == 2.50
        assert bulk.is_sanctioned("Bala Ged Recovery") is True


def test_missing_file_does_not_crash():
    bulk = ScryfallBulk(Path("/nonexistent/oracle.json"))
    assert bulk.is_sanctioned("Lightning Bolt") is True  # unknown → assumed sanctioned
    assert bulk.get_market_price("Lightning Bolt") is None
    assert bulk.available is False


# --- is_token ---

def test_is_token_simple():
    with tempfile.TemporaryDirectory() as d:
        bulk = ScryfallBulk(_write_bulk([_TOKEN_STONEFORGED], d))
        assert bulk.is_token("Stoneforged Blade") is True


def test_is_token_manapool_dfc_name():
    """ManaPool appends the token face; is_token must match on the front face alone."""
    with tempfile.TemporaryDirectory() as d:
        bulk = ScryfallBulk(_write_bulk([_TOKEN_STONEFORGED], d))
        assert bulk.is_token("Stoneforged Blade // Germ") is True


def test_is_token_normal_dfc_not_flagged():
    with tempfile.TemporaryDirectory() as d:
        bulk = ScryfallBulk(_write_bulk([_DFC], d))
        assert bulk.is_token("Bala Ged Recovery // Bala Ged Sanctuary") is False
        assert bulk.is_token("Bala Ged Recovery") is False


def test_is_token_unknown_card_returns_false():
    with tempfile.TemporaryDirectory() as d:
        bulk = ScryfallBulk(_write_bulk([], d))
        assert bulk.is_token("Unknown Card") is False


# --- is_recently_released ---

def _card_with_set(set_code: str, released_at: str) -> dict:
    return {
        "id": set_code,
        "name": f"Test Card {set_code}",
        "set": set_code,
        "released_at": released_at,
        "prices": {"usd": "1.00", "usd_foil": None},
        "legalities": {"vintage": "legal"},
    }


def test_recently_released_new_set():
    yesterday = (date.today() - timedelta(days=1)).isoformat()
    with tempfile.TemporaryDirectory() as d:
        bulk = ScryfallBulk(_write_bulk([_card_with_set("new1", yesterday)], d))
        assert bulk.is_recently_released("new1", days=30) is True


def test_recently_released_old_set():
    old = (date.today() - timedelta(days=60)).isoformat()
    with tempfile.TemporaryDirectory() as d:
        bulk = ScryfallBulk(_write_bulk([_card_with_set("old1", old)], d))
        assert bulk.is_recently_released("old1", days=30) is False


def test_recently_released_presale_set():
    """Future release dates (presale) are treated as recently released."""
    future = (date.today() + timedelta(days=5)).isoformat()
    with tempfile.TemporaryDirectory() as d:
        bulk = ScryfallBulk(_write_bulk([_card_with_set("pre1", future)], d))
        assert bulk.is_recently_released("pre1", days=30) is True


def test_recently_released_unknown_set_not_excluded():
    with tempfile.TemporaryDirectory() as d:
        bulk = ScryfallBulk(_write_bulk([], d))
        assert bulk.is_recently_released("zzz", days=30) is False


def test_recently_released_case_insensitive():
    yesterday = (date.today() - timedelta(days=1)).isoformat()
    with tempfile.TemporaryDirectory() as d:
        bulk = ScryfallBulk(_write_bulk([_card_with_set("MKM", yesterday)], d))
        assert bulk.is_recently_released("mkm", days=30) is True
        assert bulk.is_recently_released("MKM", days=30) is True


# --- is_playable_set ---

def _card_with_set_type(set_code: str, set_type: str) -> dict:
    return {
        "id": set_code,
        "name": f"Test Card {set_code}",
        "set": set_code,
        "set_type": set_type,
        "released_at": "2020-01-01",
        "prices": {"usd": "1.00", "usd_foil": None},
        "legalities": {"vintage": "legal"},
    }


def test_is_playable_set_normal_expansion():
    with tempfile.TemporaryDirectory() as d:
        bulk = ScryfallBulk(_write_bulk([_card_with_set_type("MIR", "expansion")], d))
        assert bulk.is_playable_set("MIR") is True


def test_is_playable_set_memorabilia_excluded():
    with tempfile.TemporaryDirectory() as d:
        bulk = ScryfallBulk(_write_bulk([_card_with_set_type("WC04", "memorabilia")], d))
        assert bulk.is_playable_set("WC04") is False


def test_is_playable_set_funny_excluded():
    with tempfile.TemporaryDirectory() as d:
        bulk = ScryfallBulk(_write_bulk([_card_with_set_type("UNH", "funny")], d))
        assert bulk.is_playable_set("UNH") is False


def test_is_playable_set_token_excluded():
    with tempfile.TemporaryDirectory() as d:
        bulk = ScryfallBulk(_write_bulk([_card_with_set_type("TAKH", "token")], d))
        assert bulk.is_playable_set("TAKH") is False


def test_is_playable_set_unknown_set_not_excluded():
    with tempfile.TemporaryDirectory() as d:
        bulk = ScryfallBulk(_write_bulk([], d))
        assert bulk.is_playable_set("ZZZ") is True


def test_is_playable_set_case_insensitive():
    with tempfile.TemporaryDirectory() as d:
        bulk = ScryfallBulk(_write_bulk([_card_with_set_type("WC04", "memorabilia")], d))
        assert bulk.is_playable_set("wc04") is False
        assert bulk.is_playable_set("WC04") is False


# Scryfall's bulk index now lists only gzipped JSONL (no plain-JSON download_uri).
_JSONL_URL = "https://data.scryfall.io/oracle-cards/oracle-cards-20261026.jsonl.gz"
_DEFAULT_JSONL_URL = "https://data.scryfall.io/default-cards/default-cards-20261026.jsonl.gz"
_JSONL_BULK_RESPONSE = {
    "data": [
        {"type": "oracle_cards", "updated_at": "2026-10-26T09:01:56+00:00",
         "jsonl_download_uri": _JSONL_URL},
        {"type": "default_cards", "updated_at": "2026-10-26T09:05:45+00:00",
         "jsonl_download_uri": _DEFAULT_JSONL_URL},
    ]
}


def _jsonl_gz(cards: list[dict]) -> bytes:
    import gzip
    return gzip.compress("\n".join(json.dumps(c) for c in cards).encode() + b"\n")


@resp_lib.activate
def test_download_oracle_cards_converts_jsonl_to_json_array():
    cards = [{"id": "a", "name": "Lightning Bolt"}, {"id": "b", "name": "Counterspell"}]
    resp_lib.add(resp_lib.GET, _BULK_META_URL, json=_JSONL_BULK_RESPONSE)
    resp_lib.add(resp_lib.GET, _JSONL_URL, body=_jsonl_gz(cards), content_type="application/gzip")

    with tempfile.TemporaryDirectory() as d:
        path = Path(d) / "oracle.json"
        assert download_oracle_cards(path) is True
        loaded = json.loads(path.read_text(encoding="utf-8"))
        meta = json.loads(path.with_name("oracle.meta.json").read_text(encoding="utf-8"))
        leftovers = sorted(p.name for p in Path(d).iterdir())

    assert [c["name"] for c in loaded] == ["Lightning Bolt", "Counterspell"]
    assert meta["updated_at"] == "2026-10-26T09:01:56+00:00"
    assert leftovers == ["oracle.json", "oracle.meta.json"]  # temp .jsonl.gz cleaned up


@resp_lib.activate
def test_download_default_cards_keeps_gzipped_jsonl():
    from manabot.api.scryfall_bulk import download_default_cards, iter_bulk_jsonl, read_bulk_meta

    cards = [{"id": "a", "name": "Lightning Bolt"}]
    resp_lib.add(resp_lib.GET, _BULK_META_URL, json=_JSONL_BULK_RESPONSE)
    resp_lib.add(resp_lib.GET, _DEFAULT_JSONL_URL, body=_jsonl_gz(cards), content_type="application/gzip")

    with tempfile.TemporaryDirectory() as d:
        path = Path(d) / "default_cards.jsonl.gz"
        assert download_default_cards(path) is True
        assert list(iter_bulk_jsonl(path)) == cards
        assert read_bulk_meta(path)["updated_at"] == "2026-10-26T09:05:45+00:00"
        # Second call: index says the same updated_at, so no re-download.
        assert download_default_cards(path) is False
    assert len(resp_lib.calls) == 3


def test_load_token_scryfall_ids(tmp_path):
    import gzip
    from manabot.api.scryfall_bulk import load_token_scryfall_ids
    cards = [
        {"id": "tok-1", "name": "Inkling", "layout": "token", "set_type": "token"},
        {"id": "tok-2", "name": "Inkling", "layout": "token", "set_type": "masters"},  # PLST-style
        {"id": "dft-1", "name": "Fractal // Inkling", "layout": "double_faced_token", "set_type": "token"},
        {"id": "emb-1", "name": "Tezzeret Emblem", "layout": "emblem", "set_type": "token"},
        {"id": "real-1", "name": "Lightning Bolt", "layout": "normal", "set_type": "core"},
        {"id": "real-2", "name": "Tokens of Folly", "layout": "normal", "set_type": "expansion"},
    ]
    path = tmp_path / "default_cards.jsonl.gz"
    with gzip.open(path, "wt", encoding="utf-8") as f:
        for c in cards:
            f.write(json.dumps(c) + "\n")
    assert load_token_scryfall_ids(path) == {"tok-1", "tok-2", "dft-1", "emb-1"}
    assert load_token_scryfall_ids(tmp_path / "missing.jsonl.gz") is None


# --- canonical_name (nightly buy list name check, no network)

def test_canonical_name_folds_accents_case_and_finds_front_face(tmp_path):
    cards = [
        {"name": "Dáin Ironfoot", "layout": "normal"},
        {"name": "Glóin the Mighty // Easy Pickings", "layout": "adventure"},
        {"name": "Charred Foyer // Warped Space", "layout": "split"},
    ]
    bulk = ScryfallBulk(_write_bulk(cards, tmp_path))
    assert bulk.canonical_name("Dain Ironfoot") == "Dáin Ironfoot"
    assert bulk.canonical_name("Gloin the MIghty") == "Glóin the Mighty // Easy Pickings"
    assert bulk.canonical_name("Charred Foyer/Warped Space") == "Charred Foyer // Warped Space"
    assert bulk.canonical_name("Not A Real Card") is None


def test_canonical_name_real_card_wins_over_split_card_front_half(tmp_path):
    cards = [{"name": "Bind // Liberate", "layout": "split"}, {"name": "Bind", "layout": "normal"}]
    bulk = ScryfallBulk(_write_bulk(cards, tmp_path))
    assert bulk.canonical_name("Bind") == "Bind"
    assert bulk.canonical_name("Bind // Liberate") == "Bind // Liberate"


def test_canonical_name_ignores_tokens(tmp_path):
    bulk = ScryfallBulk(_write_bulk([_TOKEN_STONEFORGED], tmp_path))
    assert bulk.canonical_name("Stoneforged Blade") is None


def test_canonical_name_without_file_is_none(tmp_path):
    assert ScryfallBulk(tmp_path / "missing.json").canonical_name("Lightning Bolt") is None


def test_edhrec_rank_by_name_and_front_face(tmp_path):
    cards = [
        {"name": "Sol Ring", "layout": "normal", "edhrec_rank": 1},
        {"name": "Fell the Profane // Fell Mire", "layout": "modal_dfc", "edhrec_rank": 204},
        {"name": "Bind // Liberate", "layout": "split", "edhrec_rank": 9000},
        {"name": "Bind", "layout": "normal", "edhrec_rank": 4000},
        {"name": "Unranked Card", "layout": "normal"},
    ]
    bulk = ScryfallBulk(_write_bulk(cards, tmp_path))
    assert bulk.edhrec_rank("sol ring") == 1
    assert bulk.edhrec_rank("Fell the Profane") == 204
    assert bulk.edhrec_rank("Fell the Profane // Fell Mire") == 204
    assert bulk.edhrec_rank("Bind") == 4000
    assert bulk.edhrec_rank("Unranked Card") is None
    assert bulk.edhrec_rank("Not A Card") is None
