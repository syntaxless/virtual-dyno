"""Checks for the Dyno Logger's web version (record/index.html in syntaxless/virtual-dyno-logger-site, served at
dynologger.turboloser.co/record/), the Android stand-in for the iPhone app, and its hand-off to this dyno (#r= links).

Headless Chromium has no Bluetooth devices or moving GPS, so the init script below fakes them behind the real Web
Bluetooth and Geolocation calls: an ELM327 adapter on the usual FFF0 serial service that answers a simulated 4.8 s
pull, a Bluetooth GPS sending NMEA at 10 Hz on the Nordic UART service, a GoPro that logs what it is sent, and the
phone's GPS at 1 Hz. The page's own code then records a run, and the CSV and GPX it writes are checked against the
iPhone app's format and loaded into the real dyno through "Open in Virtual Dyno".

Run: python tools/recorder.py   (takes about 30 s; the pull is played in real time)
The logger site is read from LOGGER_SITE, else ../virtual-dyno-logger-site next to this repo. The dyno's own address,
https://dyno.turboloser.co/, is answered from this repo's files, so "Open in Virtual Dyno" lands on the page under test.
"""
import asyncio
import functools
import http.server
import os
import pathlib
import re
import sys
import threading

from playwright.async_api import async_playwright

from common import LAUNCH_ARGS, REPO, COUNTUP_MS

FAILS = []


def check(name, ok, detail=""):
    print(("PASS " if ok else "FAIL ") + name + ("" if ok else f"  ({detail})"))
    if not ok:
        FAILS.append(name)


