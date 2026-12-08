"""MusicBrainz, Cover Art Archive and AcoustID code, with every
network call faked out."""

import argparse
import io
from argparse import Namespace
from pathlib import Path
from types import SimpleNamespace
from urllib.error import HTTPError

import pytest

from conftest import make_audio, needs_ffmpeg, write_queue

RELEASE = {"release": {
    "release-group": {"id": "group-1"},
    "artist-credit": [{"artist": {"id": "artist-1", "name": "Artist A"}}],
    "medium-list": [{"track-list": [
    {"position": "1", "recording": {
        "title": "First Song",
        "artist-credit": [{"artist": {"name": "Artist A"}}],
    }},
    {"position": "2", "recording": {
        "title": "Second Song",
        "artist-credit": [
            {"artist": {"name": "Artist A"}}, " feat. ",
            {"artist": {"name": "Guest"}},
        ],
    }},
]}],
}}


class FakeMusicBrainz:
    """Stands in for the musicbrainzngs module."""

    def __init__(self, releases=({"id": "mbid-1"},)):
        # Releases lacking a title or credit echo the search's.
        self.releases = list(releases)
        self.searches = []

    def set_useragent(self, *_args):
        pass

    def search_releases(self, artist, release, limit, strict=False):
        self.searches.append((artist, release))
        return {"release-list": [
            {"title": release, "artist-credit-phrase": artist, **found}
            for found in self.releases
        ]}

    def get_release_by_id(self, release_id, includes):
        assert release_id == "mbid-1"
        return RELEASE

    def get_release_group_by_id(self, group_id, includes):
        assert (group_id, includes) == ("group-1", ["tags"])
        return {"release-group": {"tag-list": [
            {"name": "seen live", "count": "9"},
            {"name": "hip hop", "count": "4"},
            {"name": "jazz", "count": "1"},
        ]}}

    def get_artist_by_id(self, artist_id, includes):
        assert (artist_id, includes) == ("artist-1", ["tags"])
        return {"artist": {"tag-list": [{"name": "funk", "count": "2"}]}}


class FakeAcoustid:
    """Stands in for the acoustid module."""

    class AcoustidError(Exception):
        pass

    class WebServiceError(AcoustidError):
        pass

    class NoBackendError(AcoustidError):
        pass

    def __init__(self, response, duration=180):
        self.response = response
        self.duration = duration
        self.lookup_durations = []

    def fingerprint_file(self, path):
        if isinstance(self.response, Exception):
            raise self.response
        return self.duration, "fp"

    def lookup(self, api_key, fp, duration, meta):
        assert (api_key, fp) == ("key", "fp")
        self.lookup_durations.append(duration)
        return self.response


@pytest.fixture
def fake_mb(mmf, monkeypatch):
    fake = FakeMusicBrainz()
    monkeypatch.setattr(mmf, "musicbrainzngs", fake)
    return fake


def acoustid_results(*scored_titles):
    return {"status": "ok", "results": [
        {"score": score, "recordings": [{"title": title}]}
        for score, title in scored_titles
    ]}


def jpeg_bytes():
    Image = pytest.importorskip("PIL.Image")
    buffer = io.BytesIO()
    Image.new("RGB", (10, 10), "red").save(buffer, "JPEG")
    return buffer.getvalue()


# ---------------------------------------------------------------------------
# MusicBrainz
# ---------------------------------------------------------------------------

def test_recognize_via_musicbrainz_text(mmf, fake_mb):
    assert mmf.recognize_via_musicbrainz_text("Artist A", "Album") == {
        1: {"title": "First Song", "artists": ["Artist A"],
            "genre": "Hip Hop"},
        2: {"title": "Second Song", "artists": ["Artist A", "Guest"],
            "genre": "Hip Hop"},
    }
    assert fake_mb.searches == [("Artist A", "Album")]


