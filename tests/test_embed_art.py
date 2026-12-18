"""Tests for `--embedArt`, the cover-art embedder (the 6.7.0 fold of
scripts/slipcover.py, now a launcher). The brain is modes/artwork.py's
run_embed_art section: folders with a cover image get it embedded into the
audio files that lack embedded art, files that already have art are never
touched, --fetch downloads a validated image for bare folders through the
_http_get seam, and the whole thing is a dry-run-by-default write mode."""

import base64
import contextlib
import io
import json
import shutil
import sys
import tempfile
import unittest
import urllib.request
from pathlib import Path
from unittest import mock

from mutagen.flac import FLAC
from mutagen.id3 import ID3

from lattice.modes import artwork
from lattice.modes.artwork import (
    _looks_like_image,
    embed_art_file,
    fetch_art_for_dir,
    run_embed_art,
)

FIXTURES = Path(__file__).parent / "fixtures" / "library"
MP3_SRC = FIXTURES / "Cursive" / "Domestica" / "01 - The Casualty.mp3"
FLAC_SRC = FIXTURES / "Aphex Twin" / "Selected Ambient Works" / "01 - Xtal.flac"

# A real 1x1 PNG, so _looks_like_image accepts it and the embedders take it.
PNG_BYTES = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNkYPhfDwAChwGA60e6kgAAAABJRU5ErkJggg=="
)


def _png_bytes(w: int, h: int) -> bytes:
    import struct as _struct

    return (
        b"\x89PNG\r\n\x1a\n"
        + _struct.pack(">L", 13)
        + b"IHDR"
        + _struct.pack(">LL", w, h)
        + b"payload"
    )


# The fetch tests need an image that passes the v6.11.0 min-res validation
# (the tiny PNG_BYTES above is a 1x1 magic-bytes probe).
COVER_PNG = _png_bytes(600, 600)


class LooksLikeImageTests(unittest.TestCase):
    def test_accepts_jpeg_and_png_magic(self):
        self.assertEqual(_looks_like_image(b"\xff\xd8\xff\xe0rest"), "image/jpeg")
        self.assertEqual(_looks_like_image(PNG_BYTES), "image/png")

    def test_rejects_an_html_error_page(self):
        self.assertIsNone(_looks_like_image(b"<html><body>503</body></html>"))
        self.assertIsNone(_looks_like_image(b""))


class EmbedArtFileTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.td = Path(self._tmp.name)
        self.flac = self.td / "01.flac"
        shutil.copy(FLAC_SRC, self.flac)
        self.mp3 = self.td / "02.mp3"
        shutil.copy(MP3_SRC, self.mp3)

    def tearDown(self):
        self._tmp.cleanup()

    def _strip_art(self):
        f = FLAC(str(self.flac))
        f.clear_pictures()
        f.save()
        id3 = ID3(str(self.mp3))
        id3.delall("APIC")
        id3.save(str(self.mp3), v2_version=3, v1=2)

    def test_embeds_into_artless_flac_and_mp3(self):
        self._strip_art()
        self.assertTrue(embed_art_file(str(self.flac), ".flac", PNG_BYTES, "image/png"))
        audio = FLAC(str(self.flac))
        self.assertEqual(len(audio.pictures), 1)
        self.assertEqual(audio.pictures[0].data, PNG_BYTES)
        self.assertTrue(embed_art_file(str(self.mp3), ".mp3", PNG_BYTES, "image/png"))
        self.assertEqual(len(ID3(str(self.mp3)).getall("APIC")), 1)

    def test_unsupported_extension_is_a_clean_false(self):
        self.assertFalse(embed_art_file(str(self.flac), ".wav", PNG_BYTES, "image/png"))


