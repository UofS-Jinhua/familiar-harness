// The home page's paper-theatre scene, across the bottom of the page: layers of cut paper (a walled garden with a
// moon gate, a pavilion, a zigzag bridge over a lotus pond and a willow; beside it a stair up a hill to a mountain
// gate, a maple grove, a pond, a pine) in front of ink-wash mountains and drifting mist. Backlit by a full moon in
// the dark theme; ink and vermilion on white in the light one. Its background is transparent, so it sits on the
// page itself.
//
// Each layer is drawn once per size and theme into a canvas of its own: cut-paper shapes with a rim of light on
// the edges that face the moon, a grain of paper fibres, and a soft shadow on the layer behind. The layers move
// apart with the pointer (parallax, CSS transforms, nothing redrawn) and the mist bands drift with CSS
// animations. Only what lives in the scene is drawn every frame (at most 30 a second, on one small canvas): the
// walker with his lantern climbing the stair, the lanterns, koi in the garden pond, falling leaves, fireflies or
// ink birds, the moon's reflection and ripples. The willow sways by a CSS animation. Clicks do things: ripples on
// a pond (the koi dart away), a gust of leaves from the grove, the lanterns put out and lit again, the walker
// stopping to look. Nothing moves under
// prefers-reduced-motion or the Still setting, and nothing runs while the page is hidden.

const DESIGN_H = 700;
const SKY_TOP = 90; // enough room above the highest cloud curls, including parallax
const FPS = 30;
const MARGIN = 26; // css px of spare canvas around each layer, so parallax never shows an edge
// The world reaches this far either side of the 1000 × 700 design area: a wide box shows more of the garden and the
// grove, never their end.
const LEFT = -1900;
const RIGHT = 1900;
// The design x at the box's centre: between the garden's pavilion and the mountain gate.
const CENTER = -150;

/** How the design maps onto a box: its scale, and where design (0, 0) lands (css px from the box's top left). The
 *  ground sits on the box's bottom edge; *CENTER* on its middle. The open sky above SKY_TOP may be cropped,
 *  and a narrow box crops the sides rather than shrink. */
function fit(cssW: number, cssH: number): { s: number; ox: number; oy: number } {
  const span = cssW >= 900 ? 1500 : 820;
  const s = Math.min(cssH / (DESIGN_H - SKY_TOP), cssW / span);
  return { s, ox: cssW / 2 - CENTER * s, oy: cssH - DESIGN_H * s };
}

type Point = [number, number];

function random(seed: number): () => number {
  return () => {
    seed = (seed + 0x6d2b79f5) | 0;
    let t = Math.imul(seed ^ (seed >>> 15), 1 | seed);
    t = (t + Math.imul(t ^ (t >>> 7), 61 | t)) ^ t;
    return ((t ^ (t >>> 14)) >>> 0) / 4294967296;
  };
}

const lerp = (a: number, b: number, t: number) => a + (b - a) * t;
const clamp = (v: number, lo = 0, hi = 1) => Math.min(hi, Math.max(lo, v));

interface Palette {
  dark: boolean;
  moon: string;
  halo: string; // rgb, the alpha is added
  sky: string; // rgb of the wash behind the mountains, densest at the horizon
  farthest: [string, string];
  far: [string, string];
  mid: [string, string];
  mist: string;
  leaves: string[];
  leafLit: string;
  trunk: string;
  hill: string;
  hillRim: string;
  step: string;
  stepRim: string;
  fore: string;
  foreRim: string;
  gate: string;
  gateRim: string;
  plaque: string;
  pond: string;
  pondRim: string;
  reflection: string;
  shadow: string;
  grain: number;
  lantern: string;
  glow: string; // rgb
  hat: string;
  robe: string;
  flies: string[];
  ink: string;
  wall: string;
  wallShade: string;
  coping: string;
  paving: string;
  bamboo: string;
  willow: string;
  lotusLeaf: string;
  lotusFlower: string;
  koi: [string, string];
  hallLight: string;
  bambooLight: string;
  plantain: string;
  cloud: string;
  cloudEdge: string;
  star: string;
}

const NIGHT: Palette = {
  dark: true,
  moon: "#f8e8c4", halo: "255,196,120", sky: "64,78,140",
  farthest: ["#343c5e", "rgba(52,60,94,0)"],
  far: ["#48537b", "rgba(72,83,123,0)"],
  mid: ["#28304f", "rgba(40,48,79,0)"],
  mist: "rgba(176,190,226,0.17)",
  leaves: ["#6e2010", "#9c3318", "#c4501f", "#e07f2a", "#f0a243", "#fbc766"], leafLit: "#ffe29a",
  trunk: "#181316",
  hill: "#13141b", hillRim: "rgba(255,172,96,0.9)",
  step: "#2c2a2a", stepRim: "rgba(255,206,150,0.95)",
  fore: "#0a0b10", foreRim: "rgba(255,160,84,0.75)",
  gate: "#191617", gateRim: "rgba(255,184,110,0.95)", plaque: "#b9924f",
  pond: "#141c33", pondRim: "#39405a", reflection: "255,226,168",
  shadow: "rgba(0,0,0,0.6)", grain: 0.08,
  lantern: "#ffd27a", glow: "255,184,90",
  hat: "#ece0c6", robe: "#2a3966",
  flies: ["#8fe6ff", "#62c9ff", "#ffe08a"],
  ink: "#d7d0c2",
  wall: "#555c7a", wallShade: "#3a4059", coping: "#111218", paving: "#2b2f41",
  bamboo: "#111919", willow: "#121a17", lotusLeaf: "#0f1913", lotusFlower: "#e2a69d",
  koi: ["#e27a40", "#eadfca"], hallLight: "rgba(255,196,120,0.95)",
  bambooLight: "#1b2626", plantain: "#14221a", cloud: "#2a3254", cloudEdge: "rgba(196,206,238,0.5)", star: "#fff6dc",
};

const DAY: Palette = {
  dark: false,
  moon: "#d9542f", halo: "232,120,80", sky: "226,196,170",
  farthest: ["#d5d8d8", "rgba(213,216,216,0)"],
  far: ["#bcc1c5", "rgba(188,193,197,0)"],
  mid: ["#81888c", "rgba(129,136,140,0)"],
  mist: "rgba(255,255,255,0.82)",
  leaves: ["#82261a", "#a73622", "#c24a2c", "#d4633a", "#e0835a", "#eba987"], leafLit: "#f2c3a4",
  trunk: "#2a2422",
  hill: "#393b40", hillRim: "rgba(255,255,255,0.5)",
  step: "#68625c", stepRim: "rgba(255,255,255,0.85)",
  fore: "#222428", foreRim: "rgba(255,255,255,0.4)",
  gate: "#2c2a29", gateRim: "rgba(255,255,255,0.55)", plaque: "#c4502c",
  pond: "#d3dbdb", pondRim: "#7c8385", reflection: "217,84,47",
  shadow: "rgba(30,30,30,0.26)", grain: 0.07,
  lantern: "#d9542f", glow: "232,96,60",
  hat: "#ebe3d0", robe: "#3b4762",
  flies: [],
  ink: "#2b2b2b",
  wall: "#f3efe7", wallShade: "#dcd5c7", coping: "#33353a", paving: "#cbc5b8",
  bamboo: "#4a5b4f", willow: "#56664f", lotusLeaf: "#52654b", lotusFlower: "#d87b66",
  koi: ["#d9542f", "#f6f1e8"], hallLight: "rgba(255,255,255,0.9)",
  bambooLight: "#6c7f6d", plantain: "#5f7658", cloud: "#f7f5ef", cloudEdge: "rgba(110,116,120,0.55)", star: "#000000",
};

// ---------------------------------------------------------------- shapes, in design units (1000 × 700)

// The moon hangs over the garden's pavilion; the grove has a warm light of its own behind it.
const MOON: Point = [-390, 262];
const GROVE_LIGHT: Point = [760, 330];
const GATE: Point = [210, 432];
const STAIR: Point[] = [[588, 652], [532, 618], [482, 584], [432, 544], [372, 500], [302, 462], [236, 440]];
const POND = { cx: 705, cy: 664, rx: 118, ry: 21 };
const GATE_LANTERNS: Point[] = [[176, 376], [244, 376]];
// The garden, left of the hill.
const GARDEN_POND = { left: LEFT, right: -175, top: 642, bottom: 706 };
const PAVILION: Point = [-300, 612];
const LANTERNS: Point[] = [...GATE_LANTERNS, [PAVILION[0], PAVILION[1] - 74]];
const MOON_GATE = { x: -585, y: 562, r: 52 };
const WILLOW: Point = [-830, 432];
/** The garden wall's top: a "cloud wall" that rises and falls. */
const wallTop = (x: number) => 482 + 9 * Math.sin((x + 300) / 170);

function jagged(points: Point[], rnd: () => number, step: number, amount: number): Point[] {
  const out: Point[] = [];
  for (let i = 0; i < points.length - 1; i++) {
    const [x0, y0] = points[i];
    const [x1, y1] = points[i + 1];
    const n = Math.max(1, Math.round(Math.hypot(x1 - x0, y1 - y0) / step));
    for (let k = 0; k < n; k++) {
      const t = k / n;
      const edge = k === 0 ? 0 : amount;
      out.push([lerp(x0, x1, t) + (rnd() - 0.5) * edge, lerp(y0, y1, t) + (rnd() - 0.5) * edge]);
    }
  }
  out.push(points[points.length - 1]);
  return out;
}

function polygonPath(points: Point[]): Path2D {
  const p = new Path2D();
  points.forEach(([x, y], i) => (i ? p.lineTo(x, y) : p.moveTo(x, y)));
  p.closePath();
  return p;
}

/** A ridge of peaks, like the mountains of an ink painting, closed down to *base*; and its top at any x. */
function ridgePath(seed: number, base: number, lo: number, hi: number, count: number, wide: number):
  { path: Path2D; top: (x: number) => number } {
  const rnd = random(seed);
  const peaks: [number, number, number][] = [];
  for (let i = 0; i < count; i++) {
    const h = lerp(lo, hi, rnd());
    peaks.push([lerp(LEFT, RIGHT, (i + rnd() * 0.8) / count), h, h * (0.9 + rnd() * 0.8) * wide]);
  }
  const p = new Path2D();
  const tops: number[] = [];
  p.moveTo(LEFT - 20, base + 40);
  for (let x = LEFT - 20; x <= RIGHT + 20; x += 4) {
    let h = 0;
    for (const [px, ph, pw] of peaks) {
      const d = Math.abs(x - px) / pw;
      if (d < 1) h = Math.max(h, ph * (Math.pow(1 - d, 1.3) * 0.6 + (1 - d * d) * 0.4));
    }
    h += Math.sin(x * 0.07 + seed) * 3 + Math.sin(x * 0.23 + seed * 2) * 1.5;
    // Low hills behind the garden, so the moon has open sky above it.
    h *= lerp(0.42, 1, clamp((x + 620) / 520));
    p.lineTo(x, base - h);
    tops.push(base - h);
  }
  p.lineTo(RIGHT + 20, base + 40);
  p.closePath();
  return { path: p, top: (x) => tops[clamp(Math.round((x - LEFT + 20) / 4), 0, tops.length - 1)] };
}

/** A small pine as ink paintings dot along a ridge: a stem and three flat tiers. */
function ridgePine(path: Path2D, x: number, y: number, h: number): void {
  path.rect(x - 0.6, y - h, 1.2, h);
  for (let t = 0; t < 3; t++) {
    const ty = y - h * (0.35 + t * 0.24), w = h * (0.5 - t * 0.12);
    path.moveTo(x - w, ty);
    path.quadraticCurveTo(x, ty - h * 0.2, x + w, ty);
    path.quadraticCurveTo(x, ty + h * 0.05, x - w, ty);
    path.closePath();
  }
}

/** A spiral curling inwards from the edge of a circle, as the lobes of an auspicious cloud are drawn. */
function spiral(path: Path2D, cx: number, cy: number, rad: number, start: number, turn: number): void {
  const n = 28;
  for (let i = 0; i <= n; i++) {
    const q = i / n;
    const a = start + turn * q * Math.PI * 2.4;
    const k = rad * (0.82 - 0.62 * q);
    if (i) path.lineTo(cx + Math.cos(a) * k, cy + Math.sin(a) * k);
    else path.moveTo(cx + Math.cos(a) * k, cy + Math.sin(a) * k);
  }
}

/** An auspicious cloud of cut paper: an arch of round lobes, each curling inwards, on a flat base, with a tail
 *  that tapers off to one side and curls at its tip. *body* is filled; *curls* are the lines drawn on it. */
function cloudShape(body: Path2D, curls: Path2D, x: number, y: number, w: number, r: () => number): void {
  const n = 3 + Math.floor(r() * 2);
  for (let i = 0; i < n; i++) {
    const t = i / (n - 1);
    const rad = w * (0.1 + 0.08 * Math.sin(t * Math.PI)) * (0.9 + r() * 0.2);
    const lx = x - w * 0.26 + t * w * 0.52, ly = y - rad * 0.9 - Math.sin(t * Math.PI) * w * 0.07;
    body.moveTo(lx + rad, ly);
    body.arc(lx, ly, rad, 0, Math.PI * 2);
    // Each lobe curls towards the middle of the cloud.
    spiral(curls, lx, ly, rad, t < 0.5 ? Math.PI * 0.75 : Math.PI * 0.25, t < 0.5 ? 1 : -1);
  }
  body.rect(x - w * 0.3, y - w * 0.05, w * 0.6, w * 0.05);
  const side = r() < 0.5 ? -1 : 1;
  const root = x + side * w * 0.28, tip = x + side * w * 0.78;
  body.moveTo(root, y - w * 0.05);
  body.quadraticCurveTo(lerp(root, tip, 0.55), y - w * 0.02, tip, y - w * 0.09);
  body.quadraticCurveTo(lerp(root, tip, 0.5), y + w * 0.02, root, y);
  body.closePath();
  spiral(curls, tip - side * w * 0.03, y - w * 0.12, w * 0.045, side > 0 ? Math.PI : 0, side);
}

/** A maple leaf: five lobes and a serrated edge. */
function mapleLeaf(path: Path2D, x: number, y: number, r: number, angle: number): void {
  const n = 30;
  for (let i = 0; i <= n; i++) {
    const t = (i / n) * Math.PI * 2;
    const lobes = 0.5 + 0.5 * Math.pow(Math.abs(Math.cos(t * 2.5)), 0.6);
    const rr = r * (lobes + 0.07 * Math.cos(t * 15)) * (t > Math.PI * 0.35 && t < Math.PI * 0.65 ? 0.55 : 1);
    const px = x + Math.cos(t + angle) * rr;
    const py = y + Math.sin(t + angle) * rr;
    if (i) path.lineTo(px, py);
    else path.moveTo(px, py);
  }
  path.closePath();
}

