import { defaultKeymap, history, historyKeymap } from '@codemirror/commands';
import { Annotation, EditorState, StateField, Transaction } from '@codemirror/state';
import { drawSelection, EditorView, gutter, gutters, GutterMarker, keymap, lineNumbers } from '@codemirror/view';

import { errorMessage, msg, type Message } from '../i18n';
import { MAX_HEX_BODY_BYTES, normalizeBodyHex } from './replayModel';

const BYTES_PER_ROW = 16;
const DIGITS_PER_ROW = BYTES_PER_ROW * 2;
const HEX_DIGIT = /^[0-9a-f]$/i;

export type HexEditMode = 'overwrite' | 'insert';

interface HexEditorOptions {
  descriptionId: string;
  mode: () => HexEditMode;
  toggleMode: () => void;
  onChange: (hex: string) => void;
  onCaret: (hex: string, offset: number) => void;
  onError: (hex: string, error: Message | null) => void;
}

const editedHex = Annotation.define<string>();

export const replayHexValue = StateField.define<string>({
  create: (state) => normalizeBodyHex(state.doc.toString()),
  update: (hex, transaction) => transaction.docChanged
    ? transaction.annotation(editedHex) ?? normalizeBodyHex(transaction.newDoc.toString())
    : hex,
});

function formatHex(hex: string): string {
  const rows = [];
  for (let start = 0; start < hex.length; start += DIGITS_PER_ROW) {
    const row = hex.slice(start, start + DIGITS_PER_ROW);
    rows.push(row.match(/../g)?.join(' ') ?? '');
  }
  return rows.join('\n');
}

// Each byte occupies two digits and one separator. A separator at the end
// of a row takes up the same space in the document as one between bytes.
function digitAt(position: number): number {
  return position - Math.floor(position / 3);
}

function selectedBytes(from: number, to: number) {
  const first = digitAt(from);
  const last = digitAt(to);
  const start = Math.floor(first / 2) * 2;
  return { start, end: first === last ? start : Math.ceil(last / 2) * 2 };
}

class AsciiRow extends GutterMarker {
  readonly text: string;

  constructor(text: string) {
    super();
    this.text = text;
  }
  eq(other: AsciiRow) { return this.text === other.text; }
  toDOM() { return document.createTextNode(this.text); }
}

