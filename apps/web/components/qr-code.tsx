"use client";

import { useMemo } from "react";
import { encodeQr, qrSvgPath } from "@/lib/qr";

/** QR code as an inline SVG path (React attributes only, no HTML strings). */
export function QrCode({
  value,
  size = 176,
  label,
  testId = "refund-qr",
}: {
  value: string;
  size?: number;
  label: string;
  testId?: string;
}) {
  const qr = useMemo(() => {
    try {
      const matrix = encodeQr(value);
      return { path: qrSvgPath(matrix, 4), dim: matrix.size + 8 };
    } catch {
      return null;
    }
  }, [value]);
  if (!qr) return null;
  return (
    <svg
      viewBox={"0 0 " + qr.dim + " " + qr.dim}
      width={size}
      height={size}
      role="img"
      aria-label={label}
      className="max-w-full rounded-md bg-white"
      shapeRendering="crispEdges"
      data-testid={testId}
    >
      <rect width={qr.dim} height={qr.dim} fill="#ffffff" />
      <path d={qr.path} fill="#000000" />
    </svg>
  );
}
