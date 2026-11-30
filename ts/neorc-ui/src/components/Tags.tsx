import { useNav, type Route } from "../router";

/**
 * A run's tags, each a link to the runs that have it. `within` is the
 * listing the link narrows: its flow, its status and the tags it has already.
 */
export function Tags({
  tags,
  within = { name: "runs" },
}: {
  tags: readonly string[];
  within?: Extract<Route, { name: "runs" }>;
}) {
  const { href } = useNav();
  if (tags.length === 0) return null;
  const narrowed = (tag: string) => [...new Set([...(within.tags ?? []), tag])];
  return (
    <span className="neorc-tags">
      {tags.map((tag) => (
        <a
          key={tag}
          className="neorc-tag neorc-mono"
          href={href({ ...within, tags: narrowed(tag) })}
          title={`Runs tagged ${tag}`}
        >
          {tag}
        </a>
      ))}
    </span>
  );
}