FAKES = r"""
(() => {
  try { sessionStorage.setItem('dyno-boot', '1') } catch (e) {}
  const T = () => performance.now() / 1000;
  window.__pull = null;                       // seconds (performance clock) when the simulated pull starts
  // One gear, 40 RPM per km/h: 1 s at part throttle, 4.8 s floored from 2,000 to 6,800 RPM, then a lift.
  window.__sim = () => {
    const s = window.__pull == null ? -1 : T() - window.__pull;
    let rpm = 2000, ped = 15, map = 45;
    if (s >= 1 && s < 5.8) { const x = (s - 1) / 4.8; rpm = 2000 + 4800 * (x * .8 + x * x * .2); ped = 82; map = 100 + 140 * Math.min(1, (s - 1) / .6) }
    else if (s >= 5.8) { rpm = Math.max(1500, 6800 - (s - 5.8) * 400); ped = 15; map = 35 }
    return { s, rpm, kmh: rpm / 40, ped, map };
  };
  const enc = new TextEncoder();
  const listeners = c => { c._l = []; c.addEventListener = (t, f) => c._l.push(f); c._emit = bytes => {
    const v = new DataView(Uint8Array.from(bytes).buffer); c._l.forEach(f => f({ target: { value: v } })) }; return c };
  const svcUuid = n => '0000' + n.toString(16).padStart(4, '0') + '-0000-1000-8000-00805f9b34fb';

  // ELM327 on FFF0: FFF1 notifies, FFF2 takes writes.
  const supported = [0x0B, 0x0C, 0x0D, 0x11, 0x2F, 0x33, 0x46, 0x49];
  const supportReply = base => { const b = [0, 0, 0, 0];
    for (const p of supported) if (p > base && p <= base + 32) { const k = p - base - 1; b[k >> 3] |= 0x80 >> (k & 7) }
    if (base < 0x40) b[3] |= 1;
    return '41' + base.toString(16).padStart(2, '0').toUpperCase() + b.map(x => x.toString(16).padStart(2, '0').toUpperCase()).join('') };
  const hex = (n, w = 2) => Math.round(n).toString(16).padStart(w, '0').toUpperCase();
  function elm(cmd) {
    if (cmd === 'ATZ') return 'ELM327 v1.5';
    if (cmd.startsWith('AT')) return 'OK';
    if (/^01(00|20|40)$/.test(cmd)) return supportReply(parseInt(cmd.slice(2), 16));
    if (!cmd.startsWith('01')) return '?';
    const st = window.__sim(); let out = '41';
    for (let i = 2; i < cmd.length; i += 2) { const p = parseInt(cmd.slice(i, i + 2), 16);
      if (p === 0x0C) out += '0C' + hex(st.rpm * 4, 4);
      else if (p === 0x0D) out += '0D' + hex(st.kmh);
      else if (p === 0x49) out += '49' + hex(st.ped * 255 / 100);
      else if (p === 0x11) out += '11' + hex(st.ped * 255 / 100);
      else if (p === 0x0B) out += '0B' + hex(st.map);
      else if (p === 0x33) out += '33' + hex(98);
      else if (p === 0x46) out += '46' + hex(20 + 40);
      else if (p === 0x2F) out += '2F' + hex(.5 * 255);
      else return 'NO DATA' }
    return out;
  }
  function obdDevice() {
    const notify = listeners({ uuid: svcUuid(0xfff1), properties: { notify: true }, startNotifications: async () => notify });
    let line = '';
    const write = { uuid: svcUuid(0xfff2), properties: { write: true, writeWithoutResponse: true } };
    write.writeValueWithoutResponse = write.writeValueWithResponse = async buf => {
      line += new TextDecoder().decode(buf);
      let i; while ((i = line.indexOf('\r')) >= 0) { const cmd = line.slice(0, i).trim(); line = line.slice(i + 1);
        const r = elm(cmd); setTimeout(() => { const b = enc.encode(r + '\r\r>'); for (let k = 0; k < b.length; k += 20) notify._emit(b.slice(k, k + 20)) }, 15) } };
    const svc = { uuid: svcUuid(0xfff0), getCharacteristics: async () => [notify, write] };
    return { name: 'OBDII', gatt: { connect: async () => ({ getPrimaryServices: async () => [{ uuid: svcUuid(0x1800), getCharacteristics: async () => [] }, svc] }), disconnect() {} }, addEventListener() {} };
  }

  // NMEA GPS on the Nordic UART service, 10 Hz, heading north from a fixed point.
  const nm = s => { let x = 0; for (const c of s) x ^= c.charCodeAt(0); return '$' + s + '*' + x.toString(16).padStart(2, '0').toUpperCase() };
  let lat = 40.0, lastT = null;
  function gpsDevice() {
    const tx = listeners({ uuid: '6e400003-b5a3-f393-e0a9-e50e24dcca9e', properties: { notify: true } });
    tx.startNotifications = async () => { setInterval(() => {
      const st = window.__sim(), now = Date.now(), d = new Date(now), z = n => String(n).padStart(2, '0');
      if (lastT != null) lat += st.kmh / 3.6 * (now - lastT) / 1000 / 111320; lastT = now;
      const tm = z(d.getUTCHours()) + z(d.getUTCMinutes()) + z(d.getUTCSeconds()) + '.' + String(d.getUTCMilliseconds()).padStart(3, '0').slice(0, 2);
      const dt = z(d.getUTCDate()) + z(d.getUTCMonth() + 1) + z(d.getUTCFullYear() % 100);
      const la = Math.floor(lat) * 100 + (lat - Math.floor(lat)) * 60;
      const lat_ = la.toFixed(6).padStart(11, '0');
      const s = nm(`GPGGA,${tm},${lat_},N,10500.000000,W,1,12,0.8,1600.0,M,0,M,,`) + '\r\n' +
                nm(`GPRMC,${tm},A,${lat_},N,10500.000000,W,${(st.kmh / 1.852).toFixed(3)},0.0,${dt},,,A`) + '\r\n';
      const b = enc.encode(s); for (let k = 0; k < b.length; k += 20) tx._emit(b.slice(k, k + 20)) }, 100); return tx };
    return { name: 'GPS 10Hz', gatt: { connect: async () => ({ getPrimaryService: async () => ({ getCharacteristic: async () => tx }) }), disconnect() {} }, addEventListener() {} };
  }

  // GoPro: logs every write as hex.
  window.__gopro = [];
  function goproDevice() {
    const ch = u => ({ uuid: u, startNotifications: async () => 0, writeValueWithResponse: async b => { window.__gopro.push([...new Uint8Array(b.buffer || b)].map(x => x.toString(16).padStart(2, '0')).join(' ')) } });
    return { name: 'GoPro 1234', gatt: { connect: async () => ({ getPrimaryService: async () => ({ getCharacteristic: async u => ch(u) }) }), disconnect() {} }, addEventListener() {} };
  }

  if (window.__noBluetooth) return;
  Object.defineProperty(navigator, 'bluetooth', { configurable: true, value: { requestDevice: async o => {
    const os = (o.optionalServices || []).map(String);
    if (os.includes(String(0xfff0))) return obdDevice();
    if (os.includes(String(0xfea6))) return goproDevice();
    return gpsDevice() } } });
  // The phone's GPS at 1 Hz, deliberately 0.01 degrees east so its points are easy to spot.
  navigator.geolocation.watchPosition = ok => setInterval(() => { const st = window.__sim();
    ok({ timestamp: Date.now(), coords: { latitude: lat, longitude: -104.99, altitude: 1600, speed: st.kmh / 3.6, heading: 0, accuracy: 5 } }) }, 1000);
})();
"""