def test_recognize_numbers_later_media_after_earlier_ones(mmf, fake_mb,
                                                          monkeypatch):
    def side(*titles):
        return {"track-list": [
            {"position": str(i), "recording": {"title": title}}
            for i, title in enumerate(titles, 1)
        ]}
    release = {"release": {"medium-list": [
        side("A1", "A2", "A3"), side("B1", "B2"),
    ]}}
    monkeypatch.setattr(fake_mb, "get_release_by_id",
                        lambda _id, includes: release)
    track_map = mmf.recognize_via_musicbrainz_text("Artist A", "Album")
    assert {pos: data["title"] for pos, data in track_map.items()} == {
        1: "A1", 2: "A2", 3: "A3", 4: "B1", 5: "B2",
    }


def test_genre_falls_back_to_artist_tags(mmf, fake_mb, monkeypatch):
    monkeypatch.setattr(fake_mb, "get_release_group_by_id",
                        lambda _id, includes: {"release-group": {}})
    track_map = mmf.recognize_via_musicbrainz_text("Artist A", "Album")
    assert track_map[1]["genre"] == "Funk"


def test_genre_lookup_failure_keeps_tracks(mmf, fake_mb, monkeypatch,
                                           capsys):
    def fail(_id, includes):
        raise OSError("down")
    monkeypatch.setattr(fake_mb, "get_release_group_by_id", fail)
    monkeypatch.setattr(fake_mb, "get_artist_by_id", fail)
    track_map = mmf.recognize_via_musicbrainz_text("Artist A", "Album")
    assert track_map[2]["title"] == "Second Song"
    assert track_map[2]["genre"] is None
    assert "tag lookup failed" in capsys.readouterr().err


@pytest.mark.parametrize("tag, expected", [
    ("rock", "Rock"),
    ("drum and bass", "Drum and Bass"),
    ("r&b", "R&B"),
    ("hip-hop", "Hip-Hop"),
    ("rock 'n' roll", "Rock 'n' Roll"),
    ("the the", "The the"),
])
def test_format_genre(mmf, tag, expected):
    assert mmf.format_genre(tag) == expected


@pytest.mark.parametrize("existing, genre, expected", [
    (None, "Rock", "Rock"),
    ("  ", "Rock", "Rock"),
    ("Jazz", "Rock", None),   # existing genres are kept
    (None, None, None),
])
def test_queue_genre(mmf, existing, genre, expected):
    updates = {}
    mmf.queue_genre(updates, {"genre": existing}, genre)
    assert updates.get("genre") == expected


def test_recognize_no_release(mmf, fake_mb):
    fake_mb.releases = []
    assert mmf.recognize_via_musicbrainz_text("X", "Y") is None


def test_find_release_skips_results_not_matching_folders(mmf, fake_mb):
    fake_mb.releases = [
        {"id": "jam-jam", "title": "Jam Jam",
         "artist-credit-phrase": "Adama Dicko"},
        {"id": "pearl-jam", "title": "Pearl Jam",
         "artist-credit-phrase": "Pearl Jam"},
    ]
    assert mmf.find_release_id("Pearl Jam", "Pearl Jam") == "pearl-jam"
    fake_mb.releases = fake_mb.releases[:1]
    assert mmf.find_release_id("Pearl Jam", "Pearl Jam") is None
    assert len(fake_mb.searches) == 3  # strict, then loose, when unmatched


def release(release_id, primary_type, status, *track_counts):
    return {
        "id": release_id, "status": status,
        "release-group": {"primary-type": primary_type},
        "medium-list": [{"track-count": n} for n in track_counts],
    }


def test_find_release_prefers_closest_track_count(mmf, fake_mb):
    fake_mb.releases = [
        release("single", "Single", "Official", 2),
        release("bootleg", "Album", "Bootleg", 15),
        release("album", "Album", "Official", 15),
        release("double", "Album", "Official", 9, 9),
    ]
    assert mmf.find_release_id("A", "B", track_count=15) == "album"
    assert mmf.find_release_id("A", "B", track_count=17) == "double"
    assert mmf.find_release_id("A", "B", track_count=2) == "single"
    # Unknown count: the first official album.
    assert mmf.find_release_id("A", "B") == "album"


@pytest.mark.parametrize("filename_track, filename_title, expected", [
    (2, "whatever", 2),       # a filename track number wins
    (None, "second song", 2),  # else fuzzy title matching
    (None, "nothing like it", None),
])
def test_locate_track(mmf, fake_mb, filename_track, filename_title,
                      expected):
    track_map = mmf.album_tracks(
        "Artist A", "Album", Namespace(no_musicbrainz=False), {},
    )
    assert mmf.locate_track(
        track_map, filename_track, filename_title) == expected


