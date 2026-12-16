/** Textarea values and offsets count every line break as one LF. */
export function textareaValue(value: string): string {
  return value.replace(/\r\n?/g, '\n');
}

export function textareaOffsetToRaw(raw: string, offset: number): number {
  let index = 0;
  for (let at = 0; at < offset && index < raw.length; at++) {
    index += raw[index] === '\r' && raw[index + 1] === '\n' ? 2 : 1;
  }
  return index;
}

/** Preserve the untouched parts of a textarea edit, including mixed line
 * endings. New lines follow the format of the line being edited. */
export function preserveTextareaLineEndings(raw: string, edited: string, caret: number): string {
  if (!raw.includes('\r')) return edited;
  const previous = textareaValue(raw);
  if (previous === edited) return raw;

  // The caret disambiguates edits within runs of identical characters,
  // such as inserting a line break into several existing blank lines.
  let start = 0;
  const limit = Math.min(previous.length, edited.length, caret);
  while (start < limit && previous[start] === edited[start]) start++;

  let beforeEnd = previous.length;
  let afterEnd = edited.length;
  const added = edited.length - previous.length;
  const insertionStart = caret - added;
  if (added > 0 && insertionStart >= 0 && insertionStart <= start
      && previous.slice(insertionStart) === edited.slice(caret)) {
    start = beforeEnd = insertionStart;
    afterEnd = caret;
  } else {
    while (beforeEnd > start && afterEnd > start && previous[beforeEnd - 1] === edited[afterEnd - 1]) {
      beforeEnd--;
      afterEnd--;
    }
  }

  const rawStart = textareaOffsetToRaw(raw, start);
  const suffix = raw.slice(rawStart);
  const rawEnd = rawStart + textareaOffsetToRaw(suffix, beforeEnd - start);
  const earlier = Math.max(raw.lastIndexOf('\n', rawStart - 1), raw.lastIndexOf('\r', rawStart - 1));
  const precedingEnding = raw[earlier] === '\n' && raw[earlier - 1] === '\r' ? '\r\n' : raw[earlier];
  const ending = suffix.match(/\r\n?|\n/)?.[0] ?? precedingEnding ?? '\n';
  return raw.slice(0, rawStart) + edited.slice(start, afterEnd).replace(/\n/g, ending) + raw.slice(rawEnd);
}
