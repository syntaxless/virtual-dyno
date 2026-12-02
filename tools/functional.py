"""Functional checks of the dyno calculation and file handling. Exit code 1 if anything fails.

  python tools/functional.py                      # GPS + error-handling checks (bundled synthetic track)
  DYNO_LOG=/path/to/accessport.csv python tools/functional.py   # also exercises a real Accessport log

The reference numbers asserted for the owner's log (GolfR_NewEngine_4thGearPull_10_01_2026.csv, not stored
in this repo) are: 390 hp / 360 lb-ft / 307 whp at 4138 ft density altitude with Power Correction on Uncorrected, which
is the default, and 423 hp / 391 lb-ft / 334 whp with SAE J1349 chosen (they were 396 / 363 / 312 and 430 / 394 / 339 before
whole-MPH speed was rebuilt from RPM; see stepped_speed). The other standards are checked against factors
worked out here from each standard's published formula.
If the physics is changed on purpose, update the numbers below. Other logs are only printed, not asserted.
"""
import asyncio
import json
import math
import os
import pathlib
import sys

from playwright.async_api import async_playwright

from common import LAUNCH_ARGS, COUNTUP_MS, GPX, LOG, URL, open_page

OWNER_LOG = "GolfR_NewEngine_4thGearPull_10_01_2026.csv"
results = []


def check(name, ok, detail=""):
    results.append(ok)
    print(("PASS " if ok else "FAIL ") + name + (f"  [{detail}]" if detail else ""))


async def nums(pg):
    return [(await pg.inner_text(f"#s{i} .n")).strip() for i in (1, 2, 3)]


# (value, label) of the Power Correction choices that change the numbers
STANDARDS = [("j1349", "SAE J1349"), ("j607", "SAE J607 (STD)"), ("din", "DIN 70020"), ("iso", "ISO 1585")]


def expected_cf(std, temp_f, rh, da_ft):
    """Correction factor the page should apply, from each standard's published formula and the air the fields describe.
    T is the air temperature (K), pd the dry-air pressure and pt the total pressure (Pa). Reference conditions:
    J1349 25 C / 99 kPa dry (the 1990 form of the formula, 298 K), ISO 1585 the same with the power-law form,
    J607 (STD) 60 F / 101.325 kPa total pressure with no humidity term (what a Dynojet's STD does), DIN 70020 20 C / 1013 mbar total pressure."""
    tc = (temp_f - 32) * 5 / 9
    tk = tc + 273.15
    rho = 1.225 * (1 - 2.25577e-5 * da_ft * 0.3048) ** 4.25588
    pv = min(rh, 100) / 100 * 610.78 * 10 ** (7.5 * tc / (tc + 237.3))
    pd = max(5e4, (rho - pv / (461.495 * tk)) * 287.058 * tk)
    pt = pd + pv
    if std == "j1349":
        return 1.18 * (99000 / pd) * math.sqrt(tk / 298) - 0.18
    if std == "j607":
        return (101325 / pt) * math.sqrt(tk / 288.71)
    if std == "din":
        return (101300 / pt) * math.sqrt(tk / 293.15)
    if std == "iso":
        return (99000 / pd) ** 1.2 * (tk / 298.15) ** 0.6
    return 1.0


async def standards_match(pg, where):
    """With Power Correction on Uncorrected, read the numbers; then choose each standard and check the numbers moved by that
    standard's factor for the air in the fields (to within the rounding of the shown integers); then go back."""
    await pg.select_option("#corr", "none")
    await pg.wait_for_timeout(COUNTUP_MS)
    base = [float(x) for x in await nums(pg)]
    snap = "() => ({pts: pulls[sel].pts.map(q => [q.hp, q.tq, q.hw]), cur: cur.map(q => [q.hp, q.tq, q.hw])})"
    pts0 = await pg.evaluate(snap)       # every point of the pull and every bin of the plotted curve, uncorrected
    temp, rh, da = [float((await pg.input_value(i)).replace(",", "")) for i in ("#temp", "#humid", "#da")]
    for std, label in STANDARDS:
        await pg.select_option("#corr", std)
        await pg.wait_for_timeout(COUNTUP_MS)
        got = [float(x) for x in await nums(pg)]
        cf = expected_cf(std, temp, rh, da)
        want = [b * cf for b in base]
        pts1 = await pg.evaluate(snap)
        dev = max((abs(y / x / cf - 1) for k in ("pts", "cur") for a, c in zip(pts0[k], pts1[k]) for x, y in zip(a, c)
                   if x and y and x > 0), default=1)
        check(f"{where}: {label} is the last step: every plotted point and curve bin is its uncorrected value times the factor, applied once",
              dev < 1e-9, f"worst deviation {dev:.1e}")
        cond = await pg.inner_text("#cond")
        others = [l for v, l in STANDARDS if v != std]
        check(f"{where}: {label} scales hp / torque / whp by its own factor ({cf:.3f}) for {temp:.0f} F, {rh:.0f}% humidity, {da:.0f} ft",
              all(abs(g - w) <= 1.1 for g, w in zip(got, want)), f"{got} vs {[round(w, 1) for w in want]}")
        check(f"{where}: the conditions line names {label} and no other standard", label in cond and not any(o in cond for o in others), cond[-70:])
    await pg.select_option("#corr", "none")
    await pg.wait_for_timeout(COUNTUP_MS)
    check(f"{where}: going back to Uncorrected restores the uncorrected numbers", [float(x) for x in await nums(pg)] == base)
    cond = await pg.inner_text("#cond")
    check(f"{where}: the conditions line names no standard when Uncorrected", not any(l in cond for _, l in STANDARDS), cond[-70:])


async def correction_formulas(browser):
    """The page's corrFactor() itself: 1.000 at each standard's own reference conditions, and equal to the published
    formulas worked out independently elsewhere on the map."""
    ctx, pg, errs = await open_page(browser)
    ref = {"j1349": (298, 99000, 99000), "j607": (288.71, 101325, 101325), "din": (293.15, 98000, 101300), "iso": (298.15, 99000, 99000)}
    got = {k: await pg.evaluate("a => corrFactor(...a)", [k, *v]) for k, v in ref.items()}
    check("each standard's factor is 1.000 at its own reference conditions",
          all(abs(g - 1) < 1e-9 for g in got.values()), str(got))
    check("Uncorrected is always 1", await pg.evaluate("[corrFactor('none',250,50000,50500),corrFactor('none',320,105000,106000)]") == [1, 1])
    worst = 0.0
    for tk, pd, pt in ((305.15, 85000, 86200), (278.15, 101000, 101600), (313.15, 70000, 71500), (288.15, 95000, 95900)):
        for std, _ in STANDARDS:
            js = await pg.evaluate("a => corrFactor(...a)", [std, tk, pd, pt])
            py = {"j1349": lambda: 1.18 * (99000 / pd) * math.sqrt(tk / 298) - 0.18,
                  "j607": lambda: (101325 / pt) * math.sqrt(tk / 288.71),
                  "din": lambda: (101300 / pt) * math.sqrt(tk / 293.15),
                  "iso": lambda: (99000 / pd) ** 1.2 * (tk / 298.15) ** 0.6}[std]()
            worst = max(worst, abs(js - py))
    check("corrFactor matches the published formulas at four sets of air conditions", worst < 1e-9, f"worst difference {worst:.2e}")
    # A real Dynojet WinPEP 8 sheet (Golf R, 10/8/2026) lists STD:1.02 for 71.33 F, 29.60 inHg, 48.09% RH and again for
    # 71.47 F, 29.61 inHg, 47.41% RH. STD uses total pressure; a dry-air form would give 1.035 (shown as 1.03).
    for f_, inhg, rh in ((71.33, 29.60, 48.09), (71.47, 29.61, 47.41)):
        tc = (f_ - 32) * 5 / 9
        pt = inhg * 3386.389
        pd = pt - rh / 100 * 610.78 * 10 ** (7.5 * tc / (tc + 237.3))
        js = await pg.evaluate("a => corrFactor(...a)", ["j607", tc + 273.15, pd, pt])
        check(f"SAE J607 (STD) gives the 1.02 a Dynojet sheet shows for {f_} F, {inhg} inHg, {rh}% RH", f"{js:.2f}" == "1.02", f"{js:.4f}")
    hot_high = [await pg.evaluate("a => corrFactor(...a)", [k, 313.15, 80000, 81500]) for k, _ in STANDARDS]
    cold_dense = [await pg.evaluate("a => corrFactor(...a)", [k, 273.15, 102000, 102300]) for k, _ in STANDARDS]
    check("hot thin air raises every standard's factor above 1 and cold dense air lowers it below 1",
          all(f > 1 for f in hot_high) and all(f < 1 for f in cold_dense), f"{hot_high} / {cold_dense}")
    check("no page errors", not errs, "; ".join(errs))
    await ctx.close()


async def gps_only(browser):
    ctx, pg, errs = await open_page(browser, expand=True)
    await pg.set_input_files("#gps", GPX)
    await pg.wait_for_timeout(COUNTUP_MS)
    hp, tq, whp = await nums(pg)
    hint = (await pg.inner_text("#s2 em")).strip()
    print(f"     GPS only: hp {hp} | torque {tq} | note: {hint}")
    check("GPS only: horsepower is calculated", hp.isdigit() and int(hp) > 0, hp)
    await pg.fill("#rpmpm", "67")
    await pg.wait_for_timeout(COUNTUP_MS)
    tq = (await pg.inner_text("#s2 .n")).strip()
    check("GPS only: torque appears once RPM per mph is entered (67 -> 330 lb-ft on the synthetic track, Uncorrected, the default; 351 with SAE J1349)",
          tq == "330", tq)
    check("Power Correction is Uncorrected by default", await pg.input_value("#corr") == "none")
    await pg.select_option("#corr", "j1349")
    await pg.wait_for_timeout(COUNTUP_MS)
    check("GPS only: choosing SAE J1349 raises the torque to 351", (await pg.inner_text("#s2 .n")).strip() == "351")
    await standards_match(pg, "GPS only")
    await pg.set_input_files("#file", {"name": "x.csv", "mimeType": "text/csv", "buffer": b"a,b\n1,2\n"})
    await pg.wait_for_timeout(300)
    msg = (await pg.inner_text("#msg")).strip()
    print(f"     bad file message: {msg!r} (class {await pg.get_attribute('#msg', 'class')!r})")
    check("a file that is not an Accessport log shows an error", bool(msg))
    check("no page errors", not errs, "; ".join(errs))
    await ctx.close()


async def with_log(browser):
    ctx, pg, errs = await open_page(browser, expand=True)
    await pg.set_input_files("#file", LOG)
    await pg.wait_for_timeout(COUNTUP_MS)
    plain = await nums(pg)              # Power Correction is Uncorrected by default
    da_auto = await pg.input_value("#da")
    print(f"     log: hp/tq/whp {plain} | density altitude {da_auto} ft | temp {await pg.input_value('#temp')} F"
          f" | loss {await pg.input_value('#loss')}")
    check("log loads and produces numbers", all(n.isdigit() for n in plain), str(plain))
    check("Power Correction is Uncorrected by default", await pg.input_value("#corr") == "none")
    if os.path.basename(LOG) == OWNER_LOG:
        check("owner's log: 390 hp / 360 lb-ft / 307 whp Uncorrected (the default)", plain == ["390", "360", "307"], str(plain))
        check("owner's log: density altitude 4138 ft", da_auto.replace(",", "") == "4138", da_auto)

    # Uncorrected to start; choosing SAE J1349 raises the numbers to the corrected ones, and Uncorrected restores them
    await pg.select_option("#corr", "j1349")
    await pg.wait_for_timeout(COUNTUP_MS)
    corrected = await nums(pg)
    check("choosing SAE J1349 raises horsepower", int(corrected[0]) > int(plain[0]), f"{plain[0]} -> {corrected[0]}")
    if os.path.basename(LOG) == OWNER_LOG:
        check("owner's log: 423 hp / 391 lb-ft / 334 whp with SAE J1349", corrected == ["423", "391", "334"], str(corrected))
    await pg.select_option("#corr", "none")
    await pg.wait_for_timeout(COUNTUP_MS)
    check("choosing Uncorrected again restores the uncorrected numbers", await nums(pg) == plain)
    await standards_match(pg, "log")

    # density altitude override sticks until a new log is loaded
    await pg.fill("#da", "1000")
    await pg.wait_for_timeout(1000)
    await pg.fill("#temp", "90")
    await pg.wait_for_timeout(300)
    check("density altitude override survives editing temperature", await pg.input_value("#da") == "1000")
    await pg.set_input_files("#file", LOG)
    await pg.wait_for_timeout(500)
    check("loading a log resets density altitude to automatic", await pg.input_value("#da") == da_auto)

    # GPS attached to a log fills heading/grade/speed and reveals the weather block
    await pg.set_input_files("#gps", GPX)
    await pg.wait_for_timeout(2500)
    gmsg = (await pg.inner_text("#gmsg")).strip()
    print(f"     GPS attach: {gmsg[:100]!r} | heading {await pg.input_value('#head')} grade {await pg.input_value('#grade')}")
    check("attaching GPS to a log fills heading and shows the weather block",
          bool(await pg.input_value("#head")) and await pg.is_visible("#wx"))

    # pasted Open-Meteo JSON fills humidity/wind
    wx = {"hourly": {"time": ["2026-10-01T17:00", "2026-10-01T18:00", "2026-10-01T19:00"],
                     "relative_humidity_2m": [30, 26, 22], "wind_speed_10m": [6, 10, 14],
                     "wind_direction_10m": [240, 270, 300]}}
    before = await pg.input_value("#humid")
    await pg.evaluate("document.getElementById('wxman').open=true")
    await pg.fill("#wxin", json.dumps(wx))
    await pg.wait_for_timeout(400)
    print(f"     weather paste: {(await pg.inner_text('#wxmsg')).strip()[:100]!r} | humidity {before} -> {await pg.input_value('#humid')}")
    check("pasted weather JSON updates humidity", await pg.input_value("#humid") != before)
    check("no page errors", not errs, "; ".join(errs))
    await ctx.close()


