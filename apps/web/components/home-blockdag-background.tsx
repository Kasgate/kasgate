"use client";

import { useEffect, useRef } from "react";

type Column = {
  id: number;
  x: number;
  yPx: Float32Array;
  parents: Int8Array;
  parentCount: Uint8Array;
};

type GlowSlot = {
  active: boolean;
  col: Column | null;
  colId: number;
  row: number;
  start: number;
  duration: number;
};

type PulseSlot = {
  active: boolean;
  parentCol: Column | null;
  parentColId: number;
  parentRow: number;
  childCol: Column | null;
  childColId: number;
  childRow: number;
  start: number;
  duration: number;
};

const SPEED = 12;
const MAX_DT_SEC = 0.05;
const MAX_PARENTS_PER_NODE = 3;
const MAX_GLOW_SLOTS = 2;
const MAX_PULSE_SLOTS = 3;

const EDGE_COLOR = "rgba(22, 120, 95, 0.21)";
const NODE_FILL = "rgba(22, 120, 95, 0.13)";
const NODE_STROKE = "rgba(22, 120, 95, 0.39)";
const PULSE_TRAIL_COLOR = "rgb(26, 150, 118)";
const PULSE_HALO_COLOR = "rgb(42, 184, 146)";
const PULSE_CORE_COLOR = "rgb(20, 134, 104)";
const GLOW_HALO_COLOR = "rgb(42, 184, 146)";
const GLOW_FILL_COLOR = "rgb(38, 174, 136)";
const GLOW_STROKE_COLOR = "rgb(18, 112, 87)";

function easeInOut(t: number): number {
  return t < 0.5 ? 2 * t * t : 1 - ((-2 * t + 2) * (-2 * t + 2)) / 2;
}

function cubicAt(p0: number, p1: number, p2: number, p3: number, t: number): number {
  const u = 1 - t;
  return u * u * u * p0 + 3 * u * u * t * p1 + 3 * u * t * t * p2 + t * t * t * p3;
}

function createCenteredRoundedSquarePath(size: number, radius: number): Path2D {
  const path = new Path2D();
  const half = size / 2;
  const x = -half;
  const y = -half;
  path.moveTo(x + radius, y);
  path.arcTo(x + size, y, x + size, y + size, radius);
  path.arcTo(x + size, y + size, x, y + size, radius);
  path.arcTo(x, y + size, x, y, radius);
  path.arcTo(x, y, x + size, y, radius);
  path.closePath();
  return path;
}

