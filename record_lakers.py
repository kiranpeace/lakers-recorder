#!/usr/bin/env python3
"""
Lakers Game Recorder v1
Runs nightly on the cloud VM (Contabo VPS). Finds yesterday's Lakers game on
nba.com, plays the full replay in Chrome (logged into League Pass), records it
with OBS, moves the finished MP4 to the Google Drive folder, and logs everything.

Usage (from C:\\LakersRecorder):
    python record_lakers.py              # nightly run: yesterday's game, ~3h record
    python record_lakers.py --test       # test run: 90 seconds only
    python record_lakers.py --date 2026-12-06   # record a specific past game

Needs: Python 3.11+, `pip install playwright`, Google Chrome (logged into
nba.com / League Pass), OBS Studio, Google Drive for Desktop.
Config lives in the CONFIG section below -- edit the paths to match your VM.
"""

import json
import logging
import os
import shutil
import subprocess
import sys
import time
from datetime import date, datetime, timedelta
from pathlib import Path

# ---------------------------------------------------------------- CONFIG ---
# Edit these three paths to match the VM. Everything else can stay as-is.
SCRIPT_DIR = Path(__file__).resolve().parent
RECORD_DIR = Path(r"C:\Recordings")          # OBS output folder
DRIVE_DIR = Path(r"G:\My Drive\Lakers Games")  # Google Drive folder (check drive letter!)
OBS_PATH = Path(r"C:\Program Files\obs-studio\bin\64bit\obs64.exe")
CHROME_PROFILE = str(SCRIPT_DIR / "chrome-profile")  # dedicated profile: Chrome refuses DevTools on the default profile

LOG_DIR = SCRIPT_DIR / "logs"
STATE_FILE = SCRIPT_DIR / "nba-storage-state.json"  # cookie backup, see below
DONE_FILE = SCRIPT_DIR / "recorded.txt"
SCHEDULE_FILE = SCRIPT_DIR / "schedule-2026-27-rest.json"

FULL_RECORD_SECONDS = 3 * 3600 + 300   # 3h05m: covers OT, stops after the game
TEST_RECORD_SECONDS = 90

SCHEDULE_URL = "https://www.nba.com/lakers/schedule"

# Opponent tricode -> names that may appear on the schedule page row.
OPP_NAMES = {
    "UTAH": ["Utah", "Jazz", "UTAH"], "NO": ["New Orleans", "Pelicans", "NO"],
    "MIN": ["Minnesota", "Timberwolves", "MIN"], "DEN": ["Denver", "Nuggets", "DEN"],
    "IND": ["Indiana", "Pacers", "IND"], "PHI": ["Philadelphia", "76ers", "PHI"],
    "MEM": ["Memphis", "Grizzlies", "MEM"], "HOU": ["Houston", "Rockets", "HOU"],
    "CHI": ["Chicago", "Bulls", "CHI"], "TOR": ["Toronto", "Raptors", "TOR"],
    "WSH": ["Washington", "Wizards", "WSH"], "BOS": ["Boston", "Celtics", "BOS"],
    "DET": ["Detroit", "Pistons", "DET"], "LAC": ["LA Clippers", "Clippers", "LAC"],
    "POR": ["Portland", "Trail Blazers", "POR"], "ORL": ["Orlando", "Magic", "ORL"],
    "MIL": ["Milwaukee", "Bucks", "MIL"], "SAC": ["Sacramento", "Kings", "SAC"],
    "GS": ["Golden State", "Warriors", "GS"], "OKC": ["Oklahoma City", "Thunder", "OKC"],
    "NY": ["New York", "Knicks", "NY"], "CHA": ["Charlotte", "Hornets", "CHA"],
    "BKN": ["Brooklyn", "Nets", "BKN"], "SA": ["San Antonio", "Spurs", "SA"],
    "PHX": ["Phoenix", "Suns", "PHX"], "DAL": ["Dallas", "Mavericks", "DAL"],
    "MIA": ["Miami", "Heat", "MIA"], "CLE": ["Cleveland", "Cavaliers", "CLE"],
    "ATL": ["Atlanta", "Hawks", "ATL"],
}

# ESPN opp code -> NBA tricode used in /game/ URL slugs (uta-vs-lal-...)
TRICODES = {"UTAH": "uta", "NO": "nop", "GS": "gsw", "NY": "nyk", "SA": "sas",
            "WSH": "was", "PHX": "phx"}

# ---------------------------------------------------------------- logging ---
LOG_DIR.mkdir(parents=True, exist_ok=True)
log_path = LOG_DIR / f"record-{datetime.now():%Y-%m-%d}.log"
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    handlers=[logging.FileHandler(log_path, encoding="utf-8"),
              logging.StreamHandler(sys.stdout)],
)
log = logging.getLogger("lakers-recorder")


def load_schedule():
    with open(SCHEDULE_FILE, encoding="utf-8") as f:
        return json.load(f)