async def tile_captions(browser):
    """The Peak Crank Power, Crank Torque and Wheel Power captions say only where the peak is ("at 116 MPH", "at 6,910 RPM"): the
    owner removed the "+N HP vs stock" comparison, the Factory Horsepower / Factory Torque fields and the "after 20% loss" note."""
    import re
    ctx, pg, errs = await open_page(browser, expand=True)
    first = await pg.eval_on_selector_all("#fields input", "els => els.slice(0, 2).map(e => e.id)")
    gone = await pg.evaluate("!document.getElementById('fhp') && !document.getElementById('ftq') && !/factory/i.test(document.getElementById('fields').textContent)")
    check("the Factory Horsepower and Factory Torque fields are gone (Car & Conditions starts with Curb Weight)", gone and first[:1] == ["curb"], f"{first}")
    await pg.set_input_files("#gps", GPX)
    await pg.fill("#rpmpm", "67")
    await pg.wait_for_timeout(COUNTUP_MS)
    caps = [(await pg.inner_text(f"#s{i} em")).strip() for i in (1, 2, 3)]
    print(f"     captions: {caps}")
    check("the power, torque and wheel power captions only say where the peak is (no comparison to stock, no drivetrain-loss note)",
          all(re.fullmatch(r"at [\d,]+ (RPM|MPH)", c) for c in caps), str(caps))
    check("no page errors", not errs, "; ".join(errs))
    await ctx.close()


def expected_da(msl_hpa, temp_f, rh, alt_ft):
    """Density altitude (ft) the page should show: sea-level pressure reduced to the altitude with the hour's temperature
    (hypsometric), then moist-air density, then the standard-atmosphere altitude with that density.
    msl_hpa=None means no pressure was supplied, so a standard day's pressure at that altitude is used."""
    z = alt_ft * 0.3048
    tc = (temp_f - 32) * 5 / 9
    tk = tc + 273.15
    if msl_hpa is None:
        ps = 101325 * (1 - 2.25577e-5 * z) ** 5.25588
    else:
        ps = msl_hpa * 100 * math.exp(-9.80665 * z / (287.058 * (tk + 0.0065 * z / 2)))
    pv = min(rh, 100) / 100 * 610.78 * 10 ** (7.5 * tc / (tc + 237.3))
    rho = (ps - pv) / (287.058 * tk) + pv / (461.495 * tk)
    return 44330.77 * (1 - (rho / 1.225) ** (1 / 4.25588)) / 0.3048


def wx_json(temp_f=None, msl=None, elevation=None, rh=40):
    """An Open-Meteo-shaped answer for 17:00-19:00 UTC on 2026-10-01 (the synthetic track starts at 18:00).
    temp_f / msl / elevation are left out when None, like an answer from before those variables were requested."""
    h = {"time": ["2026-10-01T17:00", "2026-10-01T18:00", "2026-10-01T19:00"],
         "relative_humidity_2m": [rh] * 3, "wind_speed_10m": [5] * 3, "wind_direction_10m": [270] * 3}
    if temp_f is not None:
        h["temperature_2m"] = [temp_f] * 3
    if msl is not None:
        h["pressure_msl"] = [msl] * 3
    out = {"hourly": h}
    if elevation is not None:
        out["elevation"] = elevation
    return json.dumps(out)


async def paste_wx(pg, text):
    await pg.evaluate("document.getElementById('wxman').open=true")
    await pg.fill("#wxin", "")
    await pg.fill("#wxin", text)
    await pg.wait_for_timeout(500)
    return (await pg.inner_text("#wxmsg")).strip()


async def weather_pressure_temp(browser):
    """Temperature and pressure from the weather answer: used when the log has none, and the log's own sensors win."""
    # GPS only: no log, so the track's altitude and the hour's pressure and temperature set the density altitude
    ctx, pg, errs = await open_page(browser, expand=True)
    await pg.set_input_files("#gps", GPX)
    await pg.wait_for_timeout(1500)
    da0 = await pg.input_value("#da")
    alt = await pg.evaluate("gi.alt")
    await paste_wx(pg, wx_json(temp_f=68, msl=1033))
    da_hi, temp = int(await pg.input_value("#da")), await pg.input_value("#temp")
    await paste_wx(pg, wx_json(temp_f=68, msl=993))
    da_lo = int(await pg.input_value("#da"))
    ap = await pg.evaluate("[...document.querySelectorAll('#wxmsg .ap')].map(e => e.textContent)")
    plain_col, ap_col = await pg.evaluate("[getComputedStyle(document.getElementById('wxmsg')).color, getComputedStyle(document.querySelector('#wxmsg .ap')).color]")
    check("the applied weather (humidity, temperature, wind, and the density altitude it set) is in an accent color, the rest of the message is not",
          len(ap) == 2 and "40% humidity" in ap[0] and "68" in ap[0] and "wind" in ap[0] and "Density altitude set to" in ap[1] and ap_col != plain_col,
          f"{ap} {ap_col} vs {plain_col}")
    print(f"     GPS only: density altitude {da0} (standard day) -> {da_hi} (1033 hPa) / {da_lo} (993 hPa), temp {temp}, altitude {alt:.0f} ft")
    check("GPS only: the weather temperature fills the air temp field", float(temp) == 68.0, temp)
    check("GPS only: density altitude follows the hour's sea-level pressure (40 hPa is roughly 1,300 ft)", 1100 < da_lo - da_hi < 1600, f"{da_hi} / {da_lo}")
    check("GPS only: density altitude matches the pressure, temperature and humidity worked out independently (+-4 ft)",
          abs(da_lo - expected_da(993, 68, 40, alt)) <= 4 and abs(da_hi - expected_da(1033, 68, 40, alt)) <= 4,
          f"{da_hi}/{da_lo} vs {expected_da(1033, 68, 40, alt):.0f}/{expected_da(993, 68, 40, alt):.0f}")
    await paste_wx(pg, wx_json())
    da_std = int(await pg.input_value("#da"))
    check("an answer without pressure (the older shape) falls back to a standard day's pressure at the track's altitude, and still fills humidity",
          abs(da_std - expected_da(None, 68, 40, alt)) <= 4 and await pg.input_value("#humid") == "40",
          f"{da_std} vs {expected_da(None, 68, 40, alt):.0f}")
    await pg.fill("#da", "1000")
    await paste_wx(pg, wx_json(temp_f=68, msl=1033))
    check("a hand-entered density altitude is not overwritten by the weather pressure", await pg.input_value("#da") == "1000", await pg.input_value("#da"))
    check("no page errors", not errs, "; ".join(errs))
    await ctx.close()

    if not LOG:
        return
    raw = open(LOG, "rb").read().decode("utf-8", "ignore")

    # log with its own temperature and pressure + GPS: the log's sensors win; a big disagreement is reported, not applied
    ctx, pg, errs = await open_page(browser, expand=True)
    await pg.set_input_files("#file", LOG)
    await pg.set_input_files("#gps", GPX)
    await pg.wait_for_timeout(2500)
    t0, d0, rh0 = await pg.input_value("#temp"), await pg.input_value("#da"), int(await pg.input_value("#humid"))
    msg = await paste_wx(pg, wx_json(temp_f=55, msl=1033, rh=rh0))     # same humidity, so only temperature and pressure could move it
    t1, d1 = await pg.input_value("#temp"), await pg.input_value("#da")
    print(f"     log + weather: temp {t0} -> {t1}, density altitude {d0} -> {d1} | {msg[-130:]!r}")
    check("log with its own temperature and pressure: both are kept", t0 == t1 and d0 == d1, f"{t0}->{t1} {d0}->{d1}")
    check("a weather temperature far from the log's sensor is reported", "55" in msg and t0.split(".")[0] in msg, msg[-120:])
    await paste_wx(pg, wx_json(temp_f=int(float(t0)), msl=1033, rh=rh0))
    check("a weather temperature close to the log's sensor adds no remark", "Open-Meteo has" not in (await pg.inner_text("#wxmsg")))
    check("no page errors", not errs, "; ".join(errs))
    await ctx.close()

    # log without temperature or pressure columns + GPS: the weather supplies both
    bare = raw.replace("Ambient Air Temp.", "Zzz Sensor").replace("Ambient Pressure", "Yyy Sensor")
    ctx, pg, errs = await open_page(browser, expand=True)
    await pg.set_input_files("#file", {"name": "bare.csv", "mimeType": "text/csv", "buffer": bare.encode()})
    await pg.set_input_files("#gps", GPX)
    await pg.wait_for_timeout(2500)
    alt = await pg.evaluate("gi.alt")
    await paste_wx(pg, wx_json(temp_f=68, msl=1013.25))
    t1, d1 = await pg.input_value("#temp"), int(await pg.input_value("#da"))
    print(f"     log without temp/pressure + weather: temp {t1}, density altitude {d1}, altitude {alt:.0f} ft")
    check("log without temperature or pressure: the weather fills both", float(t1) == 68.0 and abs(d1 - expected_da(1013.25, 68, 40, alt)) <= 4,
          f"{t1} {d1} vs {expected_da(1013.25, 68, 40, alt):.0f}")
    check("no page errors", not errs, "; ".join(errs))
    await ctx.close()

    # same log, no GPS track: the answer's own ground elevation is used (Open-Meteo returns one with every answer)
    ctx, pg, errs = await open_page(browser, expand=True)
    await pg.route("**/*open-meteo.com/**", lambda r: r.fulfill(
        status=200, headers={"access-control-allow-origin": "*", "content-type": "application/json"},
        body=wx_json(temp_f=68, msl=1013.25, elevation=1600)))
    await pg.set_input_files("#file", {"name": "bare.csv", "mimeType": "text/csv", "buffer": bare.encode()})
    await pg.wait_for_timeout(1500)
    await pg.fill("#wxplace", "39.74, -104.98")
    await pg.fill("#wxdate", "2026-10-01")
    await pg.fill("#wxtime", "18:00")
    await pg.click("#wxpget")
    await pg.wait_for_timeout(900)
    d1 = int(await pg.input_value("#da"))
    print(f"     log without temp/pressure, no GPS: density altitude {d1} (ground elevation 1600 m from the answer)")
    check("with no GPS altitude, the elevation in the weather answer is used", abs(d1 - expected_da(1013.25, 68, 40, 1600 / 0.3048)) <= 4,
          f"{d1} vs {expected_da(1013.25, 68, 40, 1600 / 0.3048):.0f}")
    ap = await pg.evaluate("[...document.querySelectorAll('#wxmsg .ap')].map(e => e.textContent)")
    msg = await pg.inner_text("#wxmsg")
    check("wind that was not applied (no heading) is not in the accent color, and only the applied humidity and temperature are",
          bool(ap) and "humidity" in ap[0] and "wind" not in ap[0] and "not applied" in msg, f"{ap} | {msg[:120]!r}")
    check("no page errors", not errs, "; ".join(errs))
    await ctx.close()


def synth_pull(speed_of, rpm_wobble=0.0, step=None):
    """A smooth full-throttle pull as Accessport CSV text: RPM 2000 up to about 6100 over 7 s at ~45 Hz.

    speed_of(t, rpm) gives the true speed in MPH; step rounds what is logged to that resolution (1 = whole MPH).
    rpm_wobble adds a 3 Hz ripple (RPM) to the RPM column only, which speed does not have.
    """
    rows = ["Time (sec),Engine Speed (RPM),Vehicle Speed (mph),Accel Pedal Position (%)"]
    for i in range(0, 316):
        t = i * 0.0222
        rpm = 2000 + 800 * t - 30 * t * t
        v = speed_of(t, rpm)
        if step:
            v = round(v / step) * step
        rows.append(f"{t:.3f},{rpm + rpm_wobble * math.sin(2 * math.pi * 3 * t):.0f},{v:.3f},100")
    return "\n".join(rows)


