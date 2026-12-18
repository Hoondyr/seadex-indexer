import xml.etree.ElementTree as ET

import pytest

from app import torznab

NS = {"torznab": "http://torznab.com/schemas/2015/feed"}


def parse_items(xml: str) -> list[tuple[str, dict[str, str]]]:
    """(title, {torznab attr name: value}) for each item - also proves the XML is well-formed."""
    root = ET.fromstring(xml)
    return [
        (
            item.findtext("title"),
            {a.get("name"): a.get("value") for a in item.findall("torznab:attr", NS)},
        )
        for item in root.iter("item")
    ]


def only_title(xml: str) -> str:
    [(title, _)] = parse_items(xml)
    return title


# ── Sonarr season tag ──────────────────────────────────────────────────────────

@pytest.mark.parametrize("title, season, expected", [
    # Before the first quality marker
    ("[SubsPlease] Sousou no Frieren (01-28) (1080p) [Batch]", 1,
     "[SubsPlease] Sousou no Frieren S01 (01-28) (1080p) [Batch]"),
    ("[Group] Show v2 [1080p]", 1, "[Group] Show S01 v2 [1080p]"),
    ("Show Name (BD 1080p)", 1, "Show Name S01 (BD 1080p)"),
    # Before a bare episode range - "Show 01-12 S02" would parse as series "Show 01-12"
    ("[Group] Show 01-12 (BD 1080p)", 2, "[Group] Show S02 01-12 (BD 1080p)"),
    # No marker at all - appended
    ("[Group] Show Name", 3, "[Group] Show Name S03"),
    # Season already present - unchanged
    ("[Group] Show S01 (1080p)", 1, "[Group] Show S01 (1080p)"),
    ("[Group] Show S01E01-E12 (1080p)", 1, "[Group] Show S01E01-E12 (1080p)"),
    ("[Group] Show Season 2 (1080p)", 2, "[Group] Show Season 2 (1080p)"),
    ("[Group] Show 2nd Season (1080p)", 2, "[Group] Show 2nd Season (1080p)"),
    # Specials get no season tag
    ("[Group] Show OVA (1080p)", 0, "[Group] Show OVA (1080p)"),
])
def test_season_tag(make_torrent, title, season, expected):
    xml = torznab.build_results_xml([make_torrent(title=title)], "sonarr", season)
    assert only_title(xml) == f"{expected} [SeaDexBest]"


# ── Radarr year tag ────────────────────────────────────────────────────────────

@pytest.mark.parametrize("title, year, expected", [
    ("[Group] Kimi no Na wa. (BD 1080p HEVC)", 2016, "[Group] Kimi no Na wa. (2016) (BD 1080p HEVC)"),
    ("[Group] Movie (2016) (BD 1080p)", 2016, "[Group] Movie (2016) (BD 1080p)"),
    ("[Group] Movie (BD 1080p)", None, "[Group] Movie (BD 1080p)"),
])
def test_year_tag(make_torrent, title, year, expected):
    xml = torznab.build_results_xml([make_torrent(title=title)], "radarr", year=year)
    assert only_title(xml) == f"{expected} [SeaDexBest]"


# ── SeaDex tags ────────────────────────────────────────────────────────────────

def test_best_alt_and_compatibility_tags(make_torrent):
    torrents = [
        make_torrent(nyaaId="1", title="[A] Show S01 (1080p)", best=True),
        make_torrent(nyaaId="2", title="[B] Show S01 (1080p)", best=False,
                     tags=["Deband Required", "Misplaced Special"]),
    ]
    titles = [t for t, _ in parse_items(torznab.build_results_xml(torrents, "sonarr", 1))]
    assert titles == [
        "[A] Show S01 (1080p) [SeaDexBest]",
        # "Misplaced Special" is rewritten - Sonarr reads "Special" as season 0
        "[B] Show S01 (1080p) [SeaDexAlt] [Deband Required] [Mis-Spec]",
    ]


def test_special_characters_survive(make_torrent):
    title = '[Grp] Show "Quoted" & <Angled> S01 (1080p)'
    xml = torznab.build_results_xml([make_torrent(title=title)], "sonarr", 1)
    assert only_title(xml) == f"{title} [SeaDexBest]"