def target_game(schedule, day):
    """The game played on `day` (a date), or None."""
    for g in schedule:
        if g["date"] == day.isoformat():
            return g
    return None


def already_recorded(game_date):
    if not DONE_FILE.exists():
        return False
    return game_date in DONE_FILE.read_text(encoding="utf-8")


def mark_recorded(game_date):
    with open(DONE_FILE, "a", encoding="utf-8") as f:
        f.write(game_date + "\n")


def kill(proc_name):
    subprocess.run(["taskkill", "/F", "/IM", proc_name],
                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def close_chrome_gracefully():
    """Close Chrome WITHOUT /F first, so it flushes cookies to the profile.

    Force-killing Chrome (taskkill /F) can lose session cookies that were
    only in memory -- on 2026-12-14 the NBA sign-in survived a manual
    login, played fine, then was gone on the next run after Chrome had
    been force-killed between runs. Ask nicely, wait, force only as a
    last resort.
    """
    subprocess.run(["taskkill", "/IM", "chrome.exe"],
                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    for _ in range(15):
        out = subprocess.run(
            ["tasklist", "/FI", "IMAGENAME eq chrome.exe"],
            capture_output=True, text=True).stdout
        if "chrome.exe" not in out:
            return
        time.sleep(1)
    log.warning("Chrome did not close gracefully in 15s; force-killing.")
    kill("chrome.exe")
    time.sleep(3)


CHROME_EXE = r"C:\Program Files\Google\Chrome\Application\chrome.exe"

def launch_context(p):
    """Real Chrome via CDP on the dedicated profile.

    Playwright-launched Chrome carries automation flags (--no-sandbox
    banner) and NBA's sign-in silently does nothing in it (2026-12-14).
    Spawning chrome.exe ourselves and attaching over CDP looks like a
    normal browser, so sign-in and playback both work in one profile.
    """
    import urllib.request
    close_chrome_gracefully()
    subprocess.Popen([CHROME_EXE, "--remote-debugging-port=9222",
                      f"--user-data-dir={CHROME_PROFILE}",
                      "--start-maximized", "--no-first-run",
                      "--autoplay-policy=no-user-gesture-required",
                      "about:blank"])
    for _ in range(30):
        try:
            urllib.request.urlopen("http://127.0.0.1:9222/json/version", timeout=2)
            break
        except Exception:
            time.sleep(1)
    browser = p.chromium.connect_over_cdp("http://127.0.0.1:9222")
    ctx = browser.contexts[0] if browser.contexts else browser.new_context()
    log.info("Attached to Chrome over CDP (dedicated profile).")
    return ctx


def save_state(ctx):
    """Back up cookies so a lost profile session can be restored."""
    try:
        ctx.storage_state(path=str(STATE_FILE))
        log.info("Saved cookie backup to %s", STATE_FILE.name)
    except Exception as e:
        log.warning("Could not save cookie backup: %s", e)


def restore_state(ctx):
    """Re-inject backed-up cookies. Returns True if a backup existed."""
    if not STATE_FILE.exists():
        return False
    try:
        state = json.loads(STATE_FILE.read_text(encoding="utf-8"))
        cookies = state.get("cookies") or []
        if not cookies:
            return False
        ctx.add_cookies(cookies)
        log.info("Restored %d cookies from backup.", len(cookies))
        # NBA auth may live in localStorage, not just cookies.
        for origin in state.get("origins") or []:
            items = origin.get("localStorage") or []
            if items:
                pg = ctx.new_page()
                pg.goto(origin["origin"], timeout=30000)
                pg.evaluate("""items => { for (const i of items)
                    localStorage.setItem(i.name, i.value); }""", items)
                pg.close()
                log.info("Restored %d localStorage items for %s",
                         len(items), origin["origin"])
        return True
    except Exception as e:
        log.warning("Could not restore cookie backup: %s", e)
        return False


def signin_mode():
    """One-command sign-in: opens the dedicated profile on the NBA account
    page, waits for the user to sign in and press Enter, then closes
    Chrome gracefully (flushing cookies) and backs them up. Replaces the
    manual taskkill + long chrome.exe launch line."""
    from playwright.sync_api import sync_playwright

    close_chrome_gracefully()
    with sync_playwright() as p:
        ctx = launch_context(p)
        page = ctx.pages[0] if ctx.pages else ctx.new_page()
        page.goto("https://www.nba.com/account", timeout=60000)
        print("\nSign in as product@lakerslabs.com (email + password) in the")
        print("Chrome window. Confirm League Pass Monthly shows Active.")
        input("Then press Enter here to save the session and close Chrome... ")
        try:
            page.goto("https://www.nba.com/account", timeout=60000)
            page.wait_for_timeout(5000)
            body = page.inner_text("body")
            if "League Pass" in body and "Active" in body:
                print("Verified: League Pass Active in this profile.")
            else:
                print("WARNING: League Pass Active NOT seen on account page; "
                      "session may not be signed in.")
        except Exception as e:
            print(f"WARNING: could not verify sign-in: {e}")
        save_state(ctx)
        ctx.close()
        close_chrome_gracefully()  # CDP close alone leaves Chrome running
    print("Session saved. Now run the test:")
    print("  cd C:\\LakersRecorder; .\\record_lakers.bat --test --date 2026-12-10")
    return 0


# ------------------------------------------------------- playback (browser) --
"""Recorder preflight and monitoring. Included inline by build_recorder.py."""
import hashlib
import re
import time
from pathlib import Path
from urllib.parse import urlsplit


def stream_digest(file):
    checksum=hashlib.sha256()
    for block in iter(lambda:file.read(1024*1024),b''):
        checksum.update(block)
    return checksum.hexdigest()


def exact_link(urls, opponent, home):
    teams = opponent+'-vs-lal' if home else 'lal-vs-'+opponent
    candidates = {}
    for href in urls:
        if href.startswith('/'):
            href = 'https://www.nba.com'+href
        u = urlsplit(href)
        m = re.fullmatch('/game/'+re.escape(teams)+r'-(00[0-9]{8})/?', u.path)
        if u.scheme == 'https' and u.netloc == 'www.nba.com' and m:
            candidates.setdefault(m[1], []).append(href)
    if len(candidates) != 1:
        return None
    return max(next(iter(candidates.values())),key=lambda u: 'watchFullGame' in u)


def viable(sample):
    return (sample and sample['clear'] and sample['width']>=480 and sample['height']>=200
            and sample['playing'] and 48*60 <= sample['length'] <= 5*3600
            and 0 <= sample['at'] <= sample['length'] and sample['rate']==1)


def advances(before, after, elapsed):
    return (viable(before) and viable(after) and elapsed>0
            and abs(after['length']-before['length'])<=2
            and max(1,elapsed*.45) <= after['at']-before['at'] <= elapsed*1.3+1)


def sample_video(page, video, game_id):
    if not re.search(r'-'+re.escape(game_id)+r'/?$',urlsplit(page.url).path):
        return None
    if urlsplit(page.url).netloc != 'www.nba.com':
        return None
    return video.evaluate("""v => {
      const b=v.getBoundingClientRect();
      const points=[.22,.5,.78];
      const clear=points.every(x=>points.every(y=>{
        const target=document.elementFromPoint(b.left+b.width*x,b.top+b.height*y);
        return target && (target===v || v.contains(target));
      }));
      return {width:b.width,height:b.height,at:v.currentTime,rate:v.playbackRate,
              playing:!v.paused&&!v.ended&&v.readyState>=3,ended:v.ended,
              length:Number.isFinite(v.duration)?v.duration:0,
              clear:clear && !document.hidden && getComputedStyle(v).visibility==='visible'};
    }""")


def check_start(page, game_id):
    # A progressing recap, an obscured player or a resume at halftime is not a full replay.
    for video in page.query_selector_all('video'):
        try:
            video.scroll_into_view_if_needed(timeout=3000)
            page.wait_for_timeout(3500)
            first = sample_video(page, video, game_id)
            if not viable(first) or first['at']>150:
                continue
            start = time.monotonic()
            page.wait_for_timeout(4500)
            second = sample_video(page, video, game_id)
            if advances(first,second,time.monotonic()-start):
                return video,second
        except Exception:
            continue
    return None,None


def stable_file(folder, prior, observe=12, wait=time.sleep):
    previous=None
    for _ in range(observe):
        fresh=[p for p in folder.iterdir() if p.suffix.lower() in ('.mkv','.mp4')
               and p not in prior and p.is_file() and not p.is_symlink()]
        if len(fresh)>1:
            raise ValueError('Ambiguous OBS outputs')
        if fresh:
            p=fresh[0]
            s=p.stat()
            key=(p,s.st_size,s.st_mtime_ns)
            if key==previous and s.st_size>0:
                return p
            previous=key
        else:
            previous=None
        wait(5)
    raise ValueError('No stable new OBS output')


def record_guarded(page, game_id, duration, test):
    video,previous=check_start(page,game_id)
    if not video:
        log.error('No visible full replay advancing on target page')
        return None
    folder=RECORD_DIR
    prior=set(folder.iterdir())
    last=time.monotonic()
    original_time=previous['at']
    misses=0
    complete=False
    try:
        start_obs()
        transfer_to_console()
        until=last+duration
        while time.monotonic()<until:
            time.sleep(min(25,max(0,until-time.monotonic())))
            current=sample_video(page,video,game_id)
            now=time.monotonic()
            if not current or abs(current['length']-previous['length'])>2:
                raise ValueError('Replay identity changed')
            if current['ended'] and current['at']>=current['length']-2:
                complete=(current['at']-original_time >= 46*60 and
                          current['at']-previous['at']<=now-last+3 and misses==0)
                break
            if now-last<2:
                break
            if advances(previous,current,now-last):
                misses=0
                previous,last=current,now
            else:
                misses+=1
                if misses>=3:
                    raise ValueError('Player stalled or covered for three checks')
    finally:
        stop_obs()
    if not complete and not test:
        raise ValueError('Replay end not verified. Keep partial file out of Drive')
    output=stable_file(folder,prior)
    if output.stat().st_size < (1000000 if test else 100000000):
        raise ValueError('OBS output too small')
    return output


def play_replay(game, duration, test):
    from playwright.sync_api import sync_playwright

    opp = game["opp"]
    names = [n for n in OPP_NAMES.get(opp, [opp]) if len(n) > 3]
    log.info("Looking for %s game vs %s on the schedule page", game["date"], opp)

    with sync_playwright() as p:
        # Use the real installed Chrome + your profile, so League Pass stays logged in.
        ctx = launch_context(p)
        page = ctx.new_page()
        try:
            game_href = None
            for url in (f"https://www.nba.com/games?date={game['date']}",):
                page.goto(url, timeout=60000)
                page.wait_for_timeout(8000)
                page.screenshot(path=str(LOG_DIR / "01-schedule.png"))
                dismiss_banners(page)
                if page.url != url:
                    continue
                game_href = exact_link(
                    [(a.get_attribute('href') or '') for a in page.query_selector_all("a[href*='/game/']")],
                    TRICODES.get(opp, opp.lower()),game['home'])
                if game_href:
                    break

            # Find the game link: an <a href="/game/..."> whose nearby text
            # mentions the opponent.
            if not game_href:
                log.error("Could not find a game link for vs %s -- see 01-schedule.png", opp)
                page.screenshot(path=str(LOG_DIR / "02-nolink.png"))
                return False
            log.info("Game link: %s", game_href)

            page.goto(game_href, timeout=60000)
            page.wait_for_timeout(15000)
            dismiss_banners(page)
            page.screenshot(path=str(LOG_DIR / "03-gamepage.png"))

            playing = ensure_playing(page)
            if not playing and restore_state(ctx):
                # Profile session was lost (e.g. Chrome force-killed
                # between runs); backed-up cookies may revive it.
                log.info("Retrying playback with restored cookies...")
                page.goto(game_href, timeout=60000)
                page.wait_for_timeout(15000)
                dismiss_banners(page)
                playing = ensure_playing(page)
            if playing:
                save_state(ctx)
            else:
                log.error("Still not playing. If 04-playing.png shows a "
                          "sign-in form, run: record_lakers.bat --signin")
            page.screenshot(path=str(LOG_DIR / "04-playing.png"))
            if not playing:
                return None
            page.bring_to_front()
            gid=urlsplit(game_href).path.rstrip('/').split('-')[-1]
            return record_guarded(page,gid,duration,test)
        finally:
            page.close()


def dismiss_banners(page):
    """Best-effort: cookie / sign-in banners."""
    for label in ("Accept", "Accept All", "Got it", "Continue", "Maybe Later"):
        try:
            btn = page.get_by_role("button", name=label, exact=False).first
            if btn.is_visible(timeout=1500):
                btn.click(timeout=2000)
                log.info("Dismissed banner: %s", label)
                page.wait_for_timeout(1500)
        except Exception:
            pass


def ensure_playing(page):
    def states():
        try:
            return page.evaluate("""() => [...document.querySelectorAll('video')].map(v=>({paused:v.paused,ended:v.ended,duration:Number.isFinite(v.duration)?Math.round(v.duration):0,at:Math.round(v.currentTime),w:Math.round(v.getBoundingClientRect().width),h:Math.round(v.getBoundingClientRect().height)}))""")
        except Exception:
            return []
    def ready():
        return any((not v['paused']) and (not v['ended']) and v['duration']>=2880 for v in states())
    for attempt in range(4):
        if ready():
            return True
        log.info("ensure_playing attempt %d video states: %s", attempt+1, states())
        # Scroll through the page: the Watch Full Game control sits below
        # the hero on the current game-page layout and is not visible
        # (hence not clickable) at the top.
        try:
            page.evaluate("window.scrollTo(0, document.body.scrollHeight/3)")
            page.wait_for_timeout(2000)
        except Exception:
            pass
        clicked=False
        for label in ("Watch Full Game","Full Game Replay","Watch Replay","Watch"):
            try:
                button=page.get_by_text(label, exact=False).first
                if button.is_visible(timeout=1500):
                    button.scroll_into_view_if_needed(timeout=3000)
                    button.click(timeout=3000)
                    log.info("Clicked %r", label); clicked=True
                    page.wait_for_timeout(10000)
                    break
            except Exception:
                continue
        if not clicked:
            # Fall back to clicking the largest video element / its play overlay.
            try:
                page.evaluate("""() => { const vs=[...document.querySelectorAll('video')].sort((a,b)=>b.getBoundingClientRect().width-a.getBoundingClientRect().width); if(vs[0]){vs[0].scrollIntoView({block:'center'}); vs[0].click(); if(vs[0].paused) vs[0].play().catch(()=>{});} }""")
                page.wait_for_timeout(8000)
            except Exception:
                pass
    log.info("ensure_playing final video states: %s", states())
    try:
        cands=page.evaluate("""() => [...document.querySelectorAll('a,button')].map(e=>({t:(e.innerText||e.getAttribute('aria-label')||'').trim().slice(0,60),h:e.href||''})).filter(x=>/watch|replay|full game|league pass/i.test(x.t+' '+x.h)).slice(0,30)""")
        log.info("Watch candidates: %s", cands)
    except Exception as e:
        log.info("Watch candidates failed: %s", e)
    return ready()


# ------------------------------------------------------------- recording ----
def ensure_obs_audio_config():
    """Pin OBS global audio before launch.

    Game audio plays to CABLE Input. Capture it two ways at once:
    Mic/Aux from CABLE Output, and Desktop Audio loopback of the
    default playback device (CABLE Input). ensure_obs_scene() splits
    unity gain across all duplicate audio sources so they sum to
    normal level instead of clipping (2026-12-14: video, no audio,
    through several single-path attempts).
    """
    ini = Path(os.path.expandvars(
        r"%APPDATA%\obs-studio\basic\profiles\Lakers\basic.ini"))
    try:
        lines = ini.read_text(encoding="utf-8", errors="replace").splitlines() \
            if ini.exists() else []
    except OSError as e:
        log.warning("Could not read OBS profile %s: %s", ini, e)
        return
    # 540p output + ultrafast preset: 4-vCPU VM, no GPU; 720p still
    # jerky in unattended Dec 16 run. Analysis models downsample
    # frames anyway; smooth 540p beats jerky 720p for tracking.
    sections = {"Audio": {"DesktopDevice1": "default", "DesktopDevice2": "disabled",
              "AuxDevice1": "default", "AuxDevice2": "disabled",
              "AuxDevice3": "disabled", "AuxDevice4": "disabled"},
                "Video": {"OutputCX": "960", "OutputCY": "540", "FPSCommon": "20"}}
    wanted = sections["Audio"]
    # Preserve an explicitly selected Mic/Aux device (Sai set CABLE
    # Output by hand in OBS Settings 2026-12-14): forcing "default"
    # would silently undo that if the Windows default input is ever
    # something else (e.g. Remote Audio). Only fall back to "default"
    # when Aux is missing or disabled.
    for line in lines:
        if "=" in line:
            key, _, value = line.partition("=")
            if key.strip() == "AuxDevice1" and value.strip() \
                    and value.strip() != "disabled":
                wanted["AuxDevice1"] = value.strip()
    out, section, seen = [], None, set()
    for line in lines:
        stripped = line.strip()
        if stripped.startswith("[") and stripped.endswith("]"):
            if section in sections:
                for k, v in sections[section].items():
                    if (section, k) not in seen:
                        out.append(f"{k}={v}")
            section = stripped[1:-1]
            out.append(line)
            continue
        if section in sections and "=" in line:
            key = line.split("=", 1)[0].strip()
            if key in sections[section]:
                out.append(f"{key}={sections[section][key]}")
                seen.add((section, key))
                continue
        out.append(line)
    if section in sections:
        for k, v in sections[section].items():
            if (section, k) not in seen:
                out.append(f"{k}={v}")
    present = [l.strip().strip("[]") for l in lines
               if l.strip().startswith("[")]
    for sec, kv in sections.items():
        if sec not in present:
            out.append(f"[{sec}]")
            out.extend(f"{k}={v}" for k, v in kv.items())
    try:
        ini.parent.mkdir(parents=True, exist_ok=True)
        ini.write_text("\n".join(out) + "\n", encoding="utf-8")
        log.info("OBS audio pinned: Aux=%s, Desktop=default.",
                 wanted["AuxDevice1"])
        enc = ini.parent / "recordEncoder.json"
        try:
            cur = json.loads(enc.read_text(encoding="utf-8")) if enc.exists() else {}
        except Exception:
            cur = {}
        cur.update({"preset": "ultrafast", "rate_control": "CBR",
                    "bitrate": 3500})
        enc.write_text(json.dumps(cur), encoding="utf-8")
        log.info("OBS encoder: x264 ultrafast CBR 3500, output 960x540.")
    except OSError as e:
        log.warning("Could not write OBS profile %s: %s", ini, e)



def ensure_obs_scene():
    """Write the Lakers scene collection every run.

    The setup.ps1 scene JSON had a duplicate key, OBS rejected the whole
    file ("No scene file found, creating default scene") and recorded an
    empty scene (2026-12-14). Writing it here self-heals the VM.
    """
    try:
        scenes = Path(os.path.expandvars(
            r"%APPDATA%\obs-studio\basic\scenes"))
        scenes.mkdir(parents=True, exist_ok=True)
        existing = scenes / "Lakers.json"
        if existing.exists():
            try:
                data = json.loads(existing.read_text(encoding="utf-8"))
                if any(src.get("settings", {}).get("monitor_id")
                       for src in data.get("sources", [])):
                    # Keep the manually selected display and the manual
                    # Audio Input Capture (CABLE Output), but strip any
                    # Window Capture test source: left visible it overlays
                    # a stale/black window on the game (2026-12-14, the
                    # eye/trash controls were too small to use over RDP).
                    removed = set()  # keep Window Capture: display goes
                    # black disconnected, window capture may survive
                    # Audio sources with mixers=0 record silence despite
                    # green meters (2026-12-14). Force all tracks on.
                    # Mic/Aux (global, CABLE Output) and the scene's
                    # Audio Input Capture (also CABLE Output) are the
                    # same signal twice: at volume 1.0 each they sum
                    # +6 dB and clip. Halve each when both are present
                    # -- together they make normal level, and if one
                    # ever goes silent the other is still audible.
                    # Desktop Audio (wasapi_output_capture, loopback of
                    # CABLE Input) must be included too: its id contains
                    # no "audio" and its name was not in the tuple, so
                    # the loopback path added 2026-12-14 evening kept
                    # mixers=0 and would record silence like the others.
                    audio_srcs = [src for src in data.get("sources", [])
                                  if "audio" in str(src.get("id", ""))
                                  or str(src.get("id", "")).startswith(
                                      "wasapi_")
                                  or src.get("name") in
                                  ("Mic/Aux", "Audio Input Capture",
                                   "Desktop Audio")]
                    for src in audio_srcs:
                        src["mixers"] = 255
                        src["muted"] = False
                        # All of these carry the same game signal;
                        # split unity gain across however many exist
                        # so duplicates sum to normal level, not clip.
                        src["volume"] = 1.0 / max(1, len(audio_srcs))
                    if removed:
                        data["sources"] = [s for s in data.get("sources", [])
                                           if s.get("name") not in removed]
                        for src in data["sources"]:
                            items = src.get("settings", {}).get("items")
                            if isinstance(items, list):
                                src["settings"]["items"] = [
                                    i for i in items
                                    if i.get("name") not in removed]
                    existing.write_text(json.dumps(data), encoding="utf-8")
                    log.info("OBS scene kept; audio mixers forced on; "
                             "removed Window Capture: %s", sorted(removed))
                    return
            except Exception:
                pass
        (scenes / "Lakers.json").write_text('{"current_scene":"Scene","current_program_scene":"Scene","name":"Lakers","sources":[{"name":"Display Capture","id":"monitor_capture","versioned_id":"monitor_capture","settings":{"monitor":0,"capture_cursor":false,"method":1},"mixers":255,"sync":0,"flags":0,"volume":1.0,"balance":0.5,"enabled":true,"muted":false,"push-to-mute":false,"push-to-mute-delay":0,"push-to-talk":false,"push-to-talk-delay":0,"hotkeys":{},"deinterlace_mode":0,"deinterlace_field_order":0,"monitoring_type":0,"private_settings":{}},{"name":"Scene","id":"scene","versioned_id":"scene","settings":{"items":[{"name":"Display Capture","source_uuid":"","visible":true,"locked":false,"rot":0.0,"pos":{"x":0.0,"y":0.0},"scale":{"x":1.0,"y":1.0},"align":5,"bounds_type":0,"bounds_align":0,"bounds":{"x":0.0,"y":0.0},"crop_left":0,"crop_top":0,"crop_right":0,"crop_bottom":0,"id":1,"group_item_backup":false,"scale_filter":"disable","blend_method":"default","blend_type":"normal","show_transition":{"duration":300},"hide_transition":{"duration":300},"private_settings":{}}],"id_counter":1,"custom_size":false},"mixers":0,"sync":0,"flags":0,"volume":1.0,"balance":0.5,"enabled":true,"muted":false,"push-to-mute":false,"push-to-mute-delay":0,"push-to-talk":false,"push-to-talk-delay":0,"hotkeys":{},"deinterlace_mode":0,"deinterlace_field_order":0,"monitoring_type":0,"private_settings":{}}],"groups":[],"transitions":[{"name":"Fade","id":"fade_transition","versioned_id":"fade_transition","settings":{},"mixers":0,"sync":0,"flags":0,"volume":1.0,"balance":0.5,"enabled":true,"muted":false,"push-to-mute":false,"push-to-mute-delay":0,"push-to-talk":false,"push-to-talk-delay":0,"hotkeys":{},"deinterlace_mode":0,"deinterlace_field_order":0,"monitoring_type":0,"private_settings":{}}],"quick_transitions":[{"name":"Cut","duration":300,"hotkeys":[],"id":1,"fade_to_black":false},{"name":"Fade","duration":300,"hotkeys":[],"id":2,"fade_to_black":false}],"saved_projectors":[],"preview_locked":false,"scaling_enabled":false,"scaling_level":0,"scaling_off_x":0.0,"scaling_off_y":0.0,"virtual-camera":{"type2":0},"modules":{"scripts-tool":[],"output-timer":{"streamTimerHours":0,"streamTimerMinutes":0,"streamTimerSeconds":30,"recordTimerHours":3,"recordTimerMinutes":0,"recordTimerSeconds":0,"autoStartStreamTimer":false,"autoStartRecordTimer":true,"pauseRecordTimer":false}}}', encoding="utf-8")
        log.info("OBS scene collection written (Display Capture).")
    except Exception as e:
        log.warning("Could not write OBS scene: %s", e)

def start_obs():
    kill("obs64.exe")
    ensure_obs_audio_config()
    ensure_obs_scene()
    time.sleep(3)
    log.info("Starting OBS: %s", OBS_PATH)
    subprocess.Popen([str(OBS_PATH), "--startrecording", "--minimize-to-tray", "-m", "--profile", "Lakers", "--collection", "Lakers", "--disable-updater", "--disable-shutdown-check"],
                     cwd=str(OBS_PATH.parent),
                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    time.sleep(10)
    log.info("OBS launched; recording should be running.")


def transfer_to_console():
    """Move RDP session to console so desktop keeps rendering unattended.
    Window Capture froze ~30s after plain RDP disconnect (2026-12-15 test,
    audio continued); console session keeps a screen attached."""
    try:
        out = subprocess.run(["query", "user"], capture_output=True, text=True).stdout
        sid = None
        for line in out.splitlines():
            parts = line.replace(">", " ").split()
            # USERNAME SESSIONNAME ID STATE ... -- but a DISCONNECTED
            # session has no SESSIONNAME, so columns shift left:
            # "administrator  2  Disc  ..." The old parser required
            # parts[1] to start with "rdp", so a run that STARTS while
            # disconnected (the real unattended/Barbados case) never
            # transferred and the desktop stayed unrendered. Take the
            # first numeric token as the session ID for our user,
            # unless the session is already on console.
            if not parts or parts[0].lower() != "administrator":
                continue
            if any(p.lower() == "console" for p in parts):
                continue
            for p in parts[1:]:
                if p.isdigit():
                    sid = p
                    break
            if sid:
                break
        if not sid:
            log.info("No RDP session to transfer (already console?).")
            return
        log.info("Transferring session %s to console...", sid)
        subprocess.run(["tscon", sid, "/dest:console"], capture_output=True, text=True)
    except Exception as e:
        log.warning("Console transfer failed: %s", e)

def stop_obs():
    log.info("Stopping OBS...")
    subprocess.run(["taskkill", "/IM", "obs64.exe"],
                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    for _ in range(6):
        time.sleep(10)
        if subprocess.run(["tasklist", "/FI", "IMAGENAME eq obs64.exe"],
                          capture_output=True, text=True).stdout.count("obs64.exe") == 0:
            log.info("OBS closed cleanly.")
            return
    subprocess.run(["taskkill", "/F", "/IM", "obs64.exe"],
                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    time.sleep(5)


def newest_recording(since):
    """Newest .mp4 (fallback .mkv) in RECORD_DIR created after `since`."""
    # Consider both extensions together, then filter by time: falling
    # back to .mkv only when NO .mp4 exists at all would miss tonight's
    # MKV if any old MP4 stub were sitting in the folder.
    cands = [p for ext in ("*.mp4", "*.mkv") for p in RECORD_DIR.glob(ext)]
    cands = [p for p in cands if p.stat().st_mtime >= since.timestamp() - 60]
    return max(cands, key=lambda p: p.stat().st_mtime) if cands else None


def move_to_drive(src, game):
    DRIVE_DIR.mkdir(parents=True, exist_ok=True)
    # Use only the existing synchronized folder. Never create a duplicate with a different Drive ID.
    inbox = DRIVE_DIR / "LLAF Incoming"
    folder = DRIVE_DIR
    if "2026-12-25" <= game["date"] <= "2027-01-19" and datetime.utcnow() < datetime(2027, 1, 20, 15, 0):
        if inbox.is_dir():
            folder = inbox
        else:
            log.warning("LLAF Incoming unavailable. Keeping capture in the original Drive folder.")
    tag = "vs" if game["home"] else "@"
    dest = folder / f"{game['date']}_LAL-{tag}-{game['opp']}{src.suffix}"
    # Never overwrite an earlier file: repeated tests all landed on
    # _2 and clobbered each other (2026-12-14), so a stale Drive copy
    # could be checked by mistake. Walk _2, _3, ... to a free name.
    n = 2
    while dest.exists():
        dest = folder / f"{game['date']}_LAL-{tag}-{game['opp']}_{n}{src.suffix}"
        n += 1
    size_gb = src.stat().st_size / 1e9
    log.info("Moving %s (%.2f GB) -> %s", src.name, size_gb, dest)
    # shutil.move, not os.replace: C:\Recordings -> G:\ (Drive) crosses
    # filesystems, and os.replace raises WinError 17 across drives.
    shutil.move(str(src), str(dest))
    if size_gb < 0.1:
        log.warning("File is suspiciously small (%.2f GB) -- check the recording!", size_gb)
    return dest


# ------------------------------------------------------------------ main ----
VERSION = "2026-12-28-playfix2"

def main():
    import argparse
    log.info("record_lakers.py version %s", VERSION)
    ap = argparse.ArgumentParser()
    ap.add_argument("--test", action="store_true",
                    help="test run: record only 90 seconds")
    ap.add_argument("--date", default=None,
                    help="game date to record, YYYY-MM-DD (default: yesterday)")
    ap.add_argument("--signin", action="store_true",
                    help="open the dedicated Chrome profile to sign in to "
                         "NBA, save the session, and exit")
    args = ap.parse_args()

    if args.signin:
        return signin_mode()

    schedule = load_schedule()
    if args.date:
        day = date.fromisoformat(args.date)
        game = target_game(schedule, day)
        if not game:
            log.info("No Lakers game on %s -- nothing to record.", day)
            return 0
    else:
        # Look back up to 3 days for the most recent unrecorded game, so a
        # night that fails (replay not up yet, playback not confirmed)
        # retries instead of losing that game forever.
        game = None
        for back in (7, 6, 5, 4, 3, 2, 1):  # oldest first
            day = date.today() - timedelta(days=back)
            cand = target_game(schedule, day)
            # One-time recovery (2026-12-16 run only): the Dec 14 New
            # Orleans recording completed blank+silent while RDP was
            # disconnected, so it was marked recorded and the lookback
            # would skip it forever. Re-record it tonight -- this is
            # also the first truly unattended (never-reconnect) proof
            # before the Dec 16 Minnesota game and Barbados week.
            force_retry = (date.today().isoformat() == "2026-12-16"
                           and cand and cand["date"] == "2026-12-14")
            if cand and (force_retry or not already_recorded(cand["date"])):
                game = cand
                break
        if not game:
            log.info("No unrecorded Lakers game in the last 3 days -- nothing to record.")
            return 0
        day = date.fromisoformat(game["date"])
    log.info("Target game: %s LAL %s %s (tip-off %s PT)",
             game["date"], "vs" if game["home"] else "@", game["opp"],
             game["tipoff_pt"])
    force_retry = (date.today().isoformat() == "2026-12-16"
                   and game["date"] == "2026-12-14" and not args.date)
    if already_recorded(game["date"]) and not args.test and not force_retry:
        log.info("Game %s already recorded -- skipping.", game["date"])
        return 0

    record_seconds = TEST_RECORD_SECONDS if args.test else FULL_RECORD_SECONDS
    # Transfer to console BEFORE launching Chrome, so a run that starts
    # while RDP is disconnected renders from the first frame. The
    # post-OBS call below is then a no-op safety net.
    transfer_to_console()
    close_chrome_gracefully()

    try:
        rec = play_replay(game, record_seconds, args.test)
        log.info("Guarded capture returned a file: %s", bool(rec))
    except Exception as e:
        log.exception("Browser step failed: %s", e)
        try:
            log.info("Screenshots in %s show what the page looked like.", LOG_DIR)
        except Exception:
            pass
        return 2

    finally:
        close_chrome_gracefully()
    if not rec:
        log.error("No verified replay. Leave eligible for the next scheduled retry.")
        return 2
    if args.test:
        log.info("Test output retained outside the game inbox.")
        return 0
    with rec.open("rb") as f:
        checksum=stream_digest(f)
    dest = move_to_drive(rec, game)
    with dest.open("rb") as f:
        if stream_digest(f)!=checksum:
            raise ValueError("Transferred file changed")
    with dest.with_suffix(dest.suffix+".capture.json").open("x",encoding="utf8") as f:
        json.dump(dict(date=game["date"],opp=TRICODES.get(game["opp"],game["opp"]).upper(),home=game["home"],file=dest.name,
                       sha256=checksum,size=dest.stat().st_size,version=VERSION,
                       status="awaiting_cloud_check"),f)
    mark_recorded(game["date"])
    log.info("Done. File: %s", dest)
    return 0


if __name__ == "__main__":
    sys.exit(main())