// ---------------------------------------------------------------- drawing paper

interface Surface {
  canvas: HTMLCanvasElement;
  ctx: CanvasRenderingContext2D;
}

function surface(w: number, h: number): Surface {
  const canvas = document.createElement("canvas");
  canvas.width = Math.max(1, Math.round(w));
  canvas.height = Math.max(1, Math.round(h));
  return { canvas, ctx: canvas.getContext("2d")! };
}

/** Paper fibres and grain, a small tile used as a pattern. */
function grainTile(): HTMLCanvasElement {
  const { canvas, ctx } = surface(160, 160);
  const rnd = random(99);
  const img = ctx.createImageData(160, 160);
  for (let i = 0; i < img.data.length; i += 4) {
    const v = 110 + rnd() * 145;
    img.data[i] = img.data[i + 1] = img.data[i + 2] = v;
    img.data[i + 3] = 255;
  }
  ctx.putImageData(img, 0, 0);
  ctx.strokeStyle = "rgba(255,255,255,0.5)";
  for (let i = 0; i < 60; i++) {
    ctx.lineWidth = 0.5 + rnd();
    ctx.beginPath();
    const x = rnd() * 160, y = rnd() * 160, a = rnd() * Math.PI;
    ctx.moveTo(x, y);
    ctx.quadraticCurveTo(x + Math.cos(a) * 10, y + Math.sin(a) * 10 + 4, x + Math.cos(a) * 22, y + Math.sin(a) * 22);
    ctx.stroke();
  }
  return canvas;
}

/**
 * One layer of the theatre: draw shapes into it with *cut*, then *finish* puts the grain on and casts the layer's
 * shadow. Coordinates are design units; the layer maps them to device pixels.
 */
class PaperLayer {
  readonly out: Surface;
  private readonly work: Surface;
  private readonly one: Surface;
  private readonly grain: CanvasPattern | null;
  /** *k* device pixels per design unit; design (0, 0) lands at (*ox*, *oy*) on the canvas. */
  constructor(readonly w: number, readonly h: number, readonly k: number, ox: number, oy: number,
              tile: HTMLCanvasElement, private readonly p: Palette) {
    this.out = surface(w, h);
    this.work = surface(w, h);
    this.one = surface(w, h);
    for (const s of [this.work, this.one]) s.ctx.setTransform(k, 0, 0, k, ox, oy);
    this.grain = this.work.ctx.createPattern(tile, "repeat");
  }
  get ctx(): CanvasRenderingContext2D {
    return this.work.ctx;
  }
  /** A shape of cut paper, with a rim of light on its edges that face the light (up and to the right). */
  cut(path: Path2D, fill: string | CanvasGradient, rim: string | null, width = 2.2): void {
    if (!rim) {
      this.work.ctx.fillStyle = fill;
      this.work.ctx.fill(path);
      return;
    }
    const c = this.one.ctx;
    c.save();
    c.setTransform(1, 0, 0, 1, 0, 0);
    c.clearRect(0, 0, this.w, this.h);
    c.restore();
    // The paper itself, then the light over all of it, then the paper again shifted away from the light:
    // only the edges facing the light keep the light, and the shape stays opaque.
    c.globalCompositeOperation = "source-over";
    c.fillStyle = fill;
    c.fill(path);
    c.globalCompositeOperation = "source-atop";
    c.fillStyle = rim;
    c.fill(path);
    c.save();
    c.translate(-width, width);
    c.fillStyle = fill;
    c.fill(path);
    c.restore();
    c.globalCompositeOperation = "source-over";
    const w = this.work.ctx;
    w.save();
    w.setTransform(1, 0, 0, 1, 0, 0);
    w.drawImage(this.one.canvas, 0, 0);
    w.restore();
  }
  /** Grain on everything drawn, then onto the layer with a soft shadow below and to the left. */
  finish(shadow: number, blur = 0): HTMLCanvasElement {
    const w = this.work.ctx;
    if (this.grain) {
      w.save();
      w.setTransform(1, 0, 0, 1, 0, 0);
      w.globalCompositeOperation = "source-atop";
      w.globalAlpha = this.p.grain;
      w.fillStyle = this.grain;
      w.fillRect(0, 0, this.w, this.h);
      w.restore();
    }
    const o = this.out.ctx;
    if (shadow > 0) {
      o.shadowColor = this.p.shadow;
      o.shadowBlur = shadow * this.k;
      o.shadowOffsetX = -shadow * 0.35 * this.k;
      o.shadowOffsetY = shadow * 0.45 * this.k;
    }
    if (blur) o.filter = `blur(${blur * this.k}px)`;
    o.drawImage(this.work.canvas, 0, 0);
    return this.out.canvas;
  }
}

// ---------------------------------------------------------------- the garden

/** A bamboo culm with fans of narrow leaves, added to *path*; its nodes are returned to be marked after. */
function bamboo(path: Path2D, x: number, base: number, height: number, r: () => number): Point[] {
  const lean = (r() - 0.5) * 36;

  const w = 1.8 + r() * 1.5;
  const at = (t: number): Point => [x + lean * t * t, base - height * t];
  path.moveTo(x - w, base);
  for (let i = 1; i <= 10; i++) {
    const [px, py] = at(i / 10);
    path.lineTo(px - w * (1 - i / 14), py);
  }
  for (let i = 10; i >= 0; i--) {
    const [px, py] = at(i / 10);
    path.lineTo(px + w * (1 - i / 14), py);
  }
  path.closePath();
  for (let f = 0; f < 6; f++) {
    const [bx, by] = at(0.42 + r() * 0.58);
    const side = r() < 0.5 ? -1 : 1;
    for (let k = 0; k < 3 + Math.floor(r() * 3); k++) {
      const a = side > 0 ? 0.15 + k * 0.32 + r() * 0.2 : Math.PI - 0.15 - k * 0.32 - r() * 0.2;
      const len = 15 + r() * 12;
      const tx = bx + Math.cos(a) * len, ty = by + Math.sin(a) * len * 0.8 + 5;
      const nx = -Math.sin(a) * 2.6, ny = Math.cos(a) * 2.6;
      path.moveTo(bx, by);
      path.quadraticCurveTo((bx + tx) / 2 + nx, (by + ty) / 2 + ny, tx, ty);
      path.quadraticCurveTo((bx + tx) / 2 - nx, (by + ty) / 2 - ny, bx, by);
      path.closePath();
    }
  }
  const nodes: Point[] = [];
  for (let t = 0.12; t < 0.95; t += 0.11 + r() * 0.04) nodes.push(at(t));
  return nodes;
}

/** What shows above the garden wall and through its moon gate: the roof of a hall, and bamboo. */
function behindTheWall(l: PaperLayer, p: Palette): void {
  const c = l.ctx;
  const r = random(131);
  // The hall: a hipped roof with upturned corners over a row of lit lattice windows.
  const hx = -920, eave = 452, ridgeY = 396, half = 150;
  const body = new Path2D();
  body.rect(hx - half + 22, eave - 4, 2 * half - 44, 46);
  l.cut(body, p.wall, p.gateRim, 1.2);
  c.fillStyle = p.hallLight;
  for (let x = hx - half + 34; x < hx + half - 44; x += 26) c.fillRect(x, eave + 8, 18, 15);
  c.fillStyle = p.coping;
  for (let x = hx - half + 34; x < hx + half - 44; x += 26) {
    c.fillRect(x + 8, eave + 8, 2, 15);
    c.fillRect(x, eave + 14, 18, 2);
  }
  const roof = new Path2D();
  roof.moveTo(hx - half - 18, eave - 12);
  roof.quadraticCurveTo(hx - half + 20, eave + 2, hx - half + 54, eave);
  roof.lineTo(hx + half - 54, eave);
  roof.quadraticCurveTo(hx + half - 20, eave + 2, hx + half + 18, eave - 12);
  roof.lineTo(hx + half - 26, eave - 24);
  roof.quadraticCurveTo(hx + half * 0.62, ridgeY + 14, hx + half * 0.56, ridgeY);
  roof.lineTo(hx - half * 0.56, ridgeY);
  roof.quadraticCurveTo(hx - half * 0.62, ridgeY + 14, hx - half + 26, eave - 24);
  roof.closePath();
  roof.rect(hx - half * 0.6, ridgeY - 9, half * 1.2, 10);
  for (const side of [-1, 1]) {
    const ex = hx + side * half * 0.6;
    roof.moveTo(ex, ridgeY - 9);
    roof.quadraticCurveTo(ex + side * 12, ridgeY - 14, ex + side * 7, ridgeY - 26);
    roof.lineTo(ex - side * 3, ridgeY - 9);
    roof.closePath();
  }
  l.cut(roof, p.coping, p.gateRim, 2);
  c.save();
  c.clip(roof);
  c.strokeStyle = p.dark ? "rgba(255,200,140,0.18)" : "rgba(255,255,255,0.22)";
  c.lineWidth = 0.8;
  c.beginPath();
  for (let x = hx - half - 20; x < hx + half + 20; x += 5) {
    c.moveTo(x, ridgeY);
    c.lineTo(x + (x - hx) * 0.12, eave + 4);
  }
  c.stroke();
  c.restore();
  // Bamboo groves, one behind the moon gate: the culms behind darker than those in front.
  const back = new Path2D();
  const front = new Path2D();
  const nodes: Point[] = [];
  for (const [x0, x1] of [[-1700, -1500], [-1380, -1290], [-720, -440], [-250, -140]]) {
    for (let x = x0; x < x1; x += 6 + r() * 10) nodes.push(...bamboo(r() < 0.5 ? back : front, x, 640, 220 + r() * 120, r));
  }
  l.cut(back, p.bamboo, p.foreRim, 1.1);
  l.cut(front, p.bambooLight, p.foreRim, 1.1);
  c.fillStyle = p.foreRim;
  for (const [x, y] of nodes) c.fillRect(x - 2.5, y, 5, 1);
}

