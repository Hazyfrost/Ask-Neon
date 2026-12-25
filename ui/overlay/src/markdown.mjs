// Pure, XSS-safe Markdown parsing for the overlay UI.
// Returns plain data tokens only; the React renderer must never use innerHTML.

export function sanitizeMarkdownUrl(raw) {
  const value = String(raw || "").trim();
  if (!value) return null;
  if (/[\u0000-\u001f\u007f\s]/.test(value)) return null;
  // Decode common obfuscation before scheme verification.
  let decoded = value;
  try {
    decoded = decodeURIComponent(value);
  } catch (e) {
    decoded = value;
  }
  if (/[\u0000-\u001f\u007f\s]/.test(decoded)) return null;
  const lowered = decoded.trim().toLowerCase();
  if (!lowered.startsWith("http://") && !lowered.startsWith("https://")) {
    return null;
  }
  return value;
}

function mergeText(tokens) {
  const out = [];
  for (const token of tokens) {
    if (!token) continue;
    if (token.type === "text") {
      const prev = out[out.length - 1];
      if (prev && prev.type === "text") {
        prev.value += token.value;
        continue;
      }
      if (!token.value) continue;
    }
    out.push(token);
  }
  return out;
}

export function parseInlineTokens(input, depth = 0) {
  const text = String(input ?? "");
  if (!text) return [];
  if (depth > 6) return [{ type: "text", value: text }];
  const tokens = [];
  let i = 0;
  let buf = "";
  const flush = () => {
    if (buf) {
      tokens.push({ type: "text", value: buf });
      buf = "";
    }
  };
  while (i < text.length) {
    const ch = text[i];
    if (ch === "`") {
      let run = 1;
      while (i + run < text.length && text[i + run] === "`") run += 1;
      const ticks = "`".repeat(run);
      const close = text.indexOf(ticks, i + run);
      if (close >= 0) {
        flush();
        tokens.push({ type: "code", value: text.slice(i + run, close) });
        i = close + run;
        continue;
      }
      buf += ch;
      i += 1;
      continue;
    }
    if (ch === "[") {
      const rest = text.slice(i);
      const match = /^\[([^\]\n]+)\]\(([^)\n]+)\)/.exec(rest);
      if (match) {
        const href = sanitizeMarkdownUrl(match[2]);
        if (href) {
          flush();
          tokens.push({
            type: "link",
            href,
            children: parseInlineTokens(match[1], depth + 1),
          });
          i += match[0].length;
          continue;
        }
        // Unsafe scheme: keep literal text, never emit a link token.
        buf += match[0];
        i += match[0].length;
        continue;
      }
    }
    if (text.startsWith("**", i)) {
      const close = text.indexOf("**", i + 2);
      if (close > i + 1) {
        flush();
        tokens.push({
          type: "bold",
          children: parseInlineTokens(text.slice(i + 2, close), depth + 1),
        });
        i = close + 2;
        continue;
      }
    }
    if (text.startsWith("~~", i)) {
      const close = text.indexOf("~~", i + 2);
      if (close > i + 1) {
        flush();
        tokens.push({
          type: "strike",
          children: parseInlineTokens(text.slice(i + 2, close), depth + 1),
        });
        i = close + 2;
        continue;
      }
    }
    if (ch === "*" && text[i + 1] !== "*") {
      const close = text.indexOf("*", i + 1);
      if (close > i + 1) {
        flush();
        tokens.push({
          type: "italic",
          children: parseInlineTokens(text.slice(i + 1, close), depth + 1),
        });
        i = close + 1;
        continue;
      }
    }
    if (ch === "_") {
      const prev = i > 0 ? text[i - 1] : "";
      const boundaryOk = !prev || !/[A-Za-z0-9]/.test(prev);
      if (boundaryOk) {
        let close = -1;
        for (let j = i + 1; j < text.length; j += 1) {
          if (text[j] === "_") {
            const next = j + 1 < text.length ? text[j + 1] : "";
            if (!next || !/[A-Za-z0-9]/.test(next)) {
              close = j;
              break;
            }
          }
        }
        if (close > i + 1) {
          flush();
          tokens.push({
            type: "italic",
            children: parseInlineTokens(text.slice(i + 1, close), depth + 1),
          });
          i = close + 1;
          continue;
        }
      }
    }
    buf += ch;
    i += 1;
  }
  flush();
  return mergeText(tokens);
}

