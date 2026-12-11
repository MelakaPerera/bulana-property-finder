"""Bulana Collector - collects LankaPropertyWeb listings on the agent's
Windows computer and uploads them to the Bulana Property Finder project.

LankaPropertyWeb refuses requests from GitHub's servers, so this part has to
run on an ordinary home or office connection.

    BulanaCollector.exe              install, or show status if installed
    BulanaCollector.exe --run        collect and upload (the daily task uses this)
    BulanaCollector.exe --run --force   collect even if today's upload is done
    BulanaCollector.exe --uninstall  remove the task, shortcut and files
    BulanaCollector.exe --selftest   checks used when building the program
"""
from __future__ import annotations

import base64
import gzip
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import traceback
from datetime import datetime, timedelta, timezone
from pathlib import Path

import requests

HERE = Path(__file__).resolve().parent
if not getattr(sys, "frozen", False):
    sys.path.insert(0, str(HERE.parent))  # run from the repository

from scraper import ikman, lpw  # noqa: E402
from scraper.common import Fetcher, furnishing  # noqa: E402

try:
    from collector.version import VERSION  # noqa: E402
except ImportError:  # pragma: no cover
    from version import VERSION  # type: ignore  # noqa: E402

REPO = "MelakaPerera/bulana-property-finder"
SITE = "https://melakaperera.github.io/bulana-property-finder/"
APP_NAME = "Bulana Collector"
EXE_NAME = "BulanaCollector.exe"
TASK_NAME = "Bulana Collector"
UPLOAD_BRANCH = "lpw-upload"
# The Mac that used to do this job switches itself off when it sees this tag.
COMMIT_TAG = "(Windows collector)" if os.name == "nt" else "(collector test)"
MIN_LISTINGS = 500          # fewer than this means something went wrong
LK = timezone(timedelta(hours=5, minutes=30))
IS_WINDOWS = os.name == "nt"
FROZEN = getattr(sys, "frozen", False)

if IS_WINDOWS:
    APP_DIR = Path(os.environ.get("LOCALAPPDATA", Path.home() / "AppData" / "Local")) / APP_NAME
else:  # for testing on a Mac
    APP_DIR = Path(os.environ.get("BULANA_COLLECTOR_DIR", Path.home() / ".bulana-collector"))
SETTINGS = APP_DIR / "settings.json"
STATE = APP_DIR / "state.json"
LOG = APP_DIR / "collector.log"
LOCK = APP_DIR / "running.lock"
INSTALLED_EXE = APP_DIR / EXE_NAME


# ---------------------------------------------------------------- basics

def now_lk() -> datetime:
    return datetime.now(LK)


def log(msg: str) -> None:
    line = f"{now_lk():%Y-%m-%d %H:%M:%S}  {msg}"
    if sys.stdout:
        try:
            print(line, flush=True)
        except Exception:
            pass
    try:
        APP_DIR.mkdir(parents=True, exist_ok=True)
        if LOG.exists() and LOG.stat().st_size > 2_000_000:
            LOG.replace(LOG.with_suffix(".old.log"))
        with LOG.open("a", encoding="utf-8") as f:
            f.write(line + "\n")
    except OSError:
        pass


def read_json(path: Path, default):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return default


def write_json(path: Path, data) -> None:
    APP_DIR.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")
    tmp.replace(path)


def bundled(name: str) -> Path:
    base = Path(getattr(sys, "_MEIPASS", HERE.parent))
    return base / name


def version_tuple(v: str) -> tuple:
    return tuple(int(x) for x in "".join(c if c.isdigit() or c == "." else " " for c in v).split()[0].split(".") if x)


# ---------------------------------------------------------------- GitHub