# ── Torznab attrs ──────────────────────────────────────────────────────────────

def test_sonarr_attrs(make_torrent):
    xml = torznab.build_results_xml(
        [make_torrent(features=0)], "sonarr", 1, id_attrs={"tvdbid": "424536"},
    )
    [(_, attrs)] = parse_items(xml)
    assert attrs["category"] == "5070"
    assert attrs["seeders"] == "105"
    assert attrs["peers"] == "119"
    assert attrs["infohash"] == "143ed15e5e3df072ae91adaeb149973a887590dd"
    assert attrs["tvdbid"] == "424536"  # Sonarr always gets the ID, whatever the file count


@pytest.mark.parametrize("features, has_ids", [
    (1, True),    # single movie
    (3, False),   # film collection batch - an ID match would grab it for one film
    (0, False),   # SeaDex has no file list
])
def test_radarr_id_attrs_only_for_single_movie(make_torrent, features, has_ids):
    xml = torznab.build_results_xml(
        [make_torrent(features=features)], "radarr", year=2016,
        id_attrs={"tmdbid": "372058", "imdb": "5311514"},
    )
    [(_, attrs)] = parse_items(xml)
    assert attrs["category"] == "2070"
    assert ("tmdbid" in attrs and "imdb" in attrs) is has_ids


def test_no_infohash_attr_without_hash(make_torrent):
    [(_, attrs)] = parse_items(torznab.build_results_xml([make_torrent(hash="")], "sonarr", 1))
    assert "infohash" not in attrs


# ── Other documents ────────────────────────────────────────────────────────────

def test_error_xml_escapes_description():
    root = ET.fromstring(torznab.error_xml('SeaDex said "no" & <left>'))
    assert root.tag == "error"
    assert root.get("code") == "900"
    assert root.get("description") == 'SeaDex said "no" & <left>'


def test_empty_feed_has_no_items():
    assert parse_items(torznab.empty_xml("sonarr")) == []


def test_prowlarr_test_feed_has_one_item():
    assert len(parse_items(torznab.prowlarr_test_xml("radarr"))) == 1


@pytest.mark.parametrize("mode, search_tag, params", [
    ("sonarr", "tv-search", "q,tvdbid,season,ep"),
    ("radarr", "movie-search", "q,tmdbid,imdbid"),
])
def test_caps(mode, search_tag, params):
    root = ET.fromstring(torznab.caps_xml(mode))
    search = root.find(f"searching/{search_tag}")
    assert search.get("available") == "yes"
    assert search.get("supportedParams") == params


# ── AB items and feed labels ───────────────────────────────────────────────────

def test_ab_item_attrs(make_torrent):
    t = make_torrent(downloadVolumeFactor="1", uploadVolumeFactor="1", minimumRatio="1", minimumSeedTime="277200")
    [(_, attrs)] = parse_items(torznab.build_results_xml([t], "sonarr", 1))
    assert attrs["downloadvolumefactor"] == "1"
    assert attrs["uploadvolumefactor"] == "1"
    assert attrs["minimumratio"] == "1"
    assert attrs["minimumseedtime"] == "277200"


def test_nyaa_item_unchanged(make_torrent):
    [(_, attrs)] = parse_items(torznab.build_results_xml([make_torrent()], "sonarr", 1))
    assert attrs["downloadvolumefactor"] == "0"
    assert attrs["uploadvolumefactor"] == "1"
    assert "minimumratio" not in attrs
    assert "minimumseedtime" not in attrs


def test_ab_caps_and_ping():
    assert 'title="SeaDex AB Sonarr"' in torznab.caps_xml("sonarr", "ab")
    assert 'title="SeaDex AB Radarr"' in torznab.caps_xml("radarr", "ab")
    ping = torznab.prowlarr_test_xml("radarr", "ab")
    assert "https://seadex.moe/ab/1" in ping
    assert "nyaa.si" not in ping
    assert len(parse_items(ping)) == 1
    assert torznab.caps_xml("sonarr") == torznab.caps_xml("sonarr", "nyaa")
    assert torznab.prowlarr_test_xml("sonarr") == torznab.prowlarr_test_xml("sonarr", "nyaa")