/** The garden wall, its terrace, rocks, the pavilion, the pond and its zigzag bridge. */
function drawGarden(l: PaperLayer, p: Palette): void {
  const c = l.ctx;
  const r = random(151);
  const end = -150;
  // The wall, white plaster darkening towards the ground, under a coping of dark tiles.
  const wall = new Path2D();
  wall.moveTo(LEFT, 612);
  for (let x = LEFT; x <= end; x += 8) wall.lineTo(x, wallTop(x) + 12);
  wall.lineTo(end, 612);
  wall.closePath();
  const plaster = c.createLinearGradient(0, 470, 0, 612);
  plaster.addColorStop(0, p.wall);
  plaster.addColorStop(0.72, p.wall);
  plaster.addColorStop(1, p.wallShade);
  l.cut(wall, plaster, p.gateRim, 1.2);
  const joint = p.dark ? "rgba(0,0,0,0.35)" : "rgba(0,0,0,0.12)";
  const plinth = new Path2D();
  plinth.rect(LEFT, 594, end - LEFT, 18);
  l.cut(plinth, p.paving, p.gateRim, 1);
  c.strokeStyle = joint;
  c.lineWidth = 0.8;
  c.beginPath();
  c.moveTo(LEFT, 603);
  c.lineTo(end, 603);
  for (let x = LEFT; x < end; x += 22) {
    c.moveTo(x, 594);
    c.lineTo(x, 603);
    c.moveTo(x + 11, 603);
    c.lineTo(x + 11, 612);
  }
  c.stroke();
  const coping = new Path2D();
  coping.moveTo(LEFT, wallTop(LEFT) - 6);
  for (let x = LEFT; x <= end + 8; x += 8) coping.lineTo(x, wallTop(x) - 6);
  for (let x = end + 8; x >= LEFT; x -= 8) coping.lineTo(x, wallTop(x) + 15);
  coping.closePath();
  l.cut(coping, p.coping, p.gateRim, 1.6);
  c.fillStyle = p.dark ? "rgba(255,196,130,0.45)" : "rgba(255,255,255,0.5)";
  for (let x = LEFT; x <= end; x += 7) c.fillRect(x, wallTop(x) + 11, 3.5, 2.2);
  c.strokeStyle = p.dark ? "rgba(255,200,140,0.16)" : "rgba(255,255,255,0.24)";
  c.lineWidth = 0.8;
  c.beginPath();
  for (let x = LEFT; x <= end; x += 4.5) {
    c.moveTo(x, wallTop(x) - 4);
    c.lineTo(x + 1, wallTop(x) + 9);
  }
  c.stroke();
  // The moon gate and the lattice windows are holes: what is behind the wall shows through them.
  const windows: [Path2D, number, number, number, number][] = [];
  const hexagon = (cx: number, cy: number, w: number, h: number) => {
    const w2 = new Path2D();
    w2.moveTo(cx - w / 2, cy);
    w2.lineTo(cx - w / 4, cy - h / 2);
    w2.lineTo(cx + w / 4, cy - h / 2);
    w2.lineTo(cx + w / 2, cy);
    w2.lineTo(cx + w / 4, cy + h / 2);
    w2.lineTo(cx - w / 4, cy + h / 2);
    w2.closePath();
    return w2;
  };
  const fan = (cx: number, cy: number, rr: number) => {
    const f = new Path2D();
    f.arc(cx, cy + rr * 0.55, rr, Math.PI * 1.18, Math.PI * 1.82);
    f.arc(cx, cy + rr * 0.55, rr * 0.38, Math.PI * 1.82, Math.PI * 1.18, true);
    f.closePath();
    return f;
  };
  const round = new Path2D();
  round.arc(-1330, 544, 25, 0, Math.PI * 2);
  windows.push([hexagon(-960, 546, 70, 48), -960, 546, 70, 48], [hexagon(-1640, 546, 70, 48), -1640, 546, 70, 48],
    [round, -1330, 544, 50, 50], [fan(-430, 546, 48), -430, 538, 96, 52]);
  const gate = new Path2D();
  gate.arc(MOON_GATE.x, MOON_GATE.y, MOON_GATE.r, 0, Math.PI * 2);
  c.save();
  c.globalCompositeOperation = "destination-out";
  c.fill(gate);
  for (const [w] of windows) c.fill(w);
  c.restore();
  // Lattice in the windows, a stone frame round each, and round the moon gate.
  for (const [w, cx, cy, ww, hh] of windows) {
    // Ice-crack lattice: straight bars between scattered points, each joined to its nearest neighbours.
    c.save();
    c.clip(w);
    c.strokeStyle = p.dark ? p.coping : p.wallShade;
    c.lineWidth = 1.8;
    c.beginPath();
    const rw = random(Math.round(-cx));
    const pts: Point[] = [];
    for (let i = 0; i < 16; i++) pts.push([cx + (rw() - 0.5) * ww * 1.1, cy + (rw() - 0.5) * hh * 1.1]);
    for (const [x0, y0] of pts) {
      const near = pts.filter((q) => q[0] !== x0 || q[1] !== y0)
        .sort((a, b) => Math.hypot(a[0] - x0, a[1] - y0) - Math.hypot(b[0] - x0, b[1] - y0)).slice(0, 3);
      for (const [x1, y1] of near) {
        c.moveTo(x0, y0);
        c.lineTo(x1, y1);
      }
    }
    c.stroke();
    c.restore();
    c.strokeStyle = p.paving;
    c.lineWidth = 4;
    c.stroke(w);
  }
  const ring = new Path2D();
  ring.arc(MOON_GATE.x, MOON_GATE.y, MOON_GATE.r + 7, 0, Math.PI * 2);
  ring.arc(MOON_GATE.x, MOON_GATE.y, MOON_GATE.r, 0, Math.PI * 2, true);
  l.cut(ring, p.paving, p.gateRim, 1.2);
  {
    const gx = MOON_GATE.x, gy = MOON_GATE.y - MOON_GATE.r - 14;
    const plaque = new Path2D();
    plaque.rect(gx - 23, gy - 6, 46, 12);
    l.cut(plaque, p.paving, p.gateRim, 1);
    c.strokeStyle = p.coping;
    c.lineWidth = 0.8;
    c.strokeRect(gx - 20.5, gy - 3.5, 41, 7);
    // Three characters, written small.
    const rg = random(41);
    c.lineWidth = 0.9;
    c.beginPath();
    for (let k = -1; k <= 1; k++) {
      const x = gx + k * 12;
      for (let st = 0; st < 4; st++) {
        const horizontal = rg() < 0.5;
        const ax = x + (rg() - 0.5) * 5, ay = gy + (rg() - 0.5) * 4;
        c.moveTo(ax - (horizontal ? 2.5 : 0), ay - (horizontal ? 0 : 2.5));
        c.lineTo(ax + (horizontal ? 2.5 : 0.6), ay + (horizontal ? 0.4 : 2.5));
      }
    }
    c.stroke();
  }
  // The terrace in front of the wall.
  const terrace = new Path2D();
  terrace.rect(LEFT, 612, end - LEFT, 34);
  l.cut(terrace, p.paving, p.gateRim, 1);
  c.strokeStyle = p.dark ? "rgba(0,0,0,0.35)" : "rgba(0,0,0,0.12)";
  c.lineWidth = 0.8;
  c.beginPath();
  for (const y of [618, 632]) {
    c.moveTo(LEFT, y);
    c.lineTo(end, y);
  }
  for (let x = LEFT; x < end; x += 26) {
    c.moveTo(x, 612);
    c.lineTo(x, 618);
    c.moveTo(x + 13, 618);
    c.lineTo(x + 13, 632);
  }
  c.stroke();
  // A plantain before the wall: broad leaves arching from their stems, torn along the veins.
  {
    const [bx, by] = [-1150, 612];
    const blades = new Path2D();
    const ribs: [Point, Point, Point][] = [];
    c.strokeStyle = p.plantain;
    c.lineCap = "round";
    for (let i = 0; i < 7; i++) {
      const a = -Math.PI / 2 + (i - 3) * 0.34 + (r() - 0.5) * 0.15;
      const stemTop: Point = [bx + Math.cos(a) * 26, by - 14 + Math.sin(a) * 26];
      c.lineWidth = 3.2;
      c.beginPath();
      c.moveTo(bx + (r() - 0.5) * 6, by);
      c.lineTo(stemTop[0], stemTop[1]);
      c.stroke();
      const len = 70 + r() * 40, w = 15 + r() * 6;
      const tip: Point = [stemTop[0] + Math.cos(a) * len, stemTop[1] + Math.sin(a) * len + len * 0.3 * Math.abs(Math.cos(a))];
      const mid: Point = [(stemTop[0] + tip[0]) / 2, (stemTop[1] + tip[1]) / 2 - len * 0.12];
      const n: Point = [-Math.sin(a), Math.cos(a)];
      blades.moveTo(stemTop[0], stemTop[1]);
      blades.quadraticCurveTo(mid[0] + n[0] * w, mid[1] + n[1] * w, tip[0], tip[1]);
      blades.quadraticCurveTo(mid[0] - n[0] * w * 0.8, mid[1] - n[1] * w * 0.8, stemTop[0], stemTop[1]);
      blades.closePath();
      ribs.push([stemTop, mid, tip]);
    }
    l.cut(blades, p.plantain, p.foreRim, 1.4);
    c.lineWidth = 0.8;
    for (const [a0, m, t] of ribs) {
      c.strokeStyle = p.dark ? "rgba(255,200,140,0.3)" : "rgba(255,255,255,0.5)";
      c.beginPath();
      c.moveTo(a0[0], a0[1]);
      c.quadraticCurveTo(m[0], m[1], t[0], t[1]);
      c.stroke();
      c.strokeStyle = p.wall; // the tears show the wall behind
      c.lineWidth = 1;
      c.beginPath();
      for (const f of [0.45, 0.7]) {
        const x = lerp(lerp(a0[0], m[0], f), lerp(m[0], t[0], f), f), y = lerp(lerp(a0[1], m[1], f), lerp(m[1], t[1], f), f);
        c.moveTo(x, y);
        c.lineTo(x + 7, y + 9);
      }
      c.stroke();
      c.lineWidth = 0.8;
    }
  }
  // Scholar's rocks, tall and full of holes.
  for (const [x, h, w] of [[-1010, 150, 44], [-470, 70, 30], [-1560, 110, 40]] as [number, number, number][]) {
    const pts: Point[] = [];
    for (let i = 0; i <= 18; i++) {
      const a = Math.PI - (i / 18) * Math.PI;
      const waist = 0.55 + 0.45 * Math.sin(a) ** 0.5;
      pts.push([x + Math.cos(a) * w * waist * (0.8 + r() * 0.45), 640 - Math.sin(a) * h * (0.8 + r() * 0.3)]);
    }
    const rock = polygonPath(pts);
    l.cut(rock, p.dark ? p.wallShade : "#9b9e98", p.gateRim, 1.6);
    c.fillStyle = p.dark ? p.coping : "#6d716b";
    for (let k = 0; k < 4; k++) {
      c.beginPath();
      c.ellipse(x + (r() - 0.5) * w * 0.8, 640 - h * (0.25 + r() * 0.55), 3 + r() * w * 0.12, 4 + r() * h * 0.06, r(), 0, Math.PI * 2);
      c.fill();
    }
  }
  // The pavilion: a platform, columns, a bench rail, a sweeping roof with upturned corners and a finial.
  const [px, base] = PAVILION;
  const pav = new Path2D();
  pav.rect(px - 76, base - 6, 152, 12);
  for (const dx of [-56, 50]) pav.rect(px + dx, base - 74, 7, 68);
  for (const dx of [-32, 27]) pav.rect(px + dx, base - 72, 5, 66);
  pav.rect(px - 62, base - 32, 124, 4);
  for (let dx = -56; dx <= 56; dx += 14) pav.rect(px + dx, base - 30, 2, 24);
  pav.rect(px - 60, base - 79, 120, 6);
  pav.moveTo(px - 106, base - 96);
  pav.quadraticCurveTo(px - 76, base - 74, px - 36, base - 79);
  pav.lineTo(px + 36, base - 79);
  pav.quadraticCurveTo(px + 76, base - 74, px + 106, base - 96);
  pav.lineTo(px + 72, base - 97);
  pav.quadraticCurveTo(px + 30, base - 114, px, base - 156);
  pav.quadraticCurveTo(px - 30, base - 114, px - 72, base - 97);
  pav.closePath();
  pav.ellipse(px, base - 160, 5, 6, 0, 0, Math.PI * 2);
  pav.rect(px - 1.5, base - 172, 3, 12);
  l.cut(pav, p.gate, p.gateRim, 2);
  {
    const roofOnly = new Path2D();
    roofOnly.moveTo(px - 106, base - 96);
    roofOnly.quadraticCurveTo(px - 76, base - 74, px - 36, base - 79);
    roofOnly.lineTo(px + 36, base - 79);
    roofOnly.quadraticCurveTo(px + 76, base - 74, px + 106, base - 96);
    roofOnly.lineTo(px + 72, base - 97);
    roofOnly.quadraticCurveTo(px + 30, base - 114, px, base - 156);
    roofOnly.quadraticCurveTo(px - 30, base - 114, px - 72, base - 97);
    roofOnly.closePath();
    c.save();
    c.clip(roofOnly);
    c.strokeStyle = p.dark ? "rgba(255,200,140,0.22)" : "rgba(255,255,255,0.3)";
    c.lineWidth = 0.7;
    c.beginPath();
    for (let k = -17; k <= 17; k++) {
      c.moveTo(px, base - 152);
      c.lineTo(px + k * 6.4, base - 76);
    }
    c.stroke();
    c.restore();
    c.lineCap = "round";
    for (const side of [-1, 1]) {
      c.strokeStyle = p.gate;
      c.lineWidth = 2.6;
      c.beginPath();
      c.moveTo(px, base - 152);
      c.quadraticCurveTo(px + side * 42, base - 110, px + side * 104, base - 98);
      c.stroke();
      c.strokeStyle = p.gateRim;
      c.lineWidth = 0.7;
      c.beginPath();
      c.moveTo(px, base - 154);
      c.quadraticCurveTo(px + side * 42, base - 112, px + side * 104, base - 100);
      c.stroke();
      // A bell at the corner.
      c.fillStyle = p.gate;
      c.fillRect(px + side * 106 - 0.4, base - 96, 0.8, 7);
      c.beginPath();
      c.ellipse(px + side * 106, base - 87, 2.2, 3, 0, 0, Math.PI * 2);
      c.fill();
    }
    // A carved frieze hanging under the beam, between the front columns.
    c.fillStyle = p.gate;
    for (let x = px - 49; x <= px + 49; x += 5) c.fillRect(x, base - 73, 1, 8);
    c.fillRect(px - 49, base - 66, 99, 1.2);
    c.fillRect(px - 49, base - 70, 99, 0.8);
    const steps = new Path2D();
    steps.rect(px - 22, base + 6, 44, 5);
    steps.rect(px - 28, base + 11, 56, 5);
    l.cut(steps, p.paving, p.gateRim, 1);
  }
  // The pond: water, stones along its back edge, lily pads afloat.
  const { left, right, top, bottom } = GARDEN_POND;
  c.fillStyle = p.pond;
  c.fillRect(left, top, right - left, bottom - top);
  c.save();
  c.beginPath();
  c.rect(left, top, right - left, bottom - top);
  c.clip();
  c.translate(0, top);
  c.scale(1, -0.34);
  c.translate(0, -612);
  c.globalAlpha = p.dark ? 0.5 : 0.4;
  c.fillStyle = p.dark ? "#2c3350" : "#f6f4ee";
  c.fill(wall);
  c.fillStyle = p.dark ? "#06080f" : "#6f7578";
  c.fill(coping);
  c.fill(pav);
  c.restore();
  c.fillStyle = p.pond;
  c.globalAlpha = 0.75;
  for (let y = top + 2; y < bottom; y += 3.2) {
    for (let x = left + r() * 60; x < right; x += 30 + r() * 60) c.fillRect(x, y, 10 + r() * 30, 0.9);
  }
  c.globalAlpha = 1;
  const stones = new Path2D();
  for (let x = left; x < right; x += 14 + r() * 16) stones.ellipse(x, top + 1 + r() * 3, 9 + r() * 9, 3.5 + r() * 2.5, 0, 0, Math.PI * 2);
  l.cut(stones, p.pondRim, p.gateRim, 1);
  c.fillStyle = p.lotusLeaf;
  for (let i = 0; i < 46; i++) {
    const x = lerp(left + 40, right - 30, r()), y = top + 10 + r() * (bottom - top - 18);
    if (x > -700 && x < -500) continue;
    c.beginPath();
    c.ellipse(x, y, 10 + r() * 10, 2.6 + r() * 2, 0, 0.25, Math.PI * 2 - 0.1);
    c.lineTo(x, y);
    c.fill();
  }
  // The zigzag bridge from the moon gate across the pond.
  const zig: Point[] = [[MOON_GATE.x, 642], [-640, 656], [-560, 670], [-632, 685], [-552, 700], [-622, 716]];
  const slabs = new Path2D();
  const rails = new Path2D();
  zig.slice(0, -1).forEach(([ax, ay], i) => {
    const [bx, by] = zig[i + 1];
    const hw = 13;
    slabs.moveTo(ax - hw, ay);
    slabs.lineTo(ax + hw, ay);
    slabs.lineTo(bx + hw, by);
    slabs.lineTo(bx + hw, by + 5);
    slabs.lineTo(bx - hw, by + 5);
    slabs.lineTo(ax - hw, ay + 5);
    slabs.closePath();
    for (const side of [-1, 1]) {
      const x0 = ax + side * hw, x1 = bx + side * hw;
      rails.rect(x0 - 1, ay - 12, 2, 12);
      rails.moveTo(x0, ay - 12);
      rails.lineTo(x1, by - 12);
      rails.lineTo(x1, by - 10.4);
      rails.lineTo(x0, ay - 10.4);
      rails.closePath();
    }
  });
  l.cut(slabs, p.paving, p.gateRim, 1.2);
  l.cut(rails, p.gate, p.gateRim, 0.8);
}

