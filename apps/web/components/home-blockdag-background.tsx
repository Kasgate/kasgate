"use client";

import { useEffect, useRef } from "react";

type Column = {
  id: number;
  x: number;
  ys: number[];
  parents: number[][];
};

type BlockGlow = {
  colId: number;
  row: number;
  start: number;
  duration: number;
};

type EdgePulse = {
  parentColId: number;
  parentRow: number;
  childColId: number;
  childRow: number;
  start: number;
  duration: number;
};

const FRAME_MS = 1000 / 24;
const SPEED = 12;
const MAX_GLOWS = 2;
const MAX_PULSES = 3;

function cubicAt(p0: number, p1: number, p2: number, p3: number, t: number): number {
  const u = 1 - t;
  return u * u * u * p0 + 3 * u * u * t * p1 + 3 * u * t * t * p2 + t * t * t * p3;
}

function roundedSquarePath(ctx: CanvasRenderingContext2D, cx: number, cy: number, size: number, radius: number) {
  const half = size / 2;
  const x = cx - half;
  const y = cy - half;
  ctx.moveTo(x + radius, y);
  ctx.arcTo(x + size, y, x + size, y + size, radius);
  ctx.arcTo(x + size, y + size, x, y + size, radius);
  ctx.arcTo(x, y + size, x, y, radius);
  ctx.arcTo(x, y, x + size, y, radius);
  ctx.closePath();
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
    let spacing = 110;
    let rows = 4;
    let nodeSize = 14;
    let nextColId = 1;
    let columns: Column[] = [];
    let glows: BlockGlow[] = [];
    let pulses: EdgePulse[] = [];
    let nextGlowAt = 0;
    let nextPulseAt = 0;
    let frame = 0;
    let timer = 0;
    let last = 0;
    let visible = false;
    let disposed = false;

    const link = (child: Column, parent: Column) => {
      const count = parent.ys.length;
      child.parents = child.ys.map((_, i) => {
        const start = Math.max(0, Math.min(count - 3, i === count - 1 ? i - 2 : i - 1 + (random() < 0.5 ? 0 : 1)));
        const links = random() < 0.5 ? 2 : 3;
        if (links === 2) return i > start + 1 ? [start + 1, start + 2] : [start, start + 1];
        return [start, start + 1, start + 2];
      });
    };

    const makeColumn = (x: number): Column => ({
      id: nextColId++,
      x,
      ys: Array.from({ length: rows }, (_, i) => (i + 0.3 + random() * 0.4) / rows),
      parents: [],
    });

    const spawnGlow = (now: number, target?: { colId: number; row: number }) => {
      if (glows.length >= MAX_GLOWS) return;
      if (target) {
        if (glows.some((g) => g.colId === target.colId && g.row === target.row)) return;
        glows.push({ colId: target.colId, row: target.row, start: now, duration: 950 + random() * 250 });
        return;
      }
      const candidates = columns.filter((col) => col.x > 24 && col.x < width - 24);
      if (!candidates.length) return;
      const col = candidates[Math.floor(random() * candidates.length)]!;
      const row = Math.floor(random() * col.ys.length);
      if (glows.some((g) => g.colId === col.id && g.row === row)) return;
      glows.push({ colId: col.id, row, start: now, duration: 950 + random() * 250 });
    };

    const spawnPulse = (now: number) => {
      if (pulses.length >= MAX_PULSES || columns.length < 2) return;
      const indices: number[] = [];
      for (let c = 1; c < columns.length; c++) {
        const parent = columns[c - 1]!;
        const child = columns[c]!;
        if (parent.x > -10 && child.x < width + 10 && child.parents.length) {
          indices.push(c);
        }
      }
      if (!indices.length) return;
      const c = indices[Math.floor(random() * indices.length)]!;
      const parent = columns[c - 1]!;
      const child = columns[c]!;
      const childRow = Math.floor(random() * child.ys.length);
      const parentRows = child.parents[childRow] ?? [];
      if (!parentRows.length) return;
      const parentRow = parentRows[Math.floor(random() * parentRows.length)]!;
      const dup = pulses.some(
        (p) => p.parentColId === parent.id && p.parentRow === parentRow && p.childColId === child.id && p.childRow === childRow,
      );
      if (dup) return;
      pulses.push({
        parentColId: parent.id,
        parentRow,
        childColId: child.id,
        childRow,
        start: now,
        duration: 950 + random() * 350,
      });
    };

    const draw = (now: number, allowActivity: boolean) => {
      ctx.clearRect(0, 0, width, height);

      // Base DAG edges (1.5 to 2x clearer emerald lines)
      ctx.lineWidth = 1.15;
      ctx.strokeStyle = "rgba(22, 120, 95, 0.21)";
      ctx.beginPath();
      for (let c = 1; c < columns.length; c++) {
        const parent = columns[c - 1]!;
        const child = columns[c]!;
        if (child.x < -24 || parent.x > width + 24) continue;
        for (let i = 0; i < child.ys.length; i++) {
          const x2 = child.x;
          const y2 = child.ys[i]! * height;
          for (const p of child.parents[i] ?? []) {
            const x1 = parent.x;
            const y1 = parent.ys[p]! * height;
            const mid = (x1 + x2) / 2;
            ctx.moveTo(x1, y1);
            ctx.bezierCurveTo(mid, y1, mid, y2, x2, y2);
          }
        }
      }
      ctx.stroke();

      // Faint traveling edge pulses from parent toward newer child block
      if (allowActivity && pulses.length) {
        for (const pulse of pulses) {
          const t = (now - pulse.start) / pulse.duration;
          if (t < 0 || t > 1) continue;
          const parent = columns.find((col) => col.id === pulse.parentColId);
          const child = columns.find((col) => col.id === pulse.childColId);
          if (!parent || !child) continue;
          const x1 = parent.x;
          const y1 = (parent.ys[pulse.parentRow] ?? 0.5) * height;
          const x2 = child.x;
          const y2 = (child.ys[pulse.childRow] ?? 0.5) * height;
          const mid = (x1 + x2) / 2;
          const envelope = Math.sin(Math.PI * t);

          // Soft trailing segment along the Bezier curve
          const steps = 6;
          const trailSpan = 0.16;
          const t0 = Math.max(0, t - trailSpan);
          ctx.beginPath();
          for (let s = 0; s <= steps; s++) {
            const ts = t0 + ((t - t0) * s) / steps;
            const px = cubicAt(x1, mid, mid, x2, ts);
            const py = cubicAt(y1, y1, y2, y2, ts);
            if (s === 0) ctx.moveTo(px, py);
            else ctx.lineTo(px, py);
          }
          ctx.lineWidth = 2;
          ctx.strokeStyle = "rgba(26, 150, 118, " + (0.36 * envelope).toFixed(3) + ")";
          ctx.stroke();

          // Soft emerald pulse head
          const hx = cubicAt(x1, mid, mid, x2, t);
          const hy = cubicAt(y1, y1, y2, y2, t);
          ctx.beginPath();
          ctx.arc(hx, hy, 5.5, 0, Math.PI * 2);
          ctx.fillStyle = "rgba(42, 184, 146, " + (0.18 * envelope).toFixed(3) + ")";
          ctx.fill();

          ctx.beginPath();
          ctx.arc(hx, hy, 2.4, 0, Math.PI * 2);
          ctx.fillStyle = "rgba(20, 134, 104, " + (0.58 * envelope).toFixed(3) + ")";
          ctx.fill();
        }
      }

      // Base DAG block nodes
      ctx.beginPath();
      const radius = nodeSize >= 14 ? 3.5 : 3;
      for (const col of columns) {
        if (col.x < -24 || col.x > width + 24) continue;
        for (const row of col.ys) {
          roundedSquarePath(ctx, col.x, row * height, nodeSize, radius);
        }
      }
      ctx.fillStyle = "rgba(22, 120, 95, 0.13)";
      ctx.strokeStyle = "rgba(22, 120, 95, 0.39)";
      ctx.lineWidth = 1.15;
      ctx.fill();
      ctx.stroke();

      // Soft emerald lit block glows (smooth sine in/out over ~1s)
      if (allowActivity && glows.length) {
        for (const glow of glows) {
          const t = (now - glow.start) / glow.duration;
          if (t < 0 || t > 1) continue;
          const col = columns.find((c) => c.id === glow.colId);
          if (!col || col.x < -24 || col.x > width + 24) continue;
          const cy = (col.ys[glow.row] ?? 0.5) * height;
          const intensity = Math.sin(Math.PI * t);

          // Soft outer halo (no shadowBlur for low CPU)
          ctx.beginPath();
          roundedSquarePath(ctx, col.x, cy, nodeSize + 9, radius + 3.5);
          ctx.fillStyle = "rgba(42, 184, 146, " + (0.16 * intensity).toFixed(3) + ")";
          ctx.fill();

          // Soft inner glow fill and crisp emerald outline
          ctx.beginPath();
          roundedSquarePath(ctx, col.x, cy, nodeSize + 1, radius);
          ctx.fillStyle = "rgba(38, 174, 136, " + (0.36 * intensity).toFixed(3) + ")";
          ctx.strokeStyle = "rgba(18, 112, 87, " + (0.62 * intensity).toFixed(3) + ")";
          ctx.lineWidth = 1.35;
          ctx.fill();
          ctx.stroke();
        }
      }
    };

    const resize = () => {
      const small = window.innerWidth < 640;
      const nextWidth = Math.max(1, Math.round(canvas.clientWidth || window.innerWidth));
      const nextHeight = Math.max(1, Math.round(canvas.clientHeight || window.innerHeight));
      const dpr = Math.min(window.devicePixelRatio || 1, small ? 1 : 1.5);
      width = nextWidth;
      height = nextHeight;
      canvas.width = Math.round(width * dpr);
      canvas.height = Math.round(height * dpr);
      ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
      rows = small ? 4 : 5;
      nodeSize = small ? 12 : 14;
      spacing = Math.max(small ? 108 : 155, width / (small ? 3.5 : 8));
      columns = [];
      glows = [];
      pulses = [];
      nextColId = 1;
      seed = 0x4b415350;
      for (let x = -spacing; x <= width + spacing; x += spacing) {
        const col = makeColumn(x);
        const previous = columns[columns.length - 1];
        if (previous) link(col, previous);
        else col.parents = [];
        columns.push(col);
      }
      // Keep spare columns beyond the right edge for recycling.
      for (let i = 0; i < 2; i++) {
        const previous = columns[columns.length - 1]!;
        const col = makeColumn(previous.x + spacing);
        link(col, previous);
        columns.push(col);
      }
    };

    const stop = () => {
      if (frame) cancelAnimationFrame(frame);
      if (timer) window.clearTimeout(timer);
      frame = 0;
      timer = 0;
      last = 0;
    };

    const schedule = () => {
      timer = window.setTimeout(() => {
        timer = 0;
        frame = requestAnimationFrame(tick);
      }, FRAME_MS);
    };

    const tick = (now: number) => {
      frame = 0;
      if (disposed || !visible || document.hidden || motion.matches) return;
      const elapsed = last ? now - last : FRAME_MS;
      last = now;
      const dx = (Math.min(elapsed, 150) / 1000) * SPEED;
      for (const col of columns) col.x += dx;
      if (columns.length && columns[0]!.x > -20) {
        const recycled = columns.pop()!;
        recycled.id = nextColId++;
        recycled.x = columns[0]!.x - spacing;
        recycled.ys = makeColumn(recycled.x).ys;
        recycled.parents = [];
        columns.unshift(recycled);
        link(columns[1]!, recycled);
      }

      // Advance live activity: expire completed pulses (optionally lighting arrived child) and glows
      const activePulses: EdgePulse[] = [];
      for (const pulse of pulses) {
        if (now - pulse.start >= pulse.duration) {
          if (glows.length < MAX_GLOWS && random() < 0.6) {
            spawnGlow(now, { colId: pulse.childColId, row: pulse.childRow });
          }
        } else {
          activePulses.push(pulse);
        }
      }
      pulses = activePulses;
      glows = glows.filter((g) => now - g.start < g.duration);

      if (!nextPulseAt) nextPulseAt = now + 260;
      if (!nextGlowAt) nextGlowAt = now + 420;
      if (now >= nextPulseAt) {
        spawnPulse(now);
        nextPulseAt = now + 680 + random() * 620;
      }
      if (now >= nextGlowAt) {
        spawnGlow(now);
        nextGlowAt = now + 880 + random() * 720;
      }

      draw(now, true);
      schedule();
    };

    const sync = () => {
      stop();
      if (motion.matches) {
        glows = [];
        pulses = [];
        nextGlowAt = 0;
        nextPulseAt = 0;
        draw(0, false);
        return;
      }
      draw(performance.now(), visible && !document.hidden);
      if (!disposed && visible && !document.hidden) {
        frame = requestAnimationFrame(tick);
      }
    };

    let resizeTimer = 0;
    const resizeObserver = new ResizeObserver(() => {
      window.clearTimeout(resizeTimer);
      resizeTimer = window.setTimeout(() => {
        resize();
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
