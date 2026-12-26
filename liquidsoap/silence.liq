# Live fallbacks: digital silence on /<mount>-silence for every channel in
# mounts.list, paced in real time.
#
# Live, not a file: Icecast 2.4.4 serves a fallback FILE at ~2.5x realtime, which
# put a compositor's audio 13 s ahead of its realtime-paced video after a 9 s
# Liquidsoap outage; a live mount held 1.0x. One mount per channel, not one
# shared: a returning source with fallback-override takes EVERY listener on its
# fallback, so a shared mount would hand one channel's listeners to another.
# Restarted by the backend when a channel is added. See
# docs/contracts/audio-transport.md.

def env(name, default) =
  v = environment.get(name)
  if v == "" then default else v end
end

ice_host     = env("ICECAST_HOST", "icecast")
ice_port     = int_of_string(env("ICECAST_PORT", "8081"))
ice_password = env("ICECAST_SOURCE_PASSWORD", "")
mounts_list  = env("ICECAST_MOUNTS_LIST", "/etc/ambient/channels/mounts.list")

settings.log.stdout.set(true)
settings.log.file.set(false)
settings.log.level.set(int_of_string(env("LIQ_LOG_LEVEL", "3")))
settings.server.telnet.set(false)

if ice_password == "" then
  log.severe(label="ambient", "event=fatal reason=ICECAST_SOURCE_PASSWORD_unset")
  shutdown()
end

def mount_name(raw) =
  name = string.trim(string.replace(pattern="\r", fun (_) -> "", raw))
  if name == "" or string.sub(name, start=0, length=1) == "#" then
    ""
  else
    if string.sub(name, start=0, length=1) == "/" then string.sub(name, start=1, length=string.length(name) - 1) else name end
  end
end

lines = if file.exists(mounts_list) then string.split(separator="\n", file.contents(mounts_list)) else [] end
names = list.filter(fun (n) -> n != "", list.map(mount_name, lines))

silence = blank()
# Keeps the process alive with an empty mounts.list.
output.dummy(silence)

# Same encoding as every channel: the splice must not change format mid-demux.
list.iter(
  fun (name) -> begin
    output.icecast(
      %mp3(bitrate=256, samplerate=44100, stereo=true),
      host=ice_host,
      port=ice_port,
      mount="/#{name}-silence",
      password=ice_password,
      name="#{name}-silence",
      description="ambient-streamer live fallback",
      silence
    )
    ()
  end,
  names
)

log.important(label="ambient", "event=startup silence_mounts=#{list.length(names)} list='#{mounts_list}'")
