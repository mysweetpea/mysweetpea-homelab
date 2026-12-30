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
           meta=None, video_range="SDR", container=None, bitrate=None, quality=None):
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
    if container is not None:
        out["Container"] = container
    if bitrate is not None:
        out["Bitrate"] = bitrate
    if quality is not None:
        meta = dict(meta or {}, quality=quality)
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
        self.assertEqual(pi._compliance_class(info, "ja", False), 1)

    def test_stereo_roku_profile_rejects_aac_5_1_and_unknown_channels(self):
        caps = pi._profile_caps({
            "DirectPlayProfiles": [{"Type": "Video", "Container": "mkv",
                                    "VideoCodec": "h264", "AudioCodec": "aac"}],
            "CodecProfiles": [{"Type": "VideoAudio", "Codec": "aac",
                               "Conditions": [{"Condition": "LessThanEqual",
                                               "Property": "AudioChannels", "Value": "2"}]}],
        })
        self.assertFalse(pi._fully_playable(source("a51", acodec="aac", channels=6, container="mkv"), "roku", caps))
        self.assertFalse(pi._fully_playable(source("a0", acodec="aac", channels=0, container="mkv"), "roku", caps))
        self.assertTrue(pi._fully_playable(source("a2", acodec="aac", channels=2, container="mkv"), "roku", caps))

    def test_profile_caps_wildcard_min_scoping_and_disabled_codecs(self):
        dp = {
            "DirectPlayProfiles": [{"Type": "Video", "Container": "mkv",
                                    "VideoCodec": "hevc,h264", "AudioCodec": "aac,eac3"}],
            "CodecProfiles": [
                {"Type": "VideoAudio", "Codec": None,
                 "Conditions": [{"Condition": "LessThanEqual", "Property": "AudioChannels", "Value": "2"}]},
                {"Type": "VideoAudio", "Codec": "eac3",
                 "Conditions": [{"Condition": "LessThanEqual", "Property": "AudioChannels", "Value": "6"}]},
                {"Type": "VideoAudio", "Codec": "aac", "Container": "ts",
                 "Conditions": [{"Condition": "LessThanEqual", "Property": "AudioChannels", "Value": "8"}]},
                {"Type": "Video", "Codec": "hevc",
                 "Conditions": [{"Condition": "Equals", "Property": "VideoProfile", "Value": "none"}]},
                {"Type": "Video", "Codec": "h264",
                 "Conditions": [{"Condition": "NotEquals", "Property": "VideoRangeType", "Value": "DOVI"}]},
            ],
        }
        caps = pi._profile_caps(dp)
        self.assertEqual(caps["maxch"].get("*"), 2)
        self.assertEqual(caps["maxch"].get("eac3"), 6)
        self.assertNotIn("aac", caps["maxch"])  # scoped Container profile is ignored globally
        self.assertIn("hevc", caps["disabled_video"])
        self.assertIn("dovi", caps["disabled_ranges"].get("h264", set()))
        self.assertFalse(pi._audio_ok(pi._inspect_source(source("e6", acodec="eac3", channels=6, container="mkv")), "tizen", caps))
        self.assertFalse(pi._video_ok(pi._inspect_source(source("hevc", vcodec="hevc", acodec="aac", channels=2, container="mkv")), "native_tv", caps))
        self.assertFalse(pi._video_ok(pi._inspect_source(source("dovi", acodec="aac", channels=2, container="mkv", video_range="DOVI")), "native_tv", caps))

    def test_empty_direct_play_profiles_rejects_direct_play(self):
        caps = pi._profile_caps({"DirectPlayProfiles": []})
        self.assertFalse(pi._fully_playable(source("x", acodec="aac", channels=2, container="mkv"), "tizen", caps))

    def test_ms_from_stream_no_fabricated_atmos_subrip_or_sdr(self):
        ms = pi._ms_from_stream({
            "type": "usenet", "url": "https://x/y", "filename": "Show.S01E01.1080p.mkv",
            "parsedFile": {"resolution": "1080p", "audioTags": ["Atmos", "TrueHD"],
                           "visualTags": [], "duration": "1:42:00",
                           "subtitleTracks": [{"index": 2, "lang": "English"}]},
        })
        streams = ms["MediaStreams"]
        video = [x for x in streams if x["Type"] == "Video"][0]
        audio = [x for x in streams if x["Type"] == "Audio"][0]
        sub = [x for x in streams if x["Type"] == "Subtitle"][0]
        self.assertEqual(audio["Codec"], "truehd")
        self.assertEqual(sub["Codec"], "")
        self.assertEqual(video["VideoRange"], "")
        self.assertEqual(video["VideoRangeType"], "")
        self.assertEqual(ms["RunTimeTicks"], 6120 * 10_000_000)

    def test_lang3_placeholders_and_malay(self):
        for label in ("Unknown", "Dual Audio", "Original", "Dubbed", "und"):
            self.assertEqual(pi._lang3(label), "", label)
        self.assertEqual(pi._lang3("Malay"), "msa")
        self.assertEqual(pi._lang3("Brazilian Portuguese"), "por")
        self.assertEqual(pi._lang3("Tagalog"), "tgl")

    def test_tizen_default_subtitle_repoints_to_full_english_text(self):
        payload = {"MediaSources": [{"DefaultSubtitleStreamIndex": 4, "MediaStreams": [
            {"Type": "Subtitle", "Index": 4, "Codec": "pgssub", "Language": "eng", "IsDefault": True},
            {"Type": "Subtitle", "Index": 5, "Codec": "ass", "Language": "eng", "IsForced": True},
            {"Type": "Subtitle", "Index": 6, "Codec": "subrip", "Language": "eng", "IsForced": False},
        ]}]}
        path = "/jellyfin/u/t/Items/" + "a" * 32 + "/PlaybackInfo"
        self.assertTrue(pi._fix_tv_subtitles(payload, path, TIZEN_UA))
        self.assertEqual(payload["MediaSources"][0]["DefaultSubtitleStreamIndex"], 6)

    def test_equal_scores_break_tie_deterministically(self):
        # AIOStreams list order is not stable; equal scores must not flip the pick
        a = source("zzz", eng_subs=True, bitrate=6_500_000)
        b = source("aaa", eng_subs=True, bitrate=6_500_000)
        self.assertEqual(self.fix([a, b])[0], "aaa")
        self.assertEqual(self.fix([b, a])[0], "aaa")

    def test_equal_scores_prefer_higher_bitrate(self):
        # same score bucket (6-10 Mbps), different real bitrate -> the higher one wins in both orders
        lo = source("lo", eng_subs=True, bitrate=6_500_000)
        hi = source("hi", eng_subs=True, bitrate=9_000_000)
        self.assertEqual(self.fix([lo, hi])[0], "hi")
        self.assertEqual(self.fix([hi, lo])[0], "hi")

    def test_resolution_falls_back_to_aiostreams_meta_when_width_missing(self):
        nores = source("4k_meta", eng_subs=True, width=0, vcodec="hevc", meta={"resolution": "2160p"})
        hd = source("hd", eng_subs=True, width=1920)
        self.assertEqual(pi._inspect_source(nores)["width"], 3840)
        self.assertEqual(self.fix([hd, nores]), ["4k_meta", "hd"])
        self.assertEqual(self.fix([nores, hd]), ["4k_meta", "hd"])

    def test_resolution_falls_back_to_name_token(self):
        s = source("named", eng_subs=True, width=0)
        s["Name"] = "Show.S01E01.1080p.WEB-DL.mkv"
        self.assertEqual(pi._inspect_source(s)["width"], 1920)

    def test_language_falls_back_to_single_release_language(self):
        s = source("nolang", lang="", meta={"languages": ["Japanese"]})
        info = pi._inspect_source(s)
        self.assertEqual(info["dflt_lang"], "ja")
        self.assertEqual(pi._lang_tier(info, "ja"), 3)
        # a multi-language release is ambiguous -> no inference
        multi = source("multi", lang="", meta={"languages": ["English", "Japanese"]})
        self.assertEqual(pi._inspect_source(multi)["dflt_lang"], "")
        dual = source("dual", lang="", meta={"languages": ["Dual Audio"]})
        self.assertEqual(pi._inspect_source(dual)["dflt_lang"], "")


if __name__ == "__main__":
    unittest.main(verbosity=2)