class GitHub:
    def __init__(self, token: str):
        self.s = requests.Session()
        self.s.headers.update({
            "Authorization": f"Bearer {token.strip()}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": f"BulanaCollector/{VERSION}",
        })

    def call(self, method: str, path: str, **kw) -> requests.Response:
        url = path if path.startswith("http") else f"https://api.github.com/repos/{REPO}{path}"
        last = None
        for attempt in range(4):
            try:
                r = self.s.request(method, url, timeout=120, **kw)
                if r.status_code < 500:
                    return r
                last = f"GitHub answered {r.status_code}"
            except requests.RequestException as exc:
                last = f"{type(exc).__name__}"
            time.sleep(5 * (attempt + 1))
        raise RuntimeError(f"Could not reach GitHub ({last})")

    def check_key(self) -> str | None:
        """Return None if the key can upload, otherwise a plain explanation."""
        r = self.call("GET", "")
        if r.status_code == 401:
            return "This key is not valid. It may have been mistyped or have expired."
        if r.status_code in (403, 404):
            return "This key does not give access to the Bulana project."
        if r.status_code != 200:
            return f"GitHub answered with an unexpected error ({r.status_code})."
        # A tiny unreferenced blob proves the key may write; GitHub discards it.
        r = self.call("POST", "/git/blobs", json={"content": "key check", "encoding": "utf-8"})
        if r.status_code != 201:
            return "This key can read the project but not upload to it. It needs 'Contents: Read and write'."
        return None

    def upload(self, payload: dict) -> None:
        body = gzip.compress(json.dumps(payload, ensure_ascii=False).encode("utf-8"), 9)
        r = self.call("POST", "/git/blobs", json={"content": base64.b64encode(body).decode(), "encoding": "base64"})
        if r.status_code != 201:
            raise RuntimeError(f"Upload refused ({r.status_code}): {r.text[:200]}")
        blob = r.json()["sha"]
        r = self.call("POST", "/git/trees", json={"tree": [
            {"path": "lpw.json.gz", "mode": "100644", "type": "blob", "sha": blob}]})
        tree = r.json()["sha"]
        r = self.call("POST", "/git/commits", json={
            "message": f"LankaPropertyWeb listings {payload['date']} {COMMIT_TAG}",
            "tree": tree, "parents": []})
        commit = r.json()["sha"]
        r = self.call("PATCH", f"/git/refs/heads/{UPLOAD_BRANCH}", json={"sha": commit, "force": True})
        if r.status_code == 422:  # branch does not exist yet
            r = self.call("POST", "/git/refs", json={"ref": f"refs/heads/{UPLOAD_BRANCH}", "sha": commit})
        if r.status_code not in (200, 201):
            raise RuntimeError(f"Could not save the upload ({r.status_code}): {r.text[:200]}")
        # Ask GitHub to rebuild the website with these listings.
        r = self.call("POST", "/dispatches", json={"event_type": "lpw-upload"})
        if r.status_code != 204:
            raise RuntimeError(f"Uploaded, but could not start the website update ({r.status_code})")

    def latest_release(self) -> dict | None:
        r = self.call("GET", "/releases/latest")
        return r.json() if r.status_code == 200 else None


# ---------------------------------------------------------------- collecting

def load_config() -> dict:
    try:
        r = requests.get(f"https://raw.githubusercontent.com/{REPO}/main/config.json", timeout=30)
        if r.status_code == 200:
            return r.json()
    except (requests.RequestException, ValueError):
        pass
    log("Using the settings built into this program (could not download the latest).")
    return json.loads(bundled("config.json").read_text(encoding="utf-8"))


def self_update(gh: GitHub) -> None:
    """Fetch a newer version if one has been published. It is used from the
    next run onwards (Windows lets a running program be renamed, not replaced)."""
    if not (FROZEN and IS_WINDOWS and Path(sys.executable).resolve() == INSTALLED_EXE.resolve()):
        return
    try:
        rel = gh.latest_release()
        if not rel or version_tuple(rel["tag_name"]) <= version_tuple(VERSION):
            return
        asset = next(a for a in rel.get("assets", []) if a["name"] == EXE_NAME)
        url = asset["browser_download_url"]
        if not url.startswith(f"https://github.com/{REPO}/releases/download/"):
            return
        new = APP_DIR / "BulanaCollector.new"
        with requests.get(url, timeout=300, stream=True) as r:
            r.raise_for_status()
            with new.open("wb") as f:
                for chunk in r.iter_content(1 << 20):
                    f.write(chunk)
        if new.stat().st_size < 3_000_000 or new.stat().st_size != asset.get("size", new.stat().st_size):
            new.unlink(missing_ok=True)
            return
        old = APP_DIR / "BulanaCollector.old"
        old.unlink(missing_ok=True)
        INSTALLED_EXE.replace(old)
        new.replace(INSTALLED_EXE)
        log(f"Downloaded version {rel['tag_name']}; it will be used from the next run.")
    except Exception as exc:  # never let an update problem stop collecting
        log(f"Update check skipped: {exc}")


