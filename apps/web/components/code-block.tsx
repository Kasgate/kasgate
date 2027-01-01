import { CopyButton } from "./copy-button";
import { containsEmailAddress, guardedCodeHtml } from "./email-off";

export function CodeBlock({ code, title }: { code: string; title?: string }) {
  return (
    <div
      data-code-block=""
      className="overflow-hidden rounded-xl border border-[#253c36] bg-[#13211e] text-[#e6f2ee] shadow-sm"
    >
      <div className="flex items-center justify-between border-b border-[#253c36] bg-[#1a2e29] px-3.5 py-2">
        <span className="font-mono text-xs text-[#9ec4b8]">{title ?? "shell"}</span>
        <CopyButton value={code} className="!py-1" />
      </div>
      <pre className="overflow-x-auto p-4 font-mono text-[13px] leading-relaxed text-[#e6f2ee]">
        {containsEmailAddress(code) ? (
          // email_off comments keep edge email obfuscation from rewriting addresses inside the sample.
          <code dangerouslySetInnerHTML={{ __html: guardedCodeHtml(code) }} />
        ) : (
          <code>{code}</code>
        )}
      </pre>
    </div>
  );
}
