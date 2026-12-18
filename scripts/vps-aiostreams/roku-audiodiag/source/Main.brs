sub Main()
    ' Roku audio/video capability probe: install as the dev channel (plugin_install,
    ' digest auth rokudev : $ROKU_DEV_PW), launch with POST :8060/launch/dev, then
    ' read the console on tcp/8085 (single connection). Values are what
    ' roDeviceInfo reports, i.e. exactly what Moonfin's getDeviceProfile() puts in
    ' its PlaybackInfo DeviceProfile (CanDecodeAudio / CanDecodeVideo at call time).
    di = CreateObject("roDeviceInfo")
    print "AUDIO_DIAG start"
    print "output_channel="; di.GetAudioOutputChannel()
    codecs = ["aac", "ac3", "eac3", "dts", "flac", "mp3", "opus", "vorbis", "alac", "pcm"]
    for each c in codecs
        line = c + ":"
        for each ch in [2, 6, 8]
            r = di.CanDecodeAudio({Codec: c, ChCnt: ch})
            if r.Result then line = line + " " + ch.toStr() + "=Y" else line = line + " " + ch.toStr() + "=N"
        end for
        rk = di.CanDecodeAudio({Codec: c, ChCnt: 6, Container: "mkv"})
        if rk.Result then line = line + " mkv6=Y" else line = line + " mkv6=N"
        print line
    end for
    for each c in ["mp4", "mkv", "ts"]
        line = "video " + c + ":"
        for each v in ["h264", "mpeg4 avc", "vp9", "hevc", "mpeg1"]
            r = di.CanDecodeVideo({Codec: v, Container: c})
            if r.Result then line = line + " " + v + "=Y" else line = line + " " + v + "=N"
        end for
        print line
    end for
    on = di.GetAudioDecodeInfo()
    if type(on) = "roAssociativeArray" then print "audio_decode_info="; FormatJson(on)
    print "AUDIO_DIAG done"
    sleep(15000)
end sub
