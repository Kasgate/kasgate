/**
 * Outbound URL / host guards (SSRF protection) shared by the KasGate and Shopify clients.
 */

import { isIP } from "node:net";
import { lookup } from "node:dns/promises";

const BLOCKED_SUFFIXES = [".localhost", ".local", ".internal", ".lan", ".home", ".corp", ".intranet", ".localdomain", ".arpa"];
const DNS_NAME_RE = /^(?=.{1,253}$)([a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}$/;

function ipv4ToInt(ip) {
  return ip.split(".").reduce((acc, part) => ((acc << 8) | Number(part)) >>> 0, 0) >>> 0;
}

function inV4Range(ip, base, bits) {
  const mask = bits === 0 ? 0 : (~0 << (32 - bits)) >>> 0;
  return (ipv4ToInt(ip) & mask) === (ipv4ToInt(base) & mask);
}

/** Expand an IPv6 literal into 8 hextets, or null. */
function expandV6(ip) {
  let text = ip.toLowerCase();
  const zone = text.indexOf("%");
  if (zone !== -1) text = text.slice(0, zone);
  let tail = [];
  const v4 = text.match(/(\d+\.\d+\.\d+\.\d+)$/);
  if (v4) {
    if (isIP(v4[1]) !== 4) return null;
    const n = ipv4ToInt(v4[1]);
    tail = [(n >>> 16) & 0xffff, n & 0xffff];
    text = text.slice(0, -v4[1].length).replace(/:$/, "");
  }
  const halves = text.split("::");
  if (halves.length > 2) return null;
  const head = halves[0] ? halves[0].split(":") : [];
  const rest = halves.length === 2 && halves[1] ? halves[1].split(":") : [];
  let groups;
  if (halves.length === 2) {
    const fill = 8 - head.length - rest.length - tail.length;
    if (fill < 0) return null;
    groups = [...head, ...Array(fill).fill("0"), ...rest];
  } else {
    groups = head;
  }
  groups = groups.map((g) => parseInt(g || "0", 16));
  if (v4) groups = [...groups.slice(0, 6), ...tail];
  return groups.length === 8 && groups.every((g) => Number.isInteger(g) && g >= 0 && g <= 0xffff) ? groups : null;
}

export function isPublicIpv4(ip) {
  const blocked = [
    ["0.0.0.0", 8], ["10.0.0.0", 8], ["100.64.0.0", 10], ["127.0.0.0", 8], ["169.254.0.0", 16],
    ["172.16.0.0", 12], ["192.0.0.0", 24], ["192.0.2.0", 24], ["192.168.0.0", 16], ["198.18.0.0", 15],
    ["198.51.100.0", 24], ["203.0.113.0", 24], ["224.0.0.0", 4], ["240.0.0.0", 4],
  ];
  return !blocked.some(([base, bits]) => inV4Range(ip, base, bits));
}

export function isPublicIpv6(ip) {
  const g = expandV6(ip);
  if (!g) return false;
  // IPv4-mapped (::ffff:a.b.c.d) and IPv4-compatible / NAT64 (64:ff9b::) addresses are judged as IPv4.
  const mapped = g.slice(0, 5).every((x) => x === 0) && g[5] === 0xffff;
  const compat = g.slice(0, 6).every((x) => x === 0);
  const nat64 = g[0] === 0x64 && g[1] === 0xff9b && g.slice(2, 6).every((x) => x === 0);
  if (mapped || compat || nat64) {
    const v4 = `${g[6] >>> 8}.${g[6] & 0xff}.${g[7] >>> 8}.${g[7] & 0xff}`;
    if (compat && g[6] === 0 && g[7] <= 1) return false; // :: and ::1
    return isPublicIpv4(v4);
  }
  if ((g[0] & 0xfe00) === 0xfc00) return false; // fc00::/7 unique local
  if ((g[0] & 0xffc0) === 0xfe80) return false; // fe80::/10 link local
  if ((g[0] & 0xff00) === 0xff00) return false; // ff00::/8 multicast
  if (g[0] === 0x2001 && g[1] === 0x0db8) return false; // documentation
  if (g[0] === 0x2002) return false; // 2002::/16 6to4 (embeds an IPv4 address)
  if ((g[0] & 0xffc0) === 0xfec0) return false; // fec0::/10 deprecated site-local
  if (g[0] === 0x64 && g[1] === 0xff9b && g[2] === 0x1) return false; // 64:ff9b:1::/48 local-use NAT64
  return true;
}

export function isPublicIp(ip) {
  const kind = isIP(ip);
  if (kind === 4) return isPublicIpv4(ip);
  if (kind === 6) return isPublicIpv6(ip);
  return false;
}

/** True for a public DNS name or public IP literal (no brackets). */
export function isPublicHost(host) {
  const h = String(host || "").toLowerCase().replace(/^\[(.*)\]$/, "$1");
  if (!h || h.length > 253) return false;
  if (isIP(h)) return isPublicIp(h);
  if (!DNS_NAME_RE.test(h)) return false;
  if (h === "localhost") return false;
  return !BLOCKED_SUFFIXES.some((suffix) => h.endsWith(suffix));
}

/**
 * Validate an https base URL: https only, no credentials, query or fragment, public host.
 * Returns the normalised "https://host[:port][/path]" without a trailing slash, or null.
 */
export function normalizeHttpsBaseUrl(value) {
  const url = typeof value === "string" ? value.trim() : "";
  // eslint-disable-next-line no-control-regex
  if (!url || url.length > 2048 || /[\x00-\x20\x7f\\]/.test(url)) return null;
  let parsed;
  try {
    parsed = new URL(url);
  } catch {
    return null;
  }
  if (parsed.protocol !== "https:") return null;
  if (parsed.username || parsed.password || parsed.search || parsed.hash) return null;
  const host = parsed.hostname.toLowerCase();
  if (!isPublicHost(host)) return null;
  const port = parsed.port && parsed.port !== "443" ? `:${parsed.port}` : "";
  const path = parsed.pathname.replace(/\/+$/, "");
  if (path && (path.includes("..") || !/^(\/[A-Za-z0-9._~-]+)+$/.test(path))) return null;
  return `https://${host}${port}${path}`;
}

/**
 * Resolve a hostname and require every address to be public. IP literals are checked directly.
 * Returns true when the destination is acceptable.
 */
export async function resolvesToPublicAddresses(hostname, resolver = lookup) {
  const host = String(hostname || "").replace(/^\[(.*)\]$/, "$1");
  if (isIP(host)) return isPublicIp(host);
  if (!isPublicHost(host)) return false;
  let records;
  try {
    records = await resolver(host, { all: true });
  } catch {
    return false;
  }
  if (!Array.isArray(records) || records.length === 0) return false;
  return records.every((r) => isPublicIp(r.address));
}
