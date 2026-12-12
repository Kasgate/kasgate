/**
 * The official Kaspa coin brand mark (kaspa.org/assets "Icon / Green", https://kaspa.org/assets/svg/kaspa-icon-green.svg),
 * geometry copied verbatim from the brand kit: the Kaspa-green (#70C7BA) coin with the K knocked out over a filled
 * inner disc. Only the viewBox is tightened (the kit's 197 x 197 artboard has ~42 units of padding) so the coin fills
 * small button icons; the paths themselves are unchanged. Shared by the React mark and by /pay/v1/auto.js.
 */
export const KASPA_BRAND_SOURCE_URL = "https://kaspa.org/assets/svg/kaspa-icon-green.svg";
/** Kaspa primary green from the official brand kit. */
export const KASPA_GREEN = "#70C7BA";
/** Inner disc colour behind the knocked-out K (the kit's "Green" icon uses white). */
export const KASPA_COIN_INNER = "#FFFFFF";
/** Tight square crop around the coin (official artboard: 0 0 197.05 196.86). */
export const KASPA_COIN_VIEWBOX = "41.5 41.5 114 114";
export const KASPA_COIN_CIRCLE = { cx: 98.52, cy: 98.43, r: 41.03 } as const;
export const KASPA_COIN_PATH =
  "M149.42,76.34c-2.8-6.76-7.22-13.03-12.32-18.12-5.08-5.1-11.61-8.91-18.38-11.71-6.51-2.71-13.78-4.07-21.28-4.07s-15.21.27-21.72,2.98c-6.76,2.8-12.42,8.12-17.51,13.22-5.1,5.1-11.02,10.51-13.82,17.26-2.71,6.53-1.83,14.48-1.83,21.99s.55,14.85,3.26,21.38c2.8,6.76,8.52,11.54,13.6,16.64,5.1,5.1,9.71,11.18,16.47,13.98,6.53,2.71,14.04,4.55,21.54,4.55s14.87-2.22,21.4-4.94c6.75-2.8,12.86-7.18,17.96-12.27,5.1-5.1,9.19-11.32,12.01-18.08,2.7-6.51,5.79-13.76,5.79-21.26s-2.48-15-5.19-21.53ZM113.16,129.83l-11.88-1.75,3.39-23-24.87,19.16-7.32-9.56,21.82-16.8-21.82-16.81,7.32-9.56,24.87,19.16-3.39-22.99,11.88-1.77,4.73,31.98-4.73,31.96Z";
