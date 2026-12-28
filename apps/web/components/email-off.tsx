import type { ReactNode } from "react";

/**
 * Edge email obfuscation rewrites email addresses in HTML text nodes and mailto hrefs in the
 * served HTML, which makes the DOM differ from what React rendered and causes hydration
 * mismatches (#418). Content between <!--email_off--> and <!--/email_off--> is left untouched.
 *
 * These helpers emit those comments through dangerouslySetInnerHTML, the same pattern the
 * footer uses, so the server HTML and the client render stay identical.
 */

const EMAIL_RE = /[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}/;

export function containsEmailAddress(value: string): boolean {
  return EMAIL_RE.test(value);
}

/** Escape text the same way React escapes text nodes and attribute values. */
export function escapeHtml(value: string): string {
  return value
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;")
    .replace(/'/g, "&#x27;");
}

export function emailOffHtml(escapedHtml: string): string {
  return "<!--email_off-->" + escapedHtml + "<!--/email_off-->";
}

/** Plain text that contains an email address, guarded against email obfuscation. */
export function EmailOffText({ text }: { text: string }) {
  return <span className="contents" dangerouslySetInnerHTML={{ __html: emailOffHtml(escapeHtml(text)) }} />;
}

/** A mailto link (href and visible text) guarded against email obfuscation. */
export function EmailOffLink({
  href,
  className,
  children,
}: {
  href: string;
  className?: string;
  children: string;
}) {
  const html =
    '<a href="' +
    escapeHtml(href) +
    '"' +
    (className ? ' class="' + escapeHtml(className) + '"' : "") +
    ">" +
    escapeHtml(children) +
    "</a>";
  return <span className="contents" dangerouslySetInnerHTML={{ __html: emailOffHtml(html) }} />;
}

/**
 * Guards arbitrary children (for example a mailto link that also contains an icon) by placing
 * the email_off comments in sibling spans that generate no box of their own.
 */
export function EmailOff({ children }: { children: ReactNode }) {
  return (
    <>
      <span className="contents" dangerouslySetInnerHTML={{ __html: "<!--email_off-->" }} />
      {children}
      <span className="contents" dangerouslySetInnerHTML={{ __html: "<!--/email_off-->" }} />
    </>
  );
}

/** Escaped code for a <code> element, wrapped in email_off comments when it contains an email address. */
export function guardedCodeHtml(code: string): string {
  const escaped = escapeHtml(code);
  return containsEmailAddress(code) ? emailOffHtml(escaped) : escaped;
}