async def pull_curve(browser, text):
    """[(rpm, wheel power)] of the plotted curve for a log given as text, uncorrected, no drag or rolling resistance."""
    ctx, pg, errs = await open_page(browser, expand=True)
    await pg.set_input_files("#file", {"name": "synthetic.csv", "mimeType": "text/csv", "buffer": text.encode()})
    await pg.wait_for_timeout(800)
    curve = await pg.evaluate("""() => {for (const [k, v] of Object.entries({cd: 0, crr: 0, grade: 0, wind: 0, loss: 0}))
        document.getElementById(k).value = v; analyze(false); return cur ? cur.map(q => [q.r, q.hw]) : null}""")
    await ctx.close()
    return curve, errs


def curve_gap(a, b, lo=2800, hi=5400):
    """RMS relative difference (percent) of two [(rpm, y)] curves over the same RPM range."""
    def at(c, x):
        for (x0, y0), (x1, y1) in zip(c, c[1:]):
            if x0 <= x <= x1:
                return y0 + (y1 - y0) * (x - x0) / (x1 - x0) if x1 > x0 else y0
        return None
    d = [(at(b, x) / at(a, x) - 1) for x in range(lo, hi + 1, 100) if at(a, x) and at(b, x)]
    return 100 * math.sqrt(sum(e * e for e in d) / len(d)), len(d)


async def stepped_speed(browser):
    """A Cobb log's speed moves in whole-MPH steps; the page rebuilds it from RPM inside the pull (see steady() in analyze()).

    Checked against the same pull logged with exact speed, which is left alone. Needs no real log.
    """
    lock = lambda t, rpm: rpm / 59.0
    exact, errs = await pull_curve(browser, synth_pull(lock))
    stepped, errs2 = await pull_curve(browser, synth_pull(lock, step=1))
    check("stepped speed: the synthetic pull is found", bool(exact) and bool(stepped) and not errs and not errs2, "; ".join(errs + errs2))
    gap, n = curve_gap(exact, stepped)
    check("whole-MPH speed gives the same curve as exact speed (0.3% RMS or better; without the rebuild it is 0.7%)", gap < 0.3, f"{gap:.2f}% over {n} points")
    # a ratio that drifts 3% over the pull (clutch slip) must still be followed, not flattened
    slip = lambda t, rpm: rpm / (59.0 + 0.4 * t)
    exact_s, _ = await pull_curve(browser, synth_pull(slip))
    stepped_s, _ = await pull_curve(browser, synth_pull(slip, step=1))
    gap, n = curve_gap(exact_s, stepped_s)
    check("a drifting RPM-per-MPH ratio (slip) is followed with whole-MPH speed (1.5% RMS or better)", gap < 1.5, f"{gap:.2f}% over {n} points")
    # speed that is not stepped is used as logged: a ripple that only the RPM column has must not reach the power
    fine, _ = await pull_curve(browser, synth_pull(lock, step=0.01, rpm_wobble=150))
    gap, n = curve_gap(exact, fine)
    check("speed with fine resolution is used as logged (an RPM-only ripple does not reach the power)", gap < 1.0, f"{gap:.2f}% over {n} points")


def with_cols(text, cols, blank_near=None):
    """Add columns to an Accessport CSV given as text. cols is [(header, fn(rpm_in_this_row) -> value)]; blank_near=(lo, hi) leaves the
    first column empty in rows whose RPM is in that range (a logger that dropped a few samples)."""
    lines = text.split("\n")
    out = [lines[0] + "".join("," + h for h, _ in cols)]
    for ln in lines[1:]:
        rpm = float(ln.split(",")[1])
        cells = []
        for k, (_, fn) in enumerate(cols):
            blank = k == 0 and blank_near and blank_near[0] <= rpm <= blank_near[1]
            cells.append("" if blank else f"{fn(rpm):.2f}")
        out.append(ln + "".join("," + c for c in cells))
    return "\n".join(out)


async def boost_tile(browser):
    """Peak Boost Pressure (the fourth tile) is read from the log's boost column, not calculated. Needs no real log.

    The synthetic pull has boost 22.0 psi at 4,200 RPM, falling away either side (a parabola, so the 100 RPM binning and the
    smoothing take about 0.1 psi off the top)."""
    boost = lambda rpm: 22.0 - 6.0 * ((rpm - 4200) / 1200) ** 2
    base = synth_pull(lambda t, rpm: rpm / 59.0)

    async def tile(text, name="synthetic.csv", gps=False):
        ctx, pg, errs = await open_page(browser, expand=True)
        if gps:
            await pg.set_input_files("#gps", GPX)
            await pg.fill("#rpmpm", "67")
        else:
            await pg.set_input_files("#file", {"name": name, "mimeType": "text/csv", "buffer": text.encode()})
        await pg.wait_for_timeout(800)
        n = (await pg.inner_text("#s4 .n")).strip()
        cap = (await pg.inner_text("#s4 em")).strip()
        others = [(await pg.inner_text(f"#s{i} .n")).strip() for i in (1, 2, 3)]
        await ctx.close()
        return n, cap, others, errs

    n, cap, others, errs = await tile(with_cols(base, [("Boost Press. (psi)", boost)]))
    import re
    rpm_at = re.search(r"([\d,]+) RPM", cap)
    rpm_at = int(rpm_at.group(1).replace(",", "")) if rpm_at else 0
    check("Peak Boost Pressure shows the log's peak to one decimal, at the RPM where it happens (22.0 psi at 4,200 RPM, within 0.3 and 100 RPM)",
          re.fullmatch(r"\d+\.\d", n) is not None and abs(float(n) - 22.0) <= 0.3 and abs(rpm_at - 4200) <= 100, f"{n} | {cap}")
    check("the other three tiles still show numbers", all(re.fullmatch(r"\d+", o) for o in others), str(others))

    # units in the header are converted to psi
    for head, k in (("Boost Press. (kPa)", 6.89476), ("Boost (bar)", 1 / 14.5038), ("Boost Press. (mbar)", 68.9476)):
        n2, cap2, _, _ = await tile(with_cols(base, [(head, lambda r, k=k: boost(r) * k)]))
        check(f"a boost column in {head.split('(')[1][:-1]} is converted to psi", abs(float(n2) - float(n)) <= 0.1 if re.fullmatch(r"\d+\.\d", n2) else False, f"{n2} vs {n}")

    # a target column (listed first) is not the measurement; neither is a duty cycle
    n3, _, _, _ = await tile(with_cols(base, [("Trgt. Boost Press. (psi)", lambda r: boost(r) + 8), ("Wastegate Duty (%)", lambda r: 50),
                                              ("Boost Press. (psi)", boost)]))
    check("a target-boost column listed before the real one is ignored", re.fullmatch(r"\d+\.\d", n3) is not None and abs(float(n3) - float(n)) <= 0.1, f"{n3} vs {n}")

    # no Boost column: a relative manifold pressure column stands in
    n4, _, _, _ = await tile(with_cols(base, [("Relative Manifold Pressure (psi)", boost)]))
    check("with no boost column, Relative Manifold Pressure stands in", re.fullmatch(r"\d+\.\d", n4) is not None and abs(float(n4) - float(n)) <= 0.1, n4)

    # a few empty cells near the peak do not blank the tile
    n5, _, _, _ = await tile(with_cols(base, [("Boost Press. (psi)", boost)], blank_near=(4100, 4300)))
    check("empty boost cells near the peak are skipped, not allowed to blank the tile", re.fullmatch(r"\d+\.\d", n5) is not None and abs(float(n5) - 22.0) <= 0.5, n5)

    # no boost at all (a naturally aspirated car, or a log without the column): N/A, and the rest of the page still works
    n6, cap6, others6, errs6 = await tile(base)
    check("a log with no boost column shows N/A (not a dash: the car may be naturally aspirated), with a caption that says why",
          n6 == "N/A" and "boost" in cap6.lower(), f"{n6!r} | {cap6!r}")
    check("the other tiles still show numbers when there is no boost column", all(re.fullmatch(r"\d+", o) for o in others6[:1] + others6[2:]), str(others6))
    n7, cap7, _, errs7 = await tile("", gps=True)
    check("GPS only shows N/A for boost, with a caption that asks for a log", n7 == "N/A" and "log" in cap7.lower(), f"{n7!r} | {cap7!r}")
    check("no page errors", not (errs or errs6 or errs7), "; ".join(errs + errs6 + errs7))


MPH, G, LB = 0.44704, 9.80665, 0.45359237


def synth_coast(crr=0.0105, grade=0.0, wind=0.0, cda_scale=1.0, v_lift=100, v_stop=30, mode="clutch", brake_after=None, ped=True,
                ambient=None, hz=45):
    """A pull then a coast as Accessport CSV text, from the same force equation the page uses, integrated here with RK4
    (3,500 lb with driver, 36 kg of wheels, Cd .32, 2.2 m2, air density at 0 ft) so the page's fit can be checked against a known answer.

    mode: "clutch" (clutch in: RPM falls away from speed), "gear" (in gear: RPM follows speed and the engine's own braking adds drag),
    "none" (the log stops at the lift). brake_after: seconds after the lift at which hard braking starts. Returns (csv, times, speeds in m/s).
    Speed is logged in whole MPH, like a Cobb log."""
    m, mw = 3500 * LB, 36.0
    kap = 0.5 * 1.225 * 0.32 * cda_scale * 2.2 / (m + mw)
    dt = 1.0 / hz
    hdr = ["Time (sec)", "Engine Speed (RPM)", "Vehicle Speed (mph)"] + (["Accel Pedal Position (%)"] if ped else []) + (["Ambient Air Temp. (F)"] if ambient else [])
    rows, times, speeds = [], [], []

    def emit(t, v, rpm, pedal):
        cells = [f"{t:.3f}", f"{rpm:.0f}", f"{round(v / MPH):g}"] + ([f"{pedal:g}"] if ped else []) + ([f"{ambient}"] if ambient else [])
        rows.append(",".join(cells)); times.append(t); speeds.append(v)

    t, v = 0.0, 30 * MPH
    while v < v_lift * MPH:                          # the pull: 2 m/s2 in a locked gear at 58.6 RPM per MPH
        emit(t, v, 58.6 * v / MPH, 100)
        v += 2.0 * dt; t += dt
    if mode == "none":
        return "\n".join([",".join(hdr)] + rows), times, speeds
    t_lift, rpm0 = t, 58.6 * v / MPH
    force = lambda x, extra: -(kap * (x + wind) * abs(x + wind) + (crr * m * G + m * G * grade) / (m + mw)) - extra
    while v > v_stop * MPH:
        el = t - t_lift
        extra = (0.35 if mode == "gear" else 0.0) + (3.0 if brake_after is not None and el > brake_after else 0.0)
        rpm = 850 + (rpm0 - 850) * math.exp(-max(0.0, el - 0.15) / 0.8) if mode == "clutch" else 58.6 * v / MPH
        emit(t, v, rpm, 0)
        k1 = force(v, extra); k2 = force(v + dt / 2 * k1, extra); k3 = force(v + dt / 2 * k2, extra); k4 = force(v + dt * k3, extra)
        v += dt / 6 * (k1 + 2 * k2 + 2 * k3 + k4); t += dt
        if brake_after is not None and el > brake_after + 3:
            break
    return "\n".join([",".join(hdr)] + rows), times, speeds


def synth_track(times, speeds, grade=0.0, lead=6.0, hz=10, relalt_grade=None, alt_of=None):
    """A GPX of the same drive, due east at 39.74 N, elevation 1,600 m + grade x distance, speed in m/s, starting `lead` s before the log
    at 2026-10-01 18:00 UTC. Exact: no GPS noise. relalt_grade adds the Dyno Logger app's barometric altitude (<dl:relalt>, metres since
    the start) on that grade, which the page should prefer over <ele> for road grade. alt_of(d) (metres, d in metres from the track's
    first point) replaces both: <ele> is 1,600 m + alt_of(d) and <dl:relalt> is alt_of(d), for a road whose grade changes."""
    import datetime
    base = datetime.datetime(2026, 10, 1, 18, 0, 0)
    T = [-lead] + times + [times[-1] + 4.0]
    V = [speeds[0]] + speeds + [speeds[-1]]
    D = [0.0]
    for i in range(1, len(T)):
        D.append(D[-1] + (T[i] - T[i - 1]) * (V[i] + V[i - 1]) / 2)

    def at(x, arr, j=[0]):
        lo, hi = 0, len(T) - 1
        while hi - lo > 1:
            mid = (lo + hi) // 2
            if T[mid] <= x:
                lo = mid
            else:
                hi = mid
        w = (x - T[lo]) / (T[hi] - T[lo])
        return arr[lo] * (1 - w) + arr[hi] * w

    pts, x = [], T[0]
    while x <= T[-1]:
        d, vv = at(x, D), at(x, V)
        ts = (base + datetime.timedelta(seconds=x + lead)).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"
        ra = alt_of(d) if alt_of else relalt_grade * d if relalt_grade is not None else None
        pts.append(f'<trkpt lat="39.7400000" lon="{-104.98 + d / (111320 * math.cos(math.radians(39.74))):.7f}"><ele>{1600 + (alt_of(d) if alt_of else grade * d):.2f}</ele>'
                   f'<time>{ts}</time><speed>{vv:.3f}</speed>'
                   + (f'<dl:relalt>{ra:.2f}</dl:relalt><dl:pressure>{1013 - ra * .12:.2f}</dl:pressure>' if ra is not None else "")
                   + '</trkpt>')
        x += 1.0 / hz
    return '<?xml version="1.0"?><gpx version="1.1" creator="synthetic"><trk><trkseg>' + "".join(pts) + "</trkseg></trk></gpx>"