def test_album_tracks_cached_and_optional(mmf, fake_mb):
    cache = {}
    args = Namespace(no_musicbrainz=False)
    mmf.album_tracks("A", "B", args, cache)
    mmf.album_tracks("A", "B", args, cache)
    assert fake_mb.searches == [("A", "B")]
    assert mmf.album_tracks(
        "A", "B", Namespace(no_musicbrainz=True), {}) is None


def test_apply_track_match(mmf):
    updates = {}
    match = {"title": "Second Song", "artists": ["Artist A", "Guest"]}
    mmf.apply_track_match(
        updates, {"title": "second song", "tracknumber": "1"}, 2, match,
    )
    assert updates == {"title": "Second Song", "tracknumber": "2"}


@pytest.mark.parametrize("existing, credited, expected", [
    (None, ["Artist A", "Guest"], "Artist A, Guest"),
    ("Artist A", ["Artist A", "Guest"], "Artist A, Guest"),
    ("Artist A, Old", ["Artist A"], "Artist A"),     # a match wins
    ("Artist A, Guest", ["Artist A", "Guest"], None),  # already right
    ("Artist A, Guest", None, None),  # unmatched keeps features
    ("Wrong, Guest", None, "Artist A"),
    (None, None, "Artist A"),
])
def test_queue_artist(mmf, existing, credited, expected):
    updates = {}
    mmf.queue_artist(updates, {"artist": existing}, "Artist A", credited)
    assert updates.get("artist") == expected


@needs_ffmpeg
def test_scan_queues_musicbrainz_changes_and_art(mmf, fake_mb, monkeypatch,
                                                 tmp_path):
    monkeypatch.setattr(mmf, "fetch_cover_art", lambda _id: jpeg_bytes())
    root = tmp_path / "root"
    make_audio(root / "Artist A" / "Album" / "02 - second.mp3",
               "-metadata", "title=old")
    queue = tmp_path / "q.yml"
    art_dir = tmp_path / "art"
    mmf.run_scan(Namespace(
        root=str(root), queue=str(queue), no_art=False,
        art_dir=str(art_dir), art_fn="art.jpg",
        musicbrainz_contact="me@example.com", no_musicbrainz=False,
        fields=None, subfolder=None,
    ))
    assert mmf.load_queue(queue) == {"Artist A/Album/02 - second.mp3": {
        "album": "Album", "artist": "Artist A, Guest", "genre": "Hip Hop",
        "title": "Second Song", "tracknumber": 2,
    }}
    assert (art_dir / "Artist A" / "Album" / "art.jpg").exists()


@needs_ffmpeg
def test_scan_only_queues_given_fields(mmf, fake_mb, monkeypatch, tmp_path):
    monkeypatch.setattr(mmf, "fetch_cover_art", lambda _id: jpeg_bytes())
    root = tmp_path / "root"
    make_audio(root / "Artist A" / "Album" / "02 - second.mp3",
               "-metadata", "title=old")
    make_audio(root / "Artist A" / "Album" / "01 - first song.mp3",
               "-metadata", "title=First Song", "-metadata", "genre=Rock")
    queue = tmp_path / "q.yml"
    art_dir = tmp_path / "art"
    mmf.run_scan(Namespace(
        root=str(root), queue=str(queue), no_art=False,
        art_dir=str(art_dir), art_fn="art.jpg",
        musicbrainz_contact="me@example.com", no_musicbrainz=False,
        fields=("genre", "title"), subfolder=None,
    ))
    assert mmf.load_queue(queue) == {
        "Artist A/Album/01 - first song.mp3": {
            "genre": "Rock", "title": "First Song",
        },
        "Artist A/Album/02 - second.mp3": {
            "genre": "Hip Hop", "title": "Second Song",
        },
    }
    assert not art_dir.exists()  # --fields skips album art