class Site:
    """A folder over http on localhost: Web Bluetooth and the wake lock need a secure context, which localhost is."""
    def __init__(self, root):
        class H(http.server.SimpleHTTPRequestHandler):
            def log_message(self, *a): pass
        self.srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), functools.partial(H, directory=str(root)))
        self.url = f"http://127.0.0.1:{self.srv.server_port}/"
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()

    def close(self):
        self.srv.shutdown(); self.srv.server_close()


async def record_run(browser, site):
    ctx = await browser.new_context(viewport={"width": 412, "height": 900}, service_workers="block")
    async def dyno(route):
        path = route.request.url.split("#")[0].split("?")[0][len("https://dyno.turboloser.co/"):] or "index.html"
        f = REPO / path
        if f.is_file():
            await route.fulfill(path=str(f))
        else:
            await route.fulfill(status=404, body="")
    await ctx.route("https://dyno.turboloser.co/**", dyno)
    pg = await ctx.new_page()
    errs = []
    pg.on("pageerror", lambda e: errs.append(str(e)))
    await pg.add_init_script(FAKES)
    await pg.goto(site.url + "record/")

    caps = await pg.inner_text("#caps")
    check("the browser check lists Bluetooth, GPS, screen and barometer",
          all(w in caps for w in ("Bluetooth LE", "Classic Bluetooth", "Phone GPS", "Keep screen on", "Barometer")), caps)
    check("not an iPhone: the App Store box is hidden", await pg.is_hidden("#ios"))

    # RaceBox decoder on a hand-built data message (RaceBox BLE protocol, 80-byte payload, UBX framing).
    rb = await pg.evaluate("""() => { const p = new Uint8Array(80), dv = new DataView(p.buffer);
        dv.setUint16(4, 2026, true); p[6] = 12; p[7] = 5; p[8] = 20; p[9] = 51; p[10] = 3; dv.setInt32(16, 250000000, true);
        p[20] = 3; p[21] = 1; p[23] = 14; dv.setInt32(24, -1049900000, true); dv.setInt32(28, 400000000, true);
        dv.setInt32(36, 1600500, true); dv.setInt32(48, 26822, true); dv.setInt32(52, 9000000, true); dv.setUint16(64, 80, true);
        const pk = [0xB5, 0x62, 0xFF, 0x01, 80, 0, ...p]; let a = 0, b = 0; for (let i = 2; i < pk.length; i++) { a = (a + pk[i]) & 255; b = (b + a) & 255 }
        pk.push(a, b); const f = raceBox()([0, 1, ...pk.slice(0, 30)]).concat(raceBox()(pk)); return f }""")
    want = {"t": 1796503863250, "lat": 40.0, "lon": -104.99, "alt": 1600.5, "spd": 26.822, "crs": 90.0, "sat": 14}
    check("RaceBox data message decodes (time, position, altitude, speed, course)",
          len(rb) == 1 and all(abs(rb[0][k] - v) < 1e-6 for k, v in want.items()), str(rb))

    await pg.click("#obdble")
    await pg.wait_for_function("document.querySelector('#obdst').textContent.includes('streaming')", timeout=10000)
    check("OBD-II adapter set up and streaming", True)
    await pg.click("#gpsble")
    await pg.click("#gopro")
    await pg.wait_for_function("document.querySelector('#gpst').textContent.includes('clock set')", timeout=5000)
    await pg.fill("#veh", "Test Car!")
    await pg.click("#go")
    await pg.evaluate("window.__pull = performance.now() / 1000")
    await pg.wait_for_timeout(8500)
    live = await pg.inner_text("#obdlive")
    rate = float(re.search(r"([\d.]+)/s", live).group(1))
    check("the engine log streams at a usable rate (10 rows a second or more)", rate >= 10, live)
    await pg.click("#go")
    await pg.wait_for_timeout(300)

    out = await pg.evaluate("({csv: last.csv, gpx: last.gpx, base: last.base, gopro: window.__gopro, wake: 'wakeLock' in navigator})")
    rows = out["csv"].strip().split("\n")
    head = rows[0].split(",")
    check("CSV header uses the iPhone app's Accessport column names",
          head == ["Time (msec)", "Engine Speed (RPM)", "Vehicle Speed (km/h)", "Accel. Pedal Position (%)",
                   "Ambient Air Temp (F)", "Ambient Pressure (psi)", "Boost Press. (psi)", "Fuel Level (%)"], rows[0])
    data = [r.split(",") for r in rows[1:]]
    ms = [int(r[0]) for r in data]
    check("Time (msec) strictly increases", all(b > a for a, b in zip(ms, ms[1:])))
    ped = [float(r[3]) for r in data if r[3]]
    check("pedal is rescaled so the floored pedal reads 100 and the resting pedal 0", max(ped) == 100 and min(ped) == 0,
          f"{min(ped)}..{max(ped)}")
    boost = [float(r[6]) for r in data if r[6]]
    check("boost is gauge pressure (MAP less the car's baro)", 15 < max(boost) < 22 and min(boost) < 0, f"{min(boost)}..{max(boost)}")
    check("ambient temperature in F and baro in psi are carried forward on every row",
          all(r[4] == "68.0" and r[5] == "14.21" for r in data), f"{data[0]} / {data[-1]}")
    check("file name is the cleaned vehicle name and the start time", re.fullmatch(r"TestCar_\d{4}-\d\d-\d\d_\d{6}", out["base"]), out["base"])

    pts = re.findall(r'<trkpt lat="([\d.-]+)" lon="([\d.-]+)">(.*?)</trkpt>', out["gpx"])
    check("GPX 1.0 with speed on every point", out["gpx"].startswith('<?xml') and 'version="1.0"' in out["gpx"]
          and pts and all("<speed>" in p[2] and "<time>" in p[2] for p in pts))
    phone = [p for p in pts if p[1].startswith("-104.99")]
    check("the 10 Hz Bluetooth GPS wins over the phone's 1 Hz GPS (no phone points while it has a fix)",
          len(pts) > 60 and not phone, f"{len(pts)} points, {len(phone)} from the phone")
    times = re.findall(r"<time>(.*?)</time>", out["gpx"])
    check("GPX times strictly increase, with milliseconds", times == sorted(set(times)) and all(re.search(r"\.\d{3}Z$", t) for t in times))
    check("GoPro got its clock, then shutter on at Record and off at Stop",
          any(w.startswith("09 0d 07") for w in out["gopro"]) and "03 01 01 01" in out["gopro"]
          and out["gopro"].index("03 01 01 01") < out["gopro"].index("03 01 01 00"), str(out["gopro"]))
    check("Save and Share are offered", await pg.is_visible("#dlcsv") and await pg.is_visible("#dlgpx"))

    # Hand the run to the dyno in a #r= link.
    await pg.click("#todyno")
    await pg.wait_for_url("https://dyno.turboloser.co/**")
    await pg.wait_for_timeout(COUNTUP_MS + 1500)
    res = await pg.evaluate("""({pull: document.querySelector('#pull') && document.querySelector('#pull').textContent,
        hp: document.querySelector('#s1') && document.querySelector('#s1').textContent,
        msg: document.querySelector('#msg').textContent, gmsg: document.querySelector('#gmsg').textContent,
        left: location.href})""")
    hp = re.search(r"(\d[\d,]*)", res["hp"] or "")
    hpv = int(hp.group(1).replace(",", "")) if hp else 0
    check("Open in Virtual Dyno loads the run: a pull is found and power is worked out",
          "Pull 1" in (res["pull"] or "") and 100 < hpv < 1500, str(res))
    print("     dyno:", res["pull"], "|", res["hp"], "|", res["msg"][:160], "|", res["gmsg"][:160])
    check("the dyno also loaded the GPS track", "GPS matched to this pull" in res["gmsg"], res["gmsg"])
    check("the #r= data is taken out of the address once loaded", res["left"] == "https://dyno.turboloser.co/", res["left"])
    check("no page errors", not errs, "; ".join(errs))
    await ctx.close()