async def coast_state(pg):
    return await pg.evaluate("""() => ({crr: document.getElementById('crr').value, tag: srcOf('crr'),
        status: coast ? coast.status : null, fit: coast && coast.crr != null ? coast.crr : null, sig: coast && coast.sig != null ? coast.sig : null,
        line: document.getElementById('coastmsg') ? document.getElementById('coastmsg').textContent : ''})""")


async def load_coast(browser, text, track=None, fields=None, before=None):
    """Open the page, optionally set fields first, load a log and a GPS track, and put density altitude at 0 ft (what the generator used)."""
    ctx, pg, errs = await open_page(browser, expand=True)
    for k, val in (fields or {}).items():
        await pg.fill("#" + k, str(val))
    await pg.set_input_files("#file", {"name": "coast.csv", "mimeType": "text/csv", "buffer": text.encode()})
    await pg.wait_for_timeout(500)
    if track:
        await pg.set_input_files("#gps", {"name": "coast.gpx", "mimeType": "application/gpx+xml", "buffer": track.encode()})
        await pg.wait_for_timeout(1200)
    await pg.fill("#da", "0")
    await pg.wait_for_timeout(250)
    return ctx, pg, errs


async def coast_fit(browser):
    """Rolling Resistance from a coast-down (pedal at 0, clutch in): the page fits it, with the road grade from GPS elevation, and fills the
    field until the user types in it. Checked against logs generated from the force equation with a known answer. Needs no real log."""
    import re
    TRUE = 0.0105

    # 1. a clean clutch-in coast on a 0.4% downhill, with an exact GPS track: the field gets the true value, tagged as measured
    txt, t, v = synth_coast(crr=TRUE, grade=-0.004, v_lift=100, v_stop=30)
    track = synth_track(t, v, grade=-0.004)
    ctx, pg, errs = await load_coast(browser, txt, track)
    st = await coast_state(pg)
    check("coast with GPS: Rolling Resistance is filled with the true value (0.0105, within 0.001) and tagged coast",
          st["status"] == "ok" and abs(float(st["crr"]) - TRUE) <= 0.001 and st["tag"] == "coast", str(st))
    check("the line under the log message names the value, the coast and its +/-, and says the grade came from GPS",
          "set to" in st["line"] and "+/-" in st["line"] and "MPH" in st["line"] and "GPS" in st["line"], st["line"][:160])
    sig = float(re.search(r"\+/-(\d\.\d+)", st["line"]).group(1)) if "+/-" in st["line"] else 9
    check("the stated uncertainty is realistic for a coast like this (0.0005 to 0.0025)", 0.0005 <= sig <= 0.0025, f"+/-{sig}")
    # the pull uses the fitted value: same numbers as typing that value in by hand, and different from the default
    grab = "() => pulls[sel].pts.map(q => q.hw)"          # wheel horsepower of every point of the pull
    auto = await pg.evaluate(grab)
    await pg.fill("#crr", st["crr"]); await pg.wait_for_timeout(300)
    by_hand = await pg.evaluate(grab)
    await pg.fill("#crr", "0.012"); await pg.wait_for_timeout(300)
    default = await pg.evaluate(grab)
    check("the pull is calculated with the fitted value (identical to typing it in), not the 0.012 default",
          max(abs(a - b) for a, b in zip(auto, by_hand)) < 1e-6 and max(abs(a - b) for a, b in zip(auto, default)) > 0.3, f"{max(abs(a - b) for a, b in zip(auto, default)):.2f} whp apart")
    st2 = await coast_state(pg)
    check("typing a Rolling Resistance keeps it (tag typed), and the line says the typed value was kept",
          st2["crr"] == "0.012" and st2["tag"] == "typed" and "kept" in st2["line"], str(st2))
    check("no page errors", not errs, "; ".join(errs))
    await ctx.close()

    # 2. the same coast with no GPS: the slope is unknown, so nothing is filled and the line says why (0.1% of grade = 0.001 of Crr)
    ctx, pg, errs = await load_coast(browser, txt)
    st = await coast_state(pg)
    check("coast with no GPS elevation and no grade typed: the field is left at 0.012 and the line explains why",
          st["status"] == "nogps" and st["crr"] == "0.012" and st["tag"] == "" and "GPS" in st["line"], str(st))
    await pg.fill("#grade", "-0.4"); await pg.wait_for_timeout(300)
    st = await coast_state(pg)
    check("typing the road grade (-0.4) is enough: the fit is used and is the true value within 0.001",
          st["status"] == "ok" and abs(float(st["crr"]) - TRUE) <= 0.001 and st["tag"] == "coast", str(st))
    await ctx.close()

    # 3. a coast that is too short or too fast to beat the default is reported but not used
    txt3, t3, v3 = synth_coast(crr=TRUE, v_lift=100, v_stop=65)
    ctx, pg, errs = await load_coast(browser, txt3, synth_track(t3, v3), None)
    st = await coast_state(pg)
    check("a short coast (100 to 65 MPH) is not used: the field stays 0.012 and the line says it is too loose",
          st["status"] == "weak" and st["crr"] == "0.012" and "too loose" in st["line"], str(st))
    await ctx.close()

    # 4. in gear (engine braking): never used, with a line that says to press the clutch in
    txt4, t4, v4 = synth_coast(crr=TRUE, v_lift=100, v_stop=40, mode="gear")
    ctx, pg, errs = await load_coast(browser, txt4, synth_track(t4, v4))
    st = await coast_state(pg)
    check("an off-throttle slow-down in gear is not used (RPM follows speed), and the line says to press the clutch in",
          st["status"] == "gear" and st["crr"] == "0.012" and "clutch" in st["line"], str(st))
    await ctx.close()

    # 5. hard braking at the end of the coast is cut off, not fitted
    txtb, tb, vb = synth_coast(crr=TRUE, grade=-0.004, v_lift=100, v_stop=30, brake_after=75)
    ctx, pg, errs = await load_coast(browser, txtb, synth_track(tb, vb, grade=-0.004))
    st = await coast_state(pg)
    check("braking hard at the end of the coast does not spoil the fit (true value within 0.0015)",
          st["status"] == "ok" and abs(float(st["crr"]) - TRUE) <= 0.0015, str(st))
    await ctx.close()

    # 6. a log with no coast, or no pedal column: nothing happens and nothing is said
    txt6, t6, v6 = synth_coast(mode="none")
    ctx, pg, errs = await load_coast(browser, txt6)
    st = await coast_state(pg)
    check("a log that ends at the lift has no coast: no line, Rolling Resistance stays 0.012", st["status"] is None and st["line"] == "" and st["crr"] == "0.012", str(st))
    await ctx.close()
    txt7, _, _ = synth_coast(crr=TRUE, ped=False)
    ctx, pg, errs = await load_coast(browser, txt7)
    st = await coast_state(pg)
    check("a log with no pedal column is not searched for a coast", st["status"] is None and st["crr"] == "0.012", str(st))
    check("no page errors", not errs, "; ".join(errs))
    await ctx.close()

    # 7. a new log replaces an earlier fit: a coast, then a log without one puts the default back and clears the tag
    ctx, pg, errs = await load_coast(browser, txt, track)
    first = await coast_state(pg)
    await pg.set_input_files("#file", {"name": "plain.csv", "mimeType": "text/csv", "buffer": synth_coast(mode="none")[0].encode()})
    await pg.wait_for_timeout(600)
    second = await coast_state(pg)
    check("loading a log with no coast after one with a coast puts the 0.012 default back and clears the tag",
          first["tag"] == "coast" and second["crr"] == "0.012" and second["tag"] == "" and second["line"] == "", f"{first['crr']} -> {second}")
    await ctx.close()


async def field_tags(browser):
    """A small tag in a field says where its value came from (log, gps, weather, coast, typed). It is CSS, so it can never reach Print."""
    txt, t, v = synth_coast(crr=0.0105, grade=-0.004, ambient=71.5)
    ctx, pg, errs = await open_page(browser, expand=True)
    await pg.route("**/*open-meteo.com/**", lambda r: r.fulfill(
        status=200, headers={"access-control-allow-origin": "*", "content-type": "application/json"}, body=wx_json(temp_f=68, msl=1013.25, rh=40)))
    tags = lambda: pg.evaluate("Object.fromEntries(FIELDS.map(([id]) => [id, srcOf(id)]))")
    check("before anything is loaded no field has a tag", not any((await tags()).values()))
    await pg.set_input_files("#file", {"name": "coast.csv", "mimeType": "text/csv", "buffer": txt.encode()})
    await pg.wait_for_timeout(600)
    tg = await tags()
    check("the air temperature from the log's sensor is tagged log", tg["temp"] == "log" and tg["head"] == "" and tg["humid"] == "", str(tg))
    await pg.set_input_files("#gps", {"name": "coast.gpx", "mimeType": "application/gpx+xml", "buffer": synth_track(t, v, grade=-0.004).encode()})
    await pg.wait_for_timeout(1500)
    tg = await tags()
    check("heading and grade from the GPS track are tagged gps, and the weather fetched on its own fills humidity, wind and density altitude",
          tg["head"] == "gps" and tg["grade"] == "gps" and tg["da"] == "weather" and tg["humid"] == "weather" and tg["wind"] == "weather", str(tg))
    check("the coast fit is tagged coast", tg["crr"] in ("coast", ""), str(tg))
    await pg.click("#wxget")
    await pg.wait_for_timeout(900)
    tg = await tags()
    check("humidity, wind and wind direction from the weather lookup are tagged weather, and so is density altitude (its sea-level pressure)",
          tg["humid"] == "weather" and tg["wind"] == "weather" and tg["wdir"] == "weather" and tg["da"] == "weather" and tg["temp"] == "log", str(tg))
    await pg.fill("#curb", "3400")
    await pg.fill("#humid", "30")
    tg = await tags()
    check("typing in a field tags it typed, and the others keep theirs", tg["curb"] == "typed" and tg["humid"] == "typed" and tg["wind"] == "weather", str(tg))
    ok = await pg.evaluate("""() => [...document.querySelectorAll('#fields label')].every((l, i) => l.firstChild.nodeType === 3 && l.children.length === 1
        && ['INPUT', 'SELECT'].includes(l.children[0].tagName) && l.firstChild.textContent === FIELDS[i][1])""")
    check("the tag is not in the label's text or markup (Print reads the label), only in CSS", ok)
    shown = await pg.evaluate("""() => { const l = document.getElementById('humid').closest('label'); return getComputedStyle(l, '::after').content }""")
    check("the tag is drawn by CSS from data-src", shown.strip('"') == "typed", shown)
    await pg.set_input_files("#file", {"name": "plain.csv", "mimeType": "text/csv", "buffer": synth_coast(mode="none")[0].encode()})
    await pg.wait_for_timeout(600)
    tg = await tags()
    check("a new log clears the tags that came from the old data and keeps the typed ones; the track is still loaded, so the weather is applied again"
          " (air temperature too, since this log has no sensor) without touching the typed humidity",
          tg["temp"] == "weather" and tg["humid"] == "typed" and tg["curb"] == "typed" and tg["wind"] == "weather", str(tg))
    check("no page errors", not errs, "; ".join(errs))
    await ctx.close()


