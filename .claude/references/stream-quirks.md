# ICY stream quirks (per-broadcaster)

`_read_icy_now_playing` in `main.py` must handle real broadcaster inconsistencies, not just
the ICY spec: always pass `follow_redirects=True` (several stations 302 to a geo-nearest edge
node — this bit production once); drop a `StreamTitle` equal to that stream's own `icy-name`
header (the broadcaster announcing itself, not a track — all three Sunshine Live streams do
this permanently); drop a `StreamTitle` with no `" - "` separator (a show/station ident, e.g.
Blue Marlin's `Djs Blue Marlin Sessions`); and in `_parse_stream_format`, `icy-br` can be a
comma-joined duplicate (`"256, 256"`), and `icy-audio-info`'s param names and even the header
name itself (`icy-` vs `ice-`) vary by broadcaster.

HLS stations have no ICY concept at all and skip straight to the Shazam fallback
(`shazam_fallback.is_hls(url)`). Before investigating a station that reports no track or a
wrong one, check `streams.md` first — it's the working log of every station already tried,
including which ones send fake/static metadata and why.
