# Phone testing checklist

Run this on a real phone before a release that changes the public pages
(`list.html`, `timelapse.html`, `live.html`, `launches.html`). Desktop browser
emulation misses iOS gesture rules, real touch targets and real mesh latency.
Test at least one iPhone (Safari) and one Android phone (Chrome), through the
Fenetre server on `:8888` both on the AREDN mesh and through the Cloudflare
tunnel.

## Small screen

- [ ] Camera list fits the width in portrait; no sideways scrolling.
- [ ] Card buttons (Fullscreen, Today's Pictures, Today's Timelapse, Previous
      Timelapses, Watch, History, Only this camera) are big enough to tap and
      wrap instead of overflowing.
- [ ] Rotating to landscape and back keeps the layout usable.
- [ ] PTZ controls (arrows, zoom, preset Go) are tappable without zooming in.
- [ ] Login and change-password panels are usable with the on-screen keyboard
      open.

## Slow network

Use the mesh from a weak node, or turn on a slow-network profile on the phone.

- [ ] The camera list appears before the map finishes loading.
- [ ] Thumbnails load one by one; a slow camera does not block the others.
- [ ] Today's Timelapse and Previous Timelapses start playing, and seeking works.
- [ ] Live view through `:8888` starts, or shows an error instead of spinning
      forever.

## Offline and no internet

- [ ] Mesh only, no internet (map CDN unreachable): the list still works and the
      map button shows as unavailable.
- [ ] Airplane mode with the page open: the page keeps the last pictures and
      recovers on its own when the network comes back (or after a reload).
- [ ] Locking the phone for a few minutes and unlocking: pictures refresh right
      away.

## Back button and new tabs

- [ ] Previous Timelapses: pick a date, tap Watch. The player opens in a new tab
      (iPhone included), and closing it returns to the list.
- [ ] Timelapse player Back button returns to the list.
- [ ] `list.html?camera=NAME` shows only that camera with its card open; All
      cameras returns to the full list; the browser back button undoes it.
- [ ] An unknown or hidden camera name shows "Camera not found".
- [ ] Fullscreen and History open in a new tab and do not lose the list.
