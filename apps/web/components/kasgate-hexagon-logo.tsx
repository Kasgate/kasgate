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
      viewBox="121.5 65.5 159 261"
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

const MARK = "<defs><linearGradient id=\"FILLID\" x1=\"0\" y1=\"0\" x2=\"0.4\" y2=\"1\"><stop offset=\"0%\" stop-color=\"#1d8f72\"/><stop offset=\"55%\" stop-color=\"#126c55\"/><stop offset=\"100%\" stop-color=\"#0d5341\"/></linearGradient><linearGradient id=\"STROKEID\" x1=\"0\" y1=\"0\" x2=\"0\" y2=\"1\"><stop offset=\"0%\" stop-color=\"#5cd8b9\" stop-opacity=\"0.7\"/><stop offset=\"100%\" stop-color=\"#0a4032\" stop-opacity=\"0.5\"/></linearGradient></defs><polygon points=\"201,68 278,112 278,280 201,324 124,280 124,112\" fill=\"url(#FILLID)\" stroke=\"url(#STROKEID)\" stroke-width=\"5\" stroke-linejoin=\"round\"/><g fill=\"#47c2a3\" fill-opacity=\"0.28\"><polygon points=\"181,84 181,96 142,118 142,274 181,296 181,308 133,280 133,112\"/><polygon points=\"221,84 221,96 260,118 260,274 221,296 221,308 269,280 269,112\"/></g><g transform=\"translate(201 196) scale(1.18) translate(-201 -196)\"><g stroke=\"#d5faf0\" stroke-width=\"3.6\" stroke-linecap=\"round\"><line x1=\"201\" y1=\"182\" x2=\"168\" y2=\"203\"/><line x1=\"201\" y1=\"182\" x2=\"234\" y2=\"203\"/><line x1=\"168\" y1=\"203\" x2=\"201\" y2=\"223\"/><line x1=\"234\" y1=\"203\" x2=\"201\" y2=\"223\"/></g><g stroke=\"#0c4e3d\" stroke-width=\"1.2\" stroke-linejoin=\"round\"><polygon points=\"188.5,174.75 201,182 201,196.5 188.5,189.25\" fill=\"#c9f6ea\"/><polygon points=\"201,182 213.5,174.75 213.5,189.25 201,196.5\" fill=\"#66dcc0\"/><polygon points=\"201,167.5 213.5,174.75 201,182 188.5,174.75\" fill=\"#ffffff\"/><polygon points=\"155.5,195.75 168,203 168,217.5 155.5,210.25\" fill=\"#c9f6ea\"/><polygon points=\"168,203 180.5,195.75 180.5,210.25 168,217.5\" fill=\"#66dcc0\"/><polygon points=\"168,188.5 180.5,195.75 168,203 155.5,195.75\" fill=\"#ffffff\"/><polygon points=\"221.5,195.75 234,203 234,217.5 221.5,210.25\" fill=\"#c9f6ea\"/><polygon points=\"234,203 246.5,195.75 246.5,210.25 234,217.5\" fill=\"#66dcc0\"/><polygon points=\"234,188.5 246.5,195.75 234,203 221.5,195.75\" fill=\"#ffffff\"/><polygon points=\"188.5,215.75 201,223 201,237.5 188.5,230.25\" fill=\"#c9f6ea\"/><polygon points=\"201,223 213.5,215.75 213.5,230.25 201,237.5\" fill=\"#66dcc0\"/><polygon points=\"201,208.5 213.5,215.75 201,223 188.5,215.75\" fill=\"#ffffff\"/></g>";