export function createReplayHexState(hex: string, options: HexEditorOptions): EditorState {
  let pendingInsertDigit: number | undefined;

  const edit = (
    view: EditorView, from: number, to: number, insert: string, cursor: number, event: string,
  ) => {
    const { doc } = view.state;
    const previous = view.state.field(replayHexValue);
    if (previous.length - (to - from) + insert.length > MAX_HEX_BODY_BYTES * 2) {
      options.onError(previous, msg('parse.replayHexTooLarge'));
      return false;
    }

    const next = previous.slice(0, from) + insert + previous.slice(to);
    options.onError(next, null);
    const anchor = Math.min(cursor + Math.floor(cursor / 2), Math.max(0, next.length / 2 * 3 - 1));
    if (next === previous) {
      view.dispatch({ selection: { anchor }, scrollIntoView: true });
      return true;
    }

    // Overwrites update only the touched rows. A length change reflows the
    // tail from the preceding digit so its first separator stays correct.
    const firstRow = Math.floor(Math.max(0, from - 1) / DIGITS_PER_ROW) + 1;
    const lastRow = Math.floor(Math.max(from, to - 1) / DIGITS_PER_ROW) + 1;
    const sameSize = next.length === previous.length;
    view.dispatch({
      changes: {
        from: doc.line(firstRow).from,
        to: sameSize ? doc.line(lastRow).to : doc.length,
        insert: formatHex(next.slice((firstRow - 1) * DIGITS_PER_ROW, sameSize ? lastRow * DIGITS_PER_ROW : undefined)),
      },
      selection: { anchor },
      annotations: [editedHex.of(next), Transaction.userEvent.of(event)],
      scrollIntoView: true,
    });
    return true;
  };

  const typeDigit = (view: EditorView, from: number, to: number, digit: string) => {
    const hex = view.state.field(replayHexValue);
    const at = digitAt(from);
    const { start, end } = selectedBytes(from, to);
    const value = digit.toLowerCase();
    const inserting = options.mode() === 'insert';
    if (start === end && at < hex.length && (!inserting || at === pendingInsertDigit)) {
      edit(view, at, at + 1, value, at + 1, 'input.type');
    } else {
      // A new byte starts with a zero low digit. The caret moves to that
      // digit so the next key completes the byte without inserting again.
      if (edit(view, start, end, value + '0', start + 1, 'input.type') && inserting) {
        pendingInsertDigit = start + 1;
      }
    }
  };

  const paste = (view: EditorView, from: number, to: number, text: string) => {
    const hex = view.state.field(replayHexValue);
    const { start, end } = selectedBytes(from, to);
    try {
      const bytes = normalizeBodyHex(text);
      if (!bytes) return;
      const replaceEnd = start === end && options.mode() === 'overwrite'
        ? Math.min(hex.length, start + bytes.length)
        : end;
      edit(view, start, replaceEnd, bytes, start + bytes.length, 'input.paste');
    } catch (error) {
      options.onError(hex, errorMessage(error));
    }
  };

  const remove = (view: EditorView, backward: boolean) => {
    const { from, to } = view.state.selection.main;
    const range = selectedBytes(from, to);
    const start = range.start !== range.end ? range.start
      : Math.floor((digitAt(from) - (backward ? 1 : 0)) / 2) * 2;
    const end = range.start !== range.end ? range.end : start + 2;
    if (start >= 0 && start < view.state.field(replayHexValue).length) {
      edit(view, start, end, '', start, backward ? 'delete.backward' : 'delete.forward');
    }
    return true;
  };

  const copy = (event: ClipboardEvent, view: EditorView) => {
    const { from, to } = view.state.selection.main;
    const { start, end } = selectedBytes(from, to);
    if (start === end || !event.clipboardData) return false;
    event.clipboardData.setData('text/plain', formatHex(view.state.field(replayHexValue).slice(start, end)));
    return true;
  };

  return EditorState.create({
    doc: formatHex(hex),
    extensions: [
      replayHexValue,
      history(),
      drawSelection(),
      gutters({ fixed: false }),
      lineNumbers({ formatNumber: (line) => ((line - 1) * BYTES_PER_ROW).toString(16).padStart(8, '0') }),
      gutter({
        side: 'after',
        class: 'replay-hex-ascii',
        lineMarkerChange: (update) => update.docChanged,
        lineMarker: (view, line) => {
          const ascii = view.state.doc.sliceString(line.from, line.to).replace(/[0-9a-f]{2} ?/g, (pair) => {
            const byte = parseInt(pair, 16);
            return byte >= 0x20 && byte < 0x7f ? String.fromCharCode(byte) : '.';
          });
          return new AsciiRow(ascii);
        },
      }),
      EditorView.contentAttributes.of({
        'aria-describedby': options.descriptionId,
        autocapitalize: 'off',
        spellcheck: 'false',
        dir: 'ltr',
      }),
      EditorView.domEventHandlers({
        keydown(event, view) {
          if (event.metaKey || event.ctrlKey || event.altKey || event.isComposing || !HEX_DIGIT.test(event.key)) return false;
          const { from, to } = view.state.selection.main;
          typeDigit(view, from, to, event.key);
          return true;
        },
        paste(event, view) {
          const text = event.clipboardData?.getData('text/plain');
          const { from, to } = view.state.selection.main;
          if (text) paste(view, from, to, text);
          return true;
        },
        copy,
        cut(event, view) {
          if (!copy(event, view)) return true;
          const { from, to } = view.state.selection.main;
          const { start, end } = selectedBytes(from, to);
          edit(view, start, end, '', start, 'delete.cut');
          return true;
        },
      }),
      EditorView.inputHandler.of((view, from, to, text) => {
        if (HEX_DIGIT.test(text)) typeDigit(view, from, to, text);
        else paste(view, from, to, text);
        return true;
      }),
      // Browser edits outside the byte commands must not disturb the row
      // geometry or introduce an incomplete byte into the request draft.
      EditorState.changeFilter.of((transaction) => (
        !transaction.docChanged || transaction.annotation(editedHex) !== undefined ||
        transaction.isUserEvent('undo') || transaction.isUserEvent('redo')
      )),
      keymap.of([
        { key: 'Insert', run: () => { options.toggleMode(); return true; } },
        { key: 'Delete', run: (view) => remove(view, false) },
        { key: 'Backspace', run: (view) => remove(view, true) },
        ...historyKeymap,
        ...defaultKeymap,
      ]),
      EditorView.updateListener.of((update) => {
        const value = update.state.field(replayHexValue);
        if (update.docChanged) options.onChange(value);
        if (update.docChanged || update.selectionSet) {
          pendingInsertDigit = undefined;
          options.onCaret(value, Math.floor(digitAt(update.state.selection.main.head) / 2));
        }
      }),
    ],
  });
}
