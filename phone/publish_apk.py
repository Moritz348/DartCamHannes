"""
publish_apk.py - build the phone app (DartCam.apk) and put it on the DartCam server, where the server's web page
offers it for download (Status → Phone app). Only needed for a new APK: changes in phone/www/ reach the phones by
themselves (self update), changes in phone/android/ need this.

    py phone/publish_apk.py              build, then upload
    py phone/publish_apk.py --no-build   upload the last build

Server address and access key: settings.json of the game (Settings → Server), like cloudsync.py.
Needs Node and Android Studio (its SDK and the JDK in its jbr folder) - see phone/README.md.
"""
import json
import os
import subprocess
import sys
import time
import urllib.error
import urllib.request

PHONE = os.path.dirname(os.path.abspath(__file__))
GAME = os.path.dirname(PHONE)
BUILD = os.path.join(os.environ["LOCALAPPDATA"], "DartCamPhoneBuild", "app") if os.environ.get("LOCALAPPDATA") \
    else os.path.join(PHONE, "android", "app", "build")             # android/build.gradle: outside OneDrive
APK = os.path.join(BUILD, "outputs", "apk", "debug", "app-debug.apk")
JBR = r"C:\Program Files\Android\Android Studio\jbr"


def build():
    env = dict(os.environ)
    if not env.get("JAVA_HOME") and os.path.isdir(JBR):
        env["JAVA_HOME"] = JBR
    sdk = os.path.join(env.get("LOCALAPPDATA", ""), "Android", "Sdk")
    if not env.get("ANDROID_HOME") and os.path.isdir(sdk):
        env["ANDROID_HOME"] = sdk
    win = os.name == "nt"
    if not os.path.isdir(os.path.join(PHONE, "node_modules")):
        subprocess.run("npm install", cwd=PHONE, shell=True, check=True, env=env)
    subprocess.run("npm run sync", cwd=PHONE, shell=True, check=True, env=env)
    subprocess.run([os.path.join(PHONE, "android", "gradlew.bat" if win else "gradlew"), "assembleDebug", "-q"],
                   cwd=os.path.join(PHONE, "android"), check=True, env=env, shell=win)


def version():
    try:
        sha = subprocess.run(["git", "rev-parse", "--short", "HEAD"], cwd=GAME, capture_output=True,
                             text=True, check=True).stdout.strip()
    except (OSError, subprocess.CalledProcessError):
        sha = ""
    return time.strftime("%Y-%m-%d %H:%M", time.localtime(os.path.getmtime(APK))) + (f" · {sha}" if sha else "")


def upload():
    with open(os.path.join(GAME, "settings.json"), encoding="utf-8") as f:
        s = json.load(f)
    bases = [u.strip().rstrip("/") for u in str(s.get("server_url") or "").split(",") if u.strip()]
    token = str(s.get("server_token") or "").strip()
    if not bases or not token:
        sys.exit("No server in settings.json (Settings → Server in the game).")
    with open(APK, "rb") as f:
        data = f.read()
    ver = version()
    errors = []
    for base in bases:
        if "://" not in base:
            base = "http://" + base
        req = urllib.request.Request(base + "/api/app/apk", data=data, method="PUT", headers={
            "Authorization": "Bearer " + token, "Content-Type": "application/vnd.android.package-archive",
            "X-DartCam-App-Version": ver})
        try:
            with urllib.request.urlopen(req, timeout=120) as r:
                json.loads(r.read())
            print(f"DartCam.apk ({len(data) / 1e6:.1f} MB, {ver}) is on the server: {base}")
            print("On the phone: open that address in the browser, log in, Status → Phone app → Download.")
            return
        except urllib.error.HTTPError as e:
            if e.code == 404:
                sys.exit(f"{base}: the server is too old for this (needs version 7) - "
                         "push to GitHub and press 'Check GitHub now' on its web page first.")
            errors.append(f"{base}: HTTP {e.code} {e.read()[:200]!r}")
        except (urllib.error.URLError, OSError) as e:
            errors.append(f"{base}: {getattr(e, 'reason', e)}")
    sys.exit("Upload failed:\n  " + "\n  ".join(errors))


if __name__ == "__main__":
    if "--no-build" not in sys.argv:
        build()
    if not os.path.isfile(APK):
        sys.exit("No APK built yet: run without --no-build.")
    upload()