def take_lock() -> bool:
    if LOCK.exists() and time.time() - LOCK.stat().st_mtime < 4 * 3600:
        return False
    APP_DIR.mkdir(parents=True, exist_ok=True)
    LOCK.write_text(str(os.getpid()))
    return True


def collect(force: bool = False) -> int:
    settings = read_json(SETTINGS, {})
    state = read_json(STATE, {})
    today = now_lk().date().isoformat()
    if not settings.get("token"):
        log("Not set up yet: no key saved. Open Bulana Collector to install it.")
        return 2
    if state.get("last_success_date") == today and not force:
        return 0
    if not take_lock():
        log("Another collection is already running.")
        return 0
    try:
        for leftover in ("BulanaCollector.old",):
            try:
                (APP_DIR / leftover).unlink(missing_ok=True)
            except OSError:
                pass
        state.update(last_attempt=now_lk().isoformat(timespec="minutes"), running=True)
        write_json(STATE, state)
        log(f"=== Collecting LankaPropertyWeb (version {VERSION}) ===")
        gh = GitHub(settings["token"])
        self_update(gh)

        config = load_config()
        config["districts"] = [d.strip().lower().replace(" ", "-") for d in config["districts"]]
        fetch = Fetcher(config.get("seconds_between_requests", 0.4))
        locations = ikman.load_locations(Fetcher(0.5))
        items = lpw.scrape(config, locations, fetch, log)
        log(f"Collected {len(items)} listings ({fetch.requests_made} pages, {fetch.failures} failed).")
        if len(items) < MIN_LISTINGS:
            raise RuntimeError(
                f"Only {len(items)} listings found, so nothing was uploaded. "
                f"LankaPropertyWeb may be unreachable from this connection. {fetch.last_error}")
        gh.upload({"date": today, "items": items, "from": f"windows-collector {VERSION}"})
        log("Uploaded. The website will show these listings in a few minutes.")
        state.update(last_success_date=today, last_success=now_lk().isoformat(timespec="minutes"),
                     last_count=len(items), last_error="", running=False)
        write_json(STATE, state)
        return 0
    except Exception as exc:
        log("FAILED: " + "".join(traceback.format_exception_only(type(exc), exc)).strip())
        log(traceback.format_exc())
        state.update(last_error=str(exc)[:400], last_error_at=now_lk().isoformat(timespec="minutes"), running=False)
        write_json(STATE, state)
        return 1
    finally:
        LOCK.unlink(missing_ok=True)


# ---------------------------------------------------------------- Windows set-up

def task_xml(exe: Path) -> str:
    start = now_lk().strftime("%Y-%m-%d")
    user = f"{os.environ.get('USERDOMAIN', '')}\\{os.environ.get('USERNAME', '')}".lstrip("\\")
    esc = lambda s: s.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")  # noqa: E731
    # 7:00 am, then every 2 hours until 9 pm in case the computer was off or
    # offline; each run does nothing once that day's upload has succeeded.
    return f"""<?xml version="1.0" encoding="UTF-16"?>
<Task version="1.2" xmlns="http://schemas.microsoft.com/windows/2004/02/mit/task">
  <RegistrationInfo>
    <Description>Collects LankaPropertyWeb listings each morning for Bulana Property Finder.</Description>
  </RegistrationInfo>
  <Triggers>
    <CalendarTrigger>
      <StartBoundary>{start}T07:00:00</StartBoundary>
      <Enabled>true</Enabled>
      <ScheduleByDay><DaysInterval>1</DaysInterval></ScheduleByDay>
      <Repetition><Interval>PT2H</Interval><Duration>PT14H</Duration><StopAtDurationEnd>false</StopAtDurationEnd></Repetition>
    </CalendarTrigger>
  </Triggers>
  <Principals>
    <Principal id="Author">
      <UserId>{esc(user)}</UserId>
      <LogonType>InteractiveToken</LogonType>
      <RunLevel>LeastPrivilege</RunLevel>
    </Principal>
  </Principals>
  <Settings>
    <MultipleInstancesPolicy>IgnoreNew</MultipleInstancesPolicy>
    <DisallowStartIfOnBatteries>false</DisallowStartIfOnBatteries>
    <StopIfGoingOnBatteries>false</StopIfGoingOnBatteries>
    <AllowHardTerminate>true</AllowHardTerminate>
    <StartWhenAvailable>true</StartWhenAvailable>
    <RunOnlyIfNetworkAvailable>true</RunOnlyIfNetworkAvailable>
    <IdleSettings><StopOnIdleEnd>false</StopOnIdleEnd><RestartOnIdle>false</RestartOnIdle></IdleSettings>
    <AllowStartOnDemand>true</AllowStartOnDemand>
    <Enabled>true</Enabled>
    <Hidden>false</Hidden>
    <RunOnlyIfIdle>false</RunOnlyIfIdle>
    <WakeToRun>false</WakeToRun>
    <ExecutionTimeLimit>PT3H</ExecutionTimeLimit>
    <Priority>7</Priority>
  </Settings>
  <Actions Context="Author">
    <Exec>
      <Command>{esc(str(exe))}</Command>
      <Arguments>--run</Arguments>
    </Exec>
  </Actions>
</Task>
"""


