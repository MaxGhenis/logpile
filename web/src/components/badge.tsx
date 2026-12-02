import Link from "next/link";

import { sourceBadgeClasses, sourceLabel } from "@/lib/sources";

export function SourceBadge({ source }: { source: string }) {
  return (
    <span
      className={`rounded px-2 py-0.5 text-[0.7rem] font-bold font-mono tracking-wide border ${sourceBadgeClasses(
        source,
      )}`}
    >
      {sourceLabel(source)}
    </span>
  );
}

export function UserBadge({
  username,
  displayName,
}: {
  username: string;
  displayName: string;
}) {
  return (
    <Link href={`/u/${username}`} className="no-underline group">
      <span className="bg-lp-raised border border-lp-border-dim rounded px-2 py-0.5 text-xs font-medium text-lp-text group-hover:border-lp-amber group-hover:text-lp-amber transition-colors">
        {displayName}
      </span>
    </Link>
  );
}
