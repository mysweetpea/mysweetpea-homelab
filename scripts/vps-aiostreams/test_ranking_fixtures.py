#!/usr/bin/env python3
"""Standalone ranking fixture suite for aiostreams-pi-filter.py.

Run:  python3 -m unittest test_ranking_fixtures.py
"""
import importlib.util
import pathlib
import unittest

_HERE = pathlib.Path(__file__).resolve().parent
_SPEC = importlib.util.spec_from_file_location("pi_filter", _HERE / "aiostreams-pi-filter.py")
pi = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(pi)

TIZEN_UA = "Mozilla/5.0 (SMART-TV; LINUX; Tizen 4.0) AppleWebKit/537.36"
ROKU_UA = "Roku/DVP-16.0 (16.0.4.853-51)"
LAVF_UA = "Lavf/62.12.100"


def source(sid, *, vcodec="h264", acodec="eac3", width=1920, lang="jpn",
           channels=6, eng_subs=False, eng_audio=False, nsub=0,
           meta=None, video_range="SDR"):
    streams = [{"Type": "Video", "Index": 0, "Codec": vcodec, "Width": width,
                "Height": 2160 if width >= 3000 else 1080, "VideoRangeType": video_range}]
    audio = [{"Type": "Audio", "Index": 1, "Codec": acodec, "Channels": channels, "Language": lang}]
    if eng_audio:
        audio.append({"Type": "Audio", "Index": 2, "Codec": "aac", "Channels": 2, "Language": "eng"})
    streams += audio
    if eng_subs:
        streams.append({"Type": "Subtitle", "Index": 9, "Codec": "subrip", "Language": "eng",
                        "IsTextSubtitleStream": True, "IsForced": False})
    for i in range(nsub):
        streams.append({"Type": "Subtitle", "Index": 10 + i, "Codec": "subrip", "Language": "spa",
                        "IsTextSubtitleStream": True, "IsForced": False})
    out = {"Id": sid, "DefaultAudioStreamIndex": 1, "MediaStreams": streams}
    if meta:
        out["aiostreams"] = meta
    return out


class RankingFixtures(unittest.TestCase):
    def setUp(self):
        self._orig_trusted = pi._trusted_groups
        self._orig_orig = pi._orig_lang
        pi._trusted_groups = lambda: frozenset()
        pi._orig_lang = lambda j, hint=None: "ja"

    def tearDown(self):
        pi._trusted_groups = self._orig_trusted
        pi._orig_lang = self._orig_orig

    def fix(self, sources, ua=TIZEN_UA, caps=None):
        payload = {"MediaSources": sources}
        pi._fix_media_sources(payload, ua, "", None, caps)
        return [s["Id"] for s in payload["MediaSources"]]

    def test_non_english_compliance_order(self):
        sources = [
            source("unsubbed"),
            source("eng_dub_subs", lang="eng", eng_subs=True),
            source("orig_subs", eng_subs=True),
            source("orig_dual", eng_subs=True, eng_audio=True),
        ]
        self.assertEqual(self.fix(sources), ["orig_dual", "orig_subs", "eng_dub_subs", "unsubbed"])

    def test_desktop_resolution_wins_within_same_compliance(self):
        sources = [
            source("1080", eng_subs=True, width=1920),
            source("4k", eng_subs=True, width=3840),
        ]
        self.assertEqual(self.fix(sources, ua=LAVF_UA), ["4k", "1080"])

    def test_tizen_cap_waiver_restores_dual_over_in_cap(self):
        # 30 over-cap text tracks + 26 in-cap: the waiver lifts the class-4 source.
        sources = [
            source("in_cap", eng_subs=True, nsub=25),
            source("over_cap_dual", eng_subs=True, eng_audio=True, nsub=30),
        ]
        self.assertEqual(self.fix(sources), ["over_cap_dual", "in_cap"])

    def test_roku_drops_unknown_video_and_dolby_audio_keeps_aac(self):
        sources = [
            source("unknown_4k", vcodec="foo", width=3840, acodec="aac"),
            source("eac3", acodec="eac3"),
            source("aac", acodec="aac"),
        ]
        self.assertEqual(self.fix(sources, ua=ROKU_UA), ["aac"])

    def test_tizen_drops_dolby_vision_only(self):
        sources = [source("dv", video_range="DOVI"), source("sdr")]
        self.assertEqual(self.fix(sources), ["sdr"])

    def test_trusted_release_group_wins_tie(self):
        pi._trusted_groups = lambda: frozenset({"trustedgrp"})
        sources = [
            source("plain", meta={"releaseGroup": "someone"}),
            source("trusted", meta={"releaseGroup": "trustedgrp"}),
        ]
        self.assertEqual(self.fix(sources), ["trusted", "plain"])

    def test_dual_audio_metadata_hint_lifts_unknown_language(self):
        dual = source("dual", lang="", meta={"languages": ["Dual Audio"], "filename": "Show.S01E01.1080p.mkv"})
        info = pi._inspect_source(dual)
        self.assertEqual(pi._en_class(info, "ja"), 0)
        self.assertTrue(pi._dual_hint(info, "ja", pi._lang_tier(info, "ja", False), 0))
        self.assertEqual(pi._compliance_class(info, "ja", False), 4)

    def test_tizen_default_subtitle_repoints_to_full_english_text(self):
        payload = {"MediaSources": [{"DefaultSubtitleStreamIndex": 4, "MediaStreams": [
            {"Type": "Subtitle", "Index": 4, "Codec": "pgssub", "Language": "eng", "IsDefault": True},
            {"Type": "Subtitle", "Index": 5, "Codec": "ass", "Language": "eng", "IsForced": True},
            {"Type": "Subtitle", "Index": 6, "Codec": "subrip", "Language": "eng", "IsForced": False},
        ]}]}
        path = "/jellyfin/u/t/Items/" + "a" * 32 + "/PlaybackInfo"
        self.assertTrue(pi._fix_tv_subtitles(payload, path, TIZEN_UA))
        self.assertEqual(payload["MediaSources"][0]["DefaultSubtitleStreamIndex"], 6)


if __name__ == "__main__":
    unittest.main(verbosity=2)
