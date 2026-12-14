import MarkdownIt, { type StateBlock, type StateInline } from 'markdown-it';
import { tex } from '@mdit/plugin-tex';

export const chatMarkdown = MarkdownIt({ breaks: true, html: false });
chatMarkdown.use(tex, {
  delimiters: 'all',
  // Cedar renders tokens as React elements.
  render: (content) => chatMarkdown.utils.escapeHtml(content),
});

const getLine = (state: StateBlock, line: number) =>
  state.src.slice(state.bMarks[line] + state.tShift[line], state.eMarks[line]);

const fenceStart = /^(?:\x60{3,}|~{3,})/;
const mathEnvironment = /^\\begin\{([a-zA-Z]+\*?)\}/;
chatMarkdown.block.ruler.before('paragraph', 'cedar_math_environment', (state, start, end, silent) => {
  const opening = mathEnvironment.exec(getLine(state, start));
  if (!opening || state.sCount[start] - state.blkIndent >= 4) return false;

  const environment = opening[1].replace('*', '\\*');
  const markers = new RegExp('\\\\(begin|end)\\{' + environment + '\\}', 'g');
  let depth = 0;
  for (let line = start; line < end; line++) {
    const raw = getLine(state, line).trimEnd();
    if (raw && (state.sCount[line] < state.blkIndent || fenceStart.test(raw))) return false;
    for (const match of raw.matchAll(markers)) {
      depth += match[1] === 'begin' ? 1 : -1;
      if (depth !== 0) continue;
      if (match.index + match[0].length !== raw.length) return false;
      if (!silent) {
        const token = state.push('math_block', 'math', 0);
        token.content = state.getLines(start, line + 1, state.blkIndent, false).trim();
        token.map = [start, line + 1];
        state.line = line + 1;
      }
      return true;
    }
  }
  return false;
}, { alt: ['paragraph', 'reference', 'blockquote', 'list'] });

// An unmatched display opener must not take its closing marker from a code example.
for (const [name, open, close] of [
  ['math_block_bracket', '\\[', '\\]'],
  ['math_block_dollar', '$$', '$$'],
]) {
  const ruler = chatMarkdown.block.ruler;
  const rule = ruler.__rules__.find((candidate) => candidate.name === name)!;
  const tokenize = rule.fn;
  ruler.at(name, (state, start, end, silent) => {
    const first = getLine(state, start);
    if (!first.startsWith(open) || first.slice(open.length).trimEnd().endsWith(close)) {
      return tokenize(state, start, end, silent);
    }
    for (let line = start + 1; line < end; line++) {
      const raw = getLine(state, line);
      if (raw && state.sCount[line] < state.blkIndent) break;
      if (fenceStart.test(raw)) return tokenize(state, start, line, silent);
      if (raw.trimEnd().endsWith(close)) break;
    }
    return tokenize(state, start, end, silent);
  }, { alt: rule.alt });
}

// Models sometimes put display delimiters in a paragraph. Closed expressions
// still get display typography; unfinished backslash delimiters stay visible.
function inlineDisplay(state: StateInline, silent: boolean) {
  const start = state.pos;
  const open = state.src.slice(start, start + 2);
  if (open !== '\\[' && open !== '$$') return false;
  const closing = open === '\\[' ? '\\]' : '$$';
  for (let pos = start + 2; pos + 1 < state.posMax && state.src[pos] !== '\n'; pos++) {
    if (state.src.startsWith(closing, pos)) {
      const content = state.src.slice(start + 2, pos).trim();
      if (!content) return false;
      if (!silent) state.push('math_display_inline', 'math', 0).content = content;
      state.pos = pos + 2;
      return true;
    }
    if (state.src[pos] === '\\' && state.src[pos + 1] !== '\n') pos++;
  }
  return false;
}
chatMarkdown.inline.ruler.before('escape', 'cedar_math_display_inline', inlineDisplay);
chatMarkdown.inline.ruler.before('escape', 'cedar_unclosed_math', (state, silent) => {
  const open = state.src.slice(state.pos, state.pos + 2);
  if (open !== '\\(' && open !== '\\[') return false;
  if (!silent) state.pending += open;
  state.pos += 2;
  return true;
});

// GFM splits tables before inline parsing. Protect pipes only in math ranges
// recognized by the inline parser, so old rows such as "| $|x|$ |" still work.
const tableMathRanges = new WeakMap<object, Array<[number, number]>>();
for (const ruleName of ['math_inline_bracket', 'math_inline_dollar', 'cedar_math_display_inline']) {
  const ruler = chatMarkdown.inline.ruler;
  const rule = ruler.__rules__.find((rule) => rule.name === ruleName)!;
  const tokenize = rule.fn;
  ruler.at(ruleName, (state, silent) => {
    const start = state.pos;
    const count = state.tokens.length;
    const matched = tokenize(state, silent);
    if (matched && state.tokens.length > count && state.tokens.at(-1)?.tag === 'math') {
      tableMathRanges.get(state.env)?.push([start, state.pos]);
    }
    return matched;
  }, { alt: rule.alt });
}

const tableRule = chatMarkdown.block.ruler.__rules__.find(({ name }) => name === 'table')!;
const parseTable = tableRule.fn;
chatMarkdown.block.ruler.at('table', (state, start, end, silent) => {
  const header = getLine(state, start);
  if (start + 1 >= end || !header.includes('|') || !/^[\s|:-]+$/.test(getLine(state, start + 1))) {
    return parseTable(state, start, end, silent);
  }

  const original = state.src;
  const parts: string[] = [];
  let copied = 0;
  for (let line = start; line < (silent ? start + 1 : end); line++) {
    const row = getLine(state, line);
    if (!row.trim() || state.sCount[line] < state.blkIndent
      || state.sCount[line] - state.blkIndent >= 4) break;
    if (!row.includes('|') || !/[$\\]/.test(row)) continue;

    const env = {};
    const ranges: Array<[number, number]> = [];
    tableMathRanges.set(env, ranges);
    chatMarkdown.parseInline(row, env);
    const offset = state.bMarks[line] + state.tShift[line];
    for (const [from, to] of ranges.sort((a, b) => a[0] - b[0])) {
      const body = row.slice(from, to);
      if (!body.includes('|') || offset + from < copied) continue;
      // NUL is replaced by Markdown-it's normalizer before this block rule.
      parts.push(original.slice(copied, offset + from), body.replaceAll('|', '\0'));
      copied = offset + to;
    }
  }
  if (!parts.length) return parseTable(state, start, end, silent);

  parts.push(original.slice(copied));
  const tokenStart = state.tokens.length;
  state.src = parts.join('');
  try {
    const matched = parseTable(state, start, end, silent);
    for (let i = tokenStart; i < state.tokens.length; i++) {
      const token = state.tokens[i];
      if (token.type === 'inline') token.content = token.content.replaceAll('\0', '|');
    }
    return matched;
  } finally {
    state.src = original;
  }
}, { alt: tableRule.alt });

// A math fence is prose only after Markdown-it has consumed its closing marker.
chatMarkdown.core.ruler.after('block', 'cedar_math_fence', ({ tokens }) => {
  for (const token of tokens) {
    if (token.type !== 'fence' || token.info.trim() !== 'math' || !token.map) continue;
    const [start, end] = token.map;
    const lineCount = token.content ? token.content.replace(/\n$/, '').split('\n').length : 0;
    if (end - start === lineCount + 2) token.type = 'math_block';
  }
});
