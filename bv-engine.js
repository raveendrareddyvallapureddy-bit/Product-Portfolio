/* BankVision AI in-browser engine: YuNet + SFace on onnxruntime-web, ported from the
   service's Python pipeline (training/src/pipeline.py, preprocess.py, app/opencv_zoo_engine.py)
   so that the browser and the API give the same answer on the same photo.
   Photos are decoded, compared and discarded inside this page; nothing is uploaded. */
(function (global) {
  "use strict";

  const POLICY = {
    threshold: 0.363, margin: 0.03, maxGroupFaces: 30,
    minFace: 48, minBlur: 20, minLuma: 35, maxLuma: 220, minConfidence: 0.80,
  };
  const DET = { score: 0.6, nms: 0.3, topK: 5000, maxSide: 1920, largeFace: 320, largeTarget: 220 };
  const TEMPLATE = [[38.2946, 51.6963], [73.5318, 51.5014], [56.0252, 71.7366], [41.5493, 92.3655], [70.7299, 92.2041]];
  const OUTPUTS = ["cls", "obj", "bbox", "kps"].flatMap((k) => [8, 16, 32].map((s) => `${k}_${s}`));

  // Python's round(): half to even.
  function pyRound(x) {
    const r = Math.round(x);
    return Math.abs(x % 1) === 0.5 && r % 2 !== 0 ? r - 1 : r;
  }
  const cvRound = pyRound;

  // --- images: { w, h, d } with d = Uint8Array of BGR pixels -----------------------------
  async function decode(blob) {
    const bitmap = await createImageBitmap(blob, { colorSpaceConversion: "none", imageOrientation: "from-image", premultiplyAlpha: "none" });
    const { width: w, height: h } = bitmap;
    const canvas = typeof OffscreenCanvas !== "undefined" ? new OffscreenCanvas(w, h) : Object.assign(document.createElement("canvas"), { width: w, height: h });
    const ctx = canvas.getContext("2d", { willReadFrequently: true });
    ctx.drawImage(bitmap, 0, 0);
    bitmap.close && bitmap.close();
    const rgba = ctx.getImageData(0, 0, w, h).data;
    const d = new Uint8Array(w * h * 3);
    for (let i = 0, j = 0; i < rgba.length; i += 4, j += 3) { d[j] = rgba[i + 2]; d[j + 1] = rgba[i + 1]; d[j + 2] = rgba[i]; }
    return { w, h, d };
  }

  // cv2.resize(..., INTER_AREA) for shrinking: exact cell-coverage weights.
  function areaTab(ssize, dsize) {
    const scale = ssize / dsize, tab = [];
    for (let dx = 0; dx < dsize; dx++) {
      const fs1 = dx * scale, fs2 = fs1 + scale, cell = Math.min(scale, ssize - fs1);
      let s1 = Math.ceil(fs1), s2 = Math.floor(fs2);
      s2 = Math.min(s2, ssize - 1); s1 = Math.min(s1, s2);
      if (s1 - fs1 > 1e-3) tab.push([dx, s1 - 1, (s1 - fs1) / cell]);
      for (let s = s1; s < s2; s++) tab.push([dx, s, 1 / cell]);
      if (fs2 - s2 > 1e-3) tab.push([dx, s2, Math.min(Math.min(fs2 - s2, 1), cell) / cell]);
    }
    return tab;
  }
  function resizeArea(img, dw, dh) {  // one source row buffer at a time: memory stays O(width)
    const xt = areaTab(img.w, dw), yt = areaTab(img.h, dh), rw = img.w * 3;
    const row = new Float64Array(rw), line = new Float64Array(dw * 3), d = new Uint8Array(dw * dh * 3);
    let k = 0;
    for (let dy = 0; dy < dh; dy++) {
      row.fill(0);
      for (; k < yt.length && yt[k][0] === dy; k++) {
        const src = yt[k][1] * rw, wy = yt[k][2];
        for (let i = 0; i < rw; i++) row[i] += img.d[src + i] * wy;
      }
      line.fill(0);
      for (const [dx, sx, wx] of xt) {
        line[dx * 3] += row[sx * 3] * wx; line[dx * 3 + 1] += row[sx * 3 + 1] * wx; line[dx * 3 + 2] += row[sx * 3 + 2] * wx;
      }
      for (let i = 0, o = dy * dw * 3; i < line.length; i++) d[o + i] = Math.max(0, Math.min(255, cvRound(line[i])));
    }
    return { w: dw, h: dh, d };
  }
  function crop(img, x0, y0, x1, y1) {
    const w = x1 - x0, h = y1 - y0, d = new Uint8Array(w * h * 3);
    for (let y = 0; y < h; y++) d.set(img.d.subarray(((y0 + y) * img.w + x0) * 3, ((y0 + y) * img.w + x1) * 3), y * w * 3);
    return { w, h, d };
  }

  // --- detection (YuNet, as cv2.FaceDetectorYN) -----------------------------------------
  let detSession = null, recSession = null, ortRef = null;

  function iouInt(a, b) {
    const ix = Math.max(0, Math.min(a[0] + a[2], b[0] + b[2]) - Math.max(a[0], b[0]));
    const iy = Math.max(0, Math.min(a[1] + a[3], b[1] + b[3]) - Math.max(a[1], b[1]));
    const inter = ix * iy, uni = a[2] * a[3] + b[2] * b[3] - inter;
    return uni > 0 ? inter / uni : 0;
  }

  async function yunetRaw(img) {
    const pw = Math.ceil(img.w / 32) * 32, ph = Math.ceil(img.h / 32) * 32, plane = pw * ph;
    const blob = new Float32Array(3 * plane);
    for (let y = 0; y < img.h; y++) for (let x = 0; x < img.w; x++) {
      const s = (y * img.w + x) * 3, t = y * pw + x;
      blob[t] = img.d[s]; blob[plane + t] = img.d[s + 1]; blob[2 * plane + t] = img.d[s + 2];
    }
    const out = await detSession.run({ input: new ortRef.Tensor("float32", blob, [1, 3, ph, pw]) }, OUTPUTS);
    let faces = [];
    for (const s of [8, 16, 32]) {
      const cols = pw / s, rows = ph / s;
      const cls = out[`cls_${s}`].data, obj = out[`obj_${s}`].data, bb = out[`bbox_${s}`].data, kp = out[`kps_${s}`].data;
      for (let idx = 0; idx < rows * cols; idx++) {
        const c = idx % cols, r = (idx - c) / cols;
        const score = Math.sqrt(Math.fround(Math.min(Math.max(cls[idx], 0), 1) * Math.min(Math.max(obj[idx], 0), 1)));
        if (score < DET.score) continue;
        const cx = (c + bb[idx * 4]) * s, cy = (r + bb[idx * 4 + 1]) * s;
        const w = Math.exp(bb[idx * 4 + 2]) * s, h = Math.exp(bb[idx * 4 + 3]) * s;
        const lm = [];
        for (let n = 0; n < 5; n++) lm.push([(kp[idx * 10 + 2 * n] + c) * s, (kp[idx * 10 + 2 * n + 1] + r) * s]);
        faces.push({ x: cx - w / 2, y: cy - h / 2, w, h, lm, score });
      }
    }
    if (faces.length > 1) {  // cv2.dnn.NMSBoxes on integer boxes
      const order = faces.map((f, i) => i).sort((a, b) => faces[b].score - faces[a].score).slice(0, DET.topK);
      const boxes = faces.map((f) => [Math.trunc(f.x), Math.trunc(f.y), Math.trunc(f.w), Math.trunc(f.h)]);
      const keep = [];
      for (const i of order) if (keep.every((k) => iouInt(boxes[i], boxes[k]) <= DET.nms)) keep.push(i);
      faces = keep.map((i) => faces[i]);
    }
    return faces;
  }

  // app/opencv_zoo_engine.rows_to_detections
  function toDetections(raw, scale, W, H) {
    const out = [];
    for (const f of raw) {
      const x = f.x / scale, y = f.y / scale, w = f.w / scale, h = f.h / scale;
      const pts = f.lm.map(([px, py]) => [px / scale, py / scale]);
      const score = Math.min(Math.max(f.score, 0), 1);
      if (w <= 1 || h <= 1) continue;
      if (pts.some(([px, py]) => px < 0 || px > W || py < 0 || py > H)) continue;
      const x1 = Math.max(0, Math.min(x, ...pts.map((p) => p[0])));
      const y1 = Math.max(0, Math.min(y, ...pts.map((p) => p[1])));
      const x2 = Math.min(W, Math.max(x + w, ...pts.map((p) => p[0])));
      const y2 = Math.min(H, Math.max(y + h, ...pts.map((p) => p[1])));
      if (x2 - x1 < 2 || y2 - y1 < 2) continue;
      out.push({ bbox: [x1, y1, x2, y2], lm: pts, conf: score });
    }
    return out;
  }
  async function detectAt(img, scale) {
    const work = scale === 1 ? img : resizeArea(img, Math.max(1, pyRound(img.w * scale)), Math.max(1, pyRound(img.h * scale)));
    return toDetections(await yunetRaw(work), scale, img.w, img.h);
  }
  function iouF(a, b) {
    const ix = Math.max(0, Math.min(a[2], b[2]) - Math.max(a[0], b[0])), iy = Math.max(0, Math.min(a[3], b[3]) - Math.max(a[1], b[1]));
    const inter = ix * iy, uni = (a[2] - a[0]) * (a[3] - a[1]) + (b[2] - b[0]) * (b[3] - b[1]) - inter;
    return uni > 0 ? inter / uni : 0;
  }
  // Large faces are re-detected smaller, as YuNetDetector.detect does.
  async function detect(img) {
    const scale = Math.min(1, DET.maxSide / Math.max(img.w, img.h));
    const first = await detectAt(img, scale);
    const widest = Math.max(0, ...first.map((d) => (d.bbox[2] - d.bbox[0]) * scale));
    if (widest <= DET.largeFace) return first;
    const second = await detectAt(img, scale * DET.largeTarget / widest);
    if (!second.length) return first;
    const kept = first.filter((d) => (d.bbox[2] - d.bbox[0]) * scale <= DET.largeFace && second.every((o) => iouF(d.bbox, o.bbox) < 0.3));
    return second.concat(kept);
  }

  // --- alignment, as training/src/preprocess.align_face ---------------------------------
  function similarity(src) {  // least-squares similarity onto the 112x112 template
    const n = src.length;
    let sx = 0, sy = 0, dx = 0, dy = 0;
    for (let i = 0; i < n; i++) { sx += src[i][0]; sy += src[i][1]; dx += TEMPLATE[i][0]; dy += TEMPLATE[i][1]; }
    sx /= n; sy /= n; dx /= n; dy /= n;
    let num1 = 0, num2 = 0, den = 0;
    for (let i = 0; i < n; i++) {
      const ax = src[i][0] - sx, ay = src[i][1] - sy, bx = TEMPLATE[i][0] - dx, by = TEMPLATE[i][1] - dy;
      num1 += ax * bx + ay * by; num2 += ax * by - ay * bx; den += ax * ax + ay * ay;
    }
    const a = num1 / den, b = num2 / den;
    return [[a, -b, dx - (a * sx - b * sy)], [b, a, dy - (b * sx + a * sy)]];
  }
  function invert(M) {
    const det = M[0][0] * M[1][1] - M[0][1] * M[1][0];
    const a = M[1][1] / det, b = -M[0][1] / det, c = -M[1][0] / det, d = M[0][0] / det;
    return [[a, b, -(a * M[0][2] + b * M[1][2])], [c, d, -(c * M[0][2] + d * M[1][2])]];
  }
  function prefilter(img, M, size) {  // _prefilter_for_downscale
    const scale = Math.sqrt(Math.abs(M[0][0] * M[1][1] - M[0][1] * M[1][0]));
    if (!isFinite(scale) || scale >= 1 || scale <= 0) return [img, M];
    const inv = invert(M), xs = [], ys = [];
    for (const [cx, cy] of [[0, 0], [size, 0], [0, size], [size, size]]) {
      xs.push(inv[0][0] * cx + inv[0][1] * cy + inv[0][2]); ys.push(inv[1][0] * cx + inv[1][1] * cy + inv[1][2]);
    }
    const x0 = Math.max(0, Math.floor(Math.min(...xs)) - 2), y0 = Math.max(0, Math.floor(Math.min(...ys)) - 2);
    const x1 = Math.min(img.w, Math.ceil(Math.max(...xs)) + 2), y1 = Math.min(img.h, Math.ceil(Math.max(...ys)) + 2);
    if (x1 - x0 < 2 || y1 - y0 < 2) return [img, M];
    const sw = Math.max(1, pyRound((x1 - x0) * scale)), sh = Math.max(1, pyRound((y1 - y0) * scale));
    const small = resizeArea(crop(img, x0, y0, x1, y1), sw, sh);
    const fx = sw / (x1 - x0), fy = sh / (y1 - y0);
    const ox = x0 + 0.5 / fx - 0.5, oy = y0 + 0.5 / fy - 0.5;
    return [small, [
      [M[0][0] / fx, M[0][1] / fy, M[0][0] * ox + M[0][1] * oy + M[0][2]],
      [M[1][0] / fx, M[1][1] / fy, M[1][0] * ox + M[1][1] * oy + M[1][2]],
    ]];
  }
  // cv2.warpAffine(INTER_LINEAR, BORDER_CONSTANT 0) with OpenCV's fixed-point arithmetic.
  const W_TAB = (() => {
    const tab = [];
    for (let fy = 0; fy < 32; fy++) for (let fx = 0; fx < 32; fx++) {
      const ay = fy / 32, ax = fx / 32;
      const v = [(1 - ay) * (1 - ax), (1 - ay) * ax, ay * (1 - ax), ay * ax];
      const iv = v.map((x) => cvRound(x * 32768));
      const sum = iv.reduce((s, x) => s + x, 0);
      if (sum !== 32768) {  // as initInterTab2D: fix the largest weight
        let k = 0;
        for (let i = 1; i < 4; i++) if (iv[i] > iv[k]) k = i;
        iv[k] += 32768 - sum;
      }
      tab.push(iv);
    }
    return tab;
  })();
  function warp(img, M, size) {
    const inv = invert(M), out = new Uint8Array(size * size * 3);
    const AB = 1024, RD = AB / 32 / 2;
    for (let y = 0; y < size; y++) {
      const X0 = cvRound((inv[0][1] * y + inv[0][2]) * AB) + RD, Y0 = cvRound((inv[1][1] * y + inv[1][2]) * AB) + RD;
      for (let x = 0; x < size; x++) {
        const X = (X0 + cvRound(inv[0][0] * x * AB)) >> 5, Y = (Y0 + cvRound(inv[1][0] * x * AB)) >> 5;
        const ix = X >> 5, iy = Y >> 5, wt = W_TAB[(Y & 31) * 32 + (X & 31)];
        for (let ch = 0; ch < 3; ch++) {
          let acc = 0;
          const taps = [[ix, iy], [ix + 1, iy], [ix, iy + 1], [ix + 1, iy + 1]];
          for (let t = 0; t < 4; t++) {
            const [px, py] = taps[t];
            if (px >= 0 && py >= 0 && px < img.w && py < img.h) acc += img.d[(py * img.w + px) * 3 + ch] * wt[t];
          }
          out[(y * size + x) * 3 + ch] = Math.max(0, Math.min(255, (acc + 16384) >> 15));
        }
      }
    }
    return { w: size, h: size, d: out };
  }
  function align(img, det) {
    const M = similarity(det.lm);
    const [src, M2] = prefilter(img, M, 112);
    return warp(src, M2, 112);
  }

  // --- quality, as assess_quality ------------------------------------------------------------
  function quality(cropImg, det) {
    const n = 112 * 112, g = new Float64Array(n);
    let luma = 0;
    for (let i = 0; i < n; i++) {
      const b = cropImg.d[i * 3], gg = cropImg.d[i * 3 + 1], r = cropImg.d[i * 3 + 2];
      g[i] = (b * 1868 + gg * 9617 + r * 4899 + 8192) >> 14; luma += g[i];
    }
    luma /= n;
    const at = (x, y) => {  // BORDER_REFLECT_101
      x = x < 0 ? -x : x >= 112 ? 2 * 111 - x : x; y = y < 0 ? -y : y >= 112 ? 2 * 111 - y : y;
      return g[y * 112 + x];
    };
    let sum = 0, sq = 0;
    for (let y = 0; y < 112; y++) for (let x = 0; x < 112; x++) {
      const l = at(x - 1, y) + at(x + 1, y) + at(x, y - 1) + at(x, y + 1) - 4 * at(x, y);
      sum += l; sq += l * l;
    }
    const blur = sq / n - (sum / n) ** 2;
    const w = det.bbox[2] - det.bbox[0], h = det.bbox[3] - det.bbox[1], reasons = [];
    if (Math.min(w, h) < POLICY.minFace) reasons.push("face_too_small");
    if (blur < POLICY.minBlur) reasons.push("blur_too_high");
    if (luma < POLICY.minLuma) reasons.push("underexposed");
    if (luma > POLICY.maxLuma) reasons.push("overexposed");
    if (det.conf < POLICY.minConfidence) reasons.push("low_detection_confidence");
    return reasons;
  }

  // --- embedding (SFace, as cv2.FaceRecognizerSF.feature) ------------------------------------
  async function embed(cropImg) {
    const n = 112 * 112, blob = new Float32Array(3 * n);
    for (let i = 0; i < n; i++) { blob[i] = cropImg.d[i * 3 + 2]; blob[n + i] = cropImg.d[i * 3 + 1]; blob[2 * n + i] = cropImg.d[i * 3]; }
    const feeds = {}; feeds[recSession.inputNames[0]] = new ortRef.Tensor("float32", blob, [1, 3, 112, 112]);
    const out = await recSession.run(feeds);
    const v = Float64Array.from(out[recSession.outputNames[0]].data);
    const norm = Math.hypot(...v);
    if (!isFinite(norm) || norm <= 1e-12) throw new Error("embedder returned an invalid vector");
    return v.map((x) => x / norm);
  }
  const dot = (a, b) => { let s = 0; for (let i = 0; i < a.length; i++) s += a[i] * b[i]; return Math.max(-1, Math.min(1, s)); };
  const box = (d) => d.bbox.map((v) => pyRound(v));
  async function process(img, dets) {
    const faces = [];
    for (const d of dets) {
      const c = align(img, d), reasons = quality(c, d);
      faces.push({ det: d, bbox: box(d), reasons, vec: reasons.length ? null : await embed(c) });
    }
    return faces;
  }

  // --- the two comparisons, as BankVisionPipeline ------------------------------------------
  async function identifyInGroup(member, group) {
    const md = await detect(member), gd = await detect(group);
    const R = (disposition, reason, extra = {}) => ({ disposition, reason, total_faces_detected: gd.length, faces: [], threshold_used: POLICY.threshold, ...extra });
    if (md.length !== 1) return R("RECAPTURE_OR_REVIEW", "individual_face_count_not_one");
    if (!gd.length) return R("RECAPTURE_OR_REVIEW", "no_group_faces_detected");
    if (gd.length > POLICY.maxGroupFaces) return R("MANUAL_REVIEW", "group_face_limit_exceeded");
    const [m] = await process(member, md);
    if (m.reasons.length) return R("RECAPTURE_OR_REVIEW", "individual_image_quality_failed");
    const faces = (await process(group, gd)).filter((f) => f.vec).map((f) => ({ similarity: dot(m.vec, f.vec), bbox: f.bbox }));
    faces.sort((a, b) => b.similarity - a.similarity);
    faces.forEach((f, i) => { f.rank = i + 1; });
    if (!faces.length) return R("RECAPTURE_OR_REVIEW", "all_group_faces_failed_quality");
    const best = faces[0].similarity, second = faces.length > 1 ? faces[1].similarity : -1;
    let disposition = "CANDIDATE_FOR_HUMAN_REVIEW", reason = "candidate_threshold_and_margin_met";
    if (best < POLICY.threshold) { disposition = "MANUAL_REVIEW"; reason = "below_candidate_threshold"; }
    else if (best - second < POLICY.margin) { disposition = "MANUAL_REVIEW"; reason = "ambiguous_top_candidates"; }
    return R(disposition, reason, { faces, highest_similarity: best });
  }

  async function compareGroups(reference, comparison) {
    const rd = await detect(reference), cd = await detect(comparison);
    const base = { reference_faces_detected: rd.length, comparison_faces_detected: cd.length, threshold_used: POLICY.threshold,
                   pairs: [], not_found: [], new_in_comparison: [], unclear: { reference: [], comparison: [] } };
    const R = (disposition, reason) => ({ ...base, disposition, reason });
    if (!rd.length) return R("RECAPTURE_OR_REVIEW", "no_reference_faces_detected");
    if (!cd.length) return R("RECAPTURE_OR_REVIEW", "no_comparison_faces_detected");
    if (Math.max(rd.length, cd.length) > POLICY.maxGroupFaces) return R("MANUAL_REVIEW", "group_face_limit_exceeded");
    const rf = await process(reference, rd), cf = await process(comparison, cd);
    base.unclear = { reference: rf.filter((f) => !f.vec).map((f) => f.bbox), comparison: cf.filter((f) => !f.vec).map((f) => f.bbox) };
    const ra = rf.filter((f) => f.vec), ca = cf.filter((f) => f.vec);
    if (!ra.length) return R("RECAPTURE_OR_REVIEW", "all_reference_faces_failed_quality");
    if (!ca.length) return R("RECAPTURE_OR_REVIEW", "all_comparison_faces_failed_quality");
    const S = ra.map((a) => ca.map((c) => dot(a.vec, c.vec)));
    const cells = [];
    S.forEach((row, i) => row.forEach((s, j) => cells.push([s, i, j])));
    cells.sort((a, b) => b[0] - a[0]);  // stable, like numpy's stable argsort of -scores
    const freeR = new Set(ra.keys()), freeC = new Set(ca.keys());
    for (const [s, i, j] of cells) {
      if (s < POLICY.threshold) break;
      if (!freeR.has(i) || !freeC.has(j)) continue;
      freeR.delete(i); freeC.delete(j);
      const rivals = S[i].filter((_, k) => k !== j).concat(S.map((row) => row[j]).filter((_, k) => k !== i));
      const runner = rivals.length ? Math.max(...rivals) : null;
      base.pairs.push({ pair: base.pairs.length + 1, similarity: s, status: runner !== null && s - runner < POLICY.margin ? "ambiguous" : "matched",
                        runner_up_similarity: runner, reference_bbox: ra[i].bbox, comparison_bbox: ca[j].bbox });
    }
    base.not_found = [...freeR].sort((a, b) => a - b).map((i) => ({ reference_bbox: ra[i].bbox, best_similarity: S[i].length ? Math.max(...S[i]) : null }));
    base.new_in_comparison = [...freeC].sort((a, b) => a - b).map((j) => ({ comparison_bbox: ca[j].bbox, best_similarity: S.length ? Math.max(...S.map((row) => row[j])) : null }));
    const ambiguous = base.pairs.some((p) => p.status === "ambiguous");
    const reason = base.not_found.length ? "members_not_found_in_comparison" : base.new_in_comparison.length ? "new_faces_in_comparison"
      : ambiguous ? "ambiguous_pairs" : (base.unclear.reference.length || base.unclear.comparison.length) ? "some_faces_unclear" : "all_members_matched";
    base.summary = {
      matched: base.pairs.filter((p) => p.status === "matched").length, ambiguous: base.pairs.filter((p) => p.status === "ambiguous").length,
      not_found: base.not_found.length, new_in_comparison: base.new_in_comparison.length,
      unclear_reference: base.unclear.reference.length, unclear_comparison: base.unclear.comparison.length,
    };
    return R(reason === "all_members_matched" ? "CANDIDATE_FOR_HUMAN_REVIEW" : "MANUAL_REVIEW", reason);
  }

  // --- loading -------------------------------------------------------------------------------
  // files: { detector: url, recognizer: [url, url, ...] (parts, joined in order), wasm: url, mjs: url }
  // Model files are either the ONNX files themselves or JSON documents holding the ONNX bytes as
  // base64, for hosts that serve data files but not binaries. Parts are joined in order.
  function fromBase64(text) {
    if (Uint8Array.fromBase64) return Uint8Array.fromBase64(text);
    const bin = atob(text), out = new Uint8Array(bin.length);
    for (let i = 0; i < bin.length; i++) out[i] = bin.charCodeAt(i);
    return out;
  }
  async function fetchAll(urls, onProgress, totalHint) {
    const parts = [];
    let received = 0;
    for (const url of urls) {
      const response = await fetch(url);
      if (!response.ok) throw new Error(`model file unavailable (${response.status})`);
      const reader = response.body.getReader(), chunks = [];
      for (;;) {
        const { done, value } = await reader.read();
        if (done) break;
        chunks.push(value); received += value.length;
        onProgress && onProgress(received, totalHint);
      }
      if (/\.json$/i.test(new URL(url, location.href).pathname)) {  // base64 document (hosts that serve data files only)
        const doc = JSON.parse(await new Blob(chunks).text());
        if (doc.format !== "onnx" || doc.encoding !== "base64") throw new Error("unexpected model file");
        parts.push(fromBase64(doc.data));
      } else {  // the ONNX file itself
        parts.push(new Uint8Array(await new Blob(chunks).arrayBuffer()));
      }
    }
    const size = parts.reduce((n, p) => n + p.length, 0), all = new Uint8Array(size);
    let at = 0;
    for (const p of parts) { all.set(p, at); at += p.length; }
    return { bytes: all, received };
  }
  async function load(ort, files, onProgress) {
    ortRef = ort;
    ort.env.logLevel = "error";  // YuNet declares 640x640 output sizes; the actual sizes follow the photo
    ort.env.wasm.numThreads = 1;
    ort.env.wasm.proxy = false;
    const abs = (u) => new URL(u, (typeof document !== "undefined" && document.baseURI) || self.location.href).href;
    ort.env.wasm.wasmPaths = { wasm: abs(files.wasm), mjs: abs(files.mjs) };
    const total = files.totalBytes || 0;
    const det = await fetchAll([files.detector], (n) => onProgress && onProgress(n, total));
    const rec = await fetchAll(files.recognizer, (n) => onProgress && onProgress(det.received + n, total));
    onProgress && onProgress(det.received + rec.received, total, "starting");
    detSession = await ort.InferenceSession.create(det.bytes, { executionProviders: ["wasm"], graphOptimizationLevel: "all", logSeverityLevel: 3 });
    recSession = await ort.InferenceSession.create(rec.bytes, { executionProviders: ["wasm"], graphOptimizationLevel: "all", logSeverityLevel: 3 });
    return true;
  }

  global.BVEngine = { POLICY, load, decode, detect, identifyInGroup, compareGroups, ready: () => !!(detSession && recSession) };
})(typeof window !== "undefined" ? window : self);