@needs_ffmpeg
def test_scan_only_folder_fields_skips_musicbrainz(mmf, fake_mb, tmp_path):
    root = tmp_path / "root"
    make_audio(root / "Artist A" / "Album" / "01 - first song.mp3",
               "-metadata", "album=Wrong")
    queue = tmp_path / "q.yml"
    mmf.run_scan(Namespace(
        root=str(root), queue=str(queue), no_art=True,
        musicbrainz_contact="me@example.com", no_musicbrainz=False,
        fields=("album",), subfolder=None,
    ))
    assert mmf.load_queue(queue) == {
        "Artist A/Album/01 - first song.mp3": {"album": "Album"},
    }
    assert fake_mb.searches == []


@needs_ffmpeg
def test_scan_subfolder_queues_every_file_in_it(mmf, fake_mb, tmp_path):
    root = tmp_path / "root"
    for rel in ("Artist A/Album/01 - a.mp3", "Artist A/Other/01 - b.mp3",
                "Artist B/Album/01 - c.mp3"):
        make_audio(root / rel, "-metadata",
                   f"album={Path(rel).parent.name}")
    queue = tmp_path / "q.yml"

    def scan(subfolder):
        mmf.run_scan(Namespace(
            root=str(root), queue=str(queue), no_art=True,
            musicbrainz_contact="me@example.com", no_musicbrainz=False,
            fields=("album",), subfolder=subfolder,
        ))
        return mmf.load_queue(queue)

    assert scan(None) == {}  # every album tag is already right
    assert scan("Artist A") == {
        "Artist A/Album/01 - a.mp3": {"album": "Album"},
        "Artist A/Other/01 - b.mp3": {"album": "Other"},
    }
    assert set(scan(str(root / "Artist A" / "Other"))) == {
        "Artist A/Other/01 - b.mp3",
    }


def test_scan_fields_arg(mmf):
    parser = mmf.build_arg_parser()
    args = parser.parse_args(["scan", "r", "--fields", "title, genre"])
    assert args.fields == ("title", "genre")
    assert parser.parse_args(["scan", "r"]).fields is None
    with pytest.raises(SystemExit):
        parser.parse_args(["scan", "r", "--fields", "year"])


def test_only_arg_sets_subfolder(mmf):
    parser = mmf.build_arg_parser()
    args = parser.parse_args(["scan", "r", "--only", "Eagles"])
    assert args.subfolder == "Eagles"
    assert parser.parse_args(["rename", "r", "%%title"]).subfolder is None


@needs_ffmpeg
def test_scan_queues_existing_tags_when_unmatched(mmf, tmp_path, capsys):
    root = tmp_path / "root"
    make_audio(root / "Artist A" / "Album" / "03 - song.mp3",
               "-metadata", "title=Song", "-metadata", "artist=Artist A",
               "-metadata", "album=Album", "-metadata", "track=3")
    queue = tmp_path / "q.yml"
    mmf.run_scan(Namespace(
        root=str(root), queue=str(queue), no_art=True,
        musicbrainz_contact="me@example.com", no_musicbrainz=True,
        fields=None, subfolder=None,
    ))
    assert mmf.load_queue(queue) == {"Artist A/Album/03 - song.mp3": {
        "album": "Album", "artist": "Artist A", "genre": None,
        "title": "Song", "tracknumber": 3,
    }}
    assert "  genre: null\n" in queue.read_text(encoding="utf-8")
    assert "queuing its existing tags" in capsys.readouterr().err


@needs_ffmpeg
def test_scan_writes_null_genre_for_untagged_albums(mmf, fake_mb,
                                                    monkeypatch, tmp_path):
    monkeypatch.setattr(fake_mb, "get_release_group_by_id",
                        lambda _id, includes: {"release-group": {}})
    monkeypatch.setattr(fake_mb, "get_artist_by_id",
                        lambda _id, includes: {"artist": {}})
    root = tmp_path / "root"
    make_audio(root / "Artist A" / "Album" / "01 - first song.mp3")
    queue = tmp_path / "q.yml"
    mmf.run_scan(Namespace(
        root=str(root), queue=str(queue), no_art=True,
        musicbrainz_contact="me@example.com", no_musicbrainz=False,
        fields=None, subfolder=None,
    ))
    text = queue.read_text(encoding="utf-8")
    assert "  genre: null\n" in text
    assert mmf.load_queue(queue)["Artist A/Album/01 - first song.mp3"][
        "title"] == "First Song"


