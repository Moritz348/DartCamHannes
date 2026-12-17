/*
 * update.js - the phone app updates itself from the DartCam server, like the PCs do (updater.py):
 * the server keeps the newest commit from GitHub and serves its phone/www/ files (GET /api/phone).
 *
 *   1. GET /api/phone -> {version, files: {path: sha256}}
 *   2. every file that differs from the files in use is downloaded (sha256 checked), the others are copied,
 *      into <app files>/web/<version>/ (written by MainActivity) ; sql-wasm.* (not in git) are copied from the files in use
 *   3. DartCamNative.useWeb(folder): from now on the page is loaded from there (survives restarts)
 *
 * Safety: a version that does not start twice in a row falls back to the files built into the APK
 * (MainActivity) and is not taken again. Installing a new APK always starts with its own files.
 * update.json {"native": n}: a version that needs a newer APK (MainActivity.NATIVE_LEVEL) is not taken.
 */
(function (root) {
  "use strict";
  var EXTRA = ["sql-wasm.js", "sql-wasm.wasm"];        // in the APK, not in git: copied from the files in use
  var native = root.DartCamNative || null;

  function load(k, d) { try { var v = JSON.parse(localStorage.getItem(k)); return v === null ? d : v; } catch (e) { return d; } }
  function store(k, v) { localStorage.setItem(k, JSON.stringify(v)); }
  function http() { return root.Capacitor && root.Capacitor.Plugins && root.Capacitor.Plugins.CapacitorHttp; }

  function toB64(bytes) {
    var s = "", CH = 0x8000;
    for (var i = 0; i < bytes.length; i += CH) s += String.fromCharCode.apply(null, bytes.subarray(i, i + CH));
    return btoa(s);
  }
  function fromB64(b64) {
    var s = atob(b64), out = new Uint8Array(s.length);
    for (var i = 0; i < s.length; i++) out[i] = s.charCodeAt(i);
    return out;
  }
  function sha256(bytes) {
    return crypto.subtle.digest("SHA-256", bytes).then(function (h) {
      return Array.prototype.map.call(new Uint8Array(h), function (b) { return (b < 16 ? "0" : "") + b.toString(16); }).join("");
    });
  }
  function local(path) {                               // a file of the page in use (relative: not through native HTTP)
    return fetch(path, { cache: "no-store" }).then(function (r) {
      if (!r.ok) throw new Error(path + ": " + r.status);
      return r.arrayBuffer();
    }).then(function (b) { return new Uint8Array(b); });
  }

  /** What is in use: {version (commit or "built-in"), date, message, app (APK version)}. */
  function current() {
    var inUse = native ? native.webPath() : "";
    var info = load("dc.web", null);
    if (!inUse || !info || inUse.split("/").pop() !== info.dir) return { version: "built-in", app: native ? native.appVersion() : "" };
    return { version: info.version, date: info.date, message: info.message, app: native ? native.appVersion() : "" };
  }

  /**
   * Look for a new version and get it ready. opts.request(method, path) = the app's server request
   * (JSON), opts.base() = the server address that answered, opts.headers() = its headers.
   * Resolves {state: "none"|"current"|"ready"|"needs-apk"|"unavailable", text, version}.
   */
  function check(opts) {
    if (!native || !native.prepareWeb || !http()) return Promise.resolve({ state: "unavailable", text: "only in the Android app" });
    var bad = load("dc.web.bad", []);
    var failed = native.takeFailed();
    if (failed) {                                      // it fell back after a version that did not start
      var info = load("dc.web", null);
      if (info && info.dir === failed && bad.indexOf(info.version) < 0) { bad.push(info.version); store("dc.web.bad", bad); }
    }
    var man;
    return opts.request("GET", "/api/phone").then(function (m) {
      man = m;
      var cur = current();
      if (cur.version === m.version) { store("dc.web.synced", m.version); return { state: "current", version: m.version, text: "up to date" }; }
      if (load("dc.web.ready", {}).version === m.version) return { state: "ready", version: m.version, text: "up to date" };
      if (bad.indexOf(m.version) >= 0) return { state: "none", text: "version " + m.version.slice(0, 7) + " did not start - skipped" };
      // which files are different from the ones in use?
      var names = Object.keys(m.files);
      if (names.indexOf("index.html") < 0) throw new Error("the update has no index.html");
      var same = {};
      return Promise.all(names.map(function (n) {
        return local(n).then(sha256).then(function (h) { if (h === m.files[n]) same[n] = true; }, function () { /* new file */ });
      })).then(function () {
        var changed = names.filter(function (n) { return !same[n]; });
        if (!changed.length) {                         // a commit without phone changes: nothing to do
          store("dc.web.synced", m.version);
          return { state: "current", version: m.version, text: "up to date" };
        }
        return download(opts, m, names, same, changed);
      });
    });
  }

  function download(opts, m, names, same, changed) {
    var name = m.version.slice(0, 12), base = opts.base(), headers = opts.headers();
    var got = {};
    function remote(n) {
      return http().request({ url: base + "/api/phone/file/" + n.split("/").map(encodeURIComponent).join("/"),
                              method: "GET", headers: headers, responseType: "arraybuffer", connectTimeout: 15000, readTimeout: 60000 })
        .then(function (r) {
          if (r.status !== 200) throw new Error(n + ": server answered " + r.status);
          return fromB64(r.data);
        });
    }
    return Promise.all(changed.map(function (n) {
      return remote(n).then(function (b) {
        return sha256(b).then(function (h) {
          if (h !== m.files[n]) throw new Error(n + ": checksum wrong");
          got[n] = b;
        });
      });
    })).then(function () {
      if (got["update.json"]) {
        var need = (JSON.parse(new TextDecoder().decode(got["update.json"])) || {}).native || 0;
        if (need > native.nativeLevel()) {
          var e = new Error("needs a new APK"); e.needsApk = true; throw e;
        }
      }
      var path = native.prepareWeb(name);
      if (!path) throw new Error("cannot make the folder for the update");
      var all = names.concat(EXTRA.filter(function (x) { return names.indexOf(x) < 0; }));
      return all.reduce(function (p, n) {              // one after the other: less memory
        return p.then(function () {
          return (got[n] ? Promise.resolve(got[n]) : local(n)).then(function (b) {
            if (!native.writeWeb(name, n, toB64(b))) throw new Error(n + ": could not be saved");
          });
        });
      }, Promise.resolve()).then(function () { return path; });
    }).then(function (path) {
      store("dc.web.ready", { version: m.version, date: m.date, message: m.message, path: path, dir: name });
      return { state: "ready", version: m.version, text: changed.length + " file(s) new" };
    }, function (e) {
      if (e.needsApk) return { state: "needs-apk", version: m.version, text: "this version needs a new app: install it from the DartCam server's web page (Status → Phone app → Download)" };
      throw e;
    });
  }

  /** Switch to the downloaded version now (the page reloads). */
  function apply() {
    var r = load("dc.web.ready", null);
    if (!r || !native) return false;
    store("dc.web", { version: r.version, date: r.date, message: r.message, dir: r.dir });
    store("dc.web.synced", r.version);
    localStorage.removeItem("dc.web.ready");
    native.useWeb(r.path);
    return true;
  }

  function ready() { return load("dc.web.ready", null); }

  /** The server commit whose phone files are the ones in use (as of the last check), or null.
   *  Sent as X-DartCam-Version, so the server's web page can compare it with its game version. */
  function synced() { return load("dc.web.synced", null); }

  /** Back to the files built into the APK. */
  function builtIn() {
    if (!native) return;
    localStorage.removeItem("dc.web.ready");
    localStorage.removeItem("dc.web.synced");
    native.useWeb("");
  }

  /** Delete downloaded versions that are not in use. */
  function cleanup() {
    if (!native || !native.cleanupWeb) return;
    native.cleanupWeb((native.webPath() || "").split("/").pop(), (ready() || {}).dir || "");
  }

  function started() { if (native) native.bootOk(); }

  root.Updater = { check: check, apply: apply, ready: ready, synced: synced, builtIn: builtIn, cleanup: cleanup, current: current, started: started };
})(typeof globalThis !== "undefined" ? globalThis : this);