export function HomeBlockDagBackground() {
  const canvasRef = useRef<HTMLCanvasElement>(null);

  useEffect(() => {
    const canvas = canvasRef.current;
    const host = canvas?.parentElement;
    if (!canvas || !host) return;
    const ctx = canvas.getContext("2d");
    if (!ctx) return;

    const motion = window.matchMedia("(prefers-reduced-motion: reduce)");
    let seed = 0x4b415350;
    const random = () => {
      seed = (Math.imul(seed, 1664525) + 1013904223) >>> 0;
      return seed / 4294967296;
    };

    let width = 0;
    let height = 0;
    let dpr = 1;
    let spacing = 140;
    let rows = 5;
    let isMobile = false;
    let maxGlows = MAX_GLOW_SLOTS;
    let maxPulses = MAX_PULSE_SLOTS;
    let nextColId = 1;

    // Prebuilt node paths (updated only on resize)
    let baseNodePath = createCenteredRoundedSquarePath(14, 3.5);
    let glowHaloPath = createCenteredRoundedSquarePath(23, 7);
    let glowInnerPath = createCenteredRoundedSquarePath(15, 3.5);

    // Pre-allocated pools to avoid per-frame allocations
    const columns: Column[] = [];
    const glowPool: GlowSlot[] = Array.from({ length: MAX_GLOW_SLOTS }, () => ({
      active: false,
      col: null,
      colId: 0,
      row: 0,
      start: 0,
      duration: 1000,
    }));
    const pulsePool: PulseSlot[] = Array.from({ length: MAX_PULSE_SLOTS }, () => ({
      active: false,
      parentCol: null,
      parentColId: 0,
      parentRow: 0,
      childCol: null,
      childColId: 0,
      childRow: 0,
      start: 0,
      duration: 1000,
    }));
    const candidateCols = new Int32Array(32);

    let nextGlowAt = 0;
    let nextPulseAt = 0;
    let frame = 0;
    let last = 0;
    let visible = false;
    let disposed = false;

    const fillColumnYs = (col: Column) => {
      for (let i = 0; i < rows; i++) {
        col.yPx[i] = ((i + 0.3 + random() * 0.4) / rows) * height;
      }
    };

    const link = (child: Column, parent: Column) => {
      const count = rows;
      for (let i = 0; i < count; i++) {
        const base = i * MAX_PARENTS_PER_NODE;
        if (isMobile) {
          // Fewer edges on mobile (1 to 2 links per node)
          const links = random() < 0.45 ? 1 : 2;
          const p0 = Math.max(0, Math.min(count - 1, i + (random() < 0.5 ? 0 : i > 0 ? -1 : 1)));
          child.parents[base] = p0;
          if (links === 2 && count > 1) {
            const p1 = p0 < count - 1 ? p0 + 1 : p0 - 1;
            child.parents[base + 1] = p1;
            child.parentCount[i] = 2;
          } else {
            child.parentCount[i] = 1;
          }
        } else {
          const start = Math.max(0, Math.min(count - 3, i === count - 1 ? i - 2 : i - 1 + (random() < 0.5 ? 0 : 1)));
          const links = random() < 0.5 ? 2 : 3;
          if (links === 2) {
            if (i > start + 1) {
              child.parents[base] = start + 1;
              child.parents[base + 1] = start + 2;
            } else {
              child.parents[base] = start;
              child.parents[base + 1] = start + 1;
            }
            child.parentCount[i] = 2;
          } else {
            child.parents[base] = start;
            child.parents[base + 1] = start + 1;
            child.parents[base + 2] = start + 2;
            child.parentCount[i] = 3;
          }
        }
      }
    };

    const makeColumn = (x: number): Column => {
      const col: Column = {
        id: nextColId++,
        x,
        yPx: new Float32Array(rows),
        parents: new Int8Array(rows * MAX_PARENTS_PER_NODE),
        parentCount: new Uint8Array(rows),
      };
      fillColumnYs(col);
      return col;
    };

    const clearActivity = () => {
      for (let i = 0; i < MAX_GLOW_SLOTS; i++) {
        glowPool[i]!.active = false;
        glowPool[i]!.col = null;
      }
      for (let i = 0; i < MAX_PULSE_SLOTS; i++) {
        pulsePool[i]!.active = false;
        pulsePool[i]!.parentCol = null;
        pulsePool[i]!.childCol = null;
      }
      nextGlowAt = 0;
      nextPulseAt = 0;
    };

    const countActiveGlows = () => {
      let n = 0;
      for (let i = 0; i < maxGlows; i++) if (glowPool[i]!.active) n++;
      return n;
    };

    const countActivePulses = () => {
      let n = 0;
      for (let i = 0; i < maxPulses; i++) if (pulsePool[i]!.active) n++;
      return n;
    };

    const spawnGlow = (now: number, targetCol: Column | null, targetRow: number) => {
      if (countActiveGlows() >= maxGlows) return;
      let col = targetCol;
      let row = targetRow;
      if (!col) {
        let candCount = 0;
        for (let c = 0; c < columns.length && candCount < candidateCols.length; c++) {
          const cx = columns[c]!.x;
          if (cx > 24 && cx < width - 24) {
            candidateCols[candCount++] = c;
          }
        }
        if (candCount === 0) return;
        col = columns[candidateCols[Math.floor(random() * candCount)]!]!;
        row = Math.floor(random() * rows);
      }
      for (let i = 0; i < maxGlows; i++) {
        const g = glowPool[i]!;
        if (g.active && g.colId === col.id && g.row === row) return;
      }
      for (let i = 0; i < maxGlows; i++) {
        const g = glowPool[i]!;
        if (!g.active) {
          g.active = true;
          g.col = col;
          g.colId = col.id;
          g.row = row;
          g.start = now;
          g.duration = 950 + random() * 250;
          return;
        }
      }
    };

    const spawnPulse = (now: number) => {
      if (countActivePulses() >= maxPulses || columns.length < 2) return;
      let candCount = 0;
      for (let c = 1; c < columns.length && candCount < candidateCols.length; c++) {
        const parent = columns[c - 1]!;
        const child = columns[c]!;
        if (parent.x > -10 && child.x < width + 10) {
          candidateCols[candCount++] = c;
        }
      }
      if (candCount === 0) return;
      const c = candidateCols[Math.floor(random() * candCount)]!;
      const parent = columns[c - 1]!;
      const child = columns[c]!;
      const childRow = Math.floor(random() * rows);
      const pCount = child.parentCount[childRow] ?? 0;
      if (pCount === 0) return;
      const parentRow = child.parents[childRow * MAX_PARENTS_PER_NODE + Math.floor(random() * pCount)] ?? 0;

      for (let i = 0; i < maxPulses; i++) {
        const p = pulsePool[i]!;
        if (
          p.active &&
          p.parentColId === parent.id &&
          p.parentRow === parentRow &&
          p.childColId === child.id &&
          p.childRow === childRow
        ) {
          return;
        }
      }
      for (let i = 0; i < maxPulses; i++) {
        const p = pulsePool[i]!;
        if (!p.active) {
          p.active = true;
          p.parentCol = parent;
          p.parentColId = parent.id;
          p.parentRow = parentRow;
          p.childCol = child;
          p.childColId = child.id;
          p.childRow = childRow;
          p.start = now;
          p.duration = 950 + random() * 350;
          return;
        }
      }
    };

    const draw = (now: number, allowActivity: boolean) => {
      ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
      ctx.globalAlpha = 1;
      ctx.clearRect(0, 0, width, height);

      // Base DAG edges (sub-pixel Bezier curves)
      ctx.lineWidth = 1.15;
      ctx.strokeStyle = EDGE_COLOR;
      ctx.beginPath();
      for (let c = 1; c < columns.length; c++) {
        const parent = columns[c - 1]!;
        const child = columns[c]!;
        if (child.x < -24 || parent.x > width + 24) continue;
        const x1 = parent.x;
        const x2 = child.x;
        const mid = (x1 + x2) * 0.5;
        for (let i = 0; i < rows; i++) {
          const y2 = child.yPx[i]!;
          const pCount = child.parentCount[i]!;
          const base = i * MAX_PARENTS_PER_NODE;
          for (let k = 0; k < pCount; k++) {
            const y1 = parent.yPx[child.parents[base + k]!]!;
            ctx.moveTo(x1, y1);
            ctx.bezierCurveTo(mid, y1, mid, y2, x2, y2);
          }
        }
      }
      ctx.stroke();

      // Faint eased traveling edge pulses from parent toward newer child block
      if (allowActivity) {
        for (let i = 0; i < maxPulses; i++) {
          const pulse = pulsePool[i]!;
          if (!pulse.active) continue;
          const parent = pulse.parentCol;
          const child = pulse.childCol;
          if (!parent || !child || parent.id !== pulse.parentColId || child.id !== pulse.childColId) {
            pulse.active = false;
            continue;
          }
          const rawT = (now - pulse.start) / pulse.duration;
          if (rawT < 0 || rawT > 1) continue;
          const t = easeInOut(rawT);
          const envelope = easeInOut(rawT < 0.5 ? rawT * 2 : (1 - rawT) * 2);

          const x1 = parent.x;
          const y1 = parent.yPx[pulse.parentRow]!;
          const x2 = child.x;
          const y2 = child.yPx[pulse.childRow]!;
          const mid = (x1 + x2) * 0.5;

          const t0 = t > 0.16 ? t - 0.16 : 0;
          ctx.beginPath();
          for (let s = 0; s <= 5; s++) {
            const ts = t0 + ((t - t0) * s) * 0.2;
            const px = cubicAt(x1, mid, mid, x2, ts);
            const py = cubicAt(y1, y1, y2, y2, ts);
            if (s === 0) ctx.moveTo(px, py);
            else ctx.lineTo(px, py);
          }
          ctx.lineWidth = 2;
          ctx.strokeStyle = PULSE_TRAIL_COLOR;
          ctx.globalAlpha = 0.36 * envelope;
          ctx.stroke();

          const hx = cubicAt(x1, mid, mid, x2, t);
          const hy = cubicAt(y1, y1, y2, y2, t);
          ctx.beginPath();
          ctx.arc(hx, hy, 5.5, 0, Math.PI * 2);
          ctx.fillStyle = PULSE_HALO_COLOR;
          ctx.globalAlpha = 0.18 * envelope;
          ctx.fill();

          ctx.beginPath();
          ctx.arc(hx, hy, 2.4, 0, Math.PI * 2);
          ctx.fillStyle = PULSE_CORE_COLOR;
          ctx.globalAlpha = 0.58 * envelope;
          ctx.fill();
        }
        ctx.globalAlpha = 1;
      }

      // Base DAG block nodes using prebuilt Path2D at sub-pixel positions
      ctx.fillStyle = NODE_FILL;
      ctx.strokeStyle = NODE_STROKE;
      ctx.lineWidth = 1.15;
      for (let c = 0; c < columns.length; c++) {
        const col = columns[c]!;
        if (col.x < -24 || col.x > width + 24) continue;
        for (let r = 0; r < rows; r++) {
          ctx.setTransform(dpr, 0, 0, dpr, col.x * dpr, col.yPx[r]! * dpr);
          ctx.fill(baseNodePath);
          ctx.stroke(baseNodePath);
        }
      }

      // Soft emerald lit block glows (smooth easeInOut over ~1s)
      if (allowActivity) {
        ctx.lineWidth = 1.35;
        for (let i = 0; i < maxGlows; i++) {
          const glow = glowPool[i]!;
          if (!glow.active) continue;
          const col = glow.col;
          if (!col || col.id !== glow.colId) {
            glow.active = false;
            continue;
          }
          if (col.x < -24 || col.x > width + 24) continue;
          const rawT = (now - glow.start) / glow.duration;
          if (rawT < 0 || rawT > 1) continue;
          const intensity = easeInOut(rawT < 0.5 ? rawT * 2 : (1 - rawT) * 2);

          ctx.setTransform(dpr, 0, 0, dpr, col.x * dpr, col.yPx[glow.row]! * dpr);

          ctx.fillStyle = GLOW_HALO_COLOR;
          ctx.globalAlpha = 0.16 * intensity;
          ctx.fill(glowHaloPath);

          ctx.fillStyle = GLOW_FILL_COLOR;
          ctx.globalAlpha = 0.36 * intensity;
          ctx.fill(glowInnerPath);

          ctx.strokeStyle = GLOW_STROKE_COLOR;
          ctx.globalAlpha = 0.62 * intensity;
          ctx.stroke(glowInnerPath);
        }
      }
      ctx.globalAlpha = 1;
      ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
    };

    const resize = (entryWidth?: number, entryHeight?: number) => {
      const nextWidth = Math.max(1, entryWidth || canvas.clientWidth || window.innerWidth);
      const nextHeight = Math.max(1, entryHeight || canvas.clientHeight || window.innerHeight);
      isMobile = nextWidth < 640;
      dpr = Math.min(window.devicePixelRatio || 1, 2);
      width = nextWidth;
      height = nextHeight;
      canvas.width = Math.round(width * dpr);
      canvas.height = Math.round(height * dpr);

      // Fewer nodes, edges, and pulses on mobile while preserving full 60fps
      rows = isMobile ? 3 : 5;
      maxGlows = isMobile ? 1 : MAX_GLOW_SLOTS;
      maxPulses = isMobile ? 2 : MAX_PULSE_SLOTS;
      const nodeSize = isMobile ? 12 : 14;
      const radius = isMobile ? 3 : 3.5;
      baseNodePath = createCenteredRoundedSquarePath(nodeSize, radius);
      glowHaloPath = createCenteredRoundedSquarePath(nodeSize + 9, radius + 3.5);
      glowInnerPath = createCenteredRoundedSquarePath(nodeSize + 1, radius);

      spacing = Math.max(isMobile ? 128 : 155, width / (isMobile ? 2.9 : 8));
      columns.length = 0;
      clearActivity();
      nextColId = 1;
      seed = 0x4b415350;

      for (let x = -spacing; x <= width + spacing; x += spacing) {
        const col = makeColumn(x);
        const previous = columns[columns.length - 1];
        if (previous) link(col, previous);
        columns.push(col);
      }
      for (let i = 0; i < 2; i++) {
        const previous = columns[columns.length - 1]!;
        const col = makeColumn(previous.x + spacing);
        link(col, previous);
        columns.push(col);
      }
    };

    const stop = () => {
      if (frame) cancelAnimationFrame(frame);
      frame = 0;
      last = 0;
    };

    const tick = (now: number) => {
      frame = 0;
      if (disposed || !visible || document.hidden || motion.matches) return;

      const dtSec = last > 0 ? Math.min((now - last) * 0.001, MAX_DT_SEC) : 1 / 60;
      last = now;
      const dx = dtSec * SPEED;

      for (let c = 0; c < columns.length; c++) {
        columns[c]!.x += dx;
      }

      if (columns.length > 1 && columns[0]!.x > -20) {
        const recycled = columns.pop()!;
        recycled.id = nextColId++;
        recycled.x = columns[0]!.x - spacing;
        fillColumnYs(recycled);
        recycled.parentCount.fill(0);
        columns.unshift(recycled);
        link(columns[1]!, recycled);
      }

      // Advance active pulses and glows in place (zero allocations)
      for (let i = 0; i < maxPulses; i++) {
        const pulse = pulsePool[i]!;
        if (!pulse.active) continue;
        if (now - pulse.start >= pulse.duration) {
          const child = pulse.childCol;
          const childRow = pulse.childRow;
          const childId = pulse.childColId;
          pulse.active = false;
          pulse.parentCol = null;
          pulse.childCol = null;
          if (child && child.id === childId && random() < 0.6) {
            spawnGlow(now, child, childRow);
          }
        }
      }
      for (let i = 0; i < maxGlows; i++) {
        const glow = glowPool[i]!;
        if (glow.active && now - glow.start >= glow.duration) {
          glow.active = false;
          glow.col = null;
        }
      }

      if (!nextPulseAt) nextPulseAt = now + 260;
      if (!nextGlowAt) nextGlowAt = now + 420;
      if (now >= nextPulseAt) {
        spawnPulse(now);
        nextPulseAt = now + (isMobile ? 900 + random() * 750 : 680 + random() * 620);
      }
      if (now >= nextGlowAt) {
        spawnGlow(now, null, 0);
        nextGlowAt = now + (isMobile ? 1150 + random() * 850 : 880 + random() * 720);
      }

      draw(now, true);
      frame = requestAnimationFrame(tick);
    };

    const sync = () => {
      stop();
      if (motion.matches) {
        clearActivity();
        draw(0, false);
        return;
      }
      draw(performance.now(), visible && !document.hidden);
      if (!disposed && visible && !document.hidden) {
        frame = requestAnimationFrame(tick);
      }
    };

    let resizeTimer = 0;
    const resizeObserver = new ResizeObserver((entries) => {
      const rect = entries[0]?.contentRect;
      const w = rect?.width;
      const h = rect?.height;
      window.clearTimeout(resizeTimer);
      resizeTimer = window.setTimeout(() => {
        resize(w, h);
        draw(performance.now(), !motion.matches);
      }, 100);
    });
    const intersection = new IntersectionObserver((entries) => {
      visible = entries.some((entry) => entry.isIntersecting);
      sync();
    });

    resize();
    draw(0, false);
    resizeObserver.observe(canvas);
    intersection.observe(host);
    document.addEventListener("visibilitychange", sync);
    motion.addEventListener("change", sync);

    return () => {
      disposed = true;
      stop();
      window.clearTimeout(resizeTimer);
      resizeObserver.disconnect();
      intersection.disconnect();
      document.removeEventListener("visibilitychange", sync);
      motion.removeEventListener("change", sync);
    };
  }, []);

  return (
    <div className="home-blockdag" aria-hidden="true" data-home-blockdag="">
      <canvas ref={canvasRef} />
    </div>
  );
}