@needs_ffmpeg
def test_scan_numbers_disc_folders_across_the_album(mmf, fake_mb,
                                                    tmp_path, answer,
                                                    capsys):
    root = tmp_path / "root"
    make_audio(root / "Artist A" / "Album (Disc 1)" / "01 - first song.mp3",
               "-metadata", "title=First Song", "-metadata", "track=1")
    make_audio(root / "Artist A" / "Album (Disc 2)" / "01 - second song.mp3",
               "-metadata", "title=Second Song", "-metadata", "track=1")
    queue = tmp_path / "q.yml"
    mmf.run_scan(Namespace(
        root=str(root), queue=str(queue), no_art=True,
        musicbrainz_contact="me@example.com", no_musicbrainz=False,
        fields=None, subfolder=None,
    ))
    entries = mmf.load_queue(queue)
    assert fake_mb.searches == [("Artist A", "Album")]
    assert entries["Artist A/Album (Disc 1)/01 - first song.mp3"][
        "tracknumber"] == 1
    assert entries["Artist A/Album (Disc 2)/01 - second song.mp3"] == {
        "album": "Album", "artist": "Artist A, Guest", "genre": "Hip Hop",
        "title": "Second Song", "tracknumber": 2,
    }
    capsys.readouterr()

    answer("2")
    mmf.run_check_step(Namespace(queue=queue))
    out = capsys.readouterr().out
    assert "filename doesn't match" not in out
    assert "No inconsistencies found" in out


def test_album_identity(mmf, tmp_path):
    artist = tmp_path / "Artist"
    for disc, count in (("Album (Disc 1)", 5), ("album (disc 2)", 1)):
        (artist / disc).mkdir(parents=True)
        for i in range(count):
            (artist / disc / f"{i + 1:02} - x.mp3").touch()
    (artist / "Album (Disc 1)" / "cover.jpg").touch()
    (artist / "Solo (Disc 1)").mkdir()
    assert mmf.album_identity(artist / "Album (Disc 1)") == ("Album", 0)
    assert mmf.album_identity(artist / "album (disc 2)") == ("album", 5)
    assert mmf.album_identity(artist / "Solo (Disc 1)") == (
        "Solo (Disc 1)", 0)


# ---------------------------------------------------------------------------
# Cover Art Archive
# ---------------------------------------------------------------------------

def test_fetch_cover_art_url(mmf, monkeypatch):
    requests = []

    def fake_urlopen(request, timeout):
        requests.append(request)
        return io.BytesIO(b"img")

    monkeypatch.setattr(mmf, "urlopen", fake_urlopen)
    assert mmf.fetch_cover_art("mbid-1") == b"img"
    assert requests[0].full_url == \
        "https://coverartarchive.org/release/mbid-1/front"


def test_download_album_art_resizes(mmf, fake_mb, monkeypatch, tmp_path):
    Image = pytest.importorskip("PIL.Image")
    monkeypatch.setattr(mmf, "fetch_cover_art", lambda _id: jpeg_bytes())
    mmf.download_album_art("A", "B", tmp_path, "art.jpg")
    with Image.open(tmp_path / "art.jpg") as image:
        assert image.size == mmf.ALBUM_ART_SIZE


def test_download_album_art_missing(mmf, fake_mb, monkeypatch, tmp_path,
                                    capsys):
    def not_found(_id):
        raise HTTPError("url", 404, "Not Found", {}, None)
    monkeypatch.setattr(mmf, "fetch_cover_art", not_found)
    mmf.download_album_art("A", "B", tmp_path, "art.jpg")
    assert "No cover art available for A/B" in capsys.readouterr().err
    assert not (tmp_path / "art.jpg").exists()


# ---------------------------------------------------------------------------
# AcoustID
# ---------------------------------------------------------------------------

def test_acoustid_titles_filter_low_scores(mmf, monkeypatch):
    monkeypatch.setattr(mmf, "acoustid", FakeAcoustid(acoustid_results(
        (0.9, "Reckoner (Live)"), (0.2, "Unlikely"),
    )))
    assert mmf.acoustid_recording_titles("x.mp3", "key") == [
        "Reckoner (Live)"]
    assert mmf.check_fingerprint_title("x.mp3", "key", "Reckoner")[0]


