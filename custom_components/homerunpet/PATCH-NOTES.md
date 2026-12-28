# Local patch: a real still for the pet cameras

**Files:** `camera.py` (changed blocks marked `LOCAL PATCH`), `still.py` (new, all of it the
patch), `homerun_api.py` (an import, a warning line and the EZVIZ token's destination, each
marked `LOCAL PATCH`).
**Date:** 2026-11-23, on homerunpet 1.3.0 (manifest `version`), Home Assistant 2026.11.2.
Third version the same day. The first handed the stream address to HA's ffmpeg helper
(review backup-petcam-1 A4 / A5); the second derived the allowed hosts from the first URL
and let a removed entity's MJPEG connection go on (review backup-petcam-2 A1 / A2; both in
ax-home `scratch/reports/platforms-20261123/`).
**By / for:** ax-home (HyperHome), README § Gateway → Cameras in `~/projects/devtools/ax-home`.

## Why

Upstream `async_camera_image` answers `/api/camera_proxy/<entity>` with a cover picture
(`pic` / `pic1`) or else a 1×1 placeholder JPEG (149 bytes). For these cameras the
lookup never finds a cover (it reads the coordinator row, where `pic` sits under
`device`, and that `pic` is only the product icon `icon/*.png` on HomeRun's resource
bucket), so every still was the placeholder and HyperHome showed 「现在没有画面」.
The only live source is the Ezviz cloud HLS address that `stream_source()` hands to
go2rtc for WebRTC. That address carries an access token, so the patch keeps it inside
Home Assistant's Python process: no command line, no log line, no other host.

What the stream looks like (checked 2026-11-23, all three cameras): `https://open.ys7.com/…m3u8`
answers 302 → another `*.ys7.com` host → 302 → a third `*.ys7.com` host, which serves a
live media playlist of 270–620 bytes (no master playlist, no `EXT-X-KEY`, no `EXT-X-MAP`;
MPEG-TS, HEVC Main, 2 s segments); its segment lines are absolute HTTPS URLs on that last
host with their own `Usr` parameter; a segment is 90–450 kB.

## What it does

When there is no cover picture, `async_camera_image` asks `StillCapture` (`still.py`):