async def auto_weather(browser):
    """Weather is fetched as soon as a GPS track is matched to a pull, with no tap. That fetch leaves typed fields alone;
    the Fetch weather again button replaces them. An answer is kept per URL, so a new log on the same track asks once."""
    txt, t, v = synth_coast(crr=0.0105, grade=-0.004, ambient=71.5)
    ctx, pg, errs = await open_page(browser, expand=True)
    reqs = []
    async def h(r):
        reqs.append(r.request.url)
        await r.fulfill(status=200, headers={"access-control-allow-origin": "*", "content-type": "application/json"}, body=wx_json(temp_f=68, msl=1013.25, rh=40))
    await pg.route("**/*open-meteo.com/**", h)
    await pg.set_input_files("#file", {"name": "coast.csv", "mimeType": "text/csv", "buffer": txt.encode()})
    await pg.wait_for_timeout(600)
    check("loading a log with no GPS fetches no weather", not reqs, str(reqs))
    await pg.fill("#humid", "55")
    await pg.set_input_files("#gps", {"name": "coast.gpx", "mimeType": "application/gpx+xml", "buffer": synth_track(t, v, grade=-0.004).encode()})
    await pg.wait_for_timeout(1500)
    msg = await pg.inner_text("#wxmsg")
    vals = await pg.evaluate("({h: $('#humid').value, w: $('#wind').value, hs: srcOf('humid'), ws: srcOf('wind')})")
    check("matching a GPS track fetches the weather once with no tap", len(reqs) == 1, str(len(reqs)))
    check("the automatic fetch fills wind but keeps the humidity that was typed, and says so",
          vals["h"] == "55" and vals["hs"] == "typed" and vals["ws"] == "weather" and "humidity you typed was kept" in msg, f"{vals} | {msg}")
    await pg.set_input_files("#file", {"name": "coast2.csv", "mimeType": "text/csv", "buffer": txt.encode()})
    await pg.wait_for_timeout(1200)
    check("a new log on the same track uses the kept answer instead of asking again", len(reqs) == 1, str(len(reqs)))
    await pg.click("#wxget")
    await pg.wait_for_timeout(900)
    vals = await pg.evaluate("({h: $('#humid').value, hs: srcOf('humid')})")
    check("Fetch weather again asks again and replaces the typed humidity", len(reqs) == 2 and vals["h"] == "40" and vals["hs"] == "weather", f"{len(reqs)} {vals}")
    check("no page errors", not errs, "; ".join(errs))
    await ctx.close()

    # Open-Meteo out of reach: the automatic fetch says so and opens the paste box, and nothing breaks
    ctx, pg, errs = await open_page(browser, expand=True)
    await pg.route("**/*open-meteo.com/**", lambda r: r.abort())
    await pg.set_input_files("#file", {"name": "coast.csv", "mimeType": "text/csv", "buffer": txt.encode()})
    await pg.set_input_files("#gps", {"name": "coast.gpx", "mimeType": "application/gpx+xml", "buffer": synth_track(t, v, grade=-0.004).encode()})
    await pg.wait_for_timeout(1500)
    st = await pg.evaluate("({m: $('#wxmsg').className, open: $('#wxman').open, b: $('#wxget').disabled})")
    check("with Open-Meteo out of reach the automatic fetch shows an error, opens Enter Weather by Hand and leaves the button on",
          "err" in st["m"] and st["open"] and not st["b"], str(st))
    check("no page errors", not errs, "; ".join(errs))
    await ctx.close()


LOGGER_WX = [("Weather Humidity (%)", lambda r: 63), ("Weather Wind (MPH)", lambda r: 8), ("Weather Wind From (deg)", lambda r: 270),
             ("Weather Air Temp (F)", lambda r: 55), ("Weather Sea-Level Pressure (hPa)", lambda r: 1020)]


async def logger_columns(browser):
    """What the Dyno Logger app adds: its Open-Meteo weather columns (used in place of a lookup, no request), the phone's barometer
    (Phone Pressure, used when there is no car pressure) and the barometric altitude in the GPX (<dl:relalt>, preferred for grade)."""
    txt, t, v = synth_coast(crr=0.0105, grade=-0.004)
    log = with_cols(txt, [("Phone Pressure (psi)", lambda r: 12.5)] + LOGGER_WX)
    ctx, pg, errs = await open_page(browser, expand=True)
    reqs = []
    async def h(rt):
        reqs.append(rt.request.url)
        await rt.fulfill(status=200, headers={"access-control-allow-origin": "*", "content-type": "application/json"}, body=wx_json(temp_f=68, msl=1013.25, rh=40))
    await pg.route("**/*open-meteo.com/**", h)
    vals = lambda: pg.evaluate("Object.fromEntries(['humid','temp','wind','wdir','da','grade'].map(id => [id, [document.getElementById(id).value, srcOf(id)]]))")
    await pg.set_input_files("#file", {"name": "logger.csv", "mimeType": "text/csv", "buffer": log.encode()})
    await pg.wait_for_timeout(700)
    f, msg, lmsg = await vals(), await pg.inner_text("#wxmsg"), await pg.inner_text("#msg")
    check("the log's weather columns fill humidity and air temperature (the log has no sensor) with a weather tag",
          f["humid"] == ["63", "weather"] and f["temp"] == ["55", "weather"], str(f))
    check("with no GPS track the log's wind is not applied and the line says it needs the heading",
          f["wind"][0] == "0" and "heading" in msg, f"{f['wind']} | {msg}")
    check("Phone Pressure fills the pressure when the log has no ambient pressure, tagged log",
          "Phone Pressure (psi)" in lmsg and "12.5 psi" in lmsg and f["da"][1] == "log", f"{f['da']} | {lmsg[:200]}")
    await pg.set_input_files("#gps", {"name": "logger.gpx", "mimeType": "application/gpx+xml", "buffer": synth_track(t, v, grade=0.0, relalt_grade=-0.004).encode()})
    await pg.wait_for_timeout(1500)
    f, msg = await vals(), await pg.inner_text("#wxmsg")
    check("with the GPS track the log's wind is applied with a weather tag", f["wind"] == ["8.0", "weather"] and f["wdir"] == ["270", "weather"], str(f))
    check("a log with weather columns asks Open-Meteo nothing", not reqs, str(reqs))
    check("the road grade comes from the barometric altitude, not the flat GPS elevation", f["grade"] == ["-0.4", "gps"], str(f))
    await pg.click("#wxget")
    await pg.wait_for_timeout(900)
    f = await vals()
    check("Fetch weather again still looks it up from Open-Meteo and replaces the log's", len(reqs) == 1 and f["humid"] == ["40", "weather"], f"{len(reqs)} {f}")
    check("no page errors", not errs, "; ".join(errs))
    await ctx.close()

    # a car pressure column wins over the phone's
    ctx, pg, errs = await open_page(browser, expand=True)
    await pg.route("**/*open-meteo.com/**", lambda rt: rt.abort())
    both = with_cols(txt, [("Ambient Pressure (psi)", lambda r: 13.1), ("Phone Pressure (psi)", lambda r: 12.5)])
    await pg.set_input_files("#file", {"name": "both.csv", "mimeType": "text/csv", "buffer": both.encode()})
    await pg.wait_for_timeout(600)
    lmsg = await pg.inner_text("#msg")
    check("the car's Ambient Pressure wins over Phone Pressure", "13.1 psi" in lmsg and "Ambient Pressure" in lmsg, lmsg[:200])
    check("no page errors", not errs, "; ".join(errs))
    await ctx.close()

    # with sea-level pressure and GPS altitude but no pressure column, the log's weather sets density altitude
    ctx, pg, errs = await open_page(browser, expand=True)
    await pg.route("**/*open-meteo.com/**", lambda rt: rt.abort())
    await pg.set_input_files("#file", {"name": "wx.csv", "mimeType": "text/csv", "buffer": with_cols(txt, LOGGER_WX).encode()})
    await pg.set_input_files("#gps", {"name": "wx.gpx", "mimeType": "application/gpx+xml", "buffer": synth_track(t, v, grade=-0.004).encode()})
    await pg.wait_for_timeout(1500)
    da = await pg.evaluate("[document.getElementById('da').value, srcOf('da'), atm.alt]")
    want = expected_da(1020, 55, 63, da[2])
    check("the log's sea-level pressure, reduced to the GPS altitude, sets density altitude with a weather tag",
          da[1] == "weather" and abs(int(da[0]) - want) <= 1, f"{da} want {want}")
    check("no page errors", not errs, "; ".join(errs))
    await ctx.close()


async def vehicle_profile(browser):
    """The logger app's vehicle profile columns fill Curb Weight, Driver + Cargo, Drag Coefficient and Frontal Area (tag log), keep
    typed fields, ignore values out of range, and change the numbers like typing them would."""
    txt, t, v = synth_coast(crr=0.0105)
    prof = with_cols(txt, [("Fuel Level (%)", lambda r: 50), ("Curb Weight (lbs)", lambda r: 3456), ("Driver + Cargo (lbs)", lambda r: 180),
                           ("Drag Coefficient", lambda r: 0.31), ("Frontal Area (m2)", lambda r: 2.25)])
    ctx, pg, errs = await open_page(browser, expand=True)
    await pg.route("**/*open-meteo.com/**", lambda rt: rt.abort())
    vals = lambda: pg.evaluate("Object.fromEntries(['curb','load','cd','area'].map(id => [id, [document.getElementById(id).value, srcOf(id)]]))")
    await pg.set_input_files("#file", {"name": "plain.csv", "mimeType": "text/csv", "buffer": txt.encode()})
    await pg.wait_for_timeout(2700)
    plain = await nums(pg)
    await pg.set_input_files("#file", {"name": "prof.csv", "mimeType": "text/csv", "buffer": prof.encode()})
    await pg.wait_for_timeout(2700)
    f, msg, got = await vals(), await pg.inner_text("#msg"), await nums(pg)
    check("the profile columns fill the four fields with a log tag", f == {"curb": ["3456", "log"], "load": ["180", "log"], "cd": ["0.31", "log"], "area": ["2.25", "log"]}, str(f))
    check("the log message names the profile values", "vehicle profile" in msg and "Curb Weight 3,456" in msg, msg[-160:])
    await pg.set_input_files("#file", {"name": "plain.csv", "mimeType": "text/csv", "buffer": txt.encode()})
    await pg.wait_for_timeout(300)
    for k, x in (("curb", "3456"), ("load", "180"), ("cd", "0.31"), ("area", "2.25")):
        await pg.fill("#" + k, x)
    await pg.wait_for_timeout(2700)
    typed = await nums(pg)
    check("profile values give the same numbers as typing them", got == typed and got != plain, f"{plain} {got} {typed}")
    await pg.fill("#curb", "3000")
    await pg.set_input_files("#file", {"name": "prof.csv", "mimeType": "text/csv", "buffer": prof.encode()})
    await pg.wait_for_timeout(600)
    f = await vals()
    check("a typed field is kept over the profile", f["curb"] == ["3000", "typed"], str(f))
    await ctx.close()
    ctx, pg, errs2 = await open_page(browser, expand=True)
    bad = with_cols(txt, [("Curb Weight (lbs)", lambda r: 33000), ("Drag Coefficient", lambda r: 32)])
    await pg.set_input_files("#file", {"name": "bad.csv", "mimeType": "text/csv", "buffer": bad.encode()})
    await pg.wait_for_timeout(600)
    f = await vals()
    check("profile values out of range are ignored", f["curb"] == ["3300", ""] and f["cd"] == ["0.32", ""], str(f))
    check("no page errors", not errs and not errs2, "; ".join(errs + errs2))
    await ctx.close()


def synth_pair(crr=0.0105, cd=0.32, grade=0.0, wind=0.0, legs=(1, -1), hz=45, lead=6.0, noise=0.0):
    """A pull east, then a coast per leg (1 = east, -1 = west) on the same road, with a turn-around and a run back up to speed between
    them. Same physics and car as synth_coast (3,500 lb, 36 kg of wheels, 2.2 m2, rho 1.225), Cd as given. grade: rise per metre going
    east (so the west leg goes down it); wind: headwind going east in m/s (a tailwind going west). Returns (csv, gpx) with the GPX
    starting `lead` s before the log, elevation 1,600 m + grade x east distance, and noise m of random GPS elevation error."""
    import datetime, random
    rnd = random.Random(3)
    m, mw = 3500 * LB, 36.0
    kap = 0.5 * 1.225 * cd * 2.2 / (m + mw)
    dt = 1.0 / hz
    rows, pts = [], []
    st = dict(t=0.0, v=30 * MPH, x=0.0, d=1)
    base = datetime.datetime(2026, 10, 1, 18, 0, 0)

    def emit(rpm, pedal):
        t, v, x = st["t"], st["v"], st["x"]
        rows.append(f"{t:.3f},{rpm:.0f},{round(v / MPH):g},{pedal:g}")
        if not pts or t - pts[-1][0] >= 0.1 - 1e-9:
            pts.append((t, x, v))

    def move(acc):
        st["x"] += st["d"] * st["v"] * dt
        st["v"] += acc * dt
        st["t"] += dt

    while st["v"] < 75 * MPH:                          # the pull, going east
        emit(58.6 * st["v"] / MPH, 100); move(2.0)
    for leg, d in enumerate(legs):
        st["d"] = d
        if leg:                                         # back up to 75 MPH after the turn-around
            while st["v"] < 75 * MPH:
                emit(58.6 * st["v"] / MPH, 30); move(1.5)
        for _ in range(int(2 * hz)):                    # cruise in gear
            emit(58.6 * st["v"] / MPH, 20); move(0.0)
        t_lift, rpm0, hw = st["t"], 58.6 * st["v"] / MPH, wind * d
        f = lambda x: -(kap * (x + hw) * abs(x + hw) + (crr * m * G + m * G * grade * d) / (m + mw))
        while st["v"] > 30 * MPH:
            el = st["t"] - t_lift
            emit(850 + (rpm0 - 850) * math.exp(-max(0.0, el - 0.15) / 0.8), 0)
            v = st["v"]
            k1 = f(v); k2 = f(v + dt / 2 * k1); k3 = f(v + dt / 2 * k2); k4 = f(v + dt * k3)
            st["x"] += d * v * dt
            st["v"] += dt / 6 * (k1 + 2 * k2 + 2 * k3 + k4)
            st["t"] += dt
    for _ in range(int(2 * hz)):
        emit(58.6 * st["v"] / MPH, 20); move(0.0)
    csv = "Time (sec),Engine Speed (RPM),Vehicle Speed (mph),Accel Pedal Position (%)\n" + "\n".join(rows)
    gp = [(-lead, 0.0, pts[0][2])] + pts
    out = []
    for t, x, v in gp:
        ts = (base + datetime.timedelta(seconds=t + lead)).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"
        out.append(f'<trkpt lat="39.7400000" lon="{-104.98 + x / (111320 * math.cos(math.radians(39.74))):.7f}"><ele>{1600 + grade * x + rnd.gauss(0, noise):.2f}</ele>'
                   f'<time>{ts}</time><speed>{v:.3f}</speed></trkpt>')
    return csv, '<?xml version="1.0"?><gpx version="1.1" creator="synthetic"><trk><trkseg>' + "".join(out) + "</trkseg></trk></gpx>"