def test_acoustid_error_status(mmf, monkeypatch):
    fake = FakeAcoustid({"status": "error", "error": {"message": "bad"}})
    monkeypatch.setattr(mmf, "acoustid", fake)
    with pytest.raises(fake.WebServiceError, match="bad"):
        mmf.acoustid_recording_titles("x.mp3", "key")


def test_acoustid_per_file_error_doesnt_abort(mmf, monkeypatch):
    fake = FakeAcoustid({"status": "error", "error": {
        "code": 3, "message": "invalid fingerprint"}})
    monkeypatch.setattr(mmf, "acoustid", fake)
    with pytest.raises(fake.AcoustidError) as raised:
        mmf.acoustid_recording_titles("x.mp3", "key")
    assert not isinstance(raised.value, fake.WebServiceError)


def test_acoustid_zero_duration_falls_back_to_mutagen(mmf, monkeypatch):
    fake = FakeAcoustid(acoustid_results((0.9, "Song")), duration=0)
    monkeypatch.setattr(mmf, "acoustid", fake)
    audio = SimpleNamespace(info=SimpleNamespace(length=201.5))
    monkeypatch.setattr(mmf, "load_track", lambda _path: ("easy", audio))
    assert mmf.acoustid_recording_titles("x.mp3", "key") == ["Song"]
    assert fake.lookup_durations == [201.5]

    audio.info.length = 0
    with pytest.raises(fake.AcoustidError, match="duration"):
        mmf.acoustid_recording_titles("x.mp3", "key")


def fingerprint(mmf, tmp_path, queue_text):
    root = tmp_path / "root"
    for name in ("a.mp3", "b.mp3"):
        (root / "A" / "B").mkdir(parents=True, exist_ok=True)
        (root / "A" / "B" / name).touch()
    queue = write_queue(tmp_path / "q.yml", queue_text)
    mmf.run_fingerprint(Namespace(
        root=str(root), queue=str(queue), acoustid_api_key="key",
    ))


def test_run_fingerprint_reports_mismatch(mmf, monkeypatch, tmp_path,
                                          capsys):
    monkeypatch.setattr(mmf, "acoustid", FakeAcoustid(acoustid_results(
        (0.9, "Pilot"),
    )))
    fingerprint(mmf, tmp_path, (
        "A/B/a.mp3: {title: Pilot}\n"
        "A/B/b.mp3: {title: Something Else}\n"
    ))
    out, err = capsys.readouterr()
    assert "[1/1] Fingerprinting A/B (2 track(s))...\n" in out
    assert "A/B/b.mp3: queued title 'Something Else' doesn't match" in err
    assert "A/B/a.mp3" not in err
    assert "2 track(s) fingerprinted, 1 mismatch(es)" in out


def test_run_fingerprint_corrects_title_keeping_was(mmf, monkeypatch,
                                                   tmp_path, capsys):
    monkeypatch.setattr(mmf, "acoustid", FakeAcoustid(acoustid_results(
        (0.9, "Pilot (Live) - Remastered 2011"),
    )))
    fingerprint(mmf, tmp_path, (
        "A/B/a.mp3:\n"
        "  title: Something Else  # was: Old Name\n"
        "  tracknumber: 1\n"
        "A/B/b.mp3:\n"
        "  title: 'Another # Thing'\n"
    ))
    out, err = capsys.readouterr()
    queue_text = (tmp_path / "q.yml").read_text(encoding="utf-8")
    assert "  title: Pilot  # was: Old Name\n" in queue_text
    assert "  tracknumber: 1\n" in queue_text
    assert "A/B/b.mp3:\n  title: Pilot\n" in queue_text
    assert "corrected to 'Pilot'" in err
    assert "2 mismatch(es), 2 corrected" in out


def test_run_fingerprint_aborts_without_fpcalc(mmf, monkeypatch, tmp_path,
                                               capsys):
    fake = FakeAcoustid(None)
    fake.response = fake.NoBackendError()
    monkeypatch.setattr(mmf, "acoustid", fake)
    fingerprint(mmf, tmp_path, "A/B/a.mp3: {title: Pilot}\n")
    assert "fpcalc/chromaprint not found" in capsys.readouterr().err