- **Fetch** (`fetch_newest_segment`), with Home Assistant's shared client session
  (`async_get_clientsession(hass)`: certificates and host names verified): the playlist;
  redirects followed by hand, at most 3; a master playlist is followed once to its
  highest-bandwidth variant; the newest (last) segment, behind its `EXT-X-MAP` init
  segment if there is one (fMP4). **Hosts:** before each request (the first URL, every
  redirect, a variant, the init segment, the media segment) the URL must be HTTPS on
  `ys7.com` or a dot-separated subdomain of it (`still.EZVIZ_DOMAIN`, a constant: EZVIZ's
  domain, where the integration's API host `open.ys7.com` and every playlist and segment
  host seen live are; not derived from the first URL), judged on the host the connection
  uses (yarl's `raw_host`, IDNA-encoded); an IP address, `evilys7.com`, `ys7.com.evil.test`
  or a URL yarl cannot read is refused (`ezviz_refusal`). Refused: a playlist over 256 kB, init + segment
  over 8 MB, `EXT-X-KEY` with any method but NONE (encryption is not handled:
  `cryptography` is in the container, add AES-128 only if Ezviz starts using it), byte-range
  segments, a TS segment that does not start like MPEG-TS, any HTTP status but 200 / 3xx.
- **Decode** (`decode_jpeg`): our own `asyncio.create_subprocess_exec` of the binary HA's
  ffmpeg integration is configured with (`get_ffmpeg_manager(hass).binary`):
  `ffmpeg -hide_banner -nostats -loglevel quiet -protocol_whitelist pipe -f mpegts|mov
  -i pipe:0 -map 0:v:0 -frames:v 1 -c:v mjpeg -q:v 4 -f image2pipe pipe:1`. The segment
  goes in on stdin, one JPEG (at most 4 MB) comes out on stdout, stderr is /dev/null. The
  format is forced and only the pipe protocol allowed, so bytes from the network cannot
  make ffmpeg open anything. Whatever ends a decode (result, error, deadline, cancellation)
  the process is SIGKILLed if still running and awaited before the coroutine returns.
- **Timing, unchanged:** only on request (nothing polls); one capture per camera at a time,
  shared by every caller (a caller that gives up does not end it); the frame answered
  again for 4 s; the whole capture (address + playlist + segment + decode) cut at 7 s,
  under the camera proxy's 10 s; the address reused 30 min (Ezviz grants 3600 s) and
  dropped after any failure; after a failure the old placeholder for 30 s without trying.
- **Ownership:** the per-camera state is in `hass.data["homerunpet_stills"][<device serial>]`,
  not on the entity (not in `hass.data["homerunpet"]`, which `services.py` and
  `media_source.py` read as coordinators). An entity's removal (unload, reload, removal):
  HA first runs its `async_on_remove` callbacks, and the one registered in `__init__` marks
  the entity removed (`_still_removed`); from then on its `async_camera_image` answers None
  (not the placeholder, also when a capture it waited for ends), which ends an MJPEG
  connection HA keeps open on the old entity's image callback (HA's
  `async_get_still_stream` loops until the callback answers nothing), and it never starts a
  capture or a decoder again. Then `async_will_remove_from_hass` (which HA awaits) cancels
  the capture in flight, waits for its decoder to be reaped and forgets the frame and the
  address. The ended task stays the camera's capture (`StillCapture.task`) until it is done,
  which is after the reap, so a caller in between (an entity created by a reload) shares it
  and gets None rather than starting a second decoder; afterwards the new entity captures
  as usual. An entity created by a reload finds the same state, so it shares a capture still
  running. HA cancels the background task at shutdown, which kills the decoder the same way.