async def two_way_coasts(browser):
    """Drag Coefficient and Rolling Resistance fitted together from two coasts the opposite way on the same stretch (pairFit), on
    generated runs with a known answer: a hill and a wind that one coast cannot separate from drag."""
    async def run(csv, gpx, before=None):
        ctx, pg, errs = await open_page(browser, expand=True)
        await pg.route("**/*open-meteo.com/**", lambda rt: rt.abort())
        if before:
            await before(pg)
        await pg.set_input_files("#file", {"name": "pair.csv", "mimeType": "text/csv", "buffer": csv.encode()})
        await pg.set_input_files("#gps", {"name": "pair.gpx", "mimeType": "application/gpx+xml", "buffer": gpx.encode()})
        await pg.wait_for_timeout(1200)
        await pg.fill("#da", "0")                       # the generated air is sea level, rho 1.225
        await pg.wait_for_timeout(600)
        st = await pg.evaluate("""() => ({cd: +document.getElementById('cd').value, crr: +document.getElementById('crr').value,
            cdTag: srcOf('cd'), crrTag: srcOf('crr'), line: (document.getElementById('coastmsg') || {}).textContent || '',
            sig: coast && coast.pair ? [coast.pair.sCd, coast.pair.sCrr] : null, status: coast && coast.status})""")
        await ctx.close()
        return st, errs
    errs_all = []
    st, e = await run(*synth_pair(crr=0.0105, cd=0.368, grade=0.004, wind=2.0))
    errs_all += e
    check("two opposite coasts on a hill in a wind fit Cd and Crr (0.368, 0.0105), tagged coast",
          st["status"] == "pair" and abs(st["cd"] - 0.368) <= 0.012 and abs(st["crr"] - 0.0105) <= 0.0008 and st["cdTag"] == "coast" and st["crrTag"] == "coast", str(st))
    check("the stated uncertainty covers the error", st["sig"] and abs(st["cd"] - 0.368) <= 2 * st["sig"][0] + .001 and abs(st["crr"] - 0.0105) <= 2 * st["sig"][1] + .0005, str(st["sig"]))
    check("the line says Drag Coefficient was set from two coasts", "Drag Coefficient set to" in st["line"] and "opposite way" in st["line"], st["line"][:160])
    st, e = await run(*synth_pair(crr=0.0105, cd=0.368, grade=0.004, wind=2.0, noise=0.5))
    errs_all += e
    check("with 0.5 m of GPS elevation noise the pair is still within its stated uncertainty or left alone",
          (st["status"] == "pair" and abs(st["cd"] - 0.368) <= 2 * st["sig"][0] + .001) or (st["status"] != "pair" and st["cd"] == 0.32), str(st))
    st, e = await run(*synth_pair(crr=0.0105, cd=0.368, grade=0.004, wind=2.0, legs=(1, 1)))
    errs_all += e
    check("two coasts the same way do not fit drag (Cd stays 0.32, untagged)", st["status"] != "pair" and st["cd"] == 0.32 and st["cdTag"] == "", str(st))
    async def typed(pg):
        await pg.fill("#cd", "0.30")
    st, e = await run(*synth_pair(crr=0.0105, cd=0.368, grade=0.004, wind=2.0), before=typed)
    errs_all += e
    check("a typed Drag Coefficient is kept and the line says what was measured", st["cd"] == 0.30 and st["cdTag"] == "typed" and "kept" in st["line"], str(st))
    check("no page errors", not errs_all, "; ".join(errs_all))


async def app_bridge(browser):
    """The Dyno Logger app's bridge: dynoRun() loads a log and a track as the upload boxes do, and the shown pull's
    peaks go to a webkit "dyno" message handler when there is one (a browser has none, and nothing breaks)."""
    ctx, pg, errs = await open_page(browser, expand=True)
    ok = await pg.evaluate("() => typeof dynoRun === 'function' && dynoRun(null) === false")
    check("app_bridge: dynoRun is there and ignores nothing to load", ok)
    await pg.evaluate("""() => { window.__msgs = []; window.webkit = {messageHandlers: {dyno: {postMessage: m => __msgs.push(m)}}} }""")
    gpx = pathlib.Path(GPX).read_text()
    csv = synth_pull(lambda t, rpm: rpm / 67)
    await pg.evaluate("([c, g]) => dynoRun({csv: c, csvName: 'GolfR_2026-12-01_170503.csv', gpx: g, gpxName: 'GolfR_2026-12-01_170503.gpx'})",
                      [csv, gpx])
    await pg.wait_for_timeout(1500)
    st = await pg.evaluate("() => ({log: logName, gps: gpsName, pulls: pulls.length, msgs: __msgs})")
    check("app_bridge: the log and the track load", st["log"].startswith("GolfR_") and st["gps"].endswith(".gpx") and st["pulls"] >= 1,
          f"{st['log']!r} {st['gps']!r} pulls={st['pulls']}")
    pk = [m for m in st["msgs"] if m.get("type") == "peaks"]
    last = pk[-1] if pk else {}
    check("app_bridge: peaks go back to the app", last.get("type") == "peaks" and (last.get("hp") or 0) > 50
          and last.get("pull") == 1 and last.get("axis") == "RPM", str(last))
    al = last.get("all") or []
    mine = next((x for x in al if x.get("pull") == last.get("pull")), {})
    check("app_bridge: every pull's peaks go too, the shown one's equal to the tiles",
          len(al) == st["pulls"] and abs((mine.get("hp") or 0) - (last.get("hp") or 0)) < 1e-6
          and all(x["t1"] > x["t0"] >= 0 and x["hp"] > 0 for x in al), str(al))
    await pg.evaluate("() => dynoRun({csv: 'Time (sec),Engine Speed (RPM),Vehicle Speed (mph)\\n0,1000,10\\n0.1,1000,10'})")
    await pg.wait_for_timeout(300)
    last = await pg.evaluate("() => __msgs.filter(m => m.type == 'peaks').pop()")
    check("app_bridge: no pulls says so", last == {"type": "peaks", "pulls": 0}, str(last))
    # The car preset fills fields nothing better filled, tagged `car`; a typed field and the log's own columns win.
    await pg.evaluate("""() => { const el = document.getElementById('loss'); el.value = 17; el.dispatchEvent(new Event('input')) }""")
    csv2 = with_cols(synth_pull(lambda t, rpm: rpm / 67), [("Curb Weight (lbs)", lambda rpm: 3450)])
    await pg.evaluate("([c]) => dynoRun({csv: c, csvName: 'car.csv', car: {curb: 2900, load: 250, crr: 0.011, loss: 22, ped: 85, bogus: 5}})", [csv2])
    await pg.wait_for_timeout(800)
    f = await pg.evaluate("""() => Object.fromEntries(['curb', 'load', 'crr', 'loss', 'ped'].map(k => [k, [+document.getElementById(k).value, srcOf(k)]]))""")
    check("app_bridge: the car fills untagged fields, tagged car", f["load"] == [250, "car"] and f["crr"] == [0.011, "car"] and f["ped"] == [85, "car"], str(f))
    check("app_bridge: the log's column and a typed field win over the car", f["curb"] == [3450, "log"] and f["loss"] == [17, "typed"], str(f))
    # Every field, its value and its tag go to the app after each change, so the app can list what was measured.
    fm = await pg.evaluate("() => __msgs.filter(m => m.type == 'fields').pop()")
    by = {x["id"]: x for x in (fm or {}).get("fields", [])}
    check("app_bridge: the fields and their tags go to the app",
          len(by) == 23 and by["curb"]["src"] == "log" and by["curb"]["value"] == 3450 and by["loss"]["src"] == "typed"
          and by["load"]["src"] == "car" and by["wind"]["src"] == "" and by["curb"]["label"].startswith("Curb Weight"), str(fm)[:300])
    n = await pg.evaluate("() => __msgs.length")
    await pg.evaluate("""() => { const el = document.getElementById('area'); el.value = 2.4; el.dispatchEvent(new Event('input')) }""")
    await pg.wait_for_timeout(300)
    new = await pg.evaluate("(n) => __msgs.slice(n).filter(m => m.type == 'fields')", n)
    area = [x for x in (new[-1]["fields"] if new else []) if x["id"] == "area"]
    check("app_bridge: typing a field sends the list again, once", len(new) == 1 and area and area[0]["src"] == "typed" and area[0]["value"] == 2.4,
          f"{len(new)} messages")
    check("app_bridge: no page errors", not errs, "; ".join(errs[:3]))
    await ctx.close()


async def app_mode(browser):
    """App mode (the Dyno Logger app sets window.dynoAppMode before the page runs, or passes app: true to dynoRun):
    the banner, title bar, upload boxes, How It Works and footer are hidden, the results come first, there is no
    boot-in, and the website without the flag is unchanged."""
    vis = """() => Object.fromEntries(['.bar', '.head', '.drops', '#demo', '.notes', '.foot', '.ps1', '.main', '.cond']
        .map(q => [q, !!document.querySelector(q) && document.querySelector(q).getClientRects().length > 0]))"""
    ctx, pg, errs = await open_page(browser, expand=True)
    web = await pg.evaluate(vis)
    check("app_mode: the website shows everything without the flag", all(web.values()), str(web))
    await pg.evaluate("() => dynoRun({app: true})")
    on = await pg.evaluate(vis)
    check("app_mode: dynoRun({app: true}) hides what only the website needs",
          not any(on[q] for q in ['.bar', '.head', '.drops', '#demo', '.notes', '.foot', '.ps1']) and on['.main'] and on['.cond'], str(on))
    await ctx.close()
    ctx = await browser.new_context(viewport={"width": 390, "height": 844})
    await ctx.add_init_script("window.dynoAppMode = true")
    pg = await ctx.new_page()
    errs2 = []
    pg.on("pageerror", lambda e: errs2.append(str(e)))
    await pg.goto(URL)
    await pg.wait_for_timeout(300)
    st = await pg.evaluate("""() => ({inapp: document.documentElement.classList.contains('inapp'), boot: document.documentElement.classList.contains('bt'),
        order: [...document.querySelectorAll('.main, .load, .cond')].map(e => [e.className, Math.round(e.getBoundingClientRect().top)]),
        wide: document.documentElement.scrollWidth <= innerWidth})""")
    check("app_mode: set before the page runs, with no boot-in", st["inapp"] and not st["boot"], str(st))
    tops = dict((c.split()[0], t) for c, t in st["order"])
    check("app_mode: results come first, then the messages, then Car & Conditions", tops["main"] < tops["load"] < tops["cond"], str(st["order"]))
    check("app_mode: no sideways scroll on a phone", st["wide"])
    check("app_mode: no page errors", not errs and not errs2, "; ".join((errs + errs2)[:3]))
    await ctx.close()