def run_quiet(args: list[str]) -> subprocess.CompletedProcess:
    flags = 0x08000000 if IS_WINDOWS else 0  # CREATE_NO_WINDOW
    return subprocess.run(args, capture_output=True, text=True, creationflags=flags)


def create_task(exe: Path, name: str = TASK_NAME) -> None:
    xml = Path(tempfile.gettempdir()) / "bulana-task.xml"
    xml.write_text(task_xml(exe), encoding="utf-16")
    r = run_quiet(["schtasks", "/Create", "/TN", name, "/XML", str(xml), "/F"])
    xml.unlink(missing_ok=True)
    if r.returncode != 0:
        raise RuntimeError("Windows would not create the daily task: " + (r.stderr or r.stdout).strip())


def delete_task(name: str = TASK_NAME) -> None:
    run_quiet(["schtasks", "/Delete", "/TN", name, "/F"])


def shortcut_path() -> Path:
    return Path(os.environ.get("APPDATA", "")) / "Microsoft" / "Windows" / "Start Menu" / "Programs" / f"{APP_NAME}.lnk"


def create_shortcut(exe: Path) -> None:
    lnk = str(shortcut_path()).replace("'", "''")
    target = str(exe).replace("'", "''")
    run_quiet(["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command",
               f"$s=(New-Object -ComObject WScript.Shell).CreateShortcut('{lnk}');"
               f"$s.TargetPath='{target}';$s.Description='Bulana Collector status';$s.Save()"])


def start_background_run() -> None:
    exe = INSTALLED_EXE if FROZEN else Path(sys.executable)
    args = [str(exe), "--run", "--force"] if FROZEN else [str(exe), str(Path(__file__).resolve()), "--run", "--force"]
    flags = (0x00000008 | 0x00000200 | 0x08000000) if IS_WINDOWS else 0  # detached, new group, no window
    subprocess.Popen(args, creationflags=flags, close_fds=True, cwd=str(APP_DIR))


def install(token: str) -> None:
    APP_DIR.mkdir(parents=True, exist_ok=True)
    if FROZEN and Path(sys.executable).resolve() != INSTALLED_EXE.resolve():
        shutil.copy2(sys.executable, INSTALLED_EXE)
    settings = read_json(SETTINGS, {})
    settings.update(token=token.strip(), installed=now_lk().isoformat(timespec="minutes"))
    write_json(SETTINGS, settings)
    if IS_WINDOWS:
        create_task(INSTALLED_EXE)
        create_shortcut(INSTALLED_EXE)
    log(f"Installed version {VERSION} in {APP_DIR}")


def uninstall() -> None:
    if IS_WINDOWS:
        delete_task()
        shortcut_path().unlink(missing_ok=True)
    for name in ("settings.json", "state.json", "running.lock", "BulanaCollector.new", "BulanaCollector.old"):
        (APP_DIR / name).unlink(missing_ok=True)
    if IS_WINDOWS and FROZEN and Path(sys.executable).resolve() == INSTALLED_EXE.resolve():
        # A running program cannot delete itself; remove it a few seconds after exit.
        run_quiet(["cmd", "/c", "start", "", "/min", "cmd", "/c",
                   f'ping 127.0.0.1 -n 4 >nul & rmdir /s /q "{APP_DIR}"'])
    else:
        shutil.rmtree(APP_DIR, ignore_errors=True)