/** The weeping willow on the pond's bank: a leaning trunk, arching boughs, strands of small leaves. */
function drawWillow(l: PaperLayer, p: Palette): void {
  const c = l.ctx;
  const r = random(171);
  const [wx, wy] = WILLOW;
  const trunk = new Path2D();
  trunk.moveTo(wx - 56, 652);
  trunk.bezierCurveTo(wx - 44, 600, wx - 34, 520, wx - 6, wy + 4);
  trunk.lineTo(wx + 6, wy + 10);
  trunk.bezierCurveTo(wx - 16, 520, wx - 22, 600, wx - 28, 652);
  trunk.closePath();
  l.cut(trunk, p.willow, p.foreRim, 1.6);
  c.strokeStyle = p.willow;
  c.fillStyle = p.willow;
  c.lineCap = "round";
  const roots: Point[] = [];
  for (let b = 0; b < 9; b++) {
    const a = -Math.PI * (0.08 + (b / 8) * 0.84);
    const reach = 60 + r() * 60;
    const end: Point = [wx + Math.cos(a) * reach * 1.5, wy + Math.sin(a) * reach * 0.55];
    c.lineWidth = 2.6 - b * 0.15;
    c.beginPath();
    c.moveTo(wx, wy);
    c.quadraticCurveTo(lerp(wx, end[0], 0.5), end[1] - 18, end[0], end[1]);
    c.stroke();
    for (let k = 0; k < 9; k++) roots.push([lerp(wx, end[0], 0.3 + k * 0.08), end[1] - 6 + r() * 10]);
  }
  for (const [sx, sy] of roots) {
    const len = 100 + r() * 140;
    const bend = (r() - 0.5) * 14;
    c.lineWidth = 0.9 + r() * 0.5;
    c.beginPath();
    c.moveTo(sx, sy);
    c.quadraticCurveTo(sx + bend, sy + len * 0.5, sx + bend * 0.5, sy + len);
    c.stroke();
    for (let d = 8; d < len; d += 5 + r() * 4) {
      const t = d / len;
      const x = (1 - t) * (1 - t) * sx + 2 * t * (1 - t) * (sx + bend) + t * t * (sx + bend * 0.5);
      c.beginPath();
      c.ellipse(x + (r() < 0.5 ? -1.8 : 1.8), sy + len * t, 1.3, 3.8, (r() - 0.5) * 0.9, 0, Math.PI * 2);
      c.fill();
    }
  }
}

/** Lotus in the front of the garden pond: leaves standing and floating, flowers and buds, reeds. */
function lotusBed(l: PaperLayer, p: Palette): void {
  const r = random(191);
  const leaves = new Path2D();
  const stems = new Path2D();
  const flowers = new Path2D();
  const reeds = new Path2D();
  const veined: [number, number, number, number][] = [];
  for (let x = LEFT + 30; x < -280; x += 20 + r() * 34) {
    if (x > -690 && x < -520) continue; // the bridge
    const standing = r() < 0.6;
    const ly = standing ? 700 - 26 - r() * 56 : 700 - r() * 6;
    const rx = 15 + r() * 13, ry = 5 + r() * 4;
    if (standing) {
      stems.rect(x - 0.8, ly, 1.6, 708 - ly);
      veined.push([x, ly, rx, ry]);
    }
    leaves.moveTo(x - rx, ly);
    leaves.quadraticCurveTo(x, ly + ry * 1.9, x + rx, ly);
    leaves.quadraticCurveTo(x + rx * 0.3, ly - ry * 0.5, x, ly - ry * 0.2);
    leaves.quadraticCurveTo(x - rx * 0.3, ly - ry * 0.5, x - rx, ly);
    leaves.closePath();
    if (r() < 0.28) {
      const fx = x + (r() - 0.5) * 22, fy = ly - 16 - r() * 30;
      stems.rect(fx - 0.7, fy, 1.4, 708 - fy);
      const open = r() < 0.6;
      for (let k = open ? -2 : 0; k <= (open ? 2 : 0); k++) {
        const a = -Math.PI / 2 + k * 0.42;
        const len = open ? 13 : 11;
        const tx = fx + Math.cos(a) * len, ty = fy + Math.sin(a) * len;
        const nx = -Math.sin(a) * (open ? 4.5 : 5), ny = Math.cos(a) * (open ? 4.5 : 5);
        flowers.moveTo(fx, fy);
        flowers.quadraticCurveTo((fx + tx) / 2 + nx, (fy + ty) / 2 + ny, tx, ty);
        flowers.quadraticCurveTo((fx + tx) / 2 - nx, (fy + ty) / 2 - ny, fx, fy);
        flowers.closePath();
      }
    }
    if (r() < 0.35) {
      const rxx = x + (r() - 0.5) * 30, h = 40 + r() * 60, lean = (r() - 0.5) * 16;
      reeds.moveTo(rxx - 1.4, 708);
      reeds.quadraticCurveTo(rxx, 708 - h * 0.6, rxx + lean, 708 - h);
      reeds.quadraticCurveTo(rxx + 0.6, 708 - h * 0.5, rxx + 1.4, 708);
      reeds.closePath();
    }
  }
  l.cut(stems, p.lotusLeaf, null);
  l.cut(reeds, p.fore, p.foreRim, 0.8);
  l.cut(leaves, p.lotusLeaf, p.foreRim, 1.4);
  const c = l.ctx;
  c.strokeStyle = p.dark ? "rgba(255,190,130,0.25)" : "rgba(255,255,255,0.4)";
  c.lineWidth = 0.6;
  c.beginPath();
  for (const [x, ly, rx, ry] of veined) {
    for (let k = 0; k <= 6; k++) {
      c.moveTo(x, ly + ry * 0.75);
      c.lineTo(x - rx * 0.92 + (k / 6) * rx * 1.84, ly - ry * 0.05 * Math.sin((k / 6) * Math.PI));
    }
  }
  c.stroke();
  l.cut(flowers, p.lotusFlower, p.dark ? "rgba(255,232,214,0.9)" : "rgba(255,255,255,0.75)", 1);
}

// ---------------------------------------------------------------- the layers

/** Where a layer's canvas sits, in css px inside the layer (which is the box plus its margins). */
interface Rect { left: number; top: number; width: number; height: number }

/** How a layer's canvas maps design units: *k* device px per unit, design (0, 0) at (*ox*, *oy*) on the canvas. */
interface Frame { k: number; w: number; h: number; ox: number; oy: number; rect: Rect }

interface Built {
  /** *live*: the live canvas goes right after this layer. *sway*: the layer sways about this design point.
   *  *rect*: the canvas covers only this part (a sprite such as the moon or the willow; a band of mist). */
  layers: { canvas: HTMLCanvasElement; depth: number; mist?: boolean; speed?: number; live?: boolean; sway?: Point; rect?: Rect;
    twinkle?: number }[];
  canopies: Point[];
  /** The mountains' top at a design x: above it is open sky. */
  skyline: (x: number) => number;
}