async def shared_chart(browser):
    """A shared chart link carries the shown curve after the #: opening it draws the same peaks, with no log and no GPS,
    and a damaged link says so."""
    ctx, pg, errs = await open_page(browser, expand=True)
    await pg.set_input_files("#file", {"name": "GolfR_2026-12-01_170503.csv", "mimeType": "text/csv",
                                       "buffer": synth_pull(lambda t, rpm: rpm / 67).encode()})
    await pg.wait_for_timeout(COUNTUP_MS)
    link = await pg.evaluate("() => dynoShareLink()")
    tiles = await pg.evaluate("() => ['s1','s2','s3'].map(i => document.querySelector('#'+i+' .n').textContent)")
    curve = await pg.evaluate("() => dynoCurve()")
    await ctx.close()
    check("shared_chart: the link is on the site, with the chart after #c=", link.startswith("https://dyno.turboloser.co/#c=") and len(link) < 6000,
          f"{len(link)} characters")
    check("shared_chart: dynoCurve gives the app the shown curve", curve and curve["u"] == "RPM" and len(curve["c"]) > 10)
    page = URL + link[link.index("#"):]
    ctx, pg, errs2 = await open_page(browser, expand=True)
    await pg.goto(page)
    await pg.wait_for_timeout(COUNTUP_MS)
    st = await pg.evaluate("""() => ({tiles: ['s1','s2','s3'].map(i => document.querySelector('#'+i+' .n').textContent),
        msg: document.getElementById('msg').textContent, print: document.getElementById('print').disabled, cur: cur && cur.length})""")
    # The link keeps 0.1 HP, so a peak right on a half can round the other way: within 1.
    same = all(abs(int(a) - int(b)) <= 1 for a, b in zip(st["tiles"], tiles)) if "–" not in st["tiles"] else False
    check("shared_chart: opening the link draws the same peaks (within 1)", same and st["cur"] > 10, f"{st['tiles']} vs {tiles}")
    check("shared_chart: it says it is a shared chart, by name, and Print is off",
          "GolfR_2026-12-01_170503" in st["msg"] and st["print"], st["msg"])
    await pg.goto(URL + "#c=AAAA")
    await pg.wait_for_timeout(600)
    bad = await pg.evaluate("() => document.getElementById('msg').className")
    check("shared_chart: a damaged link shows an error", "err" in bad)
    check("shared_chart: no page errors", not errs and not errs2, "; ".join((errs + errs2)[:3]))
    await ctx.close()


async def garage_keys(browser):
    """Your Garage finds a car by its fixed key (dragon-drive contract: garage[name].key), so a car renamed in Dragon
    Drive after the page read the garage is saved into, not added again, and the remembered car survives the rename.
    The account is faked: acApi answers from an in-page garage."""
    ctx, pg, errs = await open_page(browser, expand=True)
    await pg.evaluate("""() => {
      window.__srv = {at: 1, vehicles: ['Golf R', 'Old'], garage: {'Golf R': {key: 'k1', priv: false, about: 'mine', dyno: {cdx: 1}},
                                                                  'Old': {priv: true, dyno: {crr: .012}}}};
      window.__puts = [];
      acc = {access: 't', refresh: 'r', exp: Date.now() + 3600e3, uid: 'u1', email: 'a@b.c'};
      window.acApi = async (path, opt) => {
        if (path.startsWith('/rest/v1/snapshots')) return [JSON.parse(JSON.stringify({at: __srv.at, vehicles: __srv.vehicles, garage: __srv.garage}))];
        const b = JSON.parse(opt.body); __puts.push(b);
        if (b.base_at != __srv.at) return 'stale';
        __srv = {at: b.at, vehicles: b.vehicles, garage: b.garage}; return 'ok';
      };
    }""")
    await pg.evaluate("loadCars()")
    await pg.wait_for_timeout(300)
    st = await pg.evaluate("() => ({sel: $('#gcar').value, kept: localStorage.getItem('dyno-car')})")
    check("garage_keys: the picked car is remembered by its key", st == {"sel": "Golf R", "kept": "k1"}, str(st))
    # Dragon Drive renames the car, then a field is typed here and saved.
    await pg.evaluate("""() => { const e = __srv.garage['Golf R']; delete __srv.garage['Golf R'];
      __srv.garage['Golf R Mk7'] = e; __srv.vehicles = ['Golf R Mk7', 'Old']; __srv.at = 2; }""")
    await pg.fill("#curb", "3400")
    await pg.dispatch_event("#curb", "input")
    await pg.evaluate("saveCar()")
    await pg.wait_for_timeout(300)
    st = await pg.evaluate("() => ({srv: __srv, sel: $('#gcar').value, kept: localStorage.getItem('dyno-car'), msg: $('#acmsg').textContent})")
    g = st["srv"]["garage"]
    car = g.get("Golf R Mk7", {})
    check("garage_keys: saving after a rename elsewhere writes into the renamed car, not a new one",
          st["srv"]["vehicles"] == ["Golf R Mk7", "Old"] and "Golf R" not in g and abs(car.get("dyno", {}).get("curbKg", 0) - 3400 * .45359237) < .01,
          str(st["srv"]))
    check("garage_keys: what the dyno doesn't use is kept", car.get("about") == "mine" and car.get("priv") is False
          and car.get("key") == "k1" and car.get("dyno", {}).get("cdx") == 1, str(car))
    check("garage_keys: the page follows the new name", st["sel"] == "Golf R Mk7" and st["kept"] == "k1" and "Golf R Mk7" in st["msg"], str(st))
    # A car from before keys gets one when it is saved to.
    await pg.select_option("#gcar", "Old")
    await pg.evaluate("pickCar()")
    await pg.fill("#curb", "3000")
    await pg.dispatch_event("#curb", "input")
    await pg.evaluate("saveCar()")
    await pg.wait_for_timeout(300)
    st = await pg.evaluate("() => ({old: __srv.garage.Old, kept: localStorage.getItem('dyno-car')})")
    check("garage_keys: a car with no key gets one when saved", isinstance(st["old"].get("key"), str) and len(st["old"]["key"]) >= 6
          and st["kept"] == st["old"]["key"] and st["old"]["priv"] is True, str(st))
    check("garage_keys: no page errors", not errs, "; ".join(errs))
    await ctx.close()


async def grade_profile(browser):
    """Road grade along a pull. With the logger's barometric altitude the grade is followed point by point (a crest from +2% to -2%,
    whose straight-line average is about 0, must still be in the power), with GPS elevation only it is one straight line per pull,
    a typed grade is used as typed, and the grade line under the log message reports it with its warnings. baroSpeed() finds a
    barometer that moves with speed against GPS elevation, and finds nothing when it does not."""
    rows, T, V = ["Time (sec),Engine Speed (RPM),Vehicle Speed (mph),Accel Pedal Position (%)"], [], []
    for i in range(0, 316):
        t = i * 0.0222
        rpm = 2000 + 800 * t - 30 * t * t
        mph = rpm / 67
        rows.append(f"{t:.3f},{rpm:.0f},{mph:.3f},100")
        T.append(t)
        V.append(mph * 0.44704)
    log = "\n".join(rows)
    lead = 6.0
    # distance along the track (the same trapezoid synth_track uses) at the log's first and last sample
    d0 = lead * V[0]
    d1 = d0 + sum((T[i] - T[i - 1]) * (V[i] + V[i - 1]) / 2 for i in range(1, len(T)))
    L = d1 - d0
    crest_g = lambda d: 0.02 - 0.04 * min(max(d - d0, 0), L) / L          # grade (fraction): +2% at the start, -2% at the end
    def crest(d):                                                          # its altitude, metres
        x = min(max(d - d0, 0), L)
        return 0.02 * x - 0.02 * x * x / L + (d - d0 - x) * crest_g(d)

    async def run(track, typed=None):
        ctx, pg, errs = await open_page(browser, expand=True)
        await pg.evaluate("""() => {for (const [k, v] of Object.entries({cd: 0, crr: 0, wind: 0, loss: 0, curb: 3300, load: 200}))
            document.getElementById(k).value = v}""")
        await pg.set_input_files("#file", {"name": "g.csv", "mimeType": "text/csv", "buffer": log.encode()})
        await pg.wait_for_timeout(500)
        await pg.set_input_files("#gps", {"name": "g.gpx", "mimeType": "application/gpx+xml", "buffer": track.encode()})
        await pg.wait_for_timeout(1200)
        if typed is not None:
            await pg.fill("#grade", str(typed))
            await pg.dispatch_event("#grade", "input")
            await pg.wait_for_timeout(300)
        r = await pg.evaluate("""() => ({pts: pulls[sel].pts.map(q => [q.s, q.hw]), gq: (({src, mean, lo, hi}) => ({src, mean, lo, hi}))(pulls[sel].gq),
            line: ($('#grademsg') || {}).textContent || '', bad: [...document.querySelectorAll('#grademsg .bad')].map(e => e.textContent),
            cond: $('#cond').textContent, m: (+$('#curb').value + +$('#load').value) * LB, G, HP})""")
        await ctx.close()
        return r, errs

    flat, e1 = await run(synth_track(T, V, alt_of=lambda d: 0.0, lead=lead))
    hill, e2 = await run(synth_track(T, V, alt_of=crest, lead=lead))
    m, G, HP = flat["m"], flat["G"], flat["HP"]
    def at(s, arr):
        i = min(range(len(T)), key=lambda j: abs(T[j] - s))
        return arr[i]
    D = [d0]
    for i in range(1, len(T)):
        D.append(D[-1] + (T[i] - T[i - 1]) * (V[i] + V[i - 1]) / 2)
    want = [m * G * math.sin(math.atan(crest_g(at(s, D)))) * at(s, V) / HP for s, _ in flat["pts"]]
    got = [b[1] - a[1] for a, b in zip(flat["pts"], hill["pts"])]
    rms = lambda xs: math.sqrt(sum(x * x for x in xs) / len(xs))
    err = rms([g - w for g, w in zip(got, want)])
    check("grade_profile: a crest's changing grade is in the power point by point (barometer)",
          len(got) == len(want) and err < 0.1 * rms(want), f"rms error {err:.2f} HP of {rms(want):.2f}")
    check("grade_profile: the crest's grade reads about +2% to -2% along the pull",
          hill["gq"]["src"] == "baro" and hill["gq"]["hi"] > 1.4 and hill["gq"]["lo"] < -1.4, str(hill["gq"]))
    check("grade_profile: the grade line and conditions line say barometer and along the pull, and warn that it changes",
          "barometer" in hill["line"] and "along the pull" in hill["cond"] and any("crest" in b for b in hill["bad"]),
          f"{hill['line']!r} | {hill['cond']!r} | {hill['bad']}")
    check("grade_profile: a flat road gives no warning", flat["line"] and not flat["bad"], f"{flat['line']!r} {flat['bad']}")
    # GPS elevation only (no barometer): one straight line, a steady 3% hill, warned as steep
    ele, e3 = await run(synth_track(T, V, grade=0.03, lead=lead))
    want = [m * G * math.sin(math.atan(0.03)) * at(s, V) / HP for s, _ in flat["pts"]]
    got = [b[1] - a[1] for a, b in zip(flat["pts"], ele["pts"])]
    check("grade_profile: with GPS elevation only the pull's straight-line grade is used",
          ele["gq"]["src"] == "gps" and abs(ele["gq"]["mean"] - 3) < 0.05 and rms([g - w for g, w in zip(got, want)]) < 0.02 * rms(want),
          f"{ele['gq']} rms {rms([g - w for g, w in zip(got, want)]):.3f}")
    check("grade_profile: a 3% pull is warned as steep, and the line names GPS elevation",
          "GPS elevation" in ele["line"] and any("steep" in b for b in ele["bad"]), f"{ele['line']!r} {ele['bad']}")
    # a typed grade wins over the GPS file's, and there is no grade line
    typ, e4 = await run(synth_track(T, V, alt_of=crest, lead=lead), typed=1)
    want = [m * G * math.sin(math.atan(0.01)) * at(s, V) / HP for s, _ in flat["pts"]]
    got = [b[1] - a[1] for a, b in zip(flat["pts"], typ["pts"])]
    check("grade_profile: a typed grade is used as typed, with no grade line",
          typ["gq"]["src"] == "typed" and not typ["line"] and rms([g - w for g, w in zip(got, want)]) < 0.02 * rms(want), str(typ["gq"]))
    # baroSpeed: a barometer that reads 0.01 m per (m/s)^2 of speed, against a GPS elevation that wanders, and one that does not
    ctx, pg, errs = await open_page(browser)
    bs = await pg.evaluate("""() => {let z = 7; const rnd = () => (z = (z * 16807) % 2147483647) / 2147483647 - .5;
      const run = k => {let w = 0; GPS = []; for (let i = 0; i < 1800; i++) {const t = i / 10, v = 25 + 15 * Math.sin(t / 9), h = 5 * Math.sin(t / 40);
        w += rnd() * .3; GPS.push({t, lat: 0, lon: 0, v, ele: 1600 + h + w, ra: h + k * v * v + rnd() * .1})} return baroSpeed()};
      return [run(.01), run(0)]}""")
    await ctx.close()
    check("grade_profile: baroSpeed finds a barometer that moves with speed", bs[0] and abs(bs[0]["k"] - .01) < 3 * bs[0]["se"] and abs(bs[0]["k"]) > 3 * bs[0]["se"], str(bs))
    check("grade_profile: and nothing when it does not", bs[1] and abs(bs[1]["k"]) < 3 * bs[1]["se"], str(bs))
    errs = e1 + e2 + e3 + e4 + errs
    check("grade_profile: no page errors", not errs, "; ".join(errs[:3]))