def test_run_fingerprint_needs_key(mmf, monkeypatch, capsys):
    monkeypatch.setattr(mmf, "acoustid", SimpleNamespace())
    mmf.run_fingerprint(Namespace(acoustid_api_key=None))
    assert "no AcoustID API key" in capsys.readouterr().err


def test_queue_album_art_skips_albums_with_art(mmf, fake_mb, monkeypatch,
                                               tmp_path):
    monkeypatch.setattr(mmf, "fetch_cover_art", lambda _id: jpeg_bytes())
    root = tmp_path / "root"
    (root / "A" / "Has Art").mkdir(parents=True)
    (root / "A" / "Has Art" / "art.jpg").write_bytes(b"mine")
    (root / "A" / "No Art").mkdir(parents=True)
    art_dir = tmp_path / "art"
    mmf.queue_album_art(root, art_dir, "art.jpg", "me@example.com")
    assert fake_mb.searches == [("A", "No Art")]
    assert (art_dir / "A" / "No Art" / "art.jpg").exists()
    assert not (art_dir / "A" / "Has Art").exists()


def test_apply_album_art_keeps_existing(mmf, tmp_path, capsys):
    root = tmp_path / "root"
    for album in ("Has Art", "No Art"):
        (root / "A" / album).mkdir(parents=True)
        queued = tmp_path / "art" / "A" / album / "art.jpg"
        queued.parent.mkdir(parents=True)
        queued.write_bytes(b"new")
    (root / "A" / "Has Art" / "art.jpg").write_bytes(b"mine")
    assert mmf.apply_album_art(root, tmp_path / "art") == 1
    assert (root / "A" / "Has Art" / "art.jpg").read_bytes() == b"mine"
    assert (root / "A" / "No Art" / "art.jpg").read_bytes() == b"new"
    assert "Keeping existing album art" in capsys.readouterr().out


@pytest.mark.parametrize("name", ["art.jpg", "cover.PNG", "folder.webp"])
def test_art_filename_accepts(mmf, name):
    assert mmf.art_filename(name) == name


@pytest.mark.parametrize("name, error", [
    ("dir/art.jpg", "plain filename"), ("", "plain filename"),
    ("cover", "no image extension"), ("cover.xyz", "can't save '.xyz'"),
])
def test_art_filename_rejects(mmf, name, error):
    with pytest.raises(argparse.ArgumentTypeError, match=error):
        mmf.art_filename(name)


@pytest.mark.parametrize("name, fmt", [
    ("art.jpg", "JPEG"), ("cover.png", "PNG"), ("folder.webp", "WEBP"),
])
def test_album_art_format_follows_extension(mmf, fake_mb, monkeypatch,
                                            tmp_path, name, fmt):
    Image = pytest.importorskip("PIL.Image")
    monkeypatch.setattr(mmf, "fetch_cover_art", lambda _id: jpeg_bytes())
    mmf.download_album_art("A", "B", tmp_path, name)
    with Image.open(tmp_path / name) as image:
        assert image.format == fmt


@needs_ffmpeg
def test_scan_with_custom_art_filename(mmf, fake_mb, monkeypatch,
                                       tmp_path):
    monkeypatch.setattr(mmf, "fetch_cover_art", lambda _id: jpeg_bytes())
    root = tmp_path / "root"
    make_audio(root / "A" / "Has Cover" / "01 - x.mp3")
    make_audio(root / "A" / "No Cover" / "01 - y.mp3")
    (root / "A" / "Has Cover" / "cover.png").write_bytes(b"mine")
    art_dir = tmp_path / "art"
    mmf.run_scan(Namespace(
        root=str(root), queue=str(tmp_path / "q.yml"), no_art=False,
        art_dir=str(art_dir), art_fn="cover.png",
        musicbrainz_contact="me@example.com", no_musicbrainz=True,
        fields=None, subfolder=None,
    ))
    assert sorted(p.relative_to(art_dir).as_posix()
                  for p in art_dir.rglob("*.*")) == ["A/No Cover/cover.png"]
