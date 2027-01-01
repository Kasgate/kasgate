"use client";

import { useEffect, useRef } from "react";

type Column = {
  x: number;
  ys: number[];
  parents: number[][];
};

const FRAME_MS = 1000 / 20;
const SPEED = 12;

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
    let columns: Column[] = [];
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
      x,
      ys: Array.from({ length: rows }, (_, i) => (i + 0.3 + random() * 0.4) / rows),
      parents: [],
    });

    const draw = () => {
      ctx.clearRect(0, 0, width, height);
      ctx.lineWidth = 1;
      ctx.strokeStyle = "rgba(30, 128, 103, 0.11)";
      ctx.beginPath();
      for (let c = 1; c < columns.length; c++) {
        const parent = columns[c - 1]!;
        const child = columns[c]!;
        if (child.x < -20 || parent.x > width + 20) continue;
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

      ctx.beginPath();
      for (const col of columns) {
        if (col.x < -20 || col.x > width + 20) continue;
        for (const row of col.ys) {
          const x = col.x - 6;
          const y = row * height - 6;
          ctx.moveTo(x + 3, y);
          ctx.arcTo(x + 12, y, x + 12, y + 12, 3);
          ctx.arcTo(x + 12, y + 12, x, y + 12, 3);
          ctx.arcTo(x, y + 12, x, y, 3);
          ctx.arcTo(x, y, x + 12, y, 3);
          ctx.closePath();
        }
      }
      ctx.fillStyle = "rgba(30, 128, 103, 0.07)";
      ctx.strokeStyle = "rgba(30, 128, 103, 0.22)";
      ctx.fill();
      ctx.stroke();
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
      spacing = Math.max(small ? 140 : 160, width / (small ? 3 : 8));
      columns = [];
      seed = 0x4b415350;
      for (let x = -spacing; x <= width + spacing; x += spacing) {
        const col = makeColumn(x);
        const previous = columns[columns.length - 1]!;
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
        recycled.x = columns[0]!.x - spacing;
        recycled.ys = makeColumn(recycled.x).ys;
        recycled.parents = [];
        columns.unshift(recycled);
        link(columns[1]!, recycled);
      }
      draw();
      schedule();
    };

    const sync = () => {
      stop();
      draw();
      if (!disposed && visible && !document.hidden && !motion.matches) {
        frame = requestAnimationFrame(tick);
      }
    };

    let resizeTimer = 0;
    const resizeObserver = new ResizeObserver(() => {
      window.clearTimeout(resizeTimer);
      resizeTimer = window.setTimeout(() => {
        resize();
        draw();
      }, 100);
    });
    const intersection = new IntersectionObserver((entries) => {
      visible = entries.some((entry) => entry.isIntersecting);
      sync();
    });

    resize();
    draw();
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
