import test from "node:test";
import assert from "node:assert/strict";
import {
  formatMessageTimestamp,
  parseMarkdownBlocks,
  sanitizeMarkdownUrl,
} from "../../ui/overlay/src/markdown.mjs";

test("sanitizeMarkdownUrl allows only http/https and rejects obfuscation", () => {
  assert.equal(sanitizeMarkdownUrl("https://example.com/a"), "https://example.com/a");
  assert.equal(sanitizeMarkdownUrl("http://example.com"), "http://example.com");
  assert.equal(sanitizeMarkdownUrl("javascript:alert(1)"), null);
  assert.equal(sanitizeMarkdownUrl("  javascript:alert(1)"), null);
  assert.equal(sanitizeMarkdownUrl("java%0ascript:alert(1)"), null);
  assert.equal(sanitizeMarkdownUrl("data:text/html,<script>"), null);
  assert.equal(sanitizeMarkdownUrl("file:///C:/secret"), null);
  assert.equal(sanitizeMarkdownUrl("https://example.com/\nfoo"), null);
  assert.equal(sanitizeMarkdownUrl("//example.com"), null);
});

test("parseMarkdownBlocks parses fenced code, headings, lists, tables, quotes", () => {
  const md = [
    "# Title",
    "",
    "para **bold** and *italic* with `code` and [link](https://example.com)",
    "",
    "- one",
    "- two",
    "",
    "1. first",
    "2. second",
    "",
    "> quoted line",
    "",
    "| A | B |",
    "| --- | --- |",
    "| 1 | 2 |",
    "",
    "```js",
    "const x = 1 < 2;",
    "```",
  ].join("\n");
  const blocks = parseMarkdownBlocks(md);
  const types = blocks.map((b) => b.type);
  assert.deepEqual(types, [
    "heading",
    "paragraph",
    "list",
    "list",
    "blockquote",
    "table",
    "code",
  ]);
  assert.equal(blocks[0].level, 1);
  const inlineTypes = blocks[1].inline.map((t) => t.type);
  assert.ok(inlineTypes.includes("bold"));
  assert.ok(inlineTypes.includes("italic"));
  assert.ok(inlineTypes.includes("code"));
  assert.ok(inlineTypes.includes("link"));
  assert.equal(blocks[2].ordered, false);
  assert.equal(blocks[2].items.length, 2);
  assert.equal(blocks[3].ordered, true);
  assert.equal(blocks[5].header.length, 2);
  assert.equal(blocks[5].rows.length, 1);
  assert.equal(blocks[6].language, "js");
  assert.equal(blocks[6].text, "const x = 1 < 2;");
});

test("parseMarkdownBlocks keeps raw HTML and unsafe links as inert text tokens", () => {
  const blocks = parseMarkdownBlocks(
    '<img src=x onerror=alert(1)> [click](javascript:alert(2)) <script>alert(3)</script>'
  );
  assert.equal(blocks.length, 1);
  const tokens = blocks[0].inline;
  assert.ok(tokens.every((t) => t.type !== "link"));
  const joined = tokens.map((t) => t.value || "").join("");
  assert.ok(joined.includes("<img src=x onerror=alert(1)>"));
  assert.ok(joined.includes("<script>alert(3)</script>"));
  assert.ok(joined.includes("[click](javascript:alert(2))"));
});

test("formatMessageTimestamp is precise to the second with date fallback", () => {
  const now = new Date(2026, 11, 19, 12, 0, 0).getTime();
  const sameDay = new Date(2026, 11, 19, 9, 8, 7).getTime();
  assert.equal(formatMessageTimestamp(sameDay, now), "09:08:07");
  const otherDay = new Date(2026, 11, 18, 23, 4, 5).getTime();
  assert.equal(formatMessageTimestamp(otherDay, now), "12-18 23:04:05");
  const otherYear = new Date(2025, 0, 2, 3, 4, 5).getTime();
  assert.equal(formatMessageTimestamp(otherYear, now), "2025-01-02 03:04:05");
  assert.equal(formatMessageTimestamp("not-a-date", now), "");
  assert.equal(formatMessageTimestamp(null, now), "");
  assert.equal(
    formatMessageTimestamp(new Date(sameDay).toISOString(), now),
    "09:08:07"
  );
});