async def tire_fallback(browser):
    """Tire size and gearing are ordinary Car & Conditions fields and only fill RPM per MPH when nothing better did: a GPS-only run gets
    RPM and torque from them (tag tire), a log with RPM measures RPM per MPH from the pull instead (tag log) whatever the tire says,
    and a typed RPM per MPH wins over both."""
    ctx, pg, errs = await open_page(browser, expand=True)
    await pg.route("**/*open-meteo.com/**", lambda rt: rt.abort())
    await pg.set_input_files("#gps", str(GPX))
    await pg.wait_for_timeout(1200)
    before = await pg.evaluate("[$('#s2 .n').textContent, AX.u]")
    for k, x in (("tirew", "245"), ("tirea", "40"), ("wheel", "18"), ("gear", "1.0"), ("final", "3.683")):
        await pg.fill("#" + k, x)
    await pg.wait_for_timeout(2600)
    r = await pg.evaluate("({v: +$('#rpmpm').value, src: srcOf('rpmpm'), tq: $('#s2 .n').textContent, axis: AX.u})")
    exp = 1.0 * 3.683 * 63360 / (60 * math.pi * (18 + 2 * 245 * .4 / 25.4))
    check("tire_fallback: GPS only, the tire and gearing fill RPM per MPH, tagged tire", abs(r["v"] - round(exp, 1)) < 1e-9 and r["src"] == "tire", str(r))
    check("tire_fallback: and the run then has RPM and torque", before[1] == "MPH" and r["axis"] == "RPM" and r["tq"] not in ("–", "N/A"), f"{before} {r}")
    await pg.fill("#final", "")
    await pg.wait_for_timeout(300)
    r2 = await pg.evaluate("[+$('#rpmpm').value, srcOf('rpmpm'), AX.u]")
    check("tire_fallback: incomplete gearing takes the worked-out value away again", r2 == [0, "", "MPH"], str(r2))
    await pg.fill("#final", "3.683")
    await pg.fill("#rpmpm", "70")
    await pg.fill("#gear", "1.2")
    await pg.wait_for_timeout(300)
    r3 = await pg.evaluate("[+$('#rpmpm').value, srcOf('rpmpm')]")
    check("tire_fallback: a typed RPM per MPH is kept when the gearing changes", r3 == [70, "typed"], str(r3))
    tags = await pg.evaluate("['tirew','tirea','wheel','gear','final'].map(srcOf)")
    check("tire_fallback: the tire and gearing fields are tagged typed", tags == ["typed"] * 5, str(tags))
    await ctx.close()
    # a log with RPM: measured from the pull, the tire never used
    txt, t, v = synth_coast(crr=0.0105)
    ctx, pg, e2 = await open_page(browser, expand=True)
    await pg.route("**/*open-meteo.com/**", lambda rt: rt.abort())
    for k, x in (("tirew", "245"), ("tirea", "40"), ("wheel", "18"), ("gear", "1.0"), ("final", "3.683")):
        await pg.fill("#" + k, x)
    await pg.set_input_files("#file", {"name": "rpm.csv", "mimeType": "text/csv", "buffer": txt.encode()})
    await pg.wait_for_timeout(600)
    r4 = await pg.evaluate("[+$('#rpmpm').value, srcOf('rpmpm'), AX.u]")
    check("tire_fallback: a log with RPM measures RPM per MPH from the pull (58.6 generated), not from the tire",
          abs(r4[0] - 58.6) < 0.6 and r4[1] == "log" and r4[2] == "RPM", str(r4))
    errs += e2
    check("tire_fallback: no page errors", not errs, "; ".join(errs))
    await ctx.close()


async def fuel_weight(browser):
    """Curb Weight is with a full tank; the fuel that is missing (Fuel Tank x (1 - Fuel Level)) comes off at 6.1 lb a gallon. The log's
    Fuel Level and Fuel Tank columns fill the fields (tag log) and give the same numbers as typing them; an older Dyno Logger log
    (Curb Weight already less the fuel, no Fuel Tank column) does not take it off twice; a level from the last log does not carry over."""
    txt, t, v = synth_coast(crr=0.0105)
    ctx, pg, errs = await open_page(browser, expand=True)
    await pg.route("**/*open-meteo.com/**", lambda rt: rt.abort())
    vals = lambda: pg.evaluate("Object.fromEntries(['curb','tank','fuel'].map(id => [id, [document.getElementById(id).value, srcOf(id)]]))")
    new = with_cols(txt, [("Fuel Level (%)", lambda r: 50), ("Fuel Tank (gal)", lambda r: 20), ("Curb Weight (lbs)", lambda r: 3300)])
    await pg.set_input_files("#file", {"name": "new.csv", "mimeType": "text/csv", "buffer": new.encode()})
    await pg.wait_for_timeout(2700)
    f, got = await vals(), await nums(pg)
    check("fuel_weight: the log fills Fuel Level and Fuel Tank with a log tag", f["fuel"] == ["50", "log"] and f["tank"] == ["20", "log"] and f["curb"] == ["3300", "log"], str(f))
    m = await pg.evaluate("fuelOff(P())")
    check("fuel_weight: half of a 20 gal tank missing is 61 lb off", abs(m - 61) < 1e-9, str(m))
    plain = with_cols(txt, [("Curb Weight (lbs)", lambda r: 3239)])
    await pg.set_input_files("#file", {"name": "plain.csv", "mimeType": "text/csv", "buffer": plain.encode()})
    await pg.wait_for_timeout(2700)
    same, f2 = await nums(pg), await vals()
    check("fuel_weight: the same as a curb weight with the fuel already off", same == got, f"{got} {same}")
    check("fuel_weight: a level and tank from the last log do not carry over", f2["fuel"] == ["100", ""] and f2["tank"] == ["14.5", ""], str(f2))
    old = with_cols(txt, [("Fuel Level (%)", lambda r: 50), ("Curb Weight (lbs)", lambda r: 3239)])
    await pg.set_input_files("#file", {"name": "old.csv", "mimeType": "text/csv", "buffer": old.encode()})
    await pg.wait_for_timeout(2700)
    f3, o, msg = await vals(), await nums(pg), await pg.inner_text("#msg")
    check("fuel_weight: an older logger log (net curb weight, no tank column) is not taken off twice",
          f3["fuel"] == ["100", ""] and o == got and "missing fuel" in msg, f"{f3} {o} {got}")
    await pg.fill("#fuel", "25")
    await pg.wait_for_timeout(300)
    f4 = await vals()
    check("fuel_weight: Fuel Level can be typed", f4["fuel"] == ["25", "typed"], str(f4))
    await pg.select_option("#ftype", "6.52")
    await pg.wait_for_timeout(300)
    d = await pg.evaluate("[fuelDens(P()), fuelOff(P()), srcOf('ftype'), $('#cond').textContent]")
    check("fuel_weight: Fuel Type E85 weighs 6.52 lb a gallon", d[0] == 6.52 and abs(d[1] - 0.75 * float(await pg.evaluate("$('#tank').value")) * 6.52) < 1e-9 and d[2] == "typed", str(d[:3]))
    await pg.fill("#fgrade", "E50")
    await pg.wait_for_timeout(300)
    d2 = await pg.evaluate("[fuelDens(P()), $('#cond').textContent]")
    check("fuel_weight: an E blend in Fuel This Run wins over the car's type, and the conditions line names it", d2[0] == 6.33 and "fuel E50" in d2[1], str(d2))
    await pg.fill("#fgrade", "93")
    await pg.wait_for_timeout(300)
    d3 = await pg.evaluate("[fuelDens(P()), $('#cond').textContent]")
    check("fuel_weight: an octane is a label only (no change to the weight)", d3[0] == 6.52 and "fuel 93" in d3[1], str(d3))
    await pg.fill("#fgrade", "")
    await pg.select_option("#ftype", "6.1")
    n = iter(range(10 ** 6))
    slosh = with_cols(txt, [("Fuel Level (%)", lambda r: 10 if next(n) % 3 == 0 else 50), ("Fuel Tank (gal)", lambda r: 20), ("Curb Weight (lbs)", lambda r: 3300)])
    await pg.set_input_files("#file", {"name": "slosh.csv", "mimeType": "text/csv", "buffer": slosh.encode()})
    await pg.wait_for_timeout(600)
    f7 = await vals()
    check("fuel_weight: the log's OBD-II level replaces a typed one, as the median (slosh ignored)", f7["fuel"] == ["50", "log"], str(f7))
    # the logger app passes the level typed on its Record screen as car.fuel; the log's own column wins over it
    await pg.evaluate("([c]) => dynoRun({csv: c, csvName: 'app.csv', car: {fuel: 30, tank: 18}})", [plain])
    await pg.wait_for_timeout(600)
    f5 = await vals()
    check("fuel_weight: the app's typed level fills Fuel Level (typed) and its tank (car)", f5["fuel"] == ["30", "typed"] and f5["tank"] == ["18", "car"], str(f5))
    await pg.evaluate("([c]) => dynoRun({csv: c, csvName: 'app2.csv', car: {fuel: 30}})", [new])
    await pg.wait_for_timeout(600)
    f6 = await vals()
    check("fuel_weight: the car's OBD-II level in the log wins over the typed one", f6["fuel"] == ["50", "log"], str(f6))
    check("fuel_weight: no page errors", not errs, "; ".join(errs))
    await ctx.close()


async def dragon_drive_link(browser):
    """Dragon Drive's Open in Virtual Dyno: #d=<deflated JSON of the drive's points and the car> loads like a GPS file,
    with the car's Dragon Drive values in the fields tagged `car`; a damaged link says so."""
    ctx, pg, errs = await open_page(browser, expand=True)
    gpx = pathlib.Path(GPX).read_text()
    n = await pg.evaluate("""async g => {
        const doc = new DOMParser().parseFromString(g, 'application/xml'), pts = [];
        for (const p of doc.getElementsByTagName('trkpt')) {
          const t = p.getElementsByTagName('time')[0], s = p.getElementsByTagName('speed')[0], e = p.getElementsByTagName('ele')[0];
          pts.push([+p.getAttribute('lat'), +p.getAttribute('lon'), Date.parse(t.textContent), s ? +s.textContent : null, e ? +e.textContent : null]) }
        const o = {v: 1, n: 'Evening drive', car: {curbKg: 1600, rpmPerMph: 67}, pts};
        location.hash = 'd=' + b64u.enc(await zip(JSON.stringify(o)));
        return pts.length }""", gpx)
    await pg.wait_for_timeout(2500)
    st = await pg.evaluate("() => ({pulls: pulls.length, gps: gpsName, curb: +$('#curb').value, cs: srcOf('curb'), rp: srcOf('rpmpm'), hash: location.hash})")
    check("dragon_drive_link: the drive loads as a GPS track and finds its pulls", st["pulls"] >= 1 and st["gps"] == "Evening drive.gpx", f"{n} points {st}")
    check("dragon_drive_link: the car's values fill the fields, tagged car", abs(st["curb"] - 3527.4) < 0.2 and st["cs"] == "car" and st["rp"] == "car", str(st))
    check("dragon_drive_link: the link is taken out of the address bar", st["hash"] == "", st["hash"])
    await pg.evaluate("() => { location.hash = 'd=AAAA' }")
    await pg.wait_for_timeout(500)
    bad = await pg.evaluate("() => $('#msg').className")
    check("dragon_drive_link: a damaged link shows an error", "err" in bad, bad)
    check("dragon_drive_link: no page errors", not errs, str(errs))
    await ctx.close()


async def main():
    async with async_playwright() as pw:
        browser = await pw.chromium.launch(args=LAUNCH_ARGS)
        await correction_formulas(browser)
        await gps_only(browser)
        await tile_captions(browser)
        await stepped_speed(browser)
        await boost_tile(browser)
        await coast_fit(browser)
        await field_tags(browser)
        await auto_weather(browser)
        await logger_columns(browser)
        await vehicle_profile(browser)
        await two_way_coasts(browser)
        await app_bridge(browser)
        await app_mode(browser)
        await shared_chart(browser)
        await dragon_drive_link(browser)
        await garage_keys(browser)
        await grade_profile(browser)
        await tire_fallback(browser)
        await fuel_weight(browser)
        await weather_pressure_temp(browser)
        if LOG:
            await with_log(browser)
        else:
            print("SKIP log checks (set DYNO_LOG=/path/to/accessport.csv to run them)")
        await browser.close()
    bad = results.count(False)
    print(f"\n{len(results) - bad}/{len(results)} checks passed")
    sys.exit(1 if bad else 0)


asyncio.run(main())
