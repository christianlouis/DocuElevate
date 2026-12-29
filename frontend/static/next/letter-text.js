// The text of an own letter (#2062): buttons and keys for bold, slanted, lists and a table. They only put signs into the
// text (**bold**, *slanted*, "- item", "1. item", "| cell | cell |"); app/services/letter_text.py reads them.
(function () {
  'use strict';

  /** Replace what is selected, so that the browser can undo it, and select from..to of the new text. */
  function put(area, text, from = text.length, to = from) {
    const start = area.selectionStart;
    area.focus();
    if (!(text ? document.execCommand('insertText', false, text) : document.execCommand('delete'))) {
      area.setRangeText(text, start, area.selectionEnd, 'end');
      area.dispatchEvent(new Event('input', { bubbles: true }));
    }
    area.setSelectionRange(start + from, start + to);
  }

  /** Put the signs around the selected words, or take them away again. */
  function around(area, sign) {
    const { value } = area;
    let { selectionStart: from, selectionEnd: to } = area;
    while (from < to && /\s/.test(value[from])) from += 1;
    while (to > from && /\s/.test(value[to - 1])) to -= 1;
    const long = sign.length;
    const alone = (at, step) => sign.length > 1 || value[at + step] !== '*' || value.slice(Math.min(at, at + 2 * step), Math.max(at, at + 2 * step) + 1) === '***';
    if (value.slice(from - long, from) === sign && value.slice(to, to + long) === sign && alone(from - 1, -1) && alone(to, 1)) {
      area.setSelectionRange(from - long, to + long);
      put(area, value.slice(from, to), 0, to - from);
      return;
    }
    area.setSelectionRange(from, to);
    // A sign never spans lines, so each line gets its own.
    const text = value.slice(from, to).split('\n').map((line) => (line.trim() || from === to ? `${sign}${line}${sign}` : line)).join('\n');
    if (from === to) put(area, text, long);
    else if (text.includes('\n')) put(area, text, 0, text.length);
    else put(area, text, long, text.length - long);
  }

  const MARK = /^\s*(?:[-•*]|\d{1,3}[.)])\s+/;

  /** Select whole lines and turn them into a list, or back into lines. */
  function list(area, numbers) {
    const { value } = area;
    const from = value.lastIndexOf('\n', area.selectionStart - 1) + 1;
    let to = value.indexOf('\n', area.selectionEnd);
    if (to < 0) to = value.length;
    const lines = value.slice(from, to).split('\n');
    const wanted = numbers ? /^\s*\d{1,3}[.)]\s+/ : /^\s*[-•*]\s+/;
    const off = lines.every((line) => wanted.test(line));
    let count = 0;
    const text = lines.map((line) => {
      const bare = line.replace(MARK, '');
      if (off || (!bare.trim() && lines.length > 1)) return bare;
      count += 1;
      return `${numbers ? `${count}.` : '-'} ${bare}`;
    }).join('\n');
    area.setSelectionRange(from, to);
    put(area, text);
  }

  function table(area) {
    const { value, selectionEnd: at } = area;
    area.setSelectionRange(at, at);
    const names = area.closest('form').querySelector('[data-text-tools]').dataset;
    const before = !at || /\n\n$/.test(value.slice(0, at)) ? '' : /\n$/.test(value.slice(0, at)) ? '\n' : '\n\n';
    const head = `${before}| ${names.first} | ${names.second} |`;
    put(area, `${head}\n|  |  |\n|  |  |\n`, before.length + 2, before.length + 2 + names.first.length);
  }

  /** Turn the selected words into a gap, or put one in. A letter with a gap cannot be filed. */
  function gap(area) {
    const { selectionStart: from, selectionEnd: to } = area;
    const chosen = area.value.slice(from, to).replace(/[[\]\n]/g, ' ').trim().slice(0, 40);
    const name = chosen || area.closest('form').querySelector('[data-text-tools]').dataset.gap;
    put(area, `[${name} fehlt]`, 1, 1 + name.length);
  }

  const actions = {
    bold: (area) => around(area, '**'),
    slanted: (area) => around(area, '*'),
    bullets: (area) => list(area, false),
    numbers: (area) => list(area, true),
    table,
    gap,
  };

  document.addEventListener('click', (event) => {
    const button = event.target.closest('[data-text-do]');
    if (button) actions[button.dataset.textDo](button.closest('form').elements.body);
  });

  document.addEventListener('keydown', (event) => {
    const area = event.target;
    if (!area.matches?.('textarea[name="body"]') || event.isComposing) return;
    const key = event.key.toLowerCase();
    if ((event.ctrlKey || event.metaKey) && !event.altKey && !event.shiftKey && (key === 'b' || key === 'i')) {
      event.preventDefault();
      actions[key === 'b' ? 'bold' : 'slanted'](area);
      return;
    }
    // Enter goes on with a list, and ends it on an empty item.
    if (event.key !== 'Enter' || event.shiftKey || event.ctrlKey || event.metaKey || area.selectionStart !== area.selectionEnd) return;
    const from = area.value.lastIndexOf('\n', area.selectionStart - 1) + 1;
    const line = area.value.slice(from, area.selectionStart);
    const found = line.match(/^(?:([-•])|(\d{1,3})([.)]))[ \t]+/);
    if (!found) return;
    // "1. Januar" is no list. Only a number that follows another one goes on by itself.
    const earlier = area.value.slice(0, Math.max(from - 1, 0)).split('\n').pop().match(/^(\d{1,3})[.)]\s/);
    if (found[2] && Number(earlier?.[1]) !== Number(found[2]) - 1) return;
    event.preventDefault();
    if (line.length === found[0].length) {
      area.setSelectionRange(from, area.selectionStart);
      put(area, '');
    } else put(area, `\n${found[1] || `${Number(found[2]) + 1}${found[3]}`} `);
  });

  // What is pasted from a page or a word processor keeps bold, lists and tables, and nothing else.
  const OUT = new Set(['SCRIPT', 'STYLE', 'TEMPLATE', 'HEAD', 'TITLE', 'IMG', 'SVG', 'OBJECT', 'IFRAME']);
  const PARTS = /^(?:P|DIV|H[1-6]|SECTION|ARTICLE|BLOCKQUOTE|PRE|HEADER|FOOTER|DL|DT|DD|FIGURE|MAIN)$/;

  function inline(node) {
    if (node.nodeType === Node.TEXT_NODE) return node.data.replace(/\s+/g, ' ');
    if (node.nodeType !== Node.ELEMENT_NODE || OUT.has(node.nodeName.toUpperCase())) return '';
    if (node.nodeName === 'BR') return '\n';
    const text = [...node.childNodes].map(inline).join('');
    const weight = node.style?.fontWeight;
    // Google Docs wraps everything in a <b> whose weight is normal.
    const bold = weight ? weight === 'bold' || Number(weight) >= 600 : /^(?:B|STRONG|H[1-6])$/.test(node.nodeName);
    const slanted = node.style?.fontStyle ? node.style.fontStyle === 'italic' : /^(?:I|EM)$/.test(node.nodeName);
    const sign = `${bold ? '**' : ''}${slanted ? '*' : ''}`;
    if (!sign || text.includes('*')) return text;
    return text.split('\n').map((line) => line.replace(/^(\s*)(.*?)(\s*)$/, (all, a, words, b) => (words ? `${a}${sign}${words}${sign}${b}` : all))).join('\n');
  }

  const tidy = (text) => text.split('\n').map((line) => line.trim()).join('\n').trim();

  function parts(node) {
    const found = [];
    let loose = [];
    const close = () => {
      const text = tidy(loose.map(inline).join(''));
      if (text) found.push(text);
      loose = [];
    };
    for (const child of node.childNodes) {
      const name = child.nodeName;
      if (OUT.has(name.toUpperCase())) continue;
      if (name === 'UL' || name === 'OL') {
        close();
        const items = [...child.querySelectorAll('li')].filter((item) => !item.querySelector('li'));
        found.push(items.map((item, i) => `${name === 'OL' ? `${i + 1}.` : '-'} ${tidy(inline(item)).replace(/\n+/g, ' ')}`).join('\n'));
      } else if (name === 'TABLE') {
        close();
        const rows = [...child.rows].map((row) => `| ${[...row.cells].map((cell) => tidy(inline(cell)).replace(/\n+/g, ' ').replaceAll('|', '/').replaceAll('**', '')).join(' | ')} |`);
        found.push(rows.join('\n'));
      } else if (child.nodeType === Node.ELEMENT_NODE && (PARTS.test(name) || child.querySelector('p, div, ul, ol, table, h1, h2, h3'))) {
        close();
        if (child.querySelector('p, div, ul, ol, table, h1, h2, h3')) found.push(...parts(child));
        else {
          const text = tidy(inline(child));
          if (text) found.push(text);
        }
      } else loose.push(child);
    }
    close();
    return found;
  }

  document.addEventListener('paste', (event) => {
    const area = event.target;
    const html = area.matches?.('textarea[name="body"]') && event.clipboardData.getData('text/html');
    if (!html || !/<(?:b|strong|i|em|ul|ol|table|h[1-6])[\s>]|font-weight|font-style/i.test(html)) return; // as plain text
    // A document that DOMParser makes runs no script and loads nothing. Only its text is used.
    const text = parts(new DOMParser().parseFromString(html, 'text/html').body).join('\n\n');
    if (!text) return;
    event.preventDefault();
    put(area, text);
  });
})();
