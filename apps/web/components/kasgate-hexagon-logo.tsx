"use client";

import { useId } from "react";
import { usePathname } from "next/navigation";
import { KasGateMark } from "./kasgate-mark";

/** Filled KasGate app icon hexagon, cropped to the artwork on a transparent background. */
export function KasGateHexagonLogo({
  className = "h-7 w-auto flex-none",
  preserveCheckoutMark = false,
  legacyClassName,
}: {
  className?: string;
  preserveCheckoutMark?: boolean;
  legacyClassName?: string;
}) {
  const id = useId().split(":").join("").split("«").join("").split("»").join("");
  const pathname = usePathname();
  const parts = (pathname ?? "").split("/").filter(Boolean);
  const checkout =
    (parts.length === 2 && parts[0] === "pay" && parts[1] !== "receipt") ||
    (parts.length === 1 && parts[0] === "pos");

  if (preserveCheckoutMark && checkout) {
    return <KasGateMark className={legacyClassName ?? className} />;
  }

  const markup = MARK.replaceAll("FILLID", "kgLogoFill-" + id).replaceAll("STROKEID", "kgLogoStroke-" + id);
  return (
    <svg
      viewBox={HEX_VIEWBOX}
      width="17"
      height="28"
      className={className}
      style={{ background: "transparent" }}
      role="img"
      aria-label="KasGate"
      data-kasgate-hexagon=""
      dangerouslySetInnerHTML={{ __html: markup }}
    />
  );
}

const HEX_VIEWBOX = "134.16 56 243.68 400";
const MARK = "<defs><linearGradient id=\"FILLID\" x1=\"0\" y1=\"0\" x2=\"0.4\" y2=\"1\"><stop offset=\"0%\" stop-color=\"#1d8f72\"/><stop offset=\"55%\" stop-color=\"#126c55\"/><stop offset=\"100%\" stop-color=\"#0d5341\"/></linearGradient><linearGradient id=\"STROKEID\" x1=\"0\" y1=\"0\" x2=\"0\" y2=\"1\"><stop offset=\"0%\" stop-color=\"#5cd8b9\" stop-opacity=\"0.7\"/><stop offset=\"100%\" stop-color=\"#0a4032\" stop-opacity=\"0.5\"/></linearGradient></defs><path d=\"M 256 59.83 L 374.01 127.26 L 374.01 384.74 L 256 452.17 L 137.99 384.74 L 137.99 127.26 Z\" fill=\"url(#FILLID)\" stroke=\"url(#STROKEID)\" stroke-width=\"7.66\" stroke-linejoin=\"round\"/><g fill=\"#47c2a3\" fill-opacity=\"0.28\"><path d=\"M 225.35 84.35 L 225.35 102.74 L 165.58 136.46 L 165.58 375.54 L 225.35 409.26 L 225.35 427.65 L 151.79 384.74 L 151.79 127.26 Z\"/><path d=\"M 286.65 84.35 L 286.65 102.74 L 346.42 136.46 L 346.42 375.54 L 286.65 409.26 L 286.65 427.65 L 360.21 384.74 L 360.21 127.26 Z\"/></g><g stroke=\"#d5faf0\" stroke-width=\"5.52\" stroke-linecap=\"round\"><path d=\"M 256 234.54 L 205.43 266.73\"/><path d=\"M 256 234.54 L 306.57 266.73\"/><path d=\"M 205.43 266.73 L 256 297.38\"/><path d=\"M 306.57 266.73 L 256 297.38\"/></g><g stroke=\"#0c4e3d\" stroke-width=\"1.84\" stroke-linejoin=\"round\"><path d=\"M 236.84 223.43 L 256 234.54 L 256 256.77 L 236.84 245.66 Z\" fill=\"#c9f6ea\"/><path d=\"M 256 234.54 L 275.16 223.43 L 275.16 245.66 L 256 256.77 Z\" fill=\"#66dcc0\"/><path d=\"M 256 212.32 L 275.16 223.43 L 256 234.54 L 236.84 223.43 Z\" fill=\"#ffffff\"/><path d=\"M 186.27 255.62 L 205.43 266.73 L 205.43 288.95 L 186.27 277.84 Z\" fill=\"#c9f6ea\"/><path d=\"M 205.43 266.73 L 224.58 255.62 L 224.58 277.84 L 205.43 288.95 Z\" fill=\"#66dcc0\"/><path d=\"M 205.43 244.51 L 224.58 255.62 L 205.43 266.73 L 186.27 255.62 Z\" fill=\"#ffffff\"/><path d=\"M 287.42 255.62 L 306.57 266.73 L 306.57 288.95 L 287.42 277.84 Z\" fill=\"#c9f6ea\"/><path d=\"M 306.57 266.73 L 325.73 255.62 L 325.73 277.84 L 306.57 288.95 Z\" fill=\"#66dcc0\"/><path d=\"M 306.57 244.51 L 325.73 255.62 L 306.57 266.73 L 287.42 255.62 Z\" fill=\"#ffffff\"/><path d=\"M 236.84 286.27 L 256 297.38 L 256 319.6 L 236.84 308.49 Z\" fill=\"#c9f6ea\"/><path d=\"M 256 297.38 L 275.16 286.27 L 275.16 308.49 L 256 319.6 Z\" fill=\"#66dcc0\"/><path d=\"M 256 275.16 L 275.16 286.27 L 256 297.38 L 236.84 286.27 Z\" fill=\"#ffffff\"/></g>";