function build(p: Palette, cssW: number, cssH: number, dpr: number): Built {
  const f = fit(cssW, cssH);
  // Paper edges want the screen's own density, but at most about 2 million pixels a layer: a wide 2× screen
  // would otherwise spend over 70 MB on the scene.
  const sharp = Math.min(2, dpr, Math.sqrt(2e6 / ((cssW + 2 * MARGIN) * (cssH + 2 * MARGIN))));
  // A canvas the size of the box and its margins, or only of *crop* (design units: x0, y0, x1, y1).
  // Cropped layers can paint into the sky above the box, where the moon's halo reaches.
  const mk = (density: number, crop?: [number, number, number, number]): Frame => {
    const fullW = cssW + 2 * MARGIN, fullH = cssH + 2 * MARGIN;
    const at = (x: number, y: number): Point => [clamp(MARGIN + f.ox + x * f.s, 0, fullW), clamp(MARGIN + f.oy + y * f.s, 0, fullH)];
    const left = crop ? at(crop[0], crop[1])[0] : 0;
    const top = crop ? Math.min(MARGIN + f.oy + crop[1] * f.s, fullH) : 0;
    const [right, bottom] = crop ? at(crop[2], crop[3]) : [fullW, fullH];
    const rect = { left, top, width: Math.max(1, right - left), height: Math.max(1, bottom - top) };
    return { k: f.s * density, w: rect.width * density, h: rect.height * density,
      ox: (f.ox + MARGIN - left) * density, oy: (f.oy + MARGIN - top) * density, rect };
  };
  const tile = grainTile();
  const layer = (density: number, crop?: [number, number, number, number]) => {
    const m = mk(density, crop);
    return { l: new PaperLayer(m.w, m.h, m.k, m.ox, m.oy, tile, p), rect: m.rect };
  };
  const rnd = random(5);
  const layers: Built["layers"] = [];
  const canopies: Point[] = [];
  const ridges: ((x: number) => number)[] = [];

  // The sky: a wash of colour behind the mountains, densest at the horizon and gone before the top of the box, so
  // the mountains stand in air and not against the page.
  {
    const { l } = layer(1);
    const c = l.ctx;
    const wash = c.createLinearGradient(0, 120, 0, 560);
    // Eased in, so the wash has no edge where it starts.
    for (const [at, a] of [[0, 0], [0.15, 0.04], [0.35, 0.22], [0.6, 0.5], [1, 1]]) {
      wash.addColorStop(at, `rgba(${p.sky},${(a * (p.dark ? 0.8 : 0.55)).toFixed(3)})`);
    }
    c.fillStyle = wash;
    c.fillRect(LEFT * 4, 120, (RIGHT - LEFT) * 4, 600);
    layers.push({ canvas: l.finish(0), depth: 0.02 });
  }

  // The moon (or the sun): a disc and its halo.
  {
    const [mx, my] = MOON;
    const r = p.dark ? 92 : 54;
    const reach = r * (p.dark ? 3 : 2.2);
    const { l, rect } = layer(1, [mx - reach, my - reach, mx + reach, my + reach]);
    const c = l.ctx;
    const halo = c.createRadialGradient(mx, my, r * 0.8, mx, my, reach);
    halo.addColorStop(0, `rgba(${p.halo},${p.dark ? 0.38 : 0.1})`);
    halo.addColorStop(0.45, `rgba(${p.halo},${p.dark ? 0.12 : 0.03})`);
    halo.addColorStop(1, `rgba(${p.halo},0)`);
    c.fillStyle = halo;
    c.fillRect(mx - reach, my - reach, reach * 2, reach * 2);
    if (p.dark) {
      const disc = c.createRadialGradient(mx - r * 0.2, my - r * 0.25, r * 0.1, mx, my, r);
      disc.addColorStop(0, "#fff8e6");
      disc.addColorStop(1, p.moon);
      c.fillStyle = disc;
      c.beginPath();
      c.arc(mx, my, r, 0, Math.PI * 2);
      c.fill();
    } else {
      // The sun of an ink painting: washes of vermilion laid one over another, each a little off, so the edge is
      // uneven and darker where they pile up, and the middle paler where the brush lifted.
      const rr = random(9);
      for (let i = 0; i < 8; i++) {
        const dx = (rr() - 0.5) * 4, dy = (rr() - 0.5) * 4, rad = r * (0.93 + rr() * 0.08);
        c.fillStyle = "rgba(204,82,50,0.15)";
        c.beginPath();
        c.arc(mx + dx, my + dy, rad, 0, Math.PI * 2);
        c.fill();
        c.strokeStyle = "rgba(178,62,38,0.1)";
        c.lineWidth = 1.6;
        c.stroke();
      }
      const lift = c.createRadialGradient(mx - r * 0.3, my - r * 0.35, 0, mx - r * 0.2, my - r * 0.2, r * 0.9);
      lift.addColorStop(0, "rgba(246,214,190,0.4)");
      lift.addColorStop(1, "rgba(246,214,190,0)");
      c.fillStyle = lift;
      c.beginPath();
      c.arc(mx, my, r, 0, Math.PI * 2);
      c.fill();
    }
    if (p.dark) { // faint maria, blurred
      c.save();
      c.filter = `blur(${6 * l.k}px)`;
      c.fillStyle = "rgba(196,176,136,0.16)";
      for (const [dx, dy, rr] of [[-34, -22, 30], [22, 20, 38], [-14, 50, 20], [44, -38, 16]]) {
        c.beginPath();
        c.ellipse(mx + dx, my + dy, rr, rr * 0.8, 0.3, 0, Math.PI * 2);
        c.fill();
      }
      c.restore();
    }
    layers.push({ canvas: l.finish(0), depth: 0.03, rect });
  }

  // Stars, in two sets that twinkle out of step (a CSS animation each), behind the mountains.
  if (p.dark) {
    const rs = random(61);
    for (const [set, period] of [[0, 3.4], [1, 5.2]]) {
      const { l, rect } = layer(1, [LEFT, 120, RIGHT, 470]);
      const c = l.ctx;
      for (let i = 0; i < 170; i++) {
        const x = lerp(LEFT, RIGHT, rs()), y = 130 + rs() * 320;
        if (Math.hypot(x - MOON[0], y - MOON[1]) < 140) continue;
        const big = rs() < 0.12;
        c.fillStyle = p.star;
        c.globalAlpha = 0.45 + rs() * 0.55;
        c.beginPath();
        c.arc(x, y, big ? 1.5 : 0.7 + rs() * 0.5, 0, Math.PI * 2);
        c.fill();
        if (big) { // a glint
          c.fillRect(x - 4, y - 0.3, 8, 0.6);
          c.fillRect(x - 0.3, y - 4, 0.6, 8);
        }
      }
      c.globalAlpha = 1;
      layers.push({ canvas: l.finish(0), depth: 0.04, rect, twinkle: period + set * 0.7 });
    }
  }

  // Ink-wash mountains, far and middle, fading into the mist at their feet.
  const mountains = (seed: number, base: number, lo: number, hi: number, count: number, colours: [string, string],
                     depth: number, blur: number, pagoda: boolean) => {
    const { l } = layer(1);
    const c = l.ctx;
    const { path, top } = ridgePath(seed, base, lo, hi, count, 1.15);
    ridges.push(top);
    const g = c.createLinearGradient(0, base - hi, 0, base + 10);
    g.addColorStop(0, colours[0]);
    g.addColorStop(0.55, colours[0]);
    g.addColorStop(1, colours[1]);
    c.fillStyle = g;
    c.fill(path);
    // Brush strokes down the slopes.
    c.save();
    c.clip(path);
    const r = random(seed + 1);
    const lightInk = p.dark ? "rgba(214,222,255,0.1)" : "rgba(255,255,255,0.2)";
    const darkInk = p.dark ? "rgba(6,8,20,0.16)" : "rgba(52,58,64,0.1)";
    for (let i = 0; i < 260; i++) {
      const x = lerp(LEFT, RIGHT, r()), y = base - hi + r() * hi * 0.8;
      c.strokeStyle = r() < 0.5 ? lightInk : darkInk;
      c.lineWidth = 0.6 + r() * 1.4;
      c.beginPath();
      c.moveTo(x, y);
      c.quadraticCurveTo(x + (r() - 0.5) * 12, y + 14, x + (r() - 0.5) * 20, y + 26 + r() * 30);
      c.stroke();
    }
    // Light along the crest (the moon's, or the day's): the half of the line inside the mountain shows.
    c.strokeStyle = p.dark ? "rgba(206,216,255,0.2)" : "rgba(255,255,255,0.45)";
    c.lineWidth = 7;
    c.stroke(path);
    c.restore();
    if (pagoda) {
      // Pines dotted along the middle ridge.
      const pines = new Path2D();
      const rp = random(seed + 2);
      for (let x = LEFT; x < RIGHT; x += 7 + rp() * 16) {
        if (rp() < 0.45) ridgePine(pines, x, top(x) + 3, 7 + rp() * 9);
      }
      c.fillStyle = colours[0];
      c.fill(pines);
      // A small pagoda on the ridge, as ink paintings like to put one.
      const x = 300, crest = top(x) - 50; // standing on the ridge
      c.fillStyle = colours[0];
      for (let t = 0; t < 6; t++) {
        const w = 22 - t * 3, y = crest + 46 - t * 9;
        c.beginPath();
        c.moveTo(x - w / 2 - 4, y);
        c.quadraticCurveTo(x, y - 4, x + w / 2 + 4, y);
        c.lineTo(x + w / 2 - 1, y - 3);
        c.lineTo(x - w / 2 + 1, y - 3);
        c.fill();
        c.fillRect(x - w / 2 + 3, y - 1, w - 6, 9);
      }
      c.fillRect(x - 1, crest - 14, 2, 14);
    }
    layers.push({ canvas: l.finish(0, blur), depth });
  };
  mountains(47, 484, 230, 392, 13, p.farthest, 0.06, 3.4, false);
  mountains(11, 510, 210, 370, 22, p.far, 0.08, 2.2, false);
  {
    const band = cloudBand(p, mk(1, [LEFT * 4, SKY_TOP, RIGHT * 4, 340]), 77);
    layers.push({ canvas: band.canvas, rect: band.rect, depth: 0.1, mist: true, speed: 240 });
  }
  {
    const band = mistBand(p, mk(1, [LEFT * 4, 270, RIGHT * 4, 530]), 400, 130, 21);
    layers.push({ canvas: band.canvas, rect: band.rect, depth: 0.12, mist: true, speed: 110 });
  }
  mountains(23, 600, 140, 290, 26, p.mid, 0.2, 1, true);
  {
    const band = mistBand(p, mk(1, [LEFT * 4, 360, RIGHT * 4, 580]), 470, 110, 37);
    layers.push({ canvas: band.canvas, rect: band.rect, depth: 0.24, mist: true, speed: 75 });
  }

  // The maple grove, backlit: leaves near the moon glow.
  {
    const { l } = layer(sharp);
    const c = l.ctx;
    // Each tree: a trunk forking into branches, and clusters of leaves at the branch ends. The crowns stand at
    // different heights with sky between them; the one in front of the moon is the brightest.
    const trees: [number, number, number, number][] = [
      [540, 652, 440, 70], [652, 648, 560, 92], [770, 652, 470, 78], [872, 654, 540, 88], [968, 650, 420, 66],
      [1090, 650, 470, 80], [1215, 652, 530, 86], [1345, 650, 440, 70], [1470, 652, 500, 84], [1600, 650, 430, 70],
      [1730, 652, 480, 78]];
    behindTheWall(l, p);
    c.lineCap = "round";
    const twigs: [Point, Point, Point, number][] = [];
    const leaves: { x: number; y: number; r: number; a: number; colour: string; rank: number }[] = [];
    for (const [x, base, height, spread] of trees) {
      const top: Point = [x + (rnd() - 0.5) * 24, base - height * 0.58];
      const trunk = new Path2D();
      trunk.moveTo(x - 10, base);
      trunk.quadraticCurveTo(x - 6, lerp(base, top[1], 0.5), top[0] - 2.5, top[1]);
      trunk.lineTo(top[0] + 2.5, top[1]);
      trunk.quadraticCurveTo(x + 6, lerp(base, top[1], 0.5), x + 10, base);
      trunk.closePath();
      l.cut(trunk, p.trunk, null);
      const crownY = base - height * 0.78;
      const ends: Point[] = [];
      for (let b = 0; b < 6; b++) {
        const from = along([[x, base - height * 0.32], top], b / 6);
        const angle = -Math.PI / 2 + (b % 2 ? 1 : -1) * (0.35 + rnd() * 0.7) * (1 - b / 9);
        const reach = spread * (0.75 + rnd() * 0.5);
        const end: Point = [from[0] + Math.cos(angle) * reach, Math.max(crownY - spread * 0.45, from[1] + Math.sin(angle) * reach)];
        const mid: Point = [lerp(from[0], end[0], 0.4), lerp(from[1], end[1], 0.6)];
        twigs.push([from, mid, end, 4.2 - b * 0.45]);
        ends.push(end);
      }
      ends.push([top[0], crownY - spread * 0.2], [top[0] + (rnd() - 0.5) * spread, crownY + spread * 0.25]);
      for (const [cx, cy] of ends) {
        canopies.push([cx, cy]);
        const n = 30 + Math.floor(rnd() * 12);
        for (let i = 0; i < n; i++) {
          const a = rnd() * Math.PI * 2, d = Math.sqrt(rnd()) * (32 + rnd() * 18);
          const lx = cx + Math.cos(a) * d * 1.25, ly = cy + Math.sin(a) * d * 0.85;
          const near = clamp(1 - Math.hypot(lx - GROVE_LIGHT[0], ly - GROVE_LIGHT[1]) / 340);
          const under = clamp((ly - cy) / 30 + 0.5); // lower leaves of a cluster sit in its own shade
          const shade = clamp(0.25 + rnd() * 0.45 + near * 0.55 - under * 0.45);
          const rank = Math.min(p.leaves.length - 1, Math.floor(shade * p.leaves.length));
          leaves.push({ x: lx, y: ly, r: 6.5 + rnd() * 7, a: rnd() * 6.28, rank,
            colour: near > 0.7 && rnd() < 0.3 ? p.leafLit : p.leaves[rank] });
        }
      }
    }
    const branch = (from: Point, mid: Point, end: Point, width: number) => {
      c.strokeStyle = p.trunk;
      c.lineWidth = width;
      c.beginPath();
      c.moveTo(from[0], from[1]);
      c.quadraticCurveTo(mid[0], mid[1], end[0], end[1]);
      c.stroke();
    };
    for (const [from, mid, end, width] of twigs) branch(from, mid, end, width);
    // Leaves, the darker ones first, then a few twigs over them, as cut paper shows its branches.
    leaves.sort((a, b) => a.rank - b.rank);
    for (const leaf of leaves) {
      const path = new Path2D();
      mapleLeaf(path, leaf.x, leaf.y, leaf.r, leaf.a);
      c.fillStyle = leaf.colour;
      c.fill(path);
    }
    for (const [, mid, end, width] of twigs) {
      if (rnd() < 0.5) branch(mid, [lerp(mid[0], end[0], 0.6), lerp(mid[1], end[1], 0.3)], end, Math.max(1, width * 0.45));
    }
    layers.push({ canvas: l.finish(14), depth: 0.42 });
  }
  {
    const band = mistBand(p, mk(1, [LEFT * 4, 470, RIGHT * 4, 650]), 560, 90, 53);
    layers.push({ canvas: band.canvas, rect: band.rect, depth: 0.5, mist: true, speed: 55 });
  }

  // The walled garden: its wall with a moon gate and lattice windows, the terrace, rocks, the pavilion, the pond
  // and the zigzag bridge across it.
  {
    const { l } = layer(sharp);
    drawGarden(l, p);
    layers.push({ canvas: l.finish(12), depth: 0.55 });
  }

  // The hill: the stair up to the mountain gate, stone lanterns beside it, the pond at its foot.
  {
    const { l } = layer(sharp);
    const c = l.ctx;
    const r = random(77);
    const hill = jagged([[-215, 706], [-170, 664], [-118, 606], [-60, 540], [-4, 480], [52, 430], [110, 418], [160, 428],
      [300, 440], [360, 470], [430, 520], [520, 580], [606, 628], [700, 646], [820, 648], [RIGHT, 652], [RIGHT, 706]], r, 14, 7);
    const hillPath = polygonPath(hill);
    l.cut(hillPath, p.hill, p.hillRim, 2.6);
    // Dry-brush strokes and moss dots, so the hill is not one flat sheet.
    c.save();
    c.clip(hillPath);
    c.lineCap = "round";
    for (let i = 0; i < 260; i++) {
      const x = lerp(-200, 1200, r()), y = 420 + r() * 280;
      const light = r() < 0.55;
      c.strokeStyle = light ? (p.dark ? "rgba(255,190,130,0.1)" : "rgba(255,255,255,0.13)") : "rgba(0,0,0,0.16)";
      c.lineWidth = 0.7 + r() * 1.3;
      c.beginPath();
      c.moveTo(x, y);
      c.quadraticCurveTo(x + 6 + r() * 8, y - 3 + r() * 6, x + 12 + r() * 16, y + 2 + r() * 6);
      c.stroke();
    }
    c.fillStyle = p.dark ? "rgba(255,190,130,0.16)" : "rgba(255,255,255,0.2)";
    for (let i = 0; i < 160; i++) {
      c.beginPath();
      c.arc(lerp(-200, 1200, r()), 430 + r() * 260, 0.6 + r() * 1.1, 0, Math.PI * 2);
      c.fill();
    }
    c.restore();
    // Shrubs on the slope.
    for (let i = 0; i < 14; i++) {
      const t = r();
      const [x, y] = along(STAIR, t);
      const side = r() < 0.5 ? -1 : 1;
      const bush = new Path2D();
      const bx = x + side * (40 + r() * 70), by = y + 6 + r() * 20;
      for (let j = 0; j < 4; j++) bush.ellipse(bx + (j - 1.5) * 9, by - r() * 8, 10 + r() * 6, 7 + r() * 5, 0, 0, Math.PI * 2);
      l.cut(bush, p.hill, p.hillRim, 1.6);
    }
    // Pines on the hill, rocks by the stair.
    const pines = new Path2D();
    for (const [x, y, h] of [[62, 426, 52], [336, 452, 42], [-44, 494, 36], [486, 552, 30], [140, 424, 26]]) {
      const lean = (r() - 0.5) * h * 0.5;
      pines.moveTo(x - 3.2, y);
      pines.quadraticCurveTo(x + lean * 0.3 - 1, y - h * 0.5, x + lean - 0.6, y - h);
      pines.lineTo(x + lean + 2.4, y - h);
      pines.quadraticCurveTo(x + lean * 0.3 + 3.5, y - h * 0.5, x + 3.6, y);
      pines.closePath();
      for (let t = 0; t < 5; t++) {
        const f = 0.36 + t * 0.15, w = h * (0.55 - t * 0.08) * (0.8 + r() * 0.4);
        const cx = x + lean * f + (t % 2 ? 1 : -1) * w * 0.25, cy = y - h * f;
        pines.moveTo(cx - w, cy);
        for (let i = 0; i <= 6; i++) {
          const q = i / 6;
          pines.quadraticCurveTo(cx - w + (q - 1 / 12) * 2 * w, cy - h * 0.1 * (0.8 + Math.sin(q * Math.PI) * 0.6),
            cx - w + q * 2 * w, cy - h * 0.07 * Math.sin(q * Math.PI));
        }
        pines.quadraticCurveTo(cx, cy + h * 0.06, cx - w, cy);
        pines.closePath();
      }
    }
    l.cut(pines, p.gate, p.gateRim, 1.4);
    const rocks = new Path2D();
    for (const t of [0.08, 0.3, 0.42, 0.7, 0.86]) {
      const [x, y] = along(STAIR, t);
      const side = t * 10 % 2 < 1 ? -1 : 1;
      rocks.ellipse(x + side * lerp(46, 26, t), y + 2, lerp(9, 5, t) + r() * 4, lerp(5, 3, t), 0, 0, Math.PI * 2);
    }
    l.cut(rocks, p.pondRim, p.hillRim, 1.2);
    // The stair: each step a lit tread over a dark riser, narrowing as it climbs.
    const length = pathLength(STAIR);
    const steps = Math.floor(length / 11);
    for (let i = steps; i >= 0; i--) {
      const t = i / steps;
      const [x, y] = along(STAIR, t);
      const w = lerp(64, 30, t);
      c.fillStyle = p.step;
      c.fillRect(x - w / 2, y - 1, w, lerp(7, 4, t));
      c.fillStyle = p.stepRim;
      c.fillRect(x - w / 2, y - 1, w, lerp(1.6, 1, t));
    }
    // A rail along each side of the stair: posts every few steps, a bar along their tops.
    const rail = new Path2D();
    for (const side of [-1, 1]) {
      let last: Point | null = null;
      for (let i = 0; i <= steps; i += 3) {
        const t = i / steps;
        const [x, y] = along(STAIR, t);
        const postX = x + side * (lerp(64, 30, t) / 2 + 3), h = lerp(12, 7, t);
        rail.rect(postX - 0.8, y - h, 1.6, h);
        if (last) {
          rail.moveTo(last[0], last[1]);
          rail.lineTo(postX, y - h);
          rail.lineTo(postX, y - h + 1.3);
          rail.lineTo(last[0], last[1] + 1.3);
          rail.closePath();
        }
        last = [postX, y - h];
      }
    }
    l.cut(rail, p.gate, p.gateRim, 0.8);
    // Stone lanterns beside the stair (their lights are drawn live).
    for (const t of [0.18, 0.55]) {
      const [x, y] = along(STAIR, t);
      const sx = x + lerp(52, 30, t);
      const k = lerp(1, 0.75, t);
      const lantern = new Path2D();
      lantern.rect(sx - 4 * k, y - 26 * k, 8 * k, 26 * k);
      lantern.rect(sx - 9 * k, y - 40 * k, 18 * k, 14 * k);
      lantern.moveTo(sx - 13 * k, y - 40 * k);
      lantern.lineTo(sx, y - 50 * k);
      lantern.lineTo(sx + 13 * k, y - 40 * k);
      lantern.closePath();
      l.cut(lantern, p.gate, p.gateRim, 1.4);
      c.fillStyle = p.dark ? "rgba(255,200,120,0.9)" : "rgba(255,255,255,0.75)";
      c.fillRect(sx - 4 * k, y - 37 * k, 8 * k, 7 * k);
    }
    // The gate.
    const [gx, gy] = GATE;
    const gate = new Path2D();
    gate.rect(gx - 72, gy - 6, 144, 10);
    gate.rect(gx - 52, gy - 88, 12, 84);
    gate.rect(gx + 40, gy - 88, 12, 84);
    gate.rect(gx - 62, gy - 82, 124, 9);
    gate.rect(gx - 56, gy - 64, 112, 6);
    gate.moveTo(gx - 84, gy - 94);
    gate.quadraticCurveTo(gx - 62, gy - 82, gx - 40, gy - 88);
    gate.lineTo(gx + 40, gy - 88);
    gate.quadraticCurveTo(gx + 62, gy - 82, gx + 84, gy - 94);
    gate.lineTo(gx + 68, gy - 106);
    gate.lineTo(gx - 68, gy - 106);
    gate.closePath();
    gate.rect(gx - 60, gy - 114, 120, 9);
    gate.moveTo(gx - 66, gy - 112);
    gate.quadraticCurveTo(gx - 74, gy - 118, gx - 70, gy - 126);
    gate.lineTo(gx - 62, gy - 112);
    gate.moveTo(gx + 66, gy - 112);
    gate.quadraticCurveTo(gx + 74, gy - 118, gx + 70, gy - 126);
    gate.lineTo(gx + 62, gy - 112);
    l.cut(gate, p.gate, p.gateRim, 2);
    c.fillStyle = p.plaque;
    c.fillRect(gx - 15, gy - 80, 30, 14);
    // The pond: water, and stones round its rim.
    const { cx, cy, rx, ry } = POND;
    c.fillStyle = p.pond;
    c.beginPath();
    c.ellipse(cx, cy, rx, ry, 0, 0, Math.PI * 2);
    c.fill();
    const rimStones = new Path2D();
    for (let a = 0; a < Math.PI * 2; a += 0.16) {
      const front = Math.sin(a) > 0;
      rimStones.ellipse(cx + Math.cos(a) * rx, cy + Math.sin(a) * ry, 7 + r() * 5, front ? 4 + r() * 2 : 3, 0, 0, Math.PI * 2);
    }
    l.cut(rimStones, p.pondRim, p.hillRim, 1);
    layers.push({ canvas: l.finish(12), depth: 0.62, live: true });
  }

  // The willow on the garden pond's bank, a layer of its own so it can sway.
  {
    const { l, rect } = layer(sharp, [WILLOW[0] - 300, WILLOW[1] - 140, WILLOW[0] + 240, 700]);
    drawWillow(l, p);
    layers.push({ canvas: l.finish(10), depth: 0.7, sway: WILLOW, rect });
  }

  // The live layer goes after the hill (see Scene); then the foreground: lotus in the garden pond, rock and ferns
  // at the hill's foot, a pine, grass.
  {
    const { l } = layer(sharp);
    const r = random(91);
    lotusBed(l, p);
    const rock = jagged([[-262, 706], [-236, 650], [-176, 612], [-96, 586], [30, 566], [100, 580], [170, 594], [250, 630], [330, 664], [380, 706]], r, 12, 8);
    l.cut(polygonPath(rock), p.fore, p.foreRim, 2.6);
    // Low shrubs along the rock's crest, grass between them.
    const crest: Point[] = [[-236, 650], [-176, 612], [-96, 586], [30, 566], [100, 580], [170, 594], [250, 630], [330, 664], [380, 706]];
    const crestY = (x: number) => {
      for (let i = 1; i < crest.length; i++) {
        if (x <= crest[i][0]) return lerp(crest[i - 1][1], crest[i][1], (x - crest[i - 1][0]) / (crest[i][0] - crest[i - 1][0]));
      }
      return 706;
    };
    const shrubs = new Path2D();
    for (let x = -220; x < 340; x += 30 + r() * 30) {
      const y = crestY(x) + 4;
      for (let j = 0; j < 4; j++) {
        const bx = x + (j - 1.5) * 9 + (r() - 0.5) * 6, rad = 8 + r() * 6;
        shrubs.moveTo(bx + rad, y - rad * 0.4);
        shrubs.ellipse(bx, y - rad * 0.4 - r() * 6, rad, rad * 0.7, 0, 0, Math.PI * 2);
      }
    }
    l.cut(shrubs, p.fore, p.foreRim, 1.4);
    const tufts = new Path2D();
    for (let i = 0; i < 90; i++) {
      const x = -230 + r() * 600, y = crestY(x) + 3, h = 6 + r() * 14, lean = (r() - 0.5) * 8;
      tufts.moveTo(x - 1.2, y);
      tufts.quadraticCurveTo(x, y - h * 0.6, x + lean, y - h);
      tufts.quadraticCurveTo(x + 0.6, y - h * 0.5, x + 1.2, y);
      tufts.closePath();
    }
    l.cut(tufts, p.fore, p.foreRim, 0.8);
    const pine = new Path2D();
    pine.moveTo(946, 700);
    pine.bezierCurveTo(930, 640, 990, 600, 920, 540);
    pine.bezierCurveTo(900, 520, 905, 500, 930, 470);
    pine.lineTo(938, 474);
    pine.bezierCurveTo(918, 500, 920, 520, 934, 536);
    pine.bezierCurveTo(1004, 600, 950, 640, 972, 700);
    pine.closePath();
    const pads: [number, number, number, number][] = [[880, 528, 72, 17], [968, 470, 62, 15], [872, 458, 46, 12], [945, 568, 54, 14], [1000, 520, 40, 12]];
    for (const [x, y, rx, ry] of pads) {
      pine.moveTo(x - rx, y + ry * 0.4);
      for (let i = 0; i <= 8; i++) {
        const t = i / 8;
        const px = x - rx + t * rx * 2;
        pine.quadraticCurveTo(px - rx / 8, y - ry * (0.8 + Math.sin(t * Math.PI) * 0.6), px, y - ry * Math.sin(t * Math.PI) * 0.7);
      }
      pine.quadraticCurveTo(x, y + ry, x - rx, y + ry * 0.4);
      pine.closePath();
    }
    l.cut(pine, p.fore, p.foreRim, 2);
    const grass = new Path2D();
    for (let i = 0; i < 320; i++) {
      const x = 380 + r() * (RIGHT - 380), h = 10 + r() * 26, lean = (r() - 0.3) * 10;
      grass.moveTo(x - 2, 702);
      grass.quadraticCurveTo(x, 700 - h * 0.6, x + lean, 700 - h);
      grass.quadraticCurveTo(x + 1, 700 - h * 0.5, x + 2, 702);
      grass.closePath();
    }
    l.cut(grass, p.fore, p.foreRim, 1);
    layers.push({ canvas: l.finish(16), depth: 0.95 });
  }
  return { layers, canopies, skyline: (x) => Math.min(...ridges.map((top) => top(x))) };
}

