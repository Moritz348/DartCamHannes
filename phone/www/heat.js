/*
 * heat.js - dartboard heatmap on a <canvas>, drawn like the PC (stats.heatmap_rgba / board_rgba):
 * frame [-EXTENT, EXTENT]^2 in board units (1 = outer edge of the double ring), darts blurred with a
 * gaussian of 8 mm, turbo colours, faint areas transparent.
 *
 * Darts with a camera position (x, y) are drawn where they landed; darts typed in on the phone have no
 * position and are drawn in the middle of their field (like stats.field_center).
 *
 *   Heat.draw(canvas, darts)   darts: [[x, y, label], ...]  (x/y null = typed in)  -> {located, typed, drawn}
 */
(function (root) {
  "use strict";
  var EXTENT = 1.22, MM = 170.0, GRID = 200;
  var R = { bull: 6.35 / MM, outer_bull: 15.9 / MM, triple_in: 99 / MM, triple_out: 107 / MM, double_in: 162 / MM, double_out: 1 };
  var SECTORS = [20, 1, 18, 4, 13, 6, 10, 15, 2, 17, 3, 19, 7, 16, 8, 11, 14, 9, 12, 5];

  function direction(a) { a = a * Math.PI / 180; return [Math.sin(a), -Math.cos(a)]; }

  function fieldCenter(label) {                       // stats.field_center
    if (!label) return null;
    var t = String(label).trim().toUpperCase(), mult, n;
    if (["BULL", "25", "DB", "SB", "D25"].indexOf(t) >= 0) return [0, 0];
    if (/^[TDS]\d+$/.test(t)) { mult = { T: 3, D: 2, S: 1 }[t[0]]; n = parseInt(t.slice(1), 10); }
    else if (/^\d+$/.test(t)) { mult = 1; n = parseInt(t, 10); }
    else return null;
    var i = SECTORS.indexOf(n);
    if (i < 0) return null;
    var r = { 3: (R.triple_in + R.triple_out) / 2, 2: (R.double_in + R.double_out) / 2, 1: (R.triple_out + R.double_in) / 2 }[mult];
    var d = direction(18 * i);
    return [d[0] * r, d[1] * r];
  }

  function turbo(x) {                                 // polynomial fit of the turbo colormap (0..1 -> rgb 0..255)
    var r = 0.13572138 + x * (4.61539260 + x * (-42.66032258 + x * (132.13108234 + x * (-152.94239396 + x * 59.28637943))));
    var g = 0.09140261 + x * (2.19418839 + x * (4.84296658 + x * (-14.18503333 + x * (4.27729857 + x * 2.82956604))));
    var b = 0.10667330 + x * (12.64194608 + x * (-60.58204836 + x * (110.36276771 + x * (-89.90310912 + x * 27.34824973))));
    function c(v) { return Math.max(0, Math.min(255, Math.round(v * 255))); }
    return [c(r), c(g), c(b)];
  }

  function density(points) {                         // stats.density: counts, gaussian blur, max = 1
    var grid = new Float32Array(GRID * GRID);
    points.forEach(function (p) {
      var i = Math.floor((p[0] + EXTENT) / (2 * EXTENT) * GRID), j = Math.floor((p[1] + EXTENT) / (2 * EXTENT) * GRID);
      if (i >= 0 && j >= 0 && i < GRID && j < GRID) grid[j * GRID + i] += 1;
    });
    var sigma = Math.max(0.5, 8.0 / MM / (2 * EXTENT) * GRID), rad = Math.ceil(sigma * 3), k = [], ks = 0;
    for (var d = -rad; d <= rad; d++) { var w = Math.exp(-d * d / (2 * sigma * sigma)); k.push(w); ks += w; }
    k = k.map(function (w) { return w / ks; });
    var tmp = new Float32Array(GRID * GRID), out = new Float32Array(GRID * GRID), x, y, s, q;
    for (y = 0; y < GRID; y++) for (x = 0; x < GRID; x++) {          // rows (outside = 0, BORDER_CONSTANT)
      s = 0;
      for (q = -rad; q <= rad; q++) { var xx = x + q; if (xx >= 0 && xx < GRID) s += grid[y * GRID + xx] * k[q + rad]; }
      tmp[y * GRID + x] = s;
    }
    var m = 0;
    for (y = 0; y < GRID; y++) for (x = 0; x < GRID; x++) {          // columns
      s = 0;
      for (q = -rad; q <= rad; q++) { var yy = y + q; if (yy >= 0 && yy < GRID) s += tmp[yy * GRID + x] * k[q + rad]; }
      out[y * GRID + x] = s;
      if (s > m) m = s;
    }
    if (m > 0) for (x = 0; x < out.length; x++) out[x] /= m;
    return out;
  }

  function drawBoard(ctx, size) {                    // stats.board_rgba
    var c = size / 2, k = size / (2 * EXTENT);
    function sector(r0, r1, a0, a1, col) {
      ctx.beginPath();
      for (var s = 0; s <= 12; s++) { var d = direction(a0 + (a1 - a0) * s / 12); ctx.lineTo(c + d[0] * r1 * k, c + d[1] * r1 * k); }
      for (s = 12; s >= 0; s--) { d = direction(a0 + (a1 - a0) * s / 12); ctx.lineTo(c + d[0] * r0 * k, c + d[1] * r0 * k); }
      ctx.closePath(); ctx.fillStyle = col; ctx.fill();
    }
    function disc(r, col) { ctx.beginPath(); ctx.arc(c, c, r * k, 0, 2 * Math.PI); ctx.fillStyle = col; ctx.fill(); }
    ctx.clearRect(0, 0, size, size);
    disc(1.19, "rgb(14,14,14)");
    for (var i = 0; i < 20; i++) {
      var a0 = 18 * i - 9, a1 = 18 * i + 9;
      var single = i % 2 ? "rgb(236,223,194)" : "rgb(27,27,27)", ring = i % 2 ? "rgb(29,138,67)" : "rgb(208,52,44)";
      sector(R.double_in, R.double_out, a0, a1, ring);
      sector(R.triple_out, R.double_in, a0, a1, single);
      sector(R.triple_in, R.triple_out, a0, a1, ring);
      sector(R.outer_bull, R.triple_in, a0, a1, single);
    }
    disc(R.outer_bull, "rgb(29,138,67)");
    disc(R.bull, "rgb(208,52,44)");
    ctx.fillStyle = "#fff";
    ctx.font = "bold " + Math.round(size / 26) + "px system-ui, sans-serif";
    ctx.textAlign = "center"; ctx.textBaseline = "middle";
    SECTORS.forEach(function (n, i) { var d = direction(18 * i); ctx.fillText(String(n), c + d[0] * 1.095 * k, c + d[1] * 1.095 * k); });
  }

  function draw(canvas, darts) {
    var ratio = Math.min(3, root.devicePixelRatio || 1);
    var css = canvas.clientWidth || 320, size = Math.round(css * ratio);
    canvas.width = size; canvas.height = size;
    var ctx = canvas.getContext("2d");
    drawBoard(ctx, size);
    var pts = [], located = 0, typed = 0;
    (darts || []).forEach(function (t) {
      if (t[0] !== null && t[0] !== undefined && t[1] !== null && t[1] !== undefined) { pts.push([t[0], t[1]]); located++; }
      else { var p = fieldCenter(t[2]); if (p) { pts.push(p); typed++; } }
    });
    if (pts.length) {
      var d = density(pts), img = new ImageData(GRID, GRID), a = 0.85 * 255;
      for (var i = 0; i < d.length; i++) {
        var col = turbo(d[i]);
        img.data[i * 4] = col[0]; img.data[i * 4 + 1] = col[1]; img.data[i * 4 + 2] = col[2];
        img.data[i * 4 + 3] = Math.max(0, Math.min(1, (d[i] - 0.03) / 0.35)) * a;
      }
      var off = document.createElement("canvas");
      off.width = GRID; off.height = GRID;
      off.getContext("2d").putImageData(img, 0, 0);
      ctx.imageSmoothingEnabled = true;
      ctx.imageSmoothingQuality = "high";
      ctx.drawImage(off, 0, 0, size, size);
    }
    return { located: located, typed: typed, drawn: pts.length };
  }

  root.Heat = { draw: draw, fieldCenter: fieldCenter, density: density };
})(typeof globalThis !== "undefined" ? globalThis : this);
