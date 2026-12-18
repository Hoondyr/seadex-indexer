import pytest

from app import ab, seadex

GIB = 1024 ** 3

# Synthetic search response - made-up content in the shape the code reads
SAMPLE = {
    "Results": 2,
    "Pagination": {"Current": 1, "Max": 1.0},
    "Matches": 2,
    "Groups": [
        {
            "ID": 900,
            "CategoryName": "Manga",
            "FullName": "Some Manga - Manga&nbsp;&nbsp;[2020]",
            "GroupName": "Manga",
            "SeriesName": "Some Manga",
            "Year": "2020",
            "Torrents": [{
                "ID": 9001, "EditionData": {"EditionTitle": "Volumes 01-02"},
                "RawDownMultiplier": 1.0, "RawUpMultiplier": 1.0,
                "Link": "https://example.invalid/torrent/9001/download/PASSKEY",
                "Property": "Translated  (Someone)", "Seeders": 1, "Leechers": 0,
                "Size": 1000, "FileCount": 1,
                "FileList": [{"filename": "v01.cbz", "size": 1000}],
                "UploadTime": "2024-01-01 00:00:00",
            }],
        },
        {
            "ID": 86576,
            "CategoryName": "Anime",
            "FullName": "Frieren: Beyond Journey&#39;s End - TV Series&nbsp;&nbsp;[2023]",
            "GroupName": "TV Series",
            "SeriesName": "Frieren: Beyond Journey&#39;s End",
            "Year": "2023",
            "Torrents": [
                {
                    "ID": 1167293, "EditionData": {"EditionTitle": ""},
                    "RawDownMultiplier": 0.0, "RawUpMultiplier": 1.0,
                    "Link": "https://example.invalid/torrent/1167293/download/PASSKEY",
                    "Property": "Blu-ray | MKV | h264 | 1080p | FLAC 2.0 | Dual Audio | Softsubs (PMR) | Freeleech",
                    "Seeders": 40, "Leechers": 2, "Size": 201648714547, "FileCount": 2,
                    "FileList": [
                        {"filename": "Frieren - 01.mkv", "size": 7 * GIB},
                        {"filename": "Frieren - 02.mkv", "size": 7 * GIB},
                    ],
                    "UploadTime": "2025-04-20 06:07:45",
                },
                {
                    "ID": 1105146, "EditionData": {"EditionTitle": ""},
                    "RawDownMultiplier": 1.0, "RawUpMultiplier": 1.0,
                    "Link": "https://example.invalid/torrent/1105146/download/PASSKEY",
                    "Property": "Web | MKV | h264 | 848x480 | AAC 2.0 | Softsubs (SubsPlease)",
                    "Seeders": 3, "Leechers": 0, "Size": 5 * GIB, "FileCount": 1,
                    "FileList": [{"filename": "Frieren - 01 (480p).mkv", "size": 5 * GIB}],
                    "UploadTime": "2024-03-22 15:35:43",
                },
            ],
        },
    ],
}
TV_GROUP = SAMPLE["Groups"][1]
PMR = TV_GROUP["Torrents"][0]
META = {"abGroupId": 86576, "abTorrentId": 1167293, "alID": 154587, "best": True,
        "tags": [], "releaseGroup": "PMR", "features": 0}


# ── Parsing and release names ──────────────────────────────────────────────────

def test_parse_properties():
    assert ab._parse_properties(PMR["Property"]) == [
        "Blu-ray", "MKV", "h264", "1080p", "FLAC 2.0", "Dual Audio", "Softsubs (PMR)",
    ]
    assert ab._parse_properties("Translated  (Kirei Cake) | Free") == ["Translated (Kirei Cake)"]


def test_release_group_fallback():
    meta = {**META, "releaseGroup": ""}
    assert ab._release_group(meta, ["Web", "Softsubs (SubsPlease)"]) == "SubsPlease"
    assert ab._release_group(meta, ["Web", "MKV"]) == ""
    assert ab._release_group(META, ["Softsubs (Other)"]) == "PMR"


def test_build_title_tv():
    assert ab._build_title(TV_GROUP, PMR, META) == (
        "[PMR] Frieren: Beyond Journey's End "
        "[Blu-ray][MKV][h264][1080p][FLAC 2.0][Dual Audio][Softsubs (PMR)]"
    )


def test_build_title_movie_has_year():
    group = {"ID": 1, "GroupName": "Movie", "SeriesName": "Sword of the Stranger", "Year": "2007"}
    torrent = {**PMR, "Property": "Blu-ray | MKV | Softsubs (X)", "EditionData": None}
    title = ab._build_title(group, torrent, {**META, "releaseGroup": ""})
    assert title == "[X] Sword of the Stranger 2007 [Blu-ray][MKV][Softsubs (X)]"


def test_build_title_edition():
    torrent = {**PMR, "EditionData": {"EditionTitle": "Episodes 01-28"}}
    assert ab._build_title(TV_GROUP, torrent, META).startswith(
        "[PMR] Frieren: Beyond Journey's End Episodes 01-28 [Blu-ray]"
    )


def test_to_torrent_fields():
    t = ab._to_torrent(TV_GROUP, PMR, META)
    size = PMR["Size"]
    assert t["link"].endswith("/download/PASSKEY")
    assert t["downloadVolumeFactor"] == "0"
    assert t["uploadVolumeFactor"] == "1"
    assert t["minimumRatio"] == "1"
    assert t["minimumSeedTime"] == str(259200 + 18000 * (size // GIB))
    assert t["pubDate"] == "Sun, 20 Apr 2025 06:07:45 GMT"
    assert t["hash"] == ""
    assert t["viewUrl"] == f"{ab.BASE_URL}/torrents.php?id=86576&torrentid=1167293"
    assert t["size"] == str(size)
    assert t["seeders"] == "40"
    assert t["peers"] == "42"
    assert t["best"] is True


def test_to_torrent_bad_upload_time():
    assert ab._to_torrent(TV_GROUP, {**PMR, "UploadTime": "garbage"}, META)["pubDate"] == ""


def test_to_torrent_features_fallback():
    mapped = [{"name": f["filename"], "length": f["size"]} for f in PMR["FileList"]]
    assert ab._to_torrent(TV_GROUP, PMR, META)["features"] == seadex._count_features(mapped) == 2
    assert ab._to_torrent(TV_GROUP, PMR, {**META, "features": 3})["features"] == 3