/** A band of cut-paper clouds, twice as wide as the scene and seamless like the mist, drifting slower. */
function cloudBand(p: Palette, m: Frame, seed: number): { canvas: HTMLCanvasElement; rect: Rect } {
  const { canvas, ctx } = surface(m.w * 2, m.h);
  const r = random(seed);
  const period = m.w / m.k;
  ctx.setTransform(m.k, 0, 0, m.k, m.ox, m.oy);
  const body = new Path2D();
  const curls = new Path2D();
  for (let i = 0; i < 7; i++) {
    const x = r() * period, y = 180 + r() * 130, w = 100 + r() * 80, shape = Math.floor(r() * 1e9);
    if (Math.abs(x - MOON[0]) < 200 && y < 360) continue; // not across the moon
    // The same cloud at each repeat, so the band joins up as it drifts.
    for (const shift of [0, period, -period]) cloudShape(body, curls, x + shift, y, w, random(shape));
  }
  // The outline first, then the paper over it: only the outer edge of the joined lobes stays drawn.
  ctx.strokeStyle = p.cloudEdge;
  ctx.lineWidth = 2.6;
  ctx.stroke(body);
  ctx.fillStyle = p.cloud;
  ctx.fill(body);
  ctx.lineWidth = 1.1;
  ctx.lineCap = "round";
  ctx.stroke(curls);
  return { canvas, rect: m.rect };
}

/** A band of mist, twice as wide as the scene and seamless, so it can drift forever. */
function mistBand(p: Palette, m: Frame, y: number, height: number, seed: number): { canvas: HTMLCanvasElement; rect: Rect } {
  const { canvas, ctx } = surface(m.w * 2, m.h);
  const r = random(seed);
  // One period is exactly half the canvas (the layer's own width), so sliding it by half loops without a seam.
  const period = m.w / m.k;
  ctx.setTransform(m.k, 0, 0, m.k, m.ox, m.oy);
  for (let i = 0; i < 26; i++) {
    const x = r() * period, cy = y + (r() - 0.5) * height * 0.6, rx = 80 + r() * 140, ry = height * (0.25 + r() * 0.3);
    for (const shift of [0, period, -period]) {
      const g = ctx.createRadialGradient(x + shift, cy, 0, x + shift, cy, rx);
      g.addColorStop(0, p.mist);
      g.addColorStop(1, p.mist.replace(/[\d.]+\)$/, "0)"));
      ctx.save();
      ctx.translate(x + shift, cy);
      ctx.scale(1, ry / rx);
      ctx.translate(-(x + shift), -cy);
      ctx.fillStyle = g;
      ctx.beginPath();
      ctx.arc(x + shift, cy, rx, 0, Math.PI * 2);
      ctx.fill();
      ctx.restore();
    }
  }
  return { canvas, rect: m.rect };
}

function pathLength(points: Point[]): number {
  let total = 0;
  for (let i = 1; i < points.length; i++) total += Math.hypot(points[i][0] - points[i - 1][0], points[i][1] - points[i - 1][1]);
  return total;
}

/** The point a fraction *t* of the way along a polyline. */
function along(points: Point[], t: number): Point {
  let left = clamp(t) * pathLength(points);
  for (let i = 1; i < points.length; i++) {
    const [x0, y0] = points[i - 1];
    const [x1, y1] = points[i];
    const d = Math.hypot(x1 - x0, y1 - y0);
    if (left <= d || i === points.length - 1) {
      const f = d ? clamp(left / d) : 0;
      return [lerp(x0, x1, f), lerp(y0, y1, f)];
    }
    left -= d;
  }
  return points[points.length - 1];
}

// ---------------------------------------------------------------- what lives in the scene

interface Leaf { x: number; y: number; vx: number; vy: number; a: number; va: number; r: number; colour: string; life: number }
interface Fly { x: number; y: number; vx: number; vy: number; phase: number; colour: string; home: Point }
/** A ripple on the hill's pond or the garden's. */
interface Ripple { x: number; y: number; age: number; garden?: boolean }
/** A koi circling in the garden pond; *startle* makes it dart. */
interface Koi { cx: number; cy: number; rx: number; ry: number; speed: number; phase: number; dir: number; startle: number; white: boolean }

const inGardenPond = (x: number, y: number) =>
  x > GARDEN_POND.left && x < GARDEN_POND.right && y > GARDEN_POND.top + 4 && y < GARDEN_POND.bottom;

class Life {
  leaves: Leaf[] = [];
  flies: Fly[] = [];
  ripples: Ripple[] = [];
  koi: Koi[] = [];
  walker = { t: 0.02, dir: 1, pause: 0, stopped: false, look: 0 };
  lanternsLit = true;
  lanternBoost = 0;
  pointer: Point | null = null;
  gust = 0;
  private spawn = 0;
  private nextRipple = 4;
  private readonly rnd = random(3);

  /** The mountains' top at a design x (see Built). */
  skyline: (x: number) => number = () => 0;

  constructor(private p: Palette, private canopies: Point[]) {
    this.reset(p, canopies);
  }

  /** The trees of a scene built again at another size: the same light, so everything alive keeps its place. */
  resize(canopies: Point[]): void {
    this.canopies = canopies;
  }

  reset(p: Palette, canopies: Point[]): void {
    this.p = p;
    this.canopies = canopies;
    this.flies = [];
    const r = this.rnd;
    if (p.dark) {
      for (let i = 0; i < 34; i++) {
        const kind = i < 12 ? "wisp" : i < 22 ? "grove" : "garden";
        const home: Point = kind === "wisp" ? [40 + r() * 360, 420 + r() * 230]
          : kind === "grove" ? [520 + r() * 1100, 420 + r() * 200] : [-1500 + r() * 1250, 560 + r() * 110];
        this.flies.push({ x: home[0], y: home[1], vx: 0, vy: 0, phase: r() * 10, home,
          colour: kind === "wisp" ? p.flies[i % 2] : p.flies[2] });
      }
    }
    if (!this.koi.length) {
      for (let i = 0; i < 7; i++) {
        this.koi.push({ cx: -1450 + r() * 1150, cy: 668 + r() * 22, rx: 40 + r() * 90, ry: 5 + r() * 7,
          speed: 0.18 + r() * 0.2, phase: r() * 6.28, dir: r() < 0.5 ? -1 : 1, startle: 0, white: r() < 0.4 });
      }
    }
  }

  /** Something touched the garden pond at (x, y): a ripple, and the koi nearby dart off. */
  startle(x: number, y: number): void {
    this.ripples.push({ x, y, age: 0, garden: true });
    for (const k of this.koi) if (Math.hypot(k.cx - x, (k.cy - y) * 3) < 220) k.startle = 1;
  }

  leaf(x: number, y: number, burst = false): void {
    const r = this.rnd;
    this.leaves.push({ x, y, vx: (r() - 0.3) * (burst ? 60 : 14), vy: burst ? -20 - r() * 30 : 8 + r() * 10,
      a: r() * 6.28, va: (r() - 0.5) * 3, r: 5 + r() * 5, colour: this.p.leaves[2 + Math.floor(r() * 4)], life: 0 });
  }