async def plain_browsers(browser, site):
    # No Web Bluetooth: the buttons are off and the page says what to use instead.
    ctx = await browser.new_context(viewport={"width": 412, "height": 900})
    pg = await ctx.new_page()
    errs = []
    pg.on("pageerror", lambda e: errs.append(str(e)))
    await pg.add_init_script("Object.defineProperty(navigator,'bluetooth',{value:undefined,configurable:true});"
                             "Object.defineProperty(navigator,'serial',{value:undefined,configurable:true})")
    await pg.goto(site.url + "record/")
    cls = await pg.evaluate("[...document.querySelectorAll('#caps li')].slice(0,2).map(l=>l.className)")
    check("without Bluetooth the checks say so and the buttons are off",
          cls == ["no", "part"] and await pg.is_disabled("#obdble") and await pg.is_disabled("#gopro"), str(cls))
    check("no page errors without Bluetooth", not errs, "; ".join(errs))
    await ctx.close()
    # An iPhone gets the App Store link up top.
    ctx = await browser.new_context(viewport={"width": 390, "height": 844},
                                    user_agent="Mozilla/5.0 (iPhone; CPU iPhone OS 18_0 like Mac OS X) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/18.0 Mobile/15E148 Safari/604.1")
    pg = await ctx.new_page()
    await pg.goto(site.url + "record/")
    check("on an iPhone the App Store box shows", await pg.is_visible("#ios") and
          "apps.apple.com" in (await pg.get_attribute("#ios a", "href")))
    wide = await pg.evaluate("document.documentElement.scrollWidth <= innerWidth")
    check("no sideways scroll on a phone", wide)
    await ctx.close()


def redirect():
    page = (REPO / "record" / "index.html").read_text()
    check("dyno.turboloser.co/record/ forwards to dynologger.turboloser.co/record/",
          'location.replace("https://dynologger.turboloser.co/record/"' in page and "url=https://dynologger.turboloser.co/record/" in page)


async def main():
    root = pathlib.Path(os.environ.get("LOGGER_SITE") or REPO.parent / "virtual-dyno-logger-site").resolve()
    if not (root / "record" / "index.html").is_file():
        sys.exit(f"No web logger at {root}/record/index.html: check out syntaxless/virtual-dyno-logger-site there or set LOGGER_SITE")
    redirect()
    site = Site(root)
    async with async_playwright() as p:
        browser = await p.chromium.launch(args=LAUNCH_ARGS)
        steps = [record_run, plain_browsers]
        for step in steps:
            if len(sys.argv) < 2 or step.__name__ in sys.argv[1:]:
                print(f"--- {step.__name__}")
                await step(browser, site)
        await browser.close()
    site.close()
    print(f"\n{len(FAILS)} failed" if FAILS else "\nall passed")
    sys.exit(1 if FAILS else 0)


if __name__ == "__main__":
    asyncio.run(main())