class RunEmbedArtTests(unittest.TestCase):
    def setUp(self):
        # Force non-TTY stdin: v6.8.6's confirm gate would block
        # `python -m unittest discover` on an interactive terminal.
        not_tty = mock.patch.object(sys.stdin, "isatty", return_value=False)
        not_tty.start()
        self.addCleanup(not_tty.stop)
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.album = self.root / "Art" / "Album"
        self.album.mkdir(parents=True)
        self.flac = self.album / "01.flac"
        shutil.copy(FLAC_SRC, self.flac)
        f = FLAC(str(self.flac))
        f.clear_pictures()
        f.save()
        (self.album / "cover.jpg").write_bytes(b"\xff\xd8\xff\xe0fakejpeg")

    def tearDown(self):
        self._tmp.cleanup()

    def test_dry_run_writes_nothing(self):
        rc = run_embed_art(self.root, dry_run=True, quiet=True)
        self.assertEqual(rc, 0)
        self.assertEqual(FLAC(str(self.flac)).pictures, [])

    def test_apply_embeds_folder_cover_into_artless_file(self):
        rc = run_embed_art(self.root, dry_run=False, quiet=True)
        self.assertEqual(rc, 0)
        pictures = FLAC(str(self.flac)).pictures
        self.assertEqual(len(pictures), 1)
        self.assertEqual(pictures[0].data, b"\xff\xd8\xff\xe0fakejpeg")
        log_text = (self.root / "embedart.log").read_text(encoding="utf-8")
        self.assertIn("embedded", log_text)

    def test_file_that_already_has_art_is_untouched(self):
        FLAC(str(self.flac)).save()  # ensure a saveable state
        f = FLAC(str(self.flac))
        f.clear_pictures()
        f.save()
        # Give the file art AFTER the scan would see it: the mode must plan
        # on the scan pass, so instead seed art and confirm the worklist is
        # empty and nothing is rewritten.
        from mutagen.flac import Picture

        f = FLAC(str(self.flac))
        pic = Picture()
        pic.type = 3
        pic.mime = "image/png"
        pic.data = PNG_BYTES
        f.add_picture(pic)
        f.save()
        before = self.flac.read_bytes()
        rc = run_embed_art(self.root, dry_run=False, quiet=True)
        self.assertEqual(rc, 0)
        self.assertEqual(self.flac.read_bytes(), before)
        self.assertEqual(len(FLAC(str(self.flac)).pictures), 1)

    def test_json_summary_is_parseable_in_both_faces(self):
        import json

        for dry in (True, False):
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                rc = run_embed_art(self.root, dry_run=dry, quiet=True, json_mode=True)
            self.assertEqual(rc, 0)
            doc = json.loads(buf.getvalue())
            self.assertEqual(doc["mode"], "embedArt")
            self.assertEqual(doc["dry_run"], dry)
            self.assertIn("files_missing_art", doc["counts"])

    def test_fetch_downloads_validated_image_for_bare_folder(self):
        (self.album / "cover.jpg").unlink()
        # The candidate must describe this folder (artist/album match):
        # results[0] for an unrelated release is rejected since v6.11.0.
        search = json.dumps(
            {
                "results": [
                    {
                        "artistName": "Other Artist",
                        "collectionName": "Other Album",
                        "artworkUrl100": "https://is1.example.com/wrong100x100bb.jpg",
                    },
                    {
                        "artistName": "Aphex Twin",
                        "collectionName": "Selected Ambient Works 85-92",
                        "artworkUrl100": "https://is1.example.com/cover100x100bb.jpg",
                    },
                ]
            }
        ).encode()

        def fake_get(url):
            if "itunes.apple.com/search" in url:
                return search
            assert url.endswith("600x600bb.jpg")
            return COVER_PNG

        with mock.patch.object(
            artwork,
            "_http_get",
            side_effect=fake_get,
        ):
            rc = run_embed_art(self.root, dry_run=False, fetch=True, quiet=True)
        self.assertEqual(rc, 0)
        self.assertEqual((self.album / "cover.jpg").read_bytes(), COVER_PNG)
        self.assertEqual(len(FLAC(str(self.flac)).pictures), 1)

    def test_fetch_rejects_a_non_image_download(self):
        (self.album / "cover.jpg").unlink()
        search = json.dumps(
            {
                "results": [
                    {
                        "artistName": "Aphex Twin",
                        "collectionName": "Selected Ambient Works 85-92",
                        "artworkUrl100": "https://is1.example.com/x100x100bb.jpg",
                    }
                ]
            }
        ).encode()

        def fake_get(url):
            return search if "search" in url else b"<html>error page</html>"

        with mock.patch.object(
            artwork,
            "_http_get",
            side_effect=fake_get,
        ):
            rc = run_embed_art(self.root, dry_run=False, fetch=True, quiet=True)
        self.assertEqual(rc, 0)  # nothing errored; the folder is just bare
        self.assertFalse((self.album / "cover.jpg").exists())
        self.assertEqual(FLAC(str(self.flac)).pictures, [])

    def test_declining_fetch_does_not_download_or_write_art(self):
        cover = self.album / "cover.jpg"
        cover.unlink()
        before = self.flac.read_bytes()
        with (
            mock.patch.object(sys.stdin, "isatty", return_value=True),
            mock.patch.object(artwork, "confirm", return_value=False) as confirm,
            mock.patch.object(artwork, "_http_get") as get,
            contextlib.redirect_stdout(io.StringIO()) as out,
        ):
            rc = run_embed_art(self.root, dry_run=False, fetch=True, quiet=True)
        self.assertEqual(rc, 0)
        self.assertEqual(out.getvalue(), "")
        confirm.assert_called_once()
        get.assert_not_called()
        self.assertFalse(cover.exists())
        self.assertEqual(self.flac.read_bytes(), before)

    def test_fetch_only_confirmation_describes_the_cover_write(self):
        (self.album / "cover.jpg").unlink()
        self.flac.unlink()
        (self.album / "01.wav").touch()
        with (
            mock.patch.object(sys.stdin, "isatty", return_value=True),
            mock.patch.object(artwork, "confirm", return_value=False) as confirm,
        ):
            self.assertEqual(
                run_embed_art(self.root, dry_run=False, fetch=True, quiet=True), 0
            )
        self.assertIn("Fetch covers for 1 folder(s)", confirm.call_args.args[0])
        self.assertFalse((self.album / "cover.jpg").exists())

    def test_fetch_write_failure_keeps_audio_and_cleans_temporary_cover(self):
        cover = self.album / "cover.jpg"
        cover.unlink()
        before = self.flac.read_bytes()
        search = (
            b'{"results":[{"artistName":"Aphex Twin",'
            b'"collectionName":"Selected Ambient Works 85-92",'
            b'"artworkUrl100":"https://example.invalid/cover.jpg"}]}'
        )
        with (
            mock.patch.object(artwork, "_http_get", side_effect=[search, COVER_PNG]),
            mock.patch.object(artwork.os, "replace", side_effect=OSError("disk full")),
            contextlib.redirect_stderr(io.StringIO()) as err,
        ):
            rc = run_embed_art(
                self.root, dry_run=False, fetch=True, quiet=True, assume_yes=True
            )
        self.assertEqual(rc, 1)
        self.assertIn("disk full", err.getvalue())
        self.assertEqual(list(self.album.iterdir()), [self.flac])
        self.assertEqual(self.flac.read_bytes(), before)

    def test_fetch_seam_refuses_non_https(self):
        from lattice.modes import artwork

        with self.assertRaises(ValueError):
            artwork._http_get("http://is1.example.com/cover.jpg")

    def test_artwork_redirects_require_https(self):
        redirect = artwork._HTTPSOnlyRedirect()
        request = urllib.request.Request("https://example.invalid/search")
        args = (request, None, 302, "Found", {})
        with self.assertRaises(ValueError):
            redirect.redirect_request(*args, "http://example.invalid/cover")
        allowed = redirect.redirect_request(*args, "https://example.invalid/cover")
        self.assertEqual(allowed.full_url, "https://example.invalid/cover")

    def test_fetch_rejects_oversized_responses_with_a_bounded_read(self):
        response = mock.Mock()
        opener = mock.Mock()
        opener.open.return_value = contextlib.nullcontext(response)
        with (
            mock.patch.object(artwork, "_MAX_FETCH_BYTES", 3),
            mock.patch.object(
                artwork.urllib.request, "build_opener", return_value=opener
            ),
        ):
            response.read.return_value = b"abc"
            self.assertEqual(artwork._http_get("https://example.invalid/cover"), b"abc")
            response.read.return_value = b"abcd"
            with self.assertRaisesRegex(ValueError, "download limit"):
                artwork._http_get("https://example.invalid/cover")
        self.assertEqual(response.read.call_args_list, [mock.call(4), mock.call(4)])

    def test_slipcover_launcher_passes_yes_to_embedder(self):
        from scripts import slipcover

        with (
            mock.patch.object(sys, "argv", ["slipcover.py", str(self.root), "-y"]),
            mock.patch.object(artwork, "run_embed_art", return_value=0) as embed,
            contextlib.redirect_stderr(io.StringIO()),
        ):
            self.assertEqual(slipcover.main(), 0)
        self.assertTrue(embed.call_args.kwargs["assume_yes"])


class FetchArtForDirTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.td = Path(self._tmp.name)
        self.flac = self.td / "01.flac"
        shutil.copy(FLAC_SRC, self.flac)

    def tearDown(self):
        self._tmp.cleanup()

    def test_missing_artist_or_album_tags_refuse(self):
        f = FLAC(str(self.flac))
        f.clear_pictures()
        f["artist"] = "Someone"
        f.save()  # no album tag
        self.assertIsNone(fetch_art_for_dir(str(self.td), str(self.flac)))


class FetchHardeningTests(unittest.TestCase):
    """The v6.11.0 fetch contract: candidate artist/album matching, image
    resolution/aspect validation, and the Cover Art Archive fallback."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.album = self.root / "Art" / "Album"
        self.album.mkdir(parents=True)
        self.flac = self.album / "01.flac"
        shutil.copy(FLAC_SRC, self.flac)
        f = FLAC(str(self.flac))
        f.clear_pictures()
        f.save()

    def tearDown(self):
        self._tmp.cleanup()

    def _canned(self, body: bytes):
        return mock.patch.object(artwork, "_http_get", return_value=body)

    def _png(self, w: int, h: int) -> bytes:
        import struct as _struct

        return (
            b"\x89PNG\r\n\x1a\n"
            + _struct.pack(">L", 13)
            + b"IHDR"
            + _struct.pack(">LL", w, h)
            + b"rest"
        )

    def test_mismatched_candidate_is_rejected(self):
        body = json.dumps(
            {
                "results": [
                    {
                        "artistName": "Someone Else",
                        "collectionName": "Not This Album",
                        "artworkUrl100": "https://x.example/w100x100bb.jpg",
                    }
                ]
            }
        ).encode()
        with self._canned(body):
            self.assertIsNone(
                artwork.fetch_art_for_dir(str(self.album), str(self.flac))
            )
        self.assertFalse((self.album / "cover.jpg").exists())

    def test_small_cover_is_rejected_at_min_res(self):
        body = json.dumps(
            {
                "results": [
                    {
                        "artistName": "Aphex Twin",
                        "collectionName": "Selected Ambient Works 85-92",
                        "artworkUrl100": "https://x.example/small100x100bb.jpg",
                    }
                ]
            }
        ).encode()
        img = self._png(200, 200)
        with (
            self._canned(body),
            mock.patch.object(artwork, "_http_get", return_value=img),
        ):
            self.assertIsNone(
                artwork.fetch_art_for_dir(str(self.album), str(self.flac), min_res=500)
            )
        self.assertFalse((self.album / "cover.jpg").exists())

    def test_severely_nonsquare_cover_is_rejected(self):
        body = json.dumps(
            {
                "results": [
                    {
                        "artistName": "Aphex Twin",
                        "collectionName": "Selected Ambient Works 85-92",
                        "artworkUrl100": "https://x.example/banner100x100bb.jpg",
                    }
                ]
            }
        ).encode()
        img = self._png(1000, 300)
        with (
            self._canned(body),
            mock.patch.object(artwork, "_http_get", return_value=img),
        ):
            self.assertIsNone(
                artwork.fetch_art_for_dir(str(self.album), str(self.flac))
            )
        self.assertFalse((self.album / "cover.jpg").exists())

    def test_mbid_queries_cover_art_archive_first(self):
        from mutagen.flac import FLAC

        audio = FLAC(str(self.flac))
        audio["musicbrainz_albumid"] = ["5e2a5b6c-1e2f-4d3a-9b8c-0d1e2f3a4b5c"]
        audio.save()
        caa = json.dumps(
            {
                "images": [
                    {
                        "types": ["Front"],
                        "url": "https://coverartarchive.org/full.png",
                        "thumbnails": {"500": "https://coverartarchive.org/500.png"},
                    }
                ]
            }
        ).encode()
        seen: list[str] = []
        png = COVER_PNG

        def fake_get(url):
            seen.append(url)
            if "/release/" in url:
                return caa
            return png

        with mock.patch.object(artwork, "_http_get", side_effect=fake_get):
            cover = artwork.fetch_art_for_dir(str(self.album), str(self.flac))
        self.assertIsNotNone(cover)
        self.assertTrue(seen[0].startswith("https://coverartarchive.org/release/"))
        self.assertFalse(any("itunes" in u for u in seen))
        self.assertEqual((self.album / "cover.jpg").read_bytes(), png)


if __name__ == "__main__":
    unittest.main()