  step(dt: number, t: number): void {
    const r = this.rnd;
    // Leaves fall from the grove, more on a gust or with the pointer among the trees.
    const over = this.pointer && this.pointer[0] > 500 && this.pointer[1] < 620 ? 2.5 : 0;
    this.spawn += dt * (0.7 + over + this.gust * 8);
    this.gust = Math.max(0, this.gust - dt);
    while (this.spawn > 1 && this.leaves.length < 60) {
      this.spawn -= 1;
      const [cx, cy] = this.canopies[Math.floor(r() * this.canopies.length)] ?? [700, 400];
      this.leaf(cx + (r() - 0.5) * 60, cy + (r() - 0.5) * 30);
    }
    this.spawn = Math.min(this.spawn, 1);
    for (const leaf of this.leaves) {
      leaf.life += dt;
      leaf.vy = Math.min(26, leaf.vy + 30 * dt);
      leaf.vx += (Math.sin(t * 1.3 + leaf.a) * 10 + 6 - leaf.vx) * dt * 0.8;
      leaf.x += leaf.vx * dt;
      leaf.y += leaf.vy * dt;
      leaf.a += leaf.va * dt;
    }
    this.leaves = this.leaves.filter((l) => l.y < 715 && l.x < RIGHT + 60 && l.life < 40);
    for (const k of this.koi) {
      k.phase += k.dir * k.speed * dt * (1 + k.startle * 5);
      k.startle = Math.max(0, k.startle - dt * 0.6);
    }
    // Fireflies wander near home, drawn to the pointer when it is close.
    for (const f of this.flies) {
      const wx = Math.sin(t * 0.5 + f.phase) * 30, wy = Math.cos(t * 0.37 + f.phase * 1.3) * 20;
      let tx = f.home[0] + wx, ty = f.home[1] + wy;
      if (this.pointer) {
        const d = Math.hypot(this.pointer[0] - f.x, this.pointer[1] - f.y);
        if (d < 160) {
          tx = lerp(tx, this.pointer[0] + Math.cos(t * 2 + f.phase) * 24, 0.75);
          ty = lerp(ty, this.pointer[1] + Math.sin(t * 2.3 + f.phase) * 18, 0.75);
        }
      }
      f.vx += ((tx - f.x) * 0.9 - f.vx) * dt * 1.5;
      f.vy += ((ty - f.y) * 0.9 - f.vy) * dt * 1.5;
      f.x += f.vx * dt;
      f.y += f.vy * dt;
    }
    // The walker climbs to the gate, rests, comes back down, rests at the pond.
    const w = this.walker;
    if (w.look > 0) w.look -= dt;
    if (!w.stopped) {
      if (w.pause > 0) w.pause -= dt;
      else {
        w.t += w.dir * dt / 70;
        if (w.t >= 1 || w.t <= 0) {
          w.t = clamp(w.t);
          w.dir = -w.dir;
          w.pause = 7;
        }
      }
    }
    // Ripples: the ones clicked, and now and then a fish.
    this.nextRipple -= dt;
    if (this.nextRipple < 0) {
      this.nextRipple = 4 + r() * 5;
      const koi = this.koi[Math.floor(r() * this.koi.length)];
      if (koi && r() < 0.6) {
        const [kx, ky] = koiAt(koi);
        this.ripples.push({ x: kx, y: ky, age: 0, garden: true });
      } else {
        this.ripples.push({ x: POND.cx + (r() - 0.5) * POND.rx * 1.2, y: POND.cy + (r() - 0.5) * POND.ry * 0.8, age: 0 });
      }
    }
    for (const rp of this.ripples) rp.age += dt;
    this.ripples = this.ripples.filter((rp) => rp.age < 3);
    this.lanternBoost = this.pointer && LANTERNS.some(([x, y]) => Math.hypot(this.pointer![0] - x, this.pointer![1] - y) < 60)
      ? Math.min(1, this.lanternBoost + dt * 3) : Math.max(0, this.lanternBoost - dt * 2);
  }

  walkerAt(): { x: number; y: number; k: number } {
    const [x, y] = along(STAIR, this.walker.t);
    return { x, y, k: lerp(1.05, 0.62, this.walker.t) };
  }
}

function koiAt(k: Koi): Point {
  return [k.cx + Math.cos(k.phase) * k.rx, k.cy + Math.sin(k.phase) * k.ry];
}

function glow(ctx: CanvasRenderingContext2D, rgb: string, x: number, y: number, r: number, a: number): void {
  const g = ctx.createRadialGradient(x, y, 0, x, y, r);
  g.addColorStop(0, `rgba(${rgb},${a})`);
  g.addColorStop(0.35, `rgba(${rgb},${a * 0.35})`);
  g.addColorStop(1, `rgba(${rgb},0)`);
  ctx.fillStyle = g;
  ctx.fillRect(x - r, y - r, r * 2, r * 2);
}

function drawLife(ctx: CanvasRenderingContext2D, life: Life, p: Palette, t: number): void {
  // The pond: the moon's (or sun's) reflection broken by the water, and ripples.
  ctx.save();
  ctx.beginPath();
  ctx.ellipse(POND.cx, POND.cy, POND.rx - 4, POND.ry - 3, 0, 0, Math.PI * 2);
  ctx.clip();
  for (let i = 0; i < 7; i++) {
    const y = POND.cy - POND.ry + 5 + i * 4;
    const w = (p.dark ? 46 : 30) * (1 - i / 12) * (0.75 + 0.25 * Math.sin(t * 2.2 + i * 1.7));
    const x = POND.cx - 30 + Math.sin(t * 1.4 + i) * 4;
    ctx.fillStyle = `rgba(${p.reflection},${p.dark ? 0.55 : 0.45})`;
    ctx.fillRect(x - w / 2, y, w, 1.6);
  }
  ctx.lineWidth = 1.2;
  const ripple = (rp: Ripple) => {
    const k = rp.age / 3;
    ctx.strokeStyle = p.dark ? `rgba(220,230,255,${0.6 * (1 - k)})` : `rgba(60,70,74,${0.5 * (1 - k)})`;
    for (const ring of [1, 0.6]) {
      ctx.beginPath();
      ctx.ellipse(rp.x, rp.y, 4 + 46 * k * ring, (4 + 46 * k * ring) * 0.22, 0, 0, Math.PI * 2);
      ctx.stroke();
    }
  };
  for (const rp of life.ripples) if (!rp.garden) ripple(rp);
  ctx.restore();
  // The garden pond: koi under the water, and its ripples.
  ctx.save();
  ctx.beginPath();
  ctx.rect(GARDEN_POND.left, GARDEN_POND.top + 4, GARDEN_POND.right - GARDEN_POND.left, GARDEN_POND.bottom - GARDEN_POND.top);
  ctx.clip();
  for (let i = 0; i < 13; i++) {
    const y = GARDEN_POND.top + 7 + i * 4.4;
    const w = (p.dark ? 44 : 28) * (1 - i / 17) * (0.7 + 0.3 * Math.sin(t * 2 + i * 1.9));
    const x = MOON[0] + Math.sin(t * 1.2 + i * 0.8) * 5;
    ctx.fillStyle = `rgba(${p.reflection},${p.dark ? 0.5 : 0.32})`;
    ctx.fillRect(x - w / 2, y, w, 1.5);
  }
  // Glints either side of the reflection, each coming and going on its own.
  ctx.fillStyle = `rgb(${p.reflection})`;
  for (let i = 0; i < 26; i++) {
    const a = Math.sin(t * (1.1 + (i % 5) * 0.23) + i * 2.4);
    if (a < 0.35) continue;
    const row = (i * 7) % 13;
    ctx.globalAlpha = (a - 0.35) * (p.dark ? 1 : 0.6);
    ctx.fillRect(MOON[0] + Math.sin(i * 12.9898) * (34 + row * 5), GARDEN_POND.top + 8 + row * 4.4, 3 + (i % 3) * 2, 1);
  }
  ctx.globalAlpha = 1;
  // The pavilion's lantern on the water below it: a broken streak of its light.
  if (life.lanternsLit) {
    for (let i = 0; i < 9; i++) {
      const w = (p.dark ? 20 : 12) * (1 - i / 11) * (0.6 + 0.4 * Math.sin(t * 2.6 + i * 2.3));
      ctx.fillStyle = `rgba(${p.glow},${(p.dark ? 0.5 : 0.3) * (1 - i / 10)})`;
      ctx.fillRect(PAVILION[0] + Math.sin(t * 1.5 + i * 1.1) * 3 - w / 2, GARDEN_POND.top + 12 + i * 4.6, w, 1.5);
    }
  }
  ctx.globalAlpha = p.dark ? 0.75 : 0.85;
  for (const koi of life.koi) {
    const [kx, ky] = koiAt(koi);
    const heading = Math.atan2(Math.cos(koi.phase) * koi.ry * koi.dir, -Math.sin(koi.phase) * koi.rx * koi.dir);
    const swish = Math.sin(t * (6 + koi.startle * 10) + koi.cx) * 0.35;
    ctx.save();
    ctx.translate(kx, ky);
    ctx.rotate(heading);
    ctx.scale(1, 0.55); // seen from above at a slant
    ctx.fillStyle = koi.white ? p.koi[1] : p.koi[0];
    ctx.beginPath();
    ctx.ellipse(0, 0, 9, 3.4, 0, 0, Math.PI * 2);
    ctx.fill();
    ctx.beginPath();
    ctx.moveTo(-7, 0);
    ctx.lineTo(-14, -4 + swish * 4);
    ctx.lineTo(-13, 4 + swish * 4);
    ctx.closePath();
    ctx.fill();
    ctx.fillStyle = koi.white ? p.koi[0] : p.koi[1];
    ctx.beginPath();
    ctx.ellipse(2.5, 0, 3, 2, 0, 0, Math.PI * 2);
    ctx.fill();
    ctx.restore();
  }
  ctx.globalAlpha = 1;
  for (const rp of life.ripples) if (rp.garden) ripple(rp);
  ctx.restore();

  // The lanterns (the gate's two, the pavilion's), swaying; brighter with the pointer near; out when clicked.
  LANTERNS.forEach(([x, y], i) => {
    const sway = Math.sin(t * 1.4 + i * 2) * 2.2;
    const lx = x + sway, ly = y + 14;
    ctx.strokeStyle = p.gate;
    ctx.lineWidth = 1;
    ctx.beginPath();
    ctx.moveTo(x, y);
    ctx.lineTo(lx, ly - 7);
    ctx.stroke();
    const lit = life.lanternsLit;
    const flicker = 0.85 + 0.15 * Math.sin(t * 9 + i) * Math.sin(t * 3.7 + i * 2);
    if (lit) glow(ctx, p.glow, lx, ly, (i === 2 ? 70 : 46) + life.lanternBoost * 26, (p.dark ? 0.55 : 0.22) * flicker * (1 + life.lanternBoost * 0.6));
    ctx.fillStyle = lit ? p.lantern : p.gate;
    ctx.beginPath();
    ctx.ellipse(lx, ly, 6.5, 8, 0, 0, Math.PI * 2);
    ctx.fill();
    ctx.fillStyle = p.gate;
    ctx.fillRect(lx - 4, ly - 9, 8, 2);
    ctx.fillRect(lx - 4, ly + 7, 8, 2);
    ctx.fillRect(lx - 0.5, ly + 9, 1, 5);
  });
  // The stone lanterns' lights.
  if (p.dark) {
    for (const st of [0.18, 0.55]) {
      const [x, y] = along(STAIR, st);
      const k = lerp(1, 0.75, st);
      glow(ctx, p.glow, x + lerp(52, 30, st), y - 33 * k, 34 * k, 0.32 * (0.9 + 0.1 * Math.sin(t * 5 + st * 9)));
    }
  }

  // The walker: a broad straw hat, a long robe, a lantern on a pole.
  const { x, y, k } = life.walkerAt();
  const w = life.walker;
  const moving = !w.stopped && w.pause <= 0;
  const face = w.dir > 0 ? -1 : 1; // climbing goes up and to the left
  const stride = moving ? Math.sin(t * 6) : 0;
  const bob = moving ? Math.abs(Math.sin(t * 6)) * 1.5 * k : 0;
  ctx.save();
  ctx.translate(x, y - bob);
  ctx.scale(k, k);
  ctx.fillStyle = p.robe;
  ctx.strokeStyle = p.robe;
  ctx.lineCap = "round";
  ctx.lineWidth = 3;
  ctx.beginPath();
  ctx.moveTo(-2, -12);
  ctx.lineTo(-3 + stride * 4, 0);
  ctx.moveTo(2, -12);
  ctx.lineTo(3 - stride * 4, 0);
  ctx.stroke();
  ctx.beginPath();
  ctx.moveTo(-6, -40);
  ctx.quadraticCurveTo(-13 - stride * 2, -22, -12 + stride * 2, -9);
  ctx.lineTo(11 + stride * 2, -9);
  ctx.quadraticCurveTo(12, -24, 6, -40);
  ctx.closePath();
  ctx.fill();
  ctx.fillStyle = p.dark ? "rgba(255,190,120,0.55)" : "rgba(255,255,255,0.35)";
  ctx.fillRect(4, -38, 2, 28); // the robe's edge catching the light
  // The pole and the lantern, held forward; raised when he stops to look.
  const raise = w.look > 0 ? 8 : 0;
  const hx = face * 7, hy = -30;
  const tx = face * 22, ty = -46 - raise;
  ctx.strokeStyle = p.dark ? "#3b2c22" : "#4a3a30";
  ctx.lineWidth = 1.4;
  ctx.beginPath();
  ctx.moveTo(hx, hy);
  ctx.lineTo(tx, ty);
  ctx.stroke();
  const swing = Math.sin(t * 3) * 2;
  const lx = tx + swing, ly = ty + 13;
  ctx.beginPath();
  ctx.moveTo(tx, ty);
  ctx.lineTo(lx, ly - 6);
  ctx.stroke();
  glow(ctx, p.glow, lx, ly, 40, p.dark ? 0.6 : 0.25);
  ctx.fillStyle = p.lantern;
  ctx.beginPath();
  ctx.arc(lx, ly, 5, 0, Math.PI * 2);
  ctx.fill();
  // Head under the hat, and the hat.
  ctx.fillStyle = p.robe;
  ctx.beginPath();
  ctx.arc(0, -43, 4, 0, Math.PI * 2);
  ctx.fill();
  ctx.fillStyle = p.hat;
  ctx.beginPath();
  ctx.moveTo(-17, -45);
  ctx.quadraticCurveTo(0, -60, 17, -45);
  ctx.quadraticCurveTo(0, -42, -17, -45);
  ctx.fill();
  ctx.restore();

  // Falling leaves.
  for (const leaf of life.leaves) {
    const path = new Path2D();
    mapleLeaf(path, 0, 0, leaf.r, 0);
    ctx.save();
    ctx.translate(leaf.x, leaf.y);
    ctx.rotate(leaf.a);
    ctx.scale(1, 0.55 + 0.45 * Math.abs(Math.sin(leaf.a * 1.7)));
    ctx.globalAlpha = leaf.y > 680 ? clamp((715 - leaf.y) / 35) : 1;
    ctx.fillStyle = leaf.colour;
    ctx.fill(path);
    ctx.restore();
  }
  // Fireflies and will-o'-the-wisps at night; ink birds crossing the sky by day.
  if (p.dark) {
    // Now and then a shooting star, in the open sky above the mountains and the clouds.
    const period = 23, n = Math.floor(t / period), q = (t - n * period - 14) / 0.9;
    if (q > 0 && q < 1) {
      const pick = random(n * 7919 + 13);
      const sx = lerp(-900, 700, pick()), sy = 78 + pick() * 40, dir = pick() < 0.5 ? -1 : 1;
      const ex = sx + dir * 190, ey = sy + 62;
      if (life.skyline(ex) > ey + 12 && Math.hypot(lerp(sx, ex, 0.5) - MOON[0], lerp(sy, ey, 0.5) - MOON[1]) > 190) {
        const head = q * q * (3 - 2 * q), tail = Math.max(0, head - 0.32);
        const hx = lerp(sx, ex, head), hy = lerp(sy, ey, head);
        const trail = ctx.createLinearGradient(lerp(sx, ex, tail), lerp(sy, ey, tail), hx, hy);
        trail.addColorStop(0, "rgba(255,246,220,0)");
        trail.addColorStop(1, `rgba(255,246,220,${0.9 * Math.sin(q * Math.PI)})`);
        ctx.strokeStyle = trail;
        ctx.lineWidth = 1.5;
        ctx.lineCap = "round";
        ctx.beginPath();
        ctx.moveTo(lerp(sx, ex, tail), lerp(sy, ey, tail));
        ctx.lineTo(hx, hy);
        ctx.stroke();
        glow(ctx, "255,246,220", hx, hy, 7, 0.7 * Math.sin(q * Math.PI));
      }
    }
    for (const f of life.flies) {
      const a = 0.45 + 0.55 * Math.max(0, Math.sin(t * 2.1 + f.phase * 3));
      glow(ctx, f.colour === p.flies[2] ? "255,224,138" : "120,210,255", f.x, f.y, 12, 0.5 * a);
      ctx.fillStyle = f.colour;
      ctx.globalAlpha = a;
      ctx.beginPath();
      ctx.arc(f.x, f.y, 1.8, 0, Math.PI * 2);
      ctx.fill();
      ctx.globalAlpha = 1;
    }
  } else {
    const period = 26, phase = t % period;
    if (phase < 18) {
      const n = Math.floor(t / period);
      for (let i = 0; i < 4; i++) {
        const bx = lerp(1040, 380, phase / 18) + i * 26 + (i % 2) * 8;
        const by = 120 + (n % 3) * 30 + i * 9 + Math.sin(t * 1.5 + i) * 4;
        const flap = Math.sin(t * 7 + i * 1.3) * 5;
        ctx.strokeStyle = p.ink;
        ctx.lineWidth = 1.6;
        ctx.beginPath();
        ctx.moveTo(bx - 9, by - flap);
        ctx.quadraticCurveTo(bx - 4, by - 3, bx, by);
        ctx.quadraticCurveTo(bx + 4, by - 3, bx + 9, by - flap);
        ctx.stroke();
      }
    }
  }
}