def find_key_file() -> str:
    here = Path(sys.executable if FROZEN else __file__).resolve().parent
    for name in ("bulana-key.txt", "key.txt"):
        p = here / name
        if p.exists():
            return p.read_text(encoding="utf-8", errors="ignore").strip()
    return ""


# ---------------------------------------------------------------- windows (GUI)

def describe_state() -> str:
    st = read_json(STATE, {})
    lines = []
    if st.get("running"):
        lines.append("Collecting now. This takes about 15 minutes.")
    if st.get("last_success"):
        when = datetime.fromisoformat(st["last_success"])
        lines.append(f"Last upload: {when:%d %b %Y at %I:%M %p}, {st.get('last_count', 0):,} listings.")
    elif not st.get("running"):
        lines.append("No upload yet.")
    if st.get("last_error") and st.get("last_error_at", "") > st.get("last_success", ""):
        when = datetime.fromisoformat(st["last_error_at"])
        lines.append(f"\nLast attempt failed ({when:%d %b at %I:%M %p}):\n{st['last_error']}")
    lines.append("\nRuns every day from 7 am, or as soon as the computer is on and online.")
    return "\n".join(lines)


def gui(build_only: bool = False):
    import tkinter as tk
    from tkinter import messagebox, ttk

    root = tk.Tk()
    root.title(APP_NAME)
    root.resizable(False, False)
    frame = ttk.Frame(root, padding=18)
    frame.grid()
    installed = SETTINGS.exists() and read_json(SETTINGS, {}).get("token")

    ttk.Label(frame, text=APP_NAME, font=("Segoe UI", 14, "bold")).grid(sticky="w")
    ttk.Label(frame, text="Collects LankaPropertyWeb listings each morning for the\n"
                          "Bulana Property Finder website.", justify="left").grid(sticky="w", pady=(2, 12))

    key_var = tk.StringVar(value=find_key_file())
    status_var = tk.StringVar(value=describe_state() if installed else "")

    def on_install(change_only: bool = False):
        key = key_var.get().strip()
        if not key:
            messagebox.showwarning(APP_NAME, "Paste the key you were sent first.", parent=root)
            return
        root.config(cursor="watch")
        root.update()
        try:
            problem = GitHub(key).check_key()
            if problem:
                messagebox.showerror(APP_NAME, problem + "\n\nAsk for a new key and try again.", parent=root)
                return
            install(key)
            if not change_only:
                start_background_run()
            messagebox.showinfo(APP_NAME, (
                "Installed.\n\nThe first collection has started in the background and takes about "
                "15 minutes. After that it runs by itself every morning.\n\n"
                "To check on it later, open 'Bulana Collector' from the Start menu.")
                if not change_only else "Key updated.", parent=root)
            root.destroy()
        except Exception as exc:
            messagebox.showerror(APP_NAME, f"Something went wrong:\n{exc}", parent=root)
        finally:
            try:
                root.config(cursor="")
            except tk.TclError:
                pass

    if not installed:
        ttk.Label(frame, text="Paste the key you were sent:").grid(sticky="w")
        entry = ttk.Entry(frame, textvariable=key_var, width=58, show="•")
        entry.grid(sticky="we", pady=(4, 12))
        entry.focus_set()
        ttk.Button(frame, text="Install", command=on_install).grid(sticky="e")
    else:
        ttk.Label(frame, textvariable=status_var, justify="left", wraplength=420).grid(sticky="w", pady=(0, 14))
        buttons = ttk.Frame(frame)
        buttons.grid(sticky="we")

        def refresh():
            status_var.set(describe_state())
            root.after(5000, refresh)

        def collect_now():
            start_background_run()
            st = read_json(STATE, {})
            st["running"] = True
            write_json(STATE, st)
            refresh()

        def change_key():
            win = tk.Toplevel(root)
            win.title("Change key")
            f = ttk.Frame(win, padding=14)
            f.grid()
            ttk.Label(f, text="Paste the new key:").grid(sticky="w")
            ttk.Entry(f, textvariable=key_var, width=58, show="•").grid(pady=(4, 10))
            ttk.Button(f, text="Save", command=lambda: on_install(change_only=True)).grid(sticky="e")

        def do_uninstall():
            if messagebox.askyesno(APP_NAME, "Stop collecting and remove Bulana Collector from this computer?",
                                   parent=root):
                uninstall()
                messagebox.showinfo(APP_NAME, "Removed.", parent=root)
                root.destroy()

        ttk.Button(buttons, text="Collect now", command=collect_now).grid(row=0, column=0, padx=(0, 6))
        ttk.Button(buttons, text="Open website", command=lambda: os.startfile(SITE) if IS_WINDOWS else None
                   ).grid(row=0, column=1, padx=6)
        ttk.Button(buttons, text="Change key", command=change_key).grid(row=0, column=2, padx=6)
        ttk.Button(buttons, text="Uninstall", command=do_uninstall).grid(row=0, column=3, padx=(6, 0))
        root.after(5000, refresh)

    if build_only:
        root.update()
        root.destroy()
        return
    root.mainloop()