function isFenceLine(line) {
  return /^\s{0,3}(```+|~~~+)(.*)$/.exec(line);
}

function isBlockStart(line) {
  return (
    Boolean(isFenceLine(line)) ||
    /^\s{0,3}(#{1,6})\s+/.test(line) ||
    /^\s{0,3}>/.test(line) ||
    /^\s{0,3}([-*+]|\d+[.)])\s+/.test(line) ||
    /^\s{0,3}([-*_])(?:\s*\1){2,}\s*$/.test(line)
  );
}

export function parseMarkdownBlocks(input) {
  const raw = String(input ?? "").replace(/\r\n?/g, "\n");
  if (!raw) return [];
  const lines = raw.split("\n");
  const blocks = [];
  let i = 0;
  while (i < lines.length) {
    const line = lines[i];
    if (!line.trim()) {
      i += 1;
      continue;
    }
    const fence = isFenceLine(line);
    if (fence) {
      const markerChar = fence[1][0];
      const fenceLen = fence[1].length;
      const lang = (fence[2] || "").trim().split(/\s+/)[0] || "";
      const codeLines = [];
      i += 1;
      while (i < lines.length) {
        const closeMatch = /^\s{0,3}(```+|~~~+)\s*$/.exec(lines[i]);
        if (
          closeMatch &&
          closeMatch[1][0] === markerChar &&
          closeMatch[1].length >= fenceLen
        ) {
          i += 1;
          break;
        }
        codeLines.push(lines[i]);
        i += 1;
      }
      blocks.push({ type: "code", language: lang, text: codeLines.join("\n") });
      continue;
    }
    const heading = /^\s{0,3}(#{1,6})\s+(.*?)\s*#*\s*$/.exec(line);
    if (heading) {
      blocks.push({
        type: "heading",
        level: heading[1].length,
        inline: parseInlineTokens(heading[2]),
      });
      i += 1;
      continue;
    }
    if (/^\s{0,3}([-*_])(?:\s*\1){2,}\s*$/.test(line)) {
      blocks.push({ type: "hr" });
      i += 1;
      continue;
    }
    if (/^\s{0,3}>/.test(line)) {
      const quoteLines = [];
      while (i < lines.length && /^\s{0,3}>/.test(lines[i])) {
        quoteLines.push(lines[i].replace(/^\s{0,3}>\s?/, ""));
        i += 1;
      }
      blocks.push({
        type: "blockquote",
        inline: parseInlineTokens(quoteLines.join("\n")),
      });
      continue;
    }
    const listMatch = /^\s{0,3}([-*+]|\d+[.)])\s+(.*)$/.exec(line);
    if (listMatch) {
      const ordered = /^\d/.test(listMatch[1]);
      const items = [];
      while (i < lines.length) {
        const m = /^\s{0,3}([-*+]|\d+[.)])\s+(.*)$/.exec(lines[i]);
        if (!m || /^\d/.test(m[1]) !== ordered) break;
        items.push(parseInlineTokens(m[2]));
        i += 1;
      }
      blocks.push({ type: "list", ordered, items });
      continue;
    }
    if (
      i + 1 < lines.length &&
      line.includes("|") &&
      lines[i + 1].includes("-") &&
      /^\s*\|?\s*:?-{1,}:?\s*(\|\s*:?-{1,}:?\s*)*\|?\s*$/.test(lines[i + 1])
    ) {
      const splitRow = (row) =>
        row
          .trim()
          .replace(/^\|/, "")
          .replace(/\|$/, "")
          .split("|")
          .map((cell) => cell.trim());
      const header = splitRow(line);
      i += 2;
      const rows = [];
      while (i < lines.length && lines[i].trim() && lines[i].includes("|")) {
        rows.push(splitRow(lines[i]));
        i += 1;
      }
      blocks.push({
        type: "table",
        header: header.map((cell) => parseInlineTokens(cell)),
        rows: rows.map((row) => row.map((cell) => parseInlineTokens(cell))),
      });
      continue;
    }
    const paraLines = [line];
    i += 1;
    while (i < lines.length && lines[i].trim() && !isBlockStart(lines[i])) {
      paraLines.push(lines[i]);
      i += 1;
    }
    blocks.push({
      type: "paragraph",
      inline: parseInlineTokens(paraLines.join("\n")),
    });
  }
  return blocks;
}

export function formatMessageTimestamp(value, nowMs = Date.now()) {
  if (value === null || value === undefined || value === "") return "";
  let ms = NaN;
  if (typeof value === "number") {
    ms = Math.abs(value) < 1e12 ? value * 1000 : value;
  } else if (value instanceof Date) {
    ms = value.getTime();
  } else if (typeof value === "string") {
    const trimmed = value.trim();
    if (!trimmed) return "";
    if (/^\d+(\.\d+)?$/.test(trimmed)) {
      const num = Number(trimmed);
      ms = Math.abs(num) < 1e12 ? num * 1000 : num;
    } else {
      ms = Date.parse(trimmed);
    }
  }
  if (!Number.isFinite(ms)) return "";
  const date = new Date(ms);
  if (Number.isNaN(date.getTime())) return "";
  const pad = (n) => String(n).padStart(2, "0");
  const hh = pad(date.getHours());
  const mm = pad(date.getMinutes());
  const ss = pad(date.getSeconds());
  const now = new Date(Number.isFinite(Number(nowMs)) ? Number(nowMs) : Date.now());
  const sameYear = date.getFullYear() === now.getFullYear();
  const sameDay =
    sameYear && date.getMonth() === now.getMonth() && date.getDate() === now.getDate();
  if (sameDay) return `${hh}:${mm}:${ss}`;
  if (sameYear) return `${pad(date.getMonth() + 1)}-${pad(date.getDate())} ${hh}:${mm}:${ss}`;
  return `${date.getFullYear()}-${pad(date.getMonth() + 1)}-${pad(date.getDate())} ${hh}:${mm}:${ss}`;
}