- **Logging:** one warning at the first failure, debug after; the text is the exception
  class, an HTTP status code or a fixed phrase from `still.py` (`Refused: segment too large`,
  `Refused: host outside EZVIZ's domain`, `Refused: an IP address, not an EZVIZ host`,
  `HttpStatus: HTTP 404`, `nothing in 7 s`, `ClientConnectorCertificateError`; none of the
  phrases contains `ys7` or `m3u8`, so those in HA's log would mean an address), never a URL,
  a token, a response body or a vendor message. Errors raised by the vendor client
  (`HomerunApiError` from `stream_source()`, whose text is the vendor's) are logged by class.

`use_stream_for_stills` stays False (go2rtc's frame.jpeg would transcode HEVC→H.264 first
and re-register the go2rtc stream on every still).

## The changes in `homerun_api.py`

- `async_get_ez_token`'s warning (line 487) logged the exception's text, which can be a whole
  HTTP response body (`_request_legacy` puts it into `HomerunConnectionError`) or the vendor's
  message; it now logs the class only. `last_stream_error` still carries the text, and the
  still path only logs that error's class.
- The EZVIZ access token's destination (`async_get_ezviz_live_url`, lines 512–518 and
  553–556, and the import of `still.ezviz_refusal` at line 41). Its POST carries the token in
  the form body to `<ysDomain>/api/lapp/v2/live/address/get`, and `ysDomain` comes from
  HomeRun's ezToken answer (`https://open.ys7.com` today; the camera's `ezviz_domain`
  attribute). Before sending, that URL must pass the same rule as the stream (HTTPS on
  `ys7.com` or a subdomain, no IP); otherwise nothing is sent, `last_stream_error` says
  `萤石接口地址不在萤石的域名内（<phrase>），未发送 token` and one warning gives the phrase. The
  POST no longer follows redirects (`allow_redirects=False`): aiohttp re-sends the body,
  token and all, on a 307 / 308 to whatever host the `Location` names; a 3xx answer is now
  an error (`EZVIZ API redirect (HTTP <status>) not followed`, through the upstream
  `except ... ValueError` and its warning). The integration's session here is HA's shared
  one (`__init__.py` passes `async_get_clientsession(hass)`), so certificates are verified;
  the client's own `ssl=False` fallback session (`_get_session`) is used only when none was
  passed (not by the entry's client).

## Upstream log lines left as they are (on record; a wider patch, proposed, not done)

At WARNING, reachable when a still (or go2rtc's WebRTC view) asks for the live address:

- `homerun_api.py:571` `Ezviz live address failed for <camera serial>: 萤石取流失败 code=…,
  msg=<Ezviz's message>, protocol=…` (once per protocol tried, 2 and 4, and again after the
  token refresh in `stream_source()`: up to four lines per failed capture, one capture per
  30 s while someone looks at an offline camera);
- `homerun_api.py:580` `Could not resolve Ezviz stream for <camera serial>: 请求萤石直播接口异常…:
  <aiohttp exception text>` (the text names the API URL, which has no token: the token is in
  the POST body; a refused redirect now also ends up here, see above);
- `coordinator.py:135` `Error fetching device data: <exception>` (the polling, not the still;
  the exception text can be a vendor message or a response body).
- At ERROR, not on the still path: `homerun_api.py:773`, `:827` (device control: serial and
  exception text).

Proposal: in 571 / 580 log `code` and `protocol` only (no serial, no `msg`, the exception's
class), keeping `last_stream_error` for the raised error; in coordinator 135 the class.

Outside this patch: while someone watches live video, go2rtc still gets the address as its
`ffmpeg:` source and its own ffmpeg has it on the command line (the WebRTC path,
`stream_source()`, unchanged).

## Checked (2026-11-23)

In the container, a separate Python process importing a staged copy (HA untouched;
ax-home `scratch/scripts/petcam-still-2/test_still.py`): the three real streams, 3 captures
each 4.3 s apart, 3 callers at once on the first: feeder 1920×1080 ~176 kB 2.8 s cold /
0.6–0.7 s, fountain 1920×1080 ~107 kB 1.7 s / 0.4–0.6 s, litter box 1376×1376 ~230 kB
3.8 s / 0.5–0.7 s; every frame different; one address call and one decoder per capture.
Against a local test server (127.0.0.1, test CA): refused without a decoder, in under
0.03 s: playlist too large (with and without Content-Length), segment too large, redirect
or segment to another domain (no request reached it), plain HTTP (playlist, redirect,
segment), a redirect loop, 404, `EXT-X-KEY`, a segment that is a playlist, a self-signed
server (HA's session: `self-signed certificate`), a wrong host name; a server stalling in
the playlist or the segment: placeholder at 7.0 s; a decoder that hangs (`exec sleep 300`):
killed and reaped at 7.0 s (ps shows it at 3 s, none after); the capture cancelled or the
entity removed mid-decode: ended in ≤ 1 ms, no process left; two entities of one camera
(a reload): one decoder. fMP4 and master playlists decode / resolve.

Third version (ax-home `scratch/scripts/review2-closing/test_still_3.py`, the same way, its
output in `scratch/logs/review2-closing/`; each case also run against the second version, and
against copies missing one fix each, where it fails):

- Hosts (test CA valid for every name and for 127.0.0.1, so only the rule can refuse): the
  EZVIZ shape on `*.ys7.com` names, a master playlist and fMP4 decode; refused with no request
  reaching the host and no decoder: a first URL on `evil.test`, `evilys7.com`,
  `ys7.com.evil.test` or 127.0.0.1 (the second version fetched and decoded all four), a
  redirect, a variant, an init segment or a media segment on another domain or an IP address.
- The token (synthetic): `ysDomain` on another domain, without a scheme, a look-alike, an IP
  address, plain HTTP: no request at all (the second version POSTed it to each); a `ys7.com`
  host answering 307 to `evil.test`: refused, the token reached only the `ys7.com` host (the
  second version, through aiohttp, POSTed it on to `evil.test` too).
- Removal, through HA's own `Entity.async_remove` with HA's own `async_get_still_stream` as
  the MJPEG loop: removed between frames, the connection ended 0.01 s after, no capture
  started; removed mid-capture (a hung decoder), ended at once, decoder reaped (the second
  version kept the connection open past 6 s and started 1–2 new captures). A reload's new
  entity asking while the old capture is ending: the slot is held by it, no second capture
  (the second version started one before the first ended), and the new entity's next ask
  gets a frame.
- The three real streams (3 captures each): every host asked is under `ys7.com`; frames as
  before.
- Live, after one restart (2026-11-23 18:52), 3 fetches per camera through HA's camera proxy
  5 s apart: feeder 1920×1080 115–156 kB, fountain 1920×1080 ~102 kB, litter box 1376×1376
  ~228 kB, every frame different, 2.1–3.6 s for the first, 0.4–1.2 s after; no ffmpeg left;
  HA's log: no `ys7`, no `m3u8`, no refusal.

## Re-apply after an update of the integration

An update replaces `camera.py` and `homerun_api.py` and may delete `still.py` and this
file. Copies in `~/projects/devtools/ax-home/scratch/data/pet-cams/`:
`ha-before/camera.py` (upstream 1.3.0), `ha-before-2/` (the first version of the patch:
`camera.py`, `PATCH-NOTES.md`; its `homerun_api.py` is upstream 1.3.0), `ha-before-3/` (the
second version: `camera.py`, `still.py`, `homerun_api.py`, this file), `ha-after-3/` (this
version, the same four) with `*.diff` against the second version and `*.upstream.diff`
against upstream.

1. Copy `ha-after-3/still.py` and this file here.
2. If the new upstream `camera.py` equals `ha-before/camera.py`, copy `ha-after-3/camera.py`;
   else apply `ha-after-3/camera.py.upstream.diff` by hand (imports, the `_STILLS` key, the
   removal mark in `__init__` and at the top of `async_camera_image`, the call before the
   placeholder, `_async_stream_still`, `_async_still_source`, `_still_mark_removed`,
   `async_will_remove_from_hass`). Same for `homerun_api.py` against
   `ha-before-2/homerun_api.py` with `ha-after-3/homerun_api.py.upstream.diff` (the import,
   the warning line, the token's destination; it imports `still.py`, so copy that first).
3. `docker exec homeassistant python -m homeassistant --script check_config -c /config`
4. `docker restart homeassistant`, then `curl -s -H "Authorization: Bearer …"
   http://192.168.1.254:8123/api/camera_proxy/<camera entity> | wc -c` is far more than
   149 bytes, and `docker exec homeassistant ps -o pid,comm | grep -c ffmpeg` is 0 a few
   seconds later (go2rtc's own ffmpeg only while someone watches live).

## Two read-only services (2026-12-28)

`services.py`, `services.yaml`: `homerunpet.get_pet_events {date}` answers one day's records of every
device (what the app's 宠物动态 lists: kinds, start and end, weights, portions, the picture's id), and
`homerunpet.get_pet_event_picture {storage_id}` the picture's signed address. Both use the session the
integration already holds and change nothing on the devices. Fetch the address without a
`content-type` header: it is signed without one and answers 403 otherwise.

## Roll back

To the second version: copy the four files of `ha-before-3/` here, restart Home Assistant once.
To the first version: copy `ha-before-2/camera.py`, `ha-before-2/homerun_api.py` and
`ha-before-2/PATCH-NOTES.md` here, delete `still.py`, restart Home Assistant once.
To upstream: copy `ha-before/camera.py` and `ha-before-2/homerun_api.py` here, delete
`still.py` and this file, restart once.