# ---------------------------------------------------------------- self test

SAMPLE_CARD = """<article class="listing-item" data-ad-id="123">
<a href="/rentals/property_details-123.html" class="listing-header">
<img data-src="https://www.lankapropertyweb.com/pics/123/x.jpg"><span class="location">Nugegoda</span></a>
<div class="listing-summery"><ul><li><img alt="bed icon"><span class="count">3</span></li>
<li><img alt="floor area icon"><span class="count">1,250</span><span class="unit">sqft</span></li>
<li><span class="type">Apartment</span></li></ul></div>
<div class="listing-body"><div class="listing-price">Rs. 185,000 Per Month</div>
<h4 class="listing-title"><a href="#">3 Bedroom Apartment for Rent in Nugegoda</a></h4>
<p class="listing-description">Type: Furnished. Lift, parking... more »</p></div></article>"""


def selftest() -> int:
    out = Path(tempfile.gettempdir()) / "bulana-selftest.txt"
    results, ok = [], True

    def check(name, fn):
        nonlocal ok
        try:
            detail = fn()
            results.append(f"PASS {name} {detail or ''}")
        except Exception as exc:
            ok = False
            results.append(f"FAIL {name}: {exc!r}\n{traceback.format_exc()}")

    def parse():
        from bs4 import BeautifulSoup
        card = BeautifulSoup(SAMPLE_CARD, "html.parser").select_one("article")
        item = lpw._parse_card(card, "rentals")
        assert item["price"] == 185000 and item["unit"] == "month", item
        assert item["beds"] == 3 and item["furn"] == "full" and item["type"] == "apartment", item
        return f"{item['title']} / {item['furn']}"

    def config():
        c = json.loads(bundled("config.json").read_text(encoding="utf-8"))
        assert c["districts"], c
        return ",".join(c["districts"])

    def network():
        locs = ikman.load_locations(Fetcher(0.5))
        assert "colombo" in locs["districts"], list(locs["districts"])[:5]
        return f"{len(locs['town_to_district'])} towns"

    def task():
        if not IS_WINDOWS:
            return "skipped (not Windows)"
        create_task(Path(sys.executable), "Bulana Collector Selftest")
        q = run_quiet(["schtasks", "/Query", "/TN", "Bulana Collector Selftest", "/XML"])
        delete_task("Bulana Collector Selftest")
        assert "<Arguments>--run</Arguments>" in q.stdout, q.stdout[:300]
        return "created and removed"

    def window():
        gui(build_only=True)
        return "built"

    check("version", lambda: VERSION)
    check("furnishing", lambda: (furnishing("Unfurnished house") == "none") or (_ for _ in ()).throw(AssertionError()))
    check("parse", parse)
    check("bundled settings", config)
    check("internet + certificates", network)
    check("windows task", task)
    check("window", window)
    out.write_text("\n".join(results) + f"\n{'ALL PASSED' if ok else 'SOME FAILED'}\n", encoding="utf-8")
    return 0 if ok else 1


# ---------------------------------------------------------------- main

def main() -> int:
    args = sys.argv[1:]
    if "--selftest" in args:
        return selftest()
    if "--run" in args:
        return collect(force="--force" in args)
    if "--uninstall" in args:
        uninstall()
        return 0
    if "--install-key" in args:  # for testing without the window
        install(args[args.index("--install-key") + 1])
        return 0
    gui()
    return 0


if __name__ == "__main__":
    sys.exit(main())