// ---------------------------------------------------------------- running it

export type SceneMotion = "animated" | "still";

export interface SceneHandle {
  setDark: (dark: boolean) => void;
  setMotion: (motion: SceneMotion) => void;
  destroy: () => void;
}

/** Build the scene inside *box* (positioned by CSS) and keep it sized, themed, moving and listening. */
export function startPaperScene(box: HTMLElement, dark: boolean, motion: SceneMotion): SceneHandle {
  const REDUCED = "(prefers-reduced-motion: reduce)";
  const reduced = window.matchMedia(REDUCED);
  // Kept from the change event, and checked again about once a second: a list made earlier has been seen to
  // miss the change (emulated media in Chromium).
  let calm = reduced.matches;
  let checked = 0;
  let palette = dark ? NIGHT : DAY;
  let life: Life | null = null;
  let lit: Palette | null = null; // the palette life was last set up for
  let stage: HTMLElement | null = null;
  let fx: Surface | null = null;
  let parts: { el: HTMLElement; depth: number }[] = [];
  let size = { w: 0, h: 0, s: 1, dpr: 1, ox: 0, oy: 0 };
  let frame = 0;
  let last = 0;
  let resizeTimer = 0;
  const started = performance.now();
  const tilt = { x: 0, y: 0, tx: 0, ty: 0, pointer: false };
  const moving = () => motion === "animated" && !calm && document.visibilityState === "visible";

  const toDesign = (clientX: number, clientY: number): Point => {
    const rect = box.getBoundingClientRect();
    return [(clientX - rect.left - size.ox) / size.s, (clientY - rect.top - size.oy) / size.s];
  };

  const rebuild = () => {
    const rect = box.getBoundingClientRect();
    if (rect.width < 20 || rect.height < 20) return;
    // The live canvas follows the same cap on its pixels as the paper layers (see build).
    const dpr = Math.min(2, window.devicePixelRatio || 1, Math.sqrt(2e6 / ((rect.width + 2 * MARGIN) * (rect.height + 2 * MARGIN))));
    const f = fit(rect.width, rect.height);
    size = { w: rect.width, h: rect.height, s: f.s, dpr, ox: f.ox, oy: f.oy };
    const built = build(palette, rect.width, rect.height, dpr);
    // The layers go on a stage of their own: while the box changes size, the stage is stretched to the new fit
    // (follow), and the scene drawn for the new size fades in over it.
    const next = document.createElement("div");
    next.className = "paper-stage";
    parts = [];
    built.layers.forEach((layer) => {
      const el = document.createElement("div");
      el.className = layer.mist ? "paper-layer paper-mist" : "paper-layer";
      if (layer.mist) el.style.setProperty("--drift", `${layer.speed}s`);
      el.appendChild(layer.canvas);
      const at = layer.rect ?? { left: 0, top: 0, width: rect.width + 2 * MARGIN, height: rect.height + 2 * MARGIN };
      Object.assign(layer.canvas.style, { position: "absolute", left: `${at.left}px`, top: `${at.top}px`,
        width: `${(layer.mist ? 2 : 1) * at.width}px`, height: `${at.height}px` });
      next.appendChild(el);
      parts.push({ el, depth: layer.depth });
      // The live canvas sits between the hill and the foreground.
      if (layer.twinkle) {
        layer.canvas.classList.add("paper-twinkle");
        layer.canvas.style.setProperty("--twinkle", `${layer.twinkle}s`);
      }
      if (layer.sway) {
        // Sways about a point of its own (the willow's crown): the strands below swing, the crown hardly moves.
        layer.canvas.classList.add("paper-sway");
        layer.canvas.style.transformOrigin = `${MARGIN + size.ox + layer.sway[0] * size.s - at.left}px ${MARGIN + size.oy + layer.sway[1] * size.s - at.top}px`;
      }
      if (layer.live) {
        fx = surface((rect.width + 2 * MARGIN) * dpr, (rect.height + 2 * MARGIN) * dpr);
        fx.canvas.style.width = `${rect.width + 2 * MARGIN}px`;
        fx.canvas.style.height = `${rect.height + 2 * MARGIN}px`;
        const holder = document.createElement("div");
        holder.className = "paper-layer";
        fx.canvas.className = "paper-live";
        holder.appendChild(fx.canvas);
        next.appendChild(holder);
        parts.push({ el: holder, depth: layer.depth });
      }
    });
    const old = stage;
    stage = next;
    // Only the stage on show stays under the new one; one still fading out from an earlier change goes now.
    for (const child of [...box.children]) if (child !== old) child.remove();
    box.appendChild(next);
    if (old && !calm && document.visibilityState === "visible") {
      next.animate([{ opacity: 0 }, { opacity: 1 }], { duration: 420, easing: "ease-out" }).finished
        .then(() => old.remove(), () => undefined);
    } else old?.remove();
    if (life && lit === palette) life.resize(built.canopies);
    else if (life) life.reset(palette, built.canopies);
    else life = new Life(palette, built.canopies);
    life.skyline = built.skyline;
    lit = palette;
    box.classList.toggle("still", !moving());
    applyTilt();
    paint(performance.now());
  };

  const applyTilt = () => {
    for (const { el, depth } of parts) {
      el.style.transform = `translate3d(${(-MARGIN + tilt.x * depth * 22).toFixed(2)}px, ${(-MARGIN + tilt.y * depth * 10).toFixed(2)}px, 0)`;
    }
  };

  const paint = (now: number) => {
    if (!fx || !life) return;
    const t = moving() ? (now - started) / 1000 : 12;
    const c = fx.ctx;
    c.setTransform(1, 0, 0, 1, 0, 0);
    c.clearRect(0, 0, fx.canvas.width, fx.canvas.height);
    const k = size.s * size.dpr;
    c.setTransform(k, 0, 0, k, (size.ox + MARGIN) * size.dpr, (size.oy + MARGIN) * size.dpr);
    drawLife(c, life, palette, t);
  };

  const loop = (now: number) => {
    frame = 0;
    if (now - checked > 1000) {
      checked = now;
      if (window.matchMedia(REDUCED).matches !== calm) return onReduced();
    }
    if (!moving()) return;
    const dt = Math.min(0.1, (now - last) / 1000);
    if (now - last >= 1000 / FPS - 2) {
      last = now;
      life?.step(dt, (now - started) / 1000);
      // Ease the parallax toward the pointer; with no pointer, breathe a little.
      const t = (now - started) / 1000;
      const tx = tilt.pointer ? tilt.tx : Math.sin(t * 0.21) * 0.3;
      const ty = tilt.pointer ? tilt.ty : Math.cos(t * 0.17) * 0.15;
      tilt.x += (tx - tilt.x) * 0.08;
      tilt.y += (ty - tilt.y) * 0.08;
      applyTilt();
      paint(now);
    }
    frame = requestAnimationFrame(loop);
  };

  const kick = () => {
    if (frame) cancelAnimationFrame(frame);
    frame = 0;
    box.classList.toggle("still", !moving());
    last = performance.now();
    if (!moving()) {
      tilt.x = tilt.y = tilt.tx = tilt.ty = 0;
      applyTilt();
    }
    paint(performance.now());
    if (moving()) frame = requestAnimationFrame(loop);
  };

  const onMove = (e: PointerEvent) => {
    if (!moving()) return;
    const rect = box.getBoundingClientRect();
    tilt.tx = clamp((e.clientX - (rect.left + rect.width / 2)) / (rect.width / 2), -1.4, 1.4);
    tilt.ty = clamp((e.clientY - (rect.top + rect.height / 2)) / (rect.height / 2), -1.4, 1.4);
    tilt.pointer = true;
    const inside = e.clientX >= rect.left && e.clientX <= rect.right && e.clientY >= rect.top && e.clientY <= rect.bottom;
    if (life) life.pointer = inside ? toDesign(e.clientX, e.clientY) : null;
    box.style.cursor = inside && life && hit(toDesign(e.clientX, e.clientY)) ? "pointer" : "";
  };
  const onLeave = () => {
    tilt.pointer = false;
    if (life) life.pointer = null;
  };

  /** What a click at this design point would touch. */
  const hit = ([x, y]: Point): "pond" | "koi" | "walker" | "lanterns" | "grove" | null => {
    if (!life) return null;
    const w = life.walkerAt();
    if (Math.hypot(x - w.x, y - (w.y - 30 * w.k)) < 34 * w.k) return "walker";
    if (LANTERNS.some(([lx, ly]) => Math.hypot(x - lx, y - ly - 14) < 22)) return "lanterns";
    if (((x - POND.cx) / POND.rx) ** 2 + ((y - POND.cy) / POND.ry) ** 2 < 1.1) return "pond";
    if (inGardenPond(x, y)) return "koi";
    if (x > 500 && x < RIGHT && y > 180 && y < 600) return "grove";
    return null;
  };
  const onClick = (e: MouseEvent) => {
    if (!life || !moving()) return;
    const at = toDesign(e.clientX, e.clientY);
    const what = hit(at);
    if (what === "pond") life.ripples.push({ x: at[0], y: at[1], age: 0 });
    else if (what === "koi") life.startle(at[0], at[1]);
    else if (what === "walker") {
      life.walker.stopped = !life.walker.stopped;
      life.walker.look = life.walker.stopped ? 1e9 : 0;
    } else if (what === "lanterns") life.lanternsLit = !life.lanternsLit;
    else if (what === "grove") {
      for (let i = 0; i < 14; i++) life.leaf(at[0], at[1], true);
      life.gust = 1.2;
    }
    // What the last click did, and the lanterns' state, readable from the page (the tests use them).
    box.dataset.touched = what ?? "air";
    box.dataset.lanterns = life.lanternsLit ? "lit" : "out";
    if (!what) { // the air: fireflies scatter, a breath of wind
      for (const f of life.flies) {
        const d = Math.hypot(f.x - at[0], f.y - at[1]);
        if (d < 140) {
          f.vx += ((f.x - at[0]) / (d || 1)) * 120;
          f.vy += ((f.y - at[1]) / (d || 1)) * 120;
        }
      }
      life.gust = 0.6;
    }
  };

  /** Stretch the scene on show to the box's new size at once (the side bar closing, a window resized), so it
   *  never jumps; the scene drawn sharp for that size replaces it once the size settles. */
  const follow = () => {
    if (!stage || !size.w) return;
    const rect = box.getBoundingClientRect();
    if (rect.width < 20 || rect.height < 20) return;
    const f = fit(rect.width, rect.height);
    const k = f.s / size.s;
    stage.style.transform = `translate(${(f.ox - size.ox * k).toFixed(2)}px, ${(f.oy - size.oy * k).toFixed(2)}px) scale(${k.toFixed(4)})`;
  };

  const observer = new ResizeObserver(() => {
    // Observing reports the size it starts at, and other changes can come back to the size drawn: nothing to do.
    const rect = box.getBoundingClientRect();
    if (parts.length && Math.abs(rect.width - size.w) < 0.5 && Math.abs(rect.height - size.h) < 0.5) {
      window.clearTimeout(resizeTimer);
      if (stage) stage.style.transform = "";
      return;
    }
    follow();
    window.clearTimeout(resizeTimer);
    resizeTimer = window.setTimeout(rebuild, parts.length ? 150 : 0);
  });
  observer.observe(box);
  window.addEventListener("pointermove", onMove, { passive: true });
  document.documentElement.addEventListener("pointerleave", onLeave);
  box.addEventListener("click", onClick);
  document.addEventListener("visibilitychange", kick);
  const onReduced = () => {
    calm = window.matchMedia(REDUCED).matches;
    kick();
  };
  reduced.addEventListener("change", onReduced);
  rebuild();
  kick();
  return {
    setDark: (value) => {
      const next = value ? NIGHT : DAY;
      if (next === palette) return;
      palette = next;
      rebuild();
    },
    setMotion: (value) => {
      motion = value;
      kick();
    },
    destroy: () => {
      if (frame) cancelAnimationFrame(frame);
      window.clearTimeout(resizeTimer);
      observer.disconnect();
      window.removeEventListener("pointermove", onMove);
      document.documentElement.removeEventListener("pointerleave", onLeave);
      box.removeEventListener("click", onClick);
      document.removeEventListener("visibilitychange", kick);
      reduced.removeEventListener("change", onReduced);
      box.replaceChildren();
    },
  };
}
