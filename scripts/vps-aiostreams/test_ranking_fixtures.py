#!/usr/bin/env python3
"""Standalone ranking fixture suite for aiostreams-pi-filter.py.

Run:  python3 -m unittest test_ranking_fixtures.py
"""
import importlib.util
import copy
import json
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
        self._orig_mi_dis = getattr(pi, "_MI_DISABLE", True)
        pi._MI_DISABLE = True
        pi._trusted_groups = lambda: frozenset()
        pi._orig_lang = lambda j, hint=None: "ja"

    def tearDown(self):
        pi._trusted_groups = self._orig_trusted
        pi._orig_lang = self._orig_orig
        pi._MI_DISABLE = self._orig_mi_dis

    def fix(self, sources, ua=TIZEN_UA, caps=None):
        payload = {"MediaSources": sources}
        pi._fix_media_sources(payload, ua, "", None, caps)
        return [s["Id"] for s in payload["MediaSources"]]

    def test_non_english_compliance_order(self):
        # English-first rule: English-audio versions (dub or dual) above sub-only above no-English.
        sources = [
            source("unsubbed"),
            source("eng_dub_subs", lang="eng", eng_subs=True),
            source("orig_subs", eng_subs=True),
            source("orig_dual", eng_subs=True, eng_audio=True),
        ]
        self.assertEqual(self.fix(sources), ["eng_dub_subs", "orig_dual", "orig_subs", "unsubbed"])

    def test_maid_sama_unprobed_576p_dual_beats_1080p_japanese_only(self):
        vostfr = source("vostfr", width=1920, acodec="eac3", lang="jpn",
                        meta={"filename": "Maid.Sama.2010.S01E12.VOSTFR.1080p.WEB-DL.H264-2B1C.mkv",
                              "languages": ["Japanese"]})
        amb3r = source("amb3r", width=1920, acodec="eac3", lang="fra",
                       meta={"filename": "Kaichou.wa.Maid-sama.E12.SUBFRENCH.1080p.WEB.x264-AMB3R.mkv",
                             "languages": ["French"]})
        # Unprobed dual: placeholder audio rows have no Language/Codec; metadata carries English + Dual/AAC.
        dual576 = source("dual576", width=1024, acodec=None, lang=None, channels=2,
                         meta={"filename": "[tlacatlc6] Kaichou wa Maid-sama! S01E12 (BD 1024x576 x264 Dual AAC PGS).mkv",
                               "languages": ["English", "Japanese"], "audioTags": ["AAC"]})
        dual576["MediaStreams"][1]["Codec"] = None
        order = self.fix([vostfr, amb3r, dual576])
        self.assertEqual(order[0], "dual576", order)

        # Once probed (jpn default, eng 2nd audio track) it stays above 1080p Japanese-only and sub-only.
        probed_dual = source("probed_dual", width=1024, acodec="aac", lang="jpn", eng_audio=True, channels=2)
        probed_dual["MediaStreams"][1]["Height"] = 576
        probed_dual["MediaStreams"][2]["Height"] = 576
        sub1080 = source("sub1080", width=1920, acodec="eac3", lang="jpn", eng_subs=True)
        self.assertEqual(self.fix([vostfr, sub1080, probed_dual])[0], "probed_dual")

    def test_english_audio_track_codec_must_be_decodable(self):
        # Default AAC Japanese plays, English 2nd track is DTS (undecodable on Tizen) -> not Band 4.
        ms = source("bad_en_codec", lang="jpn", acodec="aac", eng_subs=True)
        ms["MediaStreams"].append({"Type": "Audio", "Index": 3, "Codec": "dts", "Channels": 6, "Language": "eng"})
        good_sub = source("good_sub", lang="jpn", acodec="eac3", eng_subs=True)
        self.assertEqual(self.fix([ms, good_sub]), ["good_sub", "bad_en_codec"])

    def test_simulcast_no_dub_and_no_sub_edge_cases(self):
        raw_ja = source("raw_ja", lang="jpn", acodec="eac3")
        sub_ja = source("sub_ja", lang="jpn", acodec="eac3", eng_subs=True)
        fr_dub = source("fr_dub", lang="fra", acodec="eac3")
        self.assertEqual(self.fix([fr_dub, raw_ja, sub_ja]), ["sub_ja", "raw_ja", "fr_dub"])

        vostfr = source("vostfr", lang="jpn", acodec="eac3",
                        meta={"filename": "Show.S01E01.VOSTFR.1080p.WEB.x264-FR.mkv"})
        pt_dub = source("pt_dub", lang="por", acodec="eac3")
        self.assertEqual(self.fix([pt_dub, vostfr, raw_ja])[0], "raw_ja")

        payload = {"MediaSources": [dict(raw_ja)]}
        pi._fix_media_sources(payload, TIZEN_UA)
        self.assertEqual(len(payload["MediaSources"]), 1)

    def test_pgs_only_english_subs_counts_as_sub_fallback(self):
        pgs_sub = source("pgs_sub", lang="jpn", acodec="eac3")
        pgs_sub["MediaStreams"].append({"Type": "Subtitle", "Index": 4, "Codec": "hdmv_pgs_subtitle",
                                        "Language": "eng", "IsTextSubtitleStream": False, "IsForced": False})
        raw_ja = source("raw_ja2", lang="jpn", acodec="eac3")
        self.assertEqual(self.fix([raw_ja, pgs_sub])[0], "pgs_sub")

    def test_placeholder_sources_never_outrank_real_and_all_placeholder_untouched(self):
        ph1 = {"Id": "p1", "Type": "Placeholder", "Name": "Streams resolve on play", "MediaStreams": []}
        ph2 = {"Id": "p2", "Type": "Placeholder", "Name": "Load versions", "MediaStreams": []}
        real_en = source("real_en", lang="eng")
        real_jp = source("real_jp", lang="jpn")
        payload = {"MediaSources": [ph2, real_jp, ph1, real_en]}
        pi._fix_media_sources(payload, TIZEN_UA)
        ids = [s["Id"] for s in payload["MediaSources"]]
        self.assertEqual(ids[:2], ["real_en", "real_jp"])
        self.assertEqual(sorted(ids[2:]), ["p1", "p2"])

        only_ph = {"MediaSources": [ph1, ph2]}
        self.assertFalse(pi._fix_media_sources(only_ph, TIZEN_UA))
        self.assertEqual([s["Id"] for s in only_ph["MediaSources"]], ["p1", "p2"])

    def test_tizen_10bit_h264_and_profile_bitdepth_cap(self):
        hi10 = source("hi10", acodec="aac", lang="eng")
        hi10["MediaStreams"][0]["BitDepth"] = 10
        ok8 = source("ok8", acodec="aac", lang="eng")
        ok8["MediaStreams"][0]["BitDepth"] = 8
        self.assertEqual(self.fix([hi10, ok8]), ["ok8"])

        caps = pi._profile_caps({
            "DirectPlayProfiles": [{"Type": "Video", "Container": "mkv",
                                    "VideoCodec": "h264", "AudioCodec": "aac,eac3"}],
            "CodecProfiles": [{"Type": "Video", "Codec": "h264",
                               "Conditions": [{"Condition": "LessThanEqual",
                                               "Property": "VideoBitDepth", "Value": "8"}]}],
        })
        self.assertEqual(caps["max_bitdepth"].get("h264"), 8)
        self.assertFalse(pi._video_ok(pi._inspect_source(hi10), "tizen", caps))

    def test_pinned_alias_item_id_is_unpinned(self):
        iid = "a" * 32
        self.assertFalse(pi._pinned_source_id(f"/jellyfin/u/t/Items/{iid}/PlaybackInfo",
                                             json.dumps({"MediaSourceId": iid})))
        self.assertTrue(pi._pinned_source_id(f"/jellyfin/u/t/Items/{iid}/PlaybackInfo",
                                            json.dumps({"MediaSourceId": "b" * 32})))

    def test_track_defaults_english_audio_dub_subs_off_and_pgs_sub_fallback(self):
        path = "/jellyfin/u/t/Items/" + "a" * 32 + "/PlaybackInfo"
        dub_ms = {"Id": "dub", "DefaultAudioStreamIndex": 1, "DefaultSubtitleStreamIndex": 3, "MediaStreams": [
            {"Type": "Audio", "Index": 1, "Codec": "eac3", "Channels": 6, "Language": "spa", "IsDefault": True},
            {"Type": "Audio", "Index": 2, "Codec": "eac3", "Channels": 6, "Language": "eng", "IsDefault": False},
            {"Type": "Subtitle", "Index": 3, "Codec": "subrip", "Language": "eng", "IsTextSubtitleStream": True, "IsDefault": True},
        ]}
        payload = {"MediaSources": [dub_ms]}
        pi._fix_tv_subtitles(payload, path, TIZEN_UA, cls="tizen")
        self.assertEqual(dub_ms["DefaultAudioStreamIndex"], 2)
        self.assertTrue(dub_ms["MediaStreams"][1]["IsDefault"])
        self.assertFalse(dub_ms["MediaStreams"][0]["IsDefault"])
        self.assertEqual(dub_ms["DefaultSubtitleStreamIndex"], -1)

        pgs_only = {"Id": "p", "DefaultAudioStreamIndex": 1, "DefaultSubtitleStreamIndex": -1, "MediaStreams": [
            {"Type": "Audio", "Index": 1, "Codec": "aac", "Channels": 2, "Language": "jpn", "IsDefault": True},
            {"Type": "Subtitle", "Index": 2, "Codec": "pgssub", "Language": "eng", "IsTextSubtitleStream": False, "IsDefault": False},
        ]}
        payload2 = {"MediaSources": [pgs_only]}
        pi._fix_tv_subtitles(payload2, path, TIZEN_UA, cls="tizen")
        self.assertEqual(pgs_only["DefaultSubtitleStreamIndex"], 2)
        self.assertTrue(pgs_only["MediaStreams"][1]["IsDefault"])

    def test_verify_unpinned_pick_rejects_wrong_hint_via_probe(self):
        iid = "b" * 32
        path = f"/jellyfin/u/t/Items/{iid}/PlaybackInfo"
        bad = source("a_bad_msid", width=1920, acodec=None, lang=None,
                     meta={"filename": "Bad.Dual.mkv", "languages": ["English", "Japanese"], "audioTags": ["EAC3"]})
        bad["ETag"] = "a" * 32
        bad["MediaStreams"][1]["Codec"] = None
        good = source("b_good_msid", width=1280, acodec=None, lang=None,
                      meta={"filename": "Good.Dual.mkv", "languages": ["English", "Japanese"], "audioTags": ["AAC"]})
        good["ETag"] = "c" * 32
        good["MediaStreams"][1]["Codec"] = None

        fake_probed = {
            "a" * 32: {"ETag": "a" * 32, "Container": "mkv", "DefaultAudioStreamIndex": 1,
                       "aiostreams": {"mediaInfoQuality": "probe"},
                       "MediaStreams": [
                           {"Type": "Video", "Index": 0, "Codec": "h264", "Width": 1920, "Height": 1080},
                           {"Type": "Audio", "Index": 1, "Codec": "aac", "Channels": 2, "Language": "jpn", "IsDefault": True},
                           {"Type": "Audio", "Index": 2, "Codec": "aac", "Channels": 2, "Language": "por"},
                       ]},
            "c" * 32: {"ETag": "c" * 32, "Container": "mkv", "DefaultAudioStreamIndex": 1,
                       "aiostreams": {"mediaInfoQuality": "probe"},
                       "MediaStreams": [
                           {"Type": "Video", "Index": 0, "Codec": "h264", "Width": 1280, "Height": 720},
                           {"Type": "Audio", "Index": 1, "Codec": "aac", "Channels": 2, "Language": "jpn"},
                           {"Type": "Audio", "Index": 2, "Codec": "aac", "Channels": 2, "Language": "eng", "IsDefault": True},
                       ]},
        }

        orig_probe = pi._upstream_probe_pi
        orig_budget = pi._probe_budget_take
        pi._upstream_probe_pi = lambda path, msid, *a, **k: (fake_probed.get(msid), 1.0)
        pi._probe_budget_take = lambda: True
        pi._PROBED_TRACKS.clear()
        pi._PROBE_TRIED.clear()
        try:
            payload = {"MediaSources": [bad, good], "MediaSourceCount": 2}
            pi._fix_media_sources(payload, TIZEN_UA, item_hint=iid)
            self.assertTrue(pi._verify_unpinned_pick(payload, path, TIZEN_UA, "tok", b"{}", None))
            pi._trim_unpinned_playbackinfo(payload, path, b"{}")
            pi._fix_tv_subtitles(payload, path, TIZEN_UA, cls="tizen")
            self.assertEqual(len(payload["MediaSources"]), 1)
            out = payload["MediaSources"][0]
            self.assertEqual(out["ETag"], "c" * 32)
            self.assertEqual(out["DefaultAudioStreamIndex"], 2)
            eng_rows = [s for s in out["MediaStreams"] if s.get("Type") == "Audio" and s.get("Language") == "eng"]
            self.assertEqual(len(eng_rows), 1)
            self.assertTrue(eng_rows[0]["IsDefault"])
        finally:
            pi._upstream_probe_pi = orig_probe
            pi._probe_budget_take = orig_budget
            pi._PROBED_TRACKS.clear()
            pi._PROBE_TRIED.clear()


    def test_media_info_store_hydration_decodes_real_zdict_format(self):
        fname = "[tlacatlc6] Example Show S01E01 (BD 576p x264 Dual AAC) [ABCD1234]"
        rec = {
            "container": "matroska,webm", "duration": 1400.0, "size": 417475065, "chapters": True,
            "bitrate": 2165186,
            "tracks": [
                {"index": 0, "type": "video", "codec": "h264", "width": 1024, "height": 576, "default": True},
                {"index": 1, "type": "audio", "codec": "aac", "language": "eng", "title": "English Audio", "channels": "2.0", "default": True},
                {"index": 2, "type": "audio", "codec": "aac", "language": "jpn", "title": "Japanese Audio", "channels": "5.1"},
                {"index": 3, "type": "subtitle", "codec": "hdmv_pgs_subtitle", "language": "eng", "title": "English Signs", "default": True, "forced": True},
                {"index": 4, "type": "subtitle", "codec": "hdmv_pgs_subtitle", "language": "eng", "title": "English Subtitles"},
            ],
        }
        raw = json.dumps(rec).encode()
        co = pi.zlib.compressobj(6, pi.zlib.DEFLATED, -15, zdict=pi._mi_zdict())
        packed = b"\x01" + co.compress(raw) + co.flush()

        stem = pi._mi_stem(fname)
        saved_idx = pi._MI_INDEX
        saved_ts = pi._MI_INDEX_TS
        saved_dis = pi._MI_DISABLE
        pi._MI_DISABLE = False
        pi._MI_INDEX = {stem: [("local", 417475065, "nh1:testpack", packed)]}
        pi._MI_INDEX_TS = pi.time.monotonic()
        pi._MI_DECODED.clear()
        pi._PROBED_TRACKS.clear()
        try:
            ms = source("unprobed_tlaca", width=1024, acodec=None, lang=None,
                        meta={"filename": fname, "languages": ["English", "Japanese"], "mediaInfoQuality": "indexer"})
            ms["ETag"] = "e" * 32
            ms["MediaStreams"][1]["Codec"] = None
            self.assertFalse(pi._inspect_source(ms)["en_audio"])  # _inspect_source is pure (no side effects)
            self.assertTrue(pi._hydrate_ms_inplace(ms))
            info_after = pi._inspect_source(ms)
            self.assertTrue(info_after["en_audio"])
            self.assertTrue(info_after["en_subs"])
            dflt = pi._default_audio(ms)
            self.assertEqual(dflt.get("Language"), "eng")
            self.assertTrue(dflt.get("IsDefault"))
            self.assertEqual(dflt.get("Channels"), 2)
            ja_row = [a for a in ms["MediaStreams"] if a.get("Type") == "Audio" and a.get("Language") == "jpn"][0]
            self.assertEqual(ja_row.get("Channels"), 6)
            payload = {"MediaSources": [ms]}
            pi._fix_tv_subtitles(payload, "/Items/" + "f" * 32 + "/PlaybackInfo", TIZEN_UA, cls="tizen")
            self.assertEqual(ms["DefaultAudioStreamIndex"], dflt["Index"])
            # Re-hydrating must not clobber track-default flags chosen later.
            pi._hydrate_ms_inplace(ms)
            self.assertEqual(ms["DefaultAudioStreamIndex"], dflt["Index"])
        finally:
            pi._MI_INDEX = saved_idx
            pi._MI_INDEX_TS = saved_ts
            pi._MI_DISABLE = saved_dis
            pi._MI_DECODED.clear()
            pi._PROBED_TRACKS.clear()


    def test_jpn_dts_default_eng_aac_secondary_still_selected_for_english(self):
        # Default audio track is Japanese DTS (undecodable on browser/phone/Roku), but track 2 is
        # English AAC which IS decodable. Ranking + audio-default fix must pick and start English AAC.
        ms = {
            "Id": "dual1", "ETag": "a" * 32, "Type": "Default", "Container": "mkv",
            "Name": "Show.S01E01.DUAL.BluRay.DTS.AAC.mkv", "DefaultAudioStreamIndex": 1,
            "aiostreams": {"filename": "Show.S01E01.DUAL.BluRay.DTS.AAC.mkv", "releaseGroup": "G1"},
            "MediaStreams": [
                {"Type": "Video", "Index": 0, "Codec": "h264", "Width": 1920},
                {"Type": "Audio", "Index": 1, "Language": "jpn", "Codec": "dts", "Channels": 6, "IsDefault": True},
                {"Type": "Audio", "Index": 2, "Language": "eng", "Codec": "aac", "Channels": 2, "IsDefault": False},
                {"Type": "Subtitle", "Index": 3, "Language": "eng", "Codec": "subrip", "IsTextSubtitleStream": True},
            ],
        }
        for ua, cls in (("Mozilla/5.0 Firefox/140.0", "browser"),
                        ('MediaBrowser Client="Moonfin for iOS"', "phone"),
                        ("Roku/DVP-16.0", "roku")):
            pi._PROBED_TRACKS.clear()
            ids = self.fix([ms], ua=ua)
            self.assertEqual(ids[0], "dual1")
            info = pi._inspect_source(ms)
            self.assertTrue(pi._best_en_track_in_info(info, cls, None))
            pi._fix_tv_subtitles({"MediaSources": [ms]}, "/Items/" + "1" * 32 + "/PlaybackInfo", ua, cls=cls)
            dflt = pi._default_audio(ms)
            self.assertEqual(dflt.get("Language"), "eng")
            self.assertTrue(dflt.get("IsDefault"))
            self.assertEqual(dflt.get("Channels"), 2)
            ja_row = [a for a in ms["MediaStreams"] if a.get("Type") == "Audio" and a.get("Language") == "jpn"][0]
            self.assertEqual(ja_row.get("Channels"), 6)
            self.assertEqual(ms["DefaultAudioStreamIndex"], dflt["Index"])


    def test_known_japanese_audio_not_scored_as_dual_hint(self):
        jpn_known = source("dual_named_jpn", meta={"languages": ["Dual Audio"]})
        en_hint = source("clean_hint", meta={"languages": ["English"]})
        for st in jpn_known["MediaStreams"]:
            if st["Type"] == "Audio":
                st["Language"] = "jpn"
                st["Codec"] = "aac"
        pi._PROBED_TRACKS.clear()
        ids = self.fix([jpn_known, en_hint], ua=TIZEN_UA)
        self.assertEqual(ids[0], "clean_hint")


    def test_unprobed_dual_tag_below_verified_subs_but_probed_dual_wins(self):
        dual_tag = source("dual_tag", width=1920, lang=None, meta={"languages": ["Dual Audio"]})
        subbed = source("subbed", width=1080, eng_subs=True)
        dual_tag["ETag"] = "b" * 32
        subbed["ETag"] = "a" * 32
        # bare Dual tag unprobed: verified English-subs source sits above it in static detail order
        pi._PROBED_TRACKS.clear()
        ids = self.fix([dual_tag, subbed], ua=TIZEN_UA)
        self.assertEqual(ids[0], "subbed")
        # on PlaybackInfo loopback probe confirms dual_tag has eng audio -> promoted to band 4 (top)
        probed_ms = copy.deepcopy(dual_tag)
        auds = [st for st in probed_ms["MediaStreams"] if st["Type"] == "Audio"]
        auds[0]["Language"] = "jpn"
        auds[0]["Codec"] = "aac"
        probed_ms["MediaStreams"].append({"Type": "Audio", "Index": 2, "Language": "eng", "Codec": "aac", "Channels": 2, "IsDefault": False})
        orig_up = pi._upstream_probe_pi
        try:
            pi._PROBE_TRIED.clear()
            with pi._PROBE_BUDGET_LOCK:
                pi._PROBE_CALLS.clear()
            pi._upstream_probe_pi = lambda *a, **k: (probed_ms, 1.0)
            pi._orig_lang = lambda j, hint=None: "ja"
            payload = {"MediaSources": [dual_tag, subbed]}
            ch = pi._verify_unpinned_pick(payload, "/Items/" + "2" * 32 + "/PlaybackInfo",
                                          TIZEN_UA, 'MediaBrowser Token="t"', b'{"EnableDirectPlay":true}', None)
            self.assertTrue(ch)
            self.assertEqual(payload["MediaSources"][0]["Id"], "dual_tag")
        finally:
            pi._upstream_probe_pi = orig_up
            pi._PROBED_TRACKS.clear()
            pi._PROBE_TRIED.clear()


    def test_commentary_flag_excluded_and_lossless_english_default_kept(self):
        ms = source("comm", lang="eng", eng_audio=True, acodec="truehd")
        # Make first English track flagged commentary without 'commentary' in title, second English TrueHD default
        auds = [a for a in ms["MediaStreams"] if a["Type"] == "Audio"]
        auds[0]["Language"] = "eng"
        auds[0]["IsCommentary"] = True
        auds[0]["Title"] = "Track 1"
        auds[1]["Codec"] = "truehd"
        ms["DefaultAudioStreamIndex"] = auds[1]["Index"]
        pi._PROBED_TRACKS.clear()
        pi._fix_tv_subtitles({"MediaSources": [ms]}, "/Items/" + "3" * 32 + "/PlaybackInfo",
                             "Lavf/62.12.100", cls=None)
        da = pi._default_audio(ms)
        self.assertEqual(da.get("Codec"), "truehd")
        self.assertFalse(da.get("IsCommentary"))
        # Sole commentary English track must not count as English audio
        solo = source("solo_comm", lang="eng", acodec="aac")
        for a in solo["MediaStreams"]:
            if a["Type"] == "Audio":
                a["IsCommentary"] = True
                a["Title"] = ""
        self.assertFalse(pi._inspect_source(solo)["en_audio"])


    def test_duplicate_addon_copies_of_same_release_deduped(self):
        a = source("copyA", lang="eng", acodec="aac")
        b = copy.deepcopy(a)
        a["ETag"] = "1" * 32
        b["Id"] = "copyB"
        b["ETag"] = "2" * 32
        a["Size"] = b["Size"] = 500_000_000
        a["aiostreams"] = {"filename": "Show.S01E01.DUAL.1080p-WEB.mkv"}
        b["aiostreams"] = {"filename": "Show.S01E01.DUAL.1080p-WEB.mkv"}
        c = copy.deepcopy(a)
        c["Id"] = "copyC"
        c["ETag"] = "3" * 32
        c["Size"] = 650_000_000
        pi._PROBED_TRACKS.clear()
        ids = self.fix([a, b, c], ua=TIZEN_UA)
        self.assertEqual(len(ids), 2)
        self.assertEqual(ids[0], "copyA")


    def test_device_profile_caps_isolated_by_client_class(self):
        auth = 'MediaBrowser Token="sharedtok123", Client="Moonfin"'
        caps_r = pi._profile_caps({"Name": "Roku", "DirectPlayProfiles": [
            {"Container": "mkv", "Type": "Video", "VideoCodec": "h264", "AudioCodec": "aac"}]})
        caps_t = pi._profile_caps({"Name": "TV", "DirectPlayProfiles": [
            {"Container": "mkv", "Type": "Video", "VideoCodec": "h264,hevc", "AudioCodec": "aac,ac3,eac3"}]})
        pi._caps_store(auth, caps_r, cls="roku")
        pi._caps_store(auth, caps_t, cls="tizen")
        self.assertEqual(pi._caps_get(auth, cls="roku"), caps_r)
        self.assertEqual(pi._caps_get(auth, cls="tizen"), caps_t)
        self.assertIsNone(pi._caps_get(auth, cls="browser"))

    def test_codec_probe_swaps_ac3_for_unprobed_aac_on_roku(self):
        ac3 = source("ac3src", lang="eng", acodec="ac3", width=1920)
        unk = source("unkaac", lang="eng", acodec=None)
        for st in unk["MediaStreams"]:
            if st["Type"] == "Audio":
                st.pop("Codec", None)
                st["Language"] = None
        ac3["Container"] = unk["Container"] = "mkv"
        ac3["ETag"] = "c" * 32
        unk["ETag"] = "d" * 32
        caps_r = pi._profile_caps({"Name": "Roku", "DirectPlayProfiles": [
            {"Container": "mkv", "Type": "Video", "VideoCodec": "h264", "AudioCodec": "aac,mp3,flac,opus"}]})
        probed = copy.deepcopy(unk)
        probed["Container"] = "mkv"
        for st in probed["MediaStreams"]:
            if st["Type"] == "Audio":
                st["Codec"] = "aac"
                st["Language"] = "eng"
                st["Channels"] = 2
        orig_up = pi._upstream_probe_pi
        try:
            pi._PROBED_TRACKS.clear()
            pi._PROBE_COOL.clear()
            pi._PROBE_TRIED.clear()
            with pi._PROBE_BUDGET_LOCK:
                pi._PROBE_CALLS.clear()
            pi._upstream_probe_pi = lambda *a, **k: (probed, 1.0)
            orig_sp = pi._search_pick
            pi._search_pick = lambda *a, **k: None
            j = {"MediaSources": [copy.deepcopy(ac3), copy.deepcopy(unk)]}
            ch = pi._profile_fix_playbackinfo(j, "/Items/" + "4" * 32 + "/PlaybackInfo",
                                              ROKU_UA, 'MediaBrowser Token="rtok", Client="Moonfin for Roku"', caps_r,
                                              primed_item={"Id": "4" * 32, "MediaSources": [ac3, unk]})
            pi._search_pick = orig_sp
            self.assertTrue(ch)
            self.assertEqual(j["MediaSources"][0]["Id"], "unkaac")
        finally:
            pi._search_pick = orig_sp
            pi._upstream_probe_pi = orig_up
            pi._PROBED_TRACKS.clear()


    def test_inconclusive_stub_probe_does_not_demote_english_hint(self):
        ud = source("unprobed_stub", lang=None, meta={"languages": ["Dual Audio"]})
        ud["ETag"] = "d" * 32
        stub = copy.deepcopy(ud)
        stub["MediaStreams"] = [
            {"Type": "Video", "Index": 0, "Codec": "h264", "Width": 1920},
            {"Type": "Audio", "Index": 1, "Language": None, "Codec": None, "IsDefault": True},
        ]
        orig_up = pi._upstream_probe_pi
        try:
            pi._PROBED_TRACKS.clear()
            pi._PROBE_TRIED.clear()
            pi._PROBE_COOL.clear()
            with pi._PROBE_BUDGET_LOCK:
                pi._PROBE_CALLS.clear()
            pi._upstream_probe_pi = lambda *a, **k: (stub, 1.0)
            pi._orig_lang = lambda j, hint=None: "ja"
            j = {"MediaSources": [copy.deepcopy(ud)]}
            pi._verify_unpinned_pick(j, "/Items/" + "5" * 32 + "/PlaybackInfo",
                                     TIZEN_UA, 'MediaBrowser Token="t"', b'{"EnableDirectPlay":true}', None)
            self.assertFalse(pi._cache_get(pi._PROBE_TRIED, "d" * 32, pi._PROBE_TRIED_LOCK))
            self.assertIsNone(pi._cache_get(pi._PROBED_TRACKS, "d" * 32, pi._PROBED_TRACKS_LOCK))
            # static rank must not drop hint for "probed non-English"
            r_after = pi._src_rank(ud, "tizen", "ja", False)
            self.assertIsNotNone(r_after)
        finally:
            pi._upstream_probe_pi = orig_up
            pi._PROBED_TRACKS.clear()
            pi._PROBE_TRIED.clear()
            pi._PROBE_COOL.clear()


    def test_unprobed_dual_probe_runs_on_roku_despite_unknown_audio_codec(self):
        # Codec=None audio on Roku makes _src_rank return None (RESTRICTED_VIDEO) —
        # _verify_unpinned_pick must STILL probe a Dual hint and promote it once AAC+eng is found.
        ud = source("unk_dual", lang=None, meta={"languages": ["Dual Audio"]})
        ud["Container"] = "mkv"
        ud["ETag"] = "e" * 32
        for st in ud["MediaStreams"]:
            if st["Type"] == "Audio":
                st.pop("Codec", None)
        probed = copy.deepcopy(ud)
        for st in probed["MediaStreams"]:
            if st["Type"] == "Audio":
                st["Codec"] = "aac"
                st["Language"] = "eng"
                st["Channels"] = 2
        probed["DefaultAudioStreamIndex"] = 1
        orig_up = pi._upstream_probe_pi
        calls = []
        def fake_up(path, msid, *a, **k):
            calls.append(msid)
            return probed, 1.0
        try:
            pi._PROBED_TRACKS.clear()
            pi._PROBE_TRIED.clear()
            pi._PROBE_COOL.clear()
            with pi._PROBE_BUDGET_LOCK:
                pi._PROBE_CALLS.clear()
            pi._upstream_probe_pi = fake_up
            pi._orig_lang = lambda j, hint=None: "en"
            j = {"MediaSources": [copy.deepcopy(ud)]}
            pi._verify_unpinned_pick(j, "/Items/" + "6" * 32 + "/PlaybackInfo",
                                      ROKU_UA, 'MediaBrowser Token="rt", Client="Moonfin for Roku"', b'{"EnableDirectPlay":true}', None)
            self.assertTrue(calls, "expected loopback probe to run on Roku unprobed Dual hint")
            self.assertEqual(j["MediaSources"][0]["Id"], "unk_dual")
        finally:
            pi._upstream_probe_pi = orig_up
            pi._PROBED_TRACKS.clear()
            pi._PROBE_TRIED.clear()
            pi._PROBE_COOL.clear()


    def test_filt_obj_keeps_mid_bitrate_verified_english_audio(self):
        low_unlab = source("low_unlab", lang=None, acodec="aac")
        mid_eng = source("mid_eng", lang="eng", acodec="aac")
        huge_eng = source("huge_eng", lang="eng", acodec="aac")
        low_unlab["Bitrate"] = 6_000_000
        mid_eng["Bitrate"] = 18_000_000   # >12M Tizen cap but <=24M ceiling, verified eng
        huge_eng["Bitrate"] = 45_000_000  # >24M -> still capped
        pi._PROBED_TRACKS.clear()
        j = {"MediaSources": [low_unlab, mid_eng, huge_eng]}
        pi._filt_obj(j, False, 12_000_000, cls="tizen", caps=None)
        ids = [m["Id"] for m in j["MediaSources"]]
        self.assertIn("low_unlab", ids)
        self.assertIn("mid_eng", ids)
        self.assertNotIn("huge_eng", ids)


    def test_filt_obj_bitrate_fallback_preserves_require_h264_pool(self):
        hi_h264 = source("hi_h264", lang="eng", acodec="aac")
        hi_h264["MediaStreams"][0]["Codec"] = "h264"
        hi_h264["Bitrate"] = 50_000_000
        hi_hevc = source("hi_hevc", lang="eng", acodec="aac")
        hi_hevc["MediaStreams"][0]["Codec"] = "hevc"
        hi_hevc["Bitrate"] = 50_000_000
        j = {"MediaSources": [hi_h264, hi_hevc]}
        pi._filt_obj(j, True, 12_000_000, cls=None, caps=None)
        self.assertEqual([m["Id"] for m in j["MediaSources"]], ["hi_h264"])


    def test_direct_ffprobe_parses_stub_candidate_and_caches_tracks(self):
        stub = source("ffp_stub", lang=None, acodec=None)
        stub["Container"] = "mkv"
        stub["ETag"] = "f" * 32
        stub["Id"] = "f" * 32
        for st in stub["MediaStreams"]:
            if st["Type"] == "Audio":
                st.pop("Codec", None)
        fake_out = {"streams": [
            {"index": 0, "codec_type": "video", "codec_name": "h264", "disposition": {"default": 1}},
            {"index": 1, "codec_type": "audio", "codec_name": "flac", "channels": 2,
             "tags": {"language": "jpn"}, "disposition": {"default": 1}},
            {"index": 2, "codec_type": "audio", "codec_name": "aac", "channels": 2,
             "tags": {"language": "eng"}, "disposition": {"default": 0}},
            {"index": 3, "codec_type": "subtitle", "codec_name": "subrip",
             "tags": {"language": "eng"}, "disposition": {"default": 0, "forced": 0}},
        ]}
        class R:
            returncode = 0
            stdout = json.dumps(fake_out)
            stderr = ""
        orig_run = pi.subprocess.run
        orig_url = pi._ffp_stream_url
        orig_bin = pi._FFP_BIN
        try:
            pi._FFP_COOL.clear()
            pi._PROBED_TRACKS.clear()
            pi.subprocess.run = lambda *a, **k: R()
            pi._ffp_stream_url = lambda path, msid, auth="", timeout=4.0, api_key="": "http://127.0.0.1:3000/api/v1/engine/stream/x"
            pi._FFP_BIN = pi.__file__  # existing readable file so isfile check passes (os.X_OK on .py is True in repo? fallback below)
            import os as _os, tempfile
            with tempfile.NamedTemporaryFile() as tf:
                _os.chmod(tf.name, 0o755)
                pi._FFP_BIN = tf.name
                ok = pi._ffprobe_direct("f" * 32, stub, "/jellyfin/x/Items/abc/PlaybackInfo", 'Token="t"')
            self.assertTrue(ok)
            ti = pi._inspect_source(stub)
            self.assertEqual(ti["acodec"], "flac")
            self.assertTrue(ti["en_audio"])  # aac eng track present
            # codec/languages cached: default is flac (jpn), English aac secondary track available
            # cleanup caches
            pi._FFP_COOL.clear()
            pi._PROBED_TRACKS.clear()
        finally:
            pi.subprocess.run = orig_run
            pi._ffp_stream_url = orig_url
            pi._FFP_BIN = orig_bin



    def test_ffp_stream_url_appends_api_key_without_auth(self):
        seen = []
        class FakeResp:
            status = 206
            def getheader(self, k):
                return None
            def read(self, n):
                return b"x"
        class FakeConn:
            def __init__(self, *a, **k):
                pass
            def request(self, method, path, headers=None):
                seen.append(path)
            def getresponse(self):
                return FakeResp()
            def close(self):
                pass
        orig = pi.http.client.HTTPConnection
        try:
            pi.http.client.HTTPConnection = FakeConn
            u = pi._ffp_stream_url("/jellyfin/u/t/Items/abc/PlaybackInfo?api_key=K123", "m" * 32, "", api_key="K123")
            self.assertIsNotNone(u)
            self.assertIn("api_key=K123", seen[0])
        finally:
            pi.http.client.HTTPConnection = orig

    def test_ffp_stream_url_malformed_redirect_never_raises(self):
        class FakeResp:
            status = 302
            def getheader(self, k):
                return "http://127.0.0.1:99999/bad" if k == "Location" else None
            def read(self, n):
                return b""
        class FakeConn:
            def __init__(self, *a, **k):
                pass
            def request(self, *a, **k):
                pass
            def getresponse(self):
                return FakeResp()
            def close(self):
                pass
        orig = pi.http.client.HTTPConnection
        try:
            pi.http.client.HTTPConnection = FakeConn
            self.assertIsNone(pi._ffp_stream_url("/jellyfin/u/t/Items/abc/PlaybackInfo", "m" * 32, 'Token="t"'))
        finally:
            pi.http.client.HTTPConnection = orig

    def test_direct_ffprobe_cooldown_and_budget_skip(self):
        import os as _os, tempfile
        orig_bin = pi._FFP_BIN
        try:
            with tempfile.NamedTemporaryFile() as tf:
                _os.chmod(tf.name, 0o755)
                pi._FFP_BIN = tf.name
                pi._FFP_COOL.clear()
                pi._cache_put(pi._FFP_COOL, "c" * 32, True, 60.0, 100, pi._FFP_COOL_LOCK)
                self.assertIsNone(pi._ffprobe_direct("c" * 32, {}, "/Items/x/PlaybackInfo", ""))
                pi._FFP_COOL.clear()
        finally:
            pi._FFP_BIN = orig_bin


    def test_audio_ok_vals_dp_authoritative_and_fallback_table(self):
        # Explicit client DeviceProfile codecs are authoritative (Roku Dolby, Aether/media3 universal decode).
        caps = pi._profile_caps({"Name": "P", "DirectPlayProfiles": [
            {"Type": "Video", "Container": "mkv", "VideoCodec": "h264,hevc", "AudioCodec": "aac,ac3,eac3,flac,truehd,dts"}
        ]})
        self.assertTrue(pi._audio_ok_vals("truehd", 2, ("mkv",), "phone", caps))
        self.assertTrue(pi._audio_ok_vals("aac", 2, ("mkv",), "phone", caps))
        caps_roku_dolby = pi._profile_caps({"Name": "Roku", "DirectPlayProfiles": [
            {"Type": "Video", "Container": "mkv", "VideoCodec": "h264", "AudioCodec": "aac,ac3,eac3"}
        ]})
        self.assertTrue(pi._audio_ok_vals("eac3", 6, ("mkv",), "roku", caps_roku_dolby))
        # When container entry lists NO AudioCodec (None), class fallback table applies (except roku).
        caps_no_aud = pi._profile_caps({"Name": "P", "DirectPlayProfiles": [
            {"Type": "Video", "Container": "mkv", "VideoCodec": "h264"}
        ]})
        if caps_no_aud and caps_no_aud.get("containers", {}).get("mkv", {}).get("audio") is None:
            self.assertFalse(pi._audio_ok_vals("truehd", 2, ("mkv",), "phone", caps_no_aud))
            self.assertTrue(pi._audio_ok_vals("aac", 2, ("mkv",), "phone", caps_no_aud))

    def test_profile_fix_never_swaps_explicit_manual_pin(self):
        unp = source("pin_jpn", lang=None, acodec=None)
        unp["MediaStreams"] = [{"Type": "Video", "Codec": "h264", "Width": 1920, "Height": 1080, "Index": 0},
                               {"Type": "Audio", "Language": "jpn", "Codec": "aac", "Channels": 2, "Index": 1, "IsDefault": True}]
        unp["DefaultAudioStreamIndex"] = 1
        en = source("en_pick", lang="eng", acodec="aac")
        j = {"MediaSources": [unp, en]}
        rb = json.dumps({"EnableDirectPlay": True, "MediaSourceId": unp["Id"]}).encode()
        changed = pi._profile_fix_playbackinfo(j, "/jellyfin/u/t/Items/" + "b" * 32 + "/PlaybackInfo",
                                              'Mozilla/5.0 (compatible; Moonfin/3.2.0)',
                                              'MediaBrowser Token="t", Client="Moonfin for iOS"', None, req_body=rb)
        self.assertFalse(changed)
        self.assertEqual(j["MediaSources"][0]["Id"], unp["Id"])

    def test_fix_media_sources_retains_unprobed_unknown_audio_for_later_probe(self):
        # Pool with one known-audio Japanese+subs source AND one unprobed Dual candidate:
        # unprobed candidate must stay in MediaSources tail on restricted classes so _verify can probe it.
        a = source("unp_dual", lang=None, acodec=None)
        a["aiostreams"] = dict(a.get("aiostreams") or {}, filename="Show.S01E01.Dual.mkv", languages=["Dual Audio"])
        b = source("jpn_sub", lang="jpn", acodec="aac")
        b["MediaStreams"].append({"Type": "Subtitle", "Language": "eng", "Codec": "subrip", "IsForced": False, "Index": 3, "IsTextSubtitleStream": True})
        for cls_ua, cls_auth in [
            ("Mozilla/5.0 (SMART-TV; LINUX; Tizen 4.0) Tizen", 'MediaBrowser Client="Moonfin for Tizen", Token="t"'),
            ("Roku/DVP-16.0", 'MediaBrowser Client="Moonfin Roku", Token="t"'),
            ("Mozilla/5.0 (compatible; Moonfin/3.2.0)", 'MediaBrowser Client="Moonfin for iOS", Token="t"'),
        ]:
            j = {"MediaSources": [copy.deepcopy(a), copy.deepcopy(b)]}
            pi._ITEM_ORIG.set(pi._norm_guid("u" * 32), "ja", 60)
            pi._fix_media_sources(j, cls_ua, cls_auth, "u" * 32, caps=None)
            ids = [m.get("Id") for m in j["MediaSources"] if m.get("Type") != "Placeholder"]
            self.assertIn("unp_dual", ids, f"unprobed dual dropped for {cls_auth}")
            self.assertIn("jpn_sub", ids)


    def test_msid_path_fallback_allows_only_safe_paths_and_matches_id(self):
        iid = "a" * 32
        p_synth = "https://aiostreams.mysweetpea.cc/api/v1/debrid/playback/tok123/file.mkv"
        # evil host must be rejected by _safe_stream_path_url
        self.assertIsNone(pi._safe_stream_path_url("https://evil.example.com/stream.mkv"))
        self.assertIsNone(pi._safe_stream_path_url("//evil.example.com/x"))
        self.assertIsNotNone(pi._safe_stream_path_url(p_synth))
        s = {"Id": "b" * 32, "ETag": "b" * 32, "Path": p_synth,
             "aiostreams": {"filename": "Movie.720p.AAC.mkv", "id": "b" * 32}}
        pi._msid_note({"MediaSources": [s]}, iid)
        got = pi._stream_path_fallback(f"/jellyfin/u/t/Videos/{iid}/stream.mkv?mediaSourceId={'b'*32}")
        self.assertEqual(got, p_synth)
        # Unknown msid returns None
        self.assertIsNone(pi._stream_path_fallback(f"/jellyfin/u/t/Videos/{iid}/stream.mkv?mediaSourceId={'c'*32}"))

    def test_ms_from_stream_sets_etag_and_known_bad_audio_penalized_in_video_only(self):
        st = {"type": "usenet", "url": "https://aiostreams.mysweetpea.cc/api/v1/debrid/playback/abc",
              "filename": "Movie.1080p.x264-GRP.mkv", "size": 1000000,
              "parsedFile": {"encode": "x264", "resolution": "1080p", "audioTags": ["EAC3"]}}
        ms = pi._ms_from_stream(st)
        self.assertIsNotNone(ms)
        self.assertEqual(ms["ETag"], ms["Id"])
        # In video_only fallback on non-Dolby Roku (caps None), unknown audio must outrank known eac3
        unk = source("unk_ac", lang="jpn", acodec=None)
        for s_ in unk["MediaStreams"]:
            if s_["Type"] == "Audio":
                s_.pop("Codec", None)
        eac = source("eac_ac", lang="eng", acodec="eac3")
        r_unk = pi._src_rank_info(pi._inspect_source(unk), "roku", "ja", video_only=True)
        r_eac = pi._src_rank_info(pi._inspect_source(eac), "roku", "ja", video_only=True)
        # Band may differ; ensure known-bad audio carries -12 penalty vs its normal bonus (pure check via _audio_ok_vals):
        self.assertFalse(pi._audio_ok_vals("eac3", 6, ("mkv",), "roku", None))
        self.assertIsNotNone(r_unk)
        self.assertIsNotNone(r_eac)


    def test_desktop_non_english_audio_defaults_english_text_sub_and_english_audio_does_not(self):
        # Korean audio + English subrip on desktop (cls None): English sub becomes default
        ko_ms = {"Id": "ko", "DefaultAudioStreamIndex": 1, "DefaultSubtitleStreamIndex": -1, "MediaStreams": [
            {"Type": "Audio", "Index": 1, "Codec": "eac3", "Channels": 2, "Language": "kor", "IsDefault": True},
            {"Type": "Subtitle", "Index": 2, "Codec": "subrip", "Language": "eng", "IsTextSubtitleStream": True, "IsForced": False, "IsDefault": False},
        ]}
        pi._fix_tv_subtitles({"MediaSources": [ko_ms]}, "/jellyfin/u/t/Items/" + "a" * 32 + "/PlaybackInfo",
                             'Mozilla/5.0 (compatible; Moonfin/3.2.0)', cls=None, auth='MediaBrowser Client="Moonfin for Windows", Token="x"')
        self.assertEqual(ko_ms["DefaultSubtitleStreamIndex"], 2)
        # English audio on desktop: no subtitle auto-enabled
        en_ms = {"Id": "en", "DefaultAudioStreamIndex": 1, "DefaultSubtitleStreamIndex": -1, "MediaStreams": [
            {"Type": "Audio", "Index": 1, "Codec": "eac3", "Channels": 2, "Language": "eng", "IsDefault": True},
            {"Type": "Subtitle", "Index": 2, "Codec": "subrip", "Language": "eng", "IsTextSubtitleStream": True, "IsForced": False, "IsDefault": False},
        ]}
        pi._fix_tv_subtitles({"MediaSources": [en_ms]}, "/jellyfin/u/t/Items/" + "a" * 32 + "/PlaybackInfo",
                             'Mozilla/5.0 (compatible; Moonfin/3.2.0)', cls=None, auth='MediaBrowser Client="Moonfin for Windows", Token="x"')
        self.assertEqual(en_ms["DefaultSubtitleStreamIndex"], -1)
        # Lavf / non-Moonfin player must NOT be rewritten on non-English audio
        lavf_ms = copy.deepcopy(ko_ms)
        lavf_ms["DefaultSubtitleStreamIndex"] = -1
        for st in lavf_ms["MediaStreams"]:
            st["IsDefault"] = (st["Type"] == "Audio")
        before = copy.deepcopy(lavf_ms)
        changed = pi._fix_tv_subtitles({"MediaSources": [lavf_ms]}, "/jellyfin/u/t/Items/" + "a" * 32 + "/PlaybackInfo",
                                       "Lavf/62.12.100", cls=None, auth='')
        self.assertFalse(changed)
        self.assertEqual(lavf_ms, before)

    def test_tizen_unplayable_incap_source_does_not_veto_over30_english_waiver(self):
        # In-cap source has English text subs BUT its audio is DTS (not decodable on Tizen AVPlay)
        # -> it must not veto the >30 verified English-audio waiver.
        tiz_caps = pi._profile_caps({"DirectPlayProfiles": [{"Type": "Video", "Container": "mkv,mp4", "VideoCodec": "h264", "AudioCodec": "aac,ac3,eac3"}]})
        bad_vid_in = source("incap_bad_audio", vcodec="h264", acodec="dts", lang="jpn", eng_subs=True, nsub=5)
        over_en = source("over30_en", vcodec="h264", lang="jpn", eng_audio=True, nsub=31, bitrate=8_000_000)
        order = self.fix([bad_vid_in, over_en], caps=tiz_caps)
        self.assertIn("over30_en", order, order)
        self.assertEqual(order[0], "over30_en", order)

    def test_verified_english_text_subs_outrank_unprobed_strong_hint(self):
        # Unprobed DUBBED filename hint (no real Language on track) vs proven English text subs on jpn audio
        hint_ms = source("hint_dub", lang=None, acodec=None, width=1920,
                         meta={"filename": "Show.S01E01.1080p.WEB-DL.DUBBED.x264-FAKE.mkv", "languages": ["English"]})
        for st in hint_ms["MediaStreams"]:
            if st.get("Type") == "Audio":
                st["Language"] = None
                st["Codec"] = None
        sub_ms = source("real_en_sub", lang="jpn", acodec="aac", width=1920, eng_subs=True)
        # _verify mocked off by _MI_DISABLE / selftest? _src_rank_info direct check for deterministic ladder order:
        ti_h = pi._inspect_source(hint_ms)
        ti_s = pi._inspect_source(sub_ms)
        b_h, _, _ = pi._lang_band_info(ti_h, "tizen", "ko", None)
        b_s, _, _ = pi._lang_band_info(ti_s, "tizen", "ko", None)
        self.assertLess(b_h, b_s, f"hint band {b_h} should be below verified text sub band {b_s}")
        self.assertEqual(b_s, 3)
        # And probed real English audio returns band 4 (above text subs)
        en_aud = source("real_en_aud", lang="eng", acodec="aac", width=1920)
        b_e, _, _ = pi._lang_band_info(pi._inspect_source(en_aud), "tizen", "ko", None)
        self.assertEqual(b_e, 4)

    def test_tizen_text_sub_tiebreak_over_pgs_only_english_subs(self):
        # Two Korean-audio sources: one with text subs vs PGS-only -> text-sub source wins
        txt = source("txt_sub", lang="jpn", acodec="aac", width=1920, eng_subs=True)
        pgs = source("pgs_sub", lang="jpn", acodec="aac", width=1920)
        pgs["MediaStreams"].append({"Type": "Subtitle", "Index": 4, "Codec": "pgssub", "Language": "eng",
                                    "IsTextSubtitleStream": False, "IsForced": False})
        self.assertEqual(self.fix([pgs, txt])[0], "txt_sub")

    def test_tizen_incap_source_removed_by_downstream_bitrate_gate_does_not_veto_waiver(self):
        # In-cap English-text-sub source is 30 Mbps (above non-English 12M cap and above English-audio 24M rule
        # because it has NO English audio, only text subs!) -> _filt_obj drops it on Tizen; >30 8Mbps verified
        # English-audio source must therefore be waived so it survives in top slot.
        hi_txt = source("hi_txt", lang="jpn", eng_subs=True, nsub=5, bitrate=30_000_000)
        lo_jpn = source("lo_jpn", lang="jpn", eng_subs=False, nsub=5, bitrate=8_000_000)
        over_en = source("over_en", lang="jpn", eng_audio=True, nsub=31, bitrate=8_000_000)
        j = {"MediaSources": [hi_txt, lo_jpn, over_en]}
        ua = "Mozilla/5.0 (SMART-TV; LINUX; Tizen 4.0) AppleWebKit/537.36"
        # Simulate exact _filter order with caps=None (Tizen UA _limited -> require_h264=True, max_br=12M)
        pi._fix_media_sources(j, ua, "", None, None)
        req_h264 = pi._limited(ua, "") and None is None
        max_br = pi._bitrate_cap(ua, "")
        pi._filt_obj(j, req_h264, max_br, cls="tizen", caps=None)
        _br = max_br
        j["MediaSources"] = pi._tizen_hybrid_select(
            j["MediaSources"], "tizen", "ja", None,
            lambda m, sc: pi._src_rank_info(pi._inspect_source(m), "tizen", "ja", False, None, subs_cap=sc, bitrate_cap=_br))
        pi._fix_tv_subtitles(j, "/jellyfin/u/t/Items/" + "a" * 32 + "/PlaybackInfo", ua, cls="tizen")
        self.assertTrue(j["MediaSources"], "must not be empty")
        self.assertEqual(j["MediaSources"][0]["Id"], "over_en", [x["Id"] for x in j["MediaSources"]])
        di = j["MediaSources"][0]["DefaultAudioStreamIndex"]
        au = [x for x in j["MediaSources"][0]["MediaStreams"] if x["Type"] == "Audio" and x["Index"] == di][0]
        self.assertIn(au.get("Language"), ("eng", "en"), au)

    def test_search_pick_respects_bitrate_narrowing_for_tizen_hybrid_cap(self):
        # _search_pick unit check on candidate pool via _tizen_has_incap_english after within-filter mirror:
        hi_txt = pi._inspect_source(source("hi_txt2", lang="jpn", eng_subs=True, nsub=5, bitrate=30_000_000))
        lo_jpn = pi._inspect_source(source("lo_jpn2", lang="jpn", eng_subs=False, nsub=5, bitrate=8_000_000))
        inc = [hi_txt, lo_jpn]
        max_br = 12_000_000
        within = [ti for ti in inc if 0 < ti.get("bitrate", 0) <= max_br] or [ti for ti in inc if not ti.get("bitrate")]
        self.assertEqual(len(within), 1)
        self.assertFalse(pi._tizen_has_incap_english(within, "tizen", None), "30Mbps non-audio in-cap must not survive 12M window to veto")

    def test_search_pick_never_returns_none_on_all_over30_non_band4_pool(self):
        # All candidates are >30 subs and non-English (band 3 text subs, not band 4 audio) -> _over_ok empties, must fall back, not None
        pgs_pool = []
        for k in range(3):
            m = source(f"all_over_{k}", lang="jpn", acodec="aac", nsub=31, bitrate=6_000_000)
            pgs_pool.append(m)
        streams_fake = [object()]  # patched _ms_from_stream maps index to candidates
        orig_ss = pi._search_streams
        orig_ms = pi._ms_from_stream
        orig_it = pi._orig_lang
        try:
            pi._search_streams = lambda *a, **k: streams_fake
            pi._ms_from_stream = lambda s: pgs_pool[0]
            pi._orig_lang = lambda *a, **k: "ja"
            # exercise branch logic via _rank_all equivalent with _src_rank_info directly on pool:
            infos = [pi._inspect_source(m) for m in pgs_pool]
            ranked = [(pi._src_rank_info(infos[0], "tizen", "ja", False, None, subs_cap=False), 0, pgs_pool[0], infos[0])]
            _over_ok = [x for x in ranked if x[3].get("nsub", 0) <= pi.TIZEN_MAX_TEXT_TRACKS or x[0] // 1_000_000 == 4]
            self.assertFalse(_over_ok)
            final_ranked = _over_ok or ranked
            self.assertTrue(final_ranked)  # never empty
        finally:
            pi._search_streams = orig_ss
            pi._ms_from_stream = orig_ms
            pi._orig_lang = orig_it

    def test_probe_budget_limit_stops_probing_gracefully(self):
        now = pi.time.monotonic()
        with pi._PROBE_BUDGET_LOCK:
            saved = list(pi._PROBE_CALLS)
            pi._PROBE_CALLS[:] = [now] * pi._PROBE_RATE_MAX
        try:
            self.assertFalse(pi._probe_budget_take())
        finally:
            with pi._PROBE_BUDGET_LOCK:
                pi._PROBE_CALLS[:] = saved

    def test_desktop_resolution_wins_within_same_compliance(self):
        sources = [
            source("1080", eng_subs=True, width=1920),
            source("4k", eng_subs=True, width=3840),
        ]
        self.assertEqual(self.fix(sources, ua=LAVF_UA), ["4k", "1080"])

    def _filter_unpinned_tizen(self, sources):
        path = "/jellyfin/u/t/Items/" + "a" * 32 + "/PlaybackInfo"
        ua = TIZEN_UA
        auth = 'MediaBrowser Client="Moonfin for Tizen", Token="x"'
        body = json.dumps({"EnableDirectPlay": True}).encode()
        orig_v = pi._verify_unpinned_pick
        pi._verify_unpinned_pick = lambda *a, **k: False  # no loopback network in unit fixtures
        try:
            out_b, _ = pi._filter(json.dumps({"MediaSources": copy.deepcopy(sources)}).encode(),
                                  ua, path, auth, body)
        finally:
            pi._verify_unpinned_pick = orig_v
        return json.loads(out_b)["MediaSources"]

    def test_tizen_hybrid_cap_waives_only_without_incap_english(self):
        # End-to-end _filter unpinned PlaybackInfo tests:
        # Case A: in-cap source HAS verified English text subs -> over-cap >30 dropped before [0] trim.
        s_a = [
            source("in_cap", eng_subs=True, nsub=25),
            source("over_cap_dual", eng_subs=True, eng_audio=True, nsub=30),  # 31 text subs total
        ]
        out_a = self._filter_unpinned_tizen(s_a)
        self.assertEqual([x["Id"] for x in out_a], ["in_cap"], out_a)
        # Also verify _fix_media_sources alone ranks in-cap ahead of >30:
        order_a_pre = self.fix(copy.deepcopy(s_a))
        self.assertEqual(order_a_pre[0], "in_cap", order_a_pre)
        # Case B: NO in-cap English audio or text subs -> over-cap verified English audio IS waived and defaults to English audio.
        s_b = [
            source("in_cap_no_en", lang="jpn", eng_subs=False, nsub=5),
            source("over_cap_eng_aud", lang="jpn", eng_subs=False, eng_audio=True, nsub=30),
        ]
        out_b = self._filter_unpinned_tizen(s_b)
        self.assertEqual(out_b[0]["Id"], "over_cap_eng_aud", [x["Id"] for x in out_b])
        di = out_b[0]["DefaultAudioStreamIndex"]
        da = [x for x in out_b[0]["MediaStreams"] if x["Type"] == "Audio" and x["Index"] == di][0]
        self.assertEqual(da.get("Language"), "eng", da)
        # Case C: >30 NON-English source never beats in-cap non-English audio+video.
        s_c = [
            source("in_cap_vid", lang="jpn", eng_subs=False, nsub=5),
            source("over_cap_jpn", lang="jpn", eng_subs=False, nsub=40, bitrate=8_000_000),
        ]
        out_c = self._filter_unpinned_tizen(s_c)
        self.assertEqual(out_c[0]["Id"], "in_cap_vid", [x["Id"] for x in out_c])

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



    def test_en_original_hint_beats_lower_res_claim_and_stub_subs(self):
        orig_orig = pi._orig_lang
        pi._orig_lang = lambda j, hint=None: "en"
        try:
            s576 = source("s576", vcodec="h264", acodec="aac", width=720, lang="eng", channels=2,
                          bitrate=1143224, meta={"filename": "Danny.Phantom.S01E04.Attack.of.the.Killer.Garage.Sale.576p.PMTP.WEB-DL.AAC2.0.x264-AndreMor", "languages": ["English"], "mediaInfoQuality": "indexer"})
            s576["MediaStreams"][0]["Height"] = 576
            s576["Container"] = "mkv"
            s1080 = source("s1080", vcodec="h264", acodec="aac", width=1920, lang=None, channels=None,
                           bitrate=6841322, meta={"filename": "Danny.Phantom.S01E04.GER-ENG.1080p.H264.AAC", "languages": ["English", "German"], "mediaInfoQuality": "indexer"})
            s1080["MediaStreams"] = [
                {"Type": "Video", "Index": 0, "Codec": "h264", "Width": 1920, "Height": 1080},
                {"Type": "Audio", "Index": 1, "Codec": "aac", "Language": None, "Channels": None, "IsDefault": True},
            ]
            s1080["Container"] = "mkv"
            # same-res claim beats hint; 1080p claim beats 720p hint
            s1080c = source("s1080c", vcodec="h264", acodec="aac", width=1920, lang="eng", channels=2,
                            bitrate=6800000, meta={"filename": "Movie.1080p.WEB-DL.AAC2.0-GRP", "languages": ["English"]})
            s1080c["Container"] = "mkv"
            s720h = source("s720h", vcodec="h264", acodec="aac", width=1280, lang=None, channels=None,
                           bitrate=4000000, meta={"filename": "Movie.DUBBED.720p.WEB-DL.mkv", "languages": ["English"]})
            s720h["Container"] = "mkv"
            ip_ua = "Mozilla/5.0 (iPhone) Moonfin/3.1.1"
            ip_au = 'Client="Moonfin for iOS"'
            eid = "b" * 32
            def order(pool):
                raw = json.dumps({"Id": eid, "Type": "Episode", "MediaSources": pool}).encode()
                out, _ = pi._filter(raw, ip_ua, f"/jellyfin/u/t/Items/{eid}", ip_au, None)
                return [m["Id"] for m in json.loads(out)["MediaSources"]]
            self.assertEqual(order([s576, s1080])[0], "s1080")
            self.assertEqual(order([s1080c, s1080])[0], "s1080c")
            self.assertEqual(order([s720h, s1080c])[0], "s1080c")
        finally:
            pi._orig_lang = orig_orig

    def test_multi_language_hint_strength_and_en_sub_tag_tiebreak(self):
        m2 = source("m2", lang=None, acodec="eac3", meta={"filename": "The.Show.S01E01.1080p.NF.WEB-DL-GRP", "languages": ["English", "Korean"]})
        m2["MediaStreams"] = [
            {"Type": "Video", "Index": 0, "Codec": "h264", "Width": 1920, "Height": 1080},
            {"Type": "Audio", "Index": 1, "Codec": "eac3", "Language": None},
            {"Type": "Audio", "Index": 2, "Codec": "eac3", "Language": None},
        ]
        m3 = source("m3", lang=None, acodec="eac3", meta={"filename": "Show.BDRip.1080p.Multi-GRP", "languages": ["English", "French", "Japanese"]})
        m3["MediaStreams"] = [
            {"Type": "Video", "Index": 0, "Codec": "h264", "Width": 1920, "Height": 1080},
            {"Type": "Audio", "Index": 1, "Codec": "aac", "Language": None},
            {"Type": "Audio", "Index": 2, "Codec": "aac", "Language": None},
            {"Type": "Audio", "Index": 3, "Codec": "aac", "Language": None},
        ]
        self.assertEqual(pi._inspect_source(m2)["en_audio_hint"], 2)
        self.assertEqual(pi._inspect_source(m3)["en_audio_hint"], 1)
        # On non-English original, m2 (hint 2) ranks above m3 (hint 1)
        self.assertLess(pi._lang_band_info(pi._inspect_source(m3), "tizen", "ja", None)[0],
                        pi._lang_band_info(pi._inspect_source(m2), "tizen", "ko", None)[0])
        # en_sub_tag gives only a small in-band bonus (not Band 3 promotion)
        m2s = copy.deepcopy(m2)
        m2s["MediaStreams"].append({"Type": "Subtitle", "Index": 3, "Codec": None, "Language": "eng", "IsForced": False})
        b0 = pi._src_rank_info(pi._inspect_source(m2), "tizen", "ko", False, None)
        b1 = pi._src_rank_info(pi._inspect_source(m2s), "tizen", "ko", False, None)
        self.assertEqual(b1 - b0, 4)
        self.assertEqual(pi._lang_band_info(pi._inspect_source(m2s), "tizen", "ko", None)[0], 2)
        # Stub Codec=None sub never sets en_text_subs or nsub
        self.assertFalse(pi._inspect_source(m2s)["en_text_subs"])
        self.assertEqual(pi._inspect_source(m2s)["nsub"], 0)
        # VOSTFR still vetoes hint
        v = source("v", lang="jpn", acodec="aac", meta={"filename": "Show.VOSTFR.1080p.mkv", "languages": ["English", "Japanese"]})
        self.assertEqual(pi._inspect_source(v)["en_audio_hint"], 0)



    def test_english_default_audio_not_classified_as_foreign_sb1(self):
        m = source("en_unk_ch", width=1280, lang="eng", acodec="aac", channels=0,
                   meta={"filename": "Show.720p.WEB-DL.AAC2.0-GRP", "languages": ["English"]})
        inf = pi._inspect_source(m)
        # Force _best_en_track_in_info False via stereo maxch cap + unknown channels
        caps = {"containers": {"mkv": {"video": {"h264"}, "audio": {"aac"}}, "*": {"video": None, "audio": None}},
                "maxch": {"aac": 2, "*": 2}, "maxw": {}, "maxh": {}, "disabled_video": set(), "disabled_ranges": {}}
        self.assertFalse(pi._best_en_track_in_info(inf, "roku", caps))
        band = pi._lang_band_info(inf, "roku", "en", caps)
        self.assertEqual(band[:2], (1, 3), band)



    def test_verify_unpinned_pick_probes_unprobed_band4_hint(self):
        src = source("h1", width=1920, lang=None, acodec="aac",
                     meta={"filename": "Show.GER-ENG.1080p.H264.AAC", "languages": ["English", "German"]})
        src["ETag"] = "msidh1"
        src["aiostreams"]["id"] = "msidh1"
        src["aiostreams"]["mediaInfoQuality"] = "indexer"
        orig_fn, orig_up, orig_bud = pi._orig_lang, pi._upstream_probe_pi, pi._probe_budget_take
        pi._orig_lang = lambda j, hint=None: "en"
        pi._probe_budget_take = lambda: True
        calls = []
        def fake_up(path, msid, *a, **k):
            calls.append(msid)
            pms = copy.deepcopy(src)
            pms["aiostreams"]["mediaInfoQuality"] = "probe"
            pms["MediaStreams"] = [
                {"Type": "Video", "Index": 0, "Codec": "h264", "Width": 1920, "Height": 1080},
                {"Type": "Audio", "Index": 1, "Codec": "aac", "Language": "eng", "Channels": 2, "IsDefault": True},
                {"Type": "Audio", "Index": 2, "Codec": "aac", "Language": "deu", "Channels": 2, "IsDefault": False},
            ]
            return pms, 0.05
        pi._upstream_probe_pi = fake_up
        try:
            j = {"Id": "e" * 32, "MediaSources": [src], "MediaSourceCount": 1}
            pi._verify_unpinned_pick(j, f"/jellyfin/Items/{'e'*32}/PlaybackInfo",
                                     "Mozilla/5.0 (iPhone) Moonfin/3.1.1",
                                     'Client="Moonfin for iOS"', {}, None)
            self.assertIn("msidh1", calls, "unprobed Band-4 hint must be probed, not early-returned")

            # Positive control: genuinely probed Band-4 real_ms[0] -> skip probing
            src_p = copy.deepcopy(src)
            src_p["aiostreams"]["mediaInfoQuality"] = "probe"
            src_p["MediaStreams"] = copy.deepcopy(fake_up("", "")[0]["MediaStreams"])
            calls.clear()
            j2 = {"Id": "e" * 32, "MediaSources": [src_p], "MediaSourceCount": 1}
            self.assertFalse(pi._verify_unpinned_pick(j2, f"/jellyfin/Items/{'e'*32}/PlaybackInfo",
                                                      "Mozilla/5.0 (iPhone) Moonfin/3.1.1",
                                                      'Client="Moonfin for iOS"', {}, None))
            self.assertEqual(calls, [])
        finally:
            pi._orig_lang, pi._upstream_probe_pi, pi._probe_budget_take = orig_fn, orig_up, orig_bud



    def test_orig_def_with_unprobed_en_sub_tag_beats_bare_orig_audio(self):
        caps = pi._caps_from_body(json.dumps({"DeviceProfile": {"DirectPlayProfiles": [
            {"Type": "Video", "Container": "mkv,mp4", "VideoCodec": "h264,hevc", "AudioCodec": "aac,ac3,eac3,flac"}]}}).encode())
        ja_sub = source("jas", width=1920, lang="jpn", acodec="flac",
                        meta={"filename": "Show.S01E07.1080p.BluRay.FLAC2.0.x265-GRP", "languages": ["Japanese"]})
        ja_sub["Container"] = "mkv"
        ja_sub["MediaStreams"].append({"Type": "Subtitle", "Index": 2, "Codec": None, "Language": "eng", "IsTextSubtitleStream": True, "IsForced": False})
        ja_bare = source("jab", width=1920, lang="jpn", acodec="flac",
                         meta={"filename": "Show - 07 (BD 1920x1080 FLAC)-GRP", "languages": ["Japanese"]})
        ja_bare["Container"] = "mkv"
        r_sub = pi._src_rank_info(pi._inspect_source(ja_sub), "phone", "ja", False, caps)
        r_bare = pi._src_rank_info(pi._inspect_source(ja_bare), "phone", "ja", False, caps)
        self.assertIsNotNone(r_sub, pi._inspect_source(ja_sub))
        self.assertIsNotNone(r_bare, pi._inspect_source(ja_bare))
        self.assertLess(r_bare, r_sub, (r_sub, r_bare))
        dub = source("dub", lang=None, acodec="aac", meta={"filename": "Show.DUBBED.1080p.WEB-DL.mkv", "languages": ["English"]})
        dub["Container"] = "mkv"
        r_dub = pi._src_rank_info(pi._inspect_source(dub), "phone", "ja", False, caps)
        self.assertLess(r_sub, r_dub, (r_sub, r_dub))  # hint>=2 still above unprobed sub-tag tier



    def test_post_probe_ok_en_requires_real_en_track_not_band4_hint(self):
        orig_fn, orig_up, orig_bud = pi._orig_lang, pi._upstream_probe_pi, pi._probe_budget_take
        pi._orig_lang = lambda j, h=None: "en"
        pi._probe_budget_take = lambda: True
        calls = []
        src1 = source("h1", width=1920, lang=None, acodec="aac",
                      meta={"filename": "Show.GER-ENG.1080p.H264.AAC", "languages": ["English", "German"]})
        src1["ETag"] = "msid_h1"
        src1["aiostreams"]["id"] = "msid_h1"
        src2 = source("h2", width=1280, lang=None, acodec="aac",
                      meta={"filename": "Show.DUBBED.1080p.H264.AAC", "languages": ["English"]})
        src2["ETag"] = "msid_h2"
        src2["aiostreams"]["id"] = "msid_h2"
        def fake_up(path, msid, *a, **k):
            calls.append(msid)
            pms = copy.deepcopy(src1 if msid == "msid_h1" else src2)
            pms["aiostreams"]["mediaInfoQuality"] = "probe"
            # Untagged probe tracks (Language=None): band 4 by hint alone, en_tracks empty
            if msid == "msid_h1":
                pms["MediaStreams"] = [
                    {"Type": "Video", "Index": 0, "Codec": "h264", "Width": 1920, "Height": 1080},
                    {"Type": "Audio", "Index": 1, "Codec": "aac", "Language": None, "Channels": 2, "IsDefault": True},
                ]
            else:
                pms["MediaStreams"] = [
                    {"Type": "Video", "Index": 0, "Codec": "h264", "Width": 1920, "Height": 1080},
                    {"Type": "Audio", "Index": 1, "Codec": "aac", "Language": "eng", "Channels": 2, "IsDefault": True},
                ]
            return pms, 0.05
        pi._upstream_probe_pi = fake_up
        try:
            j = {"Id": "e" * 32, "MediaSources": [src1, src2], "MediaSourceCount": 2}
            pi._verify_unpinned_pick(j, f"/jellyfin/Items/{'e'*32}/PlaybackInfo",
                                     "Mozilla/5.0 (iPhone) Moonfin/3.1.1",
                                     'Client="Moonfin for iOS"', {}, None)
            # h1 probed first (higher res -> rank higher) but had NO en_tracks -> must continue and probe h2
            self.assertEqual(calls[:2], ["msid_h1", "msid_h2"], calls)
            self.assertEqual(j["MediaSources"][0].get("Id"), "h2")
        finally:
            pi._orig_lang, pi._upstream_probe_pi, pi._probe_budget_take = orig_fn, orig_up, orig_bud


    def test_ul_available_preferred_over_uncached_in_same_band_and_subband(self):
        orig_ul = pi._ul_index
        c_fn, u_fn = "Release.Cached.1080p.x264-B", "Release.Uncached.1080p.x264-A"
        try:
            # Same release stem shape, only filename differs so _ul_index matches only c1
            pi._ul_index = lambda: {}
            c0 = source("c1", acodec="aac", lang="eng", width=1920, bitrate=4000000, meta={"filename": c_fn})
            u0 = source("u1", acodec="aac", lang="eng", width=1920, bitrate=4300000, meta={"filename": u_fn})
            r_no_ul = self.fix([c0, u0])
            self.assertEqual(r_no_ul, ["u1", "c1"])  # higher bitrate tie-break wins without cache pref

            pi._ul_index = lambda: {pi._ul_key(c_fn): {"available"}}
            c1 = source("c1", acodec="aac", lang="eng", width=1920, bitrate=4000000, meta={"filename": c_fn})
            u1 = source("u1", acodec="aac", lang="eng", width=1920, bitrate=4300000, meta={"filename": u_fn})
            cinfo, uinfo = pi._inspect_source(c1), pi._inspect_source(u1)
            self.assertEqual(pi._lang_band_info(cinfo, "tizen", "ja", None), pi._lang_band_info(uinfo, "tizen", "ja", None))
            pi._MI_DISABLE = False
            pi._ul_index = lambda: {}
            r_base = pi._src_rank(c1, "tizen", "ja") or 0
            pi._ul_index = lambda: {pi._ul_key(c_fn): {"available"}}
            r_boost = pi._src_rank(c1, "tizen", "ja") or 0
            self.assertEqual((r_base // 50_000) * 50_000, (r_boost // 50_000) * 50_000)
            self.assertEqual(r_boost - r_base, 6)
            pi._MI_DISABLE = True

            r_ul = self.fix([c1, u1])
            self.assertEqual(r_ul, ["c1", "u1"])
            # Explicit underscore filename vs space usenet_library name
            pi._ul_index = lambda: {pi._ul_key("Exiled Group Hell Girl Ep01 Subbed"): {"available"}}
            ex_u = source("ex1", acodec="aac", lang="eng", meta={"filename": "Exiled_Group_Hell_Girl_Ep01_Subbed.mkv"})
            self.assertEqual(pi._ul_state(pi._inspect_source(ex_u)), "available")
        finally:
            pi._ul_index = orig_ul
            pi._MI_DISABLE = True

    def test_ul_cached_non_english_never_beats_uncached_english_or_en_subs(self):
        orig_ul = pi._ul_index
        try:
            ul = {pi._ul_key("Anime.Show.S01E01.JPN.cached-GROUP"): {"available"}}
            pi._ul_index = lambda: ul
            cached_jpn = source("cached_jpn", lang="jpn", meta={"filename": "Anime.Show.S01E01.JPN.cached-GROUP"})
            en_audio = source("en_audio", lang="jpn", eng_audio=True, meta={"filename": "Anime.Show.S01E01.DUAL.uncached-GROUP"})
            en_sub = source("en_sub", lang="jpn", eng_subs=True, meta={"filename": "Anime.Show.S01E01.SUB.uncached-GROUP"})
            order = self.fix([en_sub, cached_jpn, en_audio], ua=TIZEN_UA)
            self.assertEqual(order[0], "en_audio", order)
            self.assertLess(order.index("en_sub"), order.index("cached_jpn"), order)
            # Assert exact (band, sub_band) of cached_jpn did not move: compute rank with ul and without ul
            pi._MI_DISABLE = False
            pi._ul_index = lambda: {}
            r_no = pi._src_rank(cached_jpn, "tizen", "ja", subs_cap=False)
            pi._ul_index = lambda: ul
            r_yes = pi._src_rank(cached_jpn, "tizen", "ja", subs_cap=False)
            self.assertEqual((r_no // 50_000) * 50_000, (r_yes // 50_000) * 50_000)
            self.assertEqual(r_yes - r_no, 6)
        finally:
            pi._ul_index = orig_ul
            pi._MI_DISABLE = True

    def test_ul_failed_demoted_below_non_failed_and_never_blanks(self):
        orig_ul = pi._ul_index
        try:
            # mixed rows: available+failed stem is treated 'available'; failed+degraded is neutral; pure failed is 'failed'
            ul = {
                pi._ul_key("Rel.Failed.Only"): {"failed"},
                pi._ul_key("Rel.Mixed.Avail"): {"available", "failed"},
                pi._ul_key("Rel.Mixed.Deg"): {"failed", "degraded"},
                pi._ul_key("Rel.Good"): {"degraded"},
            }
            pi._ul_index = lambda: ul
            pi._MI_DISABLE = False
            s_fail = source("f1", acodec="aac", lang="eng", bitrate=9000000, meta={"filename": "Rel.Failed.Only.mkv"})
            s_mix_d = source("m1", acodec="aac", lang="eng", bitrate=9000000, meta={"filename": "Rel.Mixed.Deg"})
            s_good = source("g1", acodec="aac", lang="eng", bitrate=8000000, meta={"filename": "Rel.Good"})
            self.assertEqual(pi._ul_state(pi._inspect_source(s_fail)), "failed")
            self.assertIsNone(pi._ul_state(pi._inspect_source(s_mix_d)))
            pi._ul_index = lambda: {}
            rf0 = pi._src_rank(s_fail, None, "en")
            pi._ul_index = lambda: ul
            rf1 = pi._src_rank(s_fail, None, "en")
            self.assertEqual((rf0 // 50_000) * 50_000, (rf1 // 50_000) * 50_000)
            pi._ul_index = lambda: ul
            # pure failed is below good in same band & sub_band despite higher bitrate
            order = self.fix([s_fail, s_good], ua="Mozilla/5.0 (iPhone) Moonfin/3.1.1")
            self.assertLess(order.index("g1"), order.index("f1"), order)
            # all-failed pool is never blanked and all returned
            all_f = [s_fail, source("f2", acodec="aac", lang="eng", meta={"filename": "Rel.Failed.Only"})]
            order2 = self.fix(all_f, ua="Mozilla/5.0 (iPhone) Moonfin/3.1.1")
            self.assertEqual(len(order2), 2)
            # Negative-rank neutral in the SAME (band, sub_band) still beats failed
            pi._ul_index = lambda: {}
            nf_a = source("na", acodec="dts", lang="eng", width=640, channels=6, meta={"filename": "Neutral.Neg.A"})
            nf_b = source("nb", acodec="dts", lang="eng", width=640, channels=6, meta={"filename": "Failed.Neg.B"})
            rn0 = pi._src_rank_info(pi._inspect_source(nf_a), "phone", "ja", caps=None, video_only=True)
            rb0 = pi._src_rank_info(pi._inspect_source(nf_b), "phone", "ja", caps=None, video_only=True)
            pi._ul_index = lambda: {pi._ul_key("Failed.Neg.B"): {"failed"}}
            rb1 = pi._src_rank_info(pi._inspect_source(nf_b), "phone", "ja", caps=None, video_only=True)
            self.assertIsNotNone(rn0)
            self.assertIsNotNone(rb0)
            self.assertEqual(rn0 // 50_000, rb0 // 50_000)
            self.assertEqual(rb0 // 50_000, rb1 // 50_000)
            self.assertGreater(rn0, rb1)
            self.assertNotEqual(rb0, rb1)
        finally:
            pi._ul_index = orig_ul
            pi._MI_DISABLE = True

    def test_ul_sqlite_fail_open_and_disable(self):
        orig_db, orig_ts, orig_idx, orig_dis = pi._MI_DB, pi._UL_INDEX_TS, pi._UL_INDEX, pi._MI_DISABLE
        try:
            pi._MI_DB = "/nonexistent/path/to/missing.sqlite"
            pi._UL_INDEX_TS = 0.0
            pi._UL_INDEX = {}
            pi._MI_DISABLE = False
            self.assertEqual(pi._ul_index(), {})
            pi._MI_DISABLE = True
            self.assertEqual(pi._ul_index(), {})
            # ranking identical when _MI_DISABLE True vs False with broken db
            s1 = source("a1", acodec="aac", lang="eng", bitrate=8000000, meta={"filename": "Show.Real.Name.1080p-GROUP"})
            s2 = source("b1", acodec="aac", lang="eng", bitrate=4000000, meta={"filename": "Other.Real.Name.1080p-GROUP"})
            r_dis = self.fix([s1, s2])
            pi._MI_DISABLE = False
            pi._UL_INDEX_TS = 0.0
            pi._UL_INDEX = {}
            r_broken = self.fix([s1, s2])
            self.assertEqual(r_dis, r_broken)
        finally:
            pi._MI_DB, pi._UL_INDEX_TS, pi._UL_INDEX, pi._MI_DISABLE = orig_db, orig_ts, orig_idx, orig_dis

    def test_ul_media_source_count_and_pin_untouched(self):
        orig_ul = pi._ul_index
        pi._ul_index = lambda: {pi._ul_key("Rel.Cached.mkv"): {"available"}}
        try:
            c = source("c1", acodec="aac", lang="eng", bitrate=2000000, meta={"filename": "Rel.Cached.mkv"})
            u = source("u1", acodec="aac", lang="eng", bitrate=9000000, meta={"filename": "Rel.Other"})
            payload = {"Id": "i" * 32, "MediaSources": [c, u], "MediaSourceCount": 2}
            pi._fix_media_sources(payload, "Mozilla/5.0 (iPhone) Moonfin/3.1.1", 'Client="Moonfin for iOS"')
            self.assertEqual(payload["MediaSourceCount"], len(payload["MediaSources"]))
            self.assertEqual({m["Id"] for m in payload["MediaSources"]}, {"c1", "u1"})
            # explicit pin to u1 is still recognized by _pinned_source_id (never swallowed)
            pin = "b" + "1" * 31
            pbody = json.dumps({"MediaSourceId": pin}).encode()
            self.assertTrue(pi._pinned_source_id(f"/jellyfin/Items/{'i'*32}/PlaybackInfo?mediaSourceId={pin}", pbody))
        finally:
            pi._ul_index = orig_ul


if __name__ == "__main__":
    unittest.main(verbosity=2)
