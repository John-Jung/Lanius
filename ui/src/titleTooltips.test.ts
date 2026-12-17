import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import { installTitleTooltips } from './titleTooltips';

let uninstall: () => void;

function button(title: string): HTMLButtonElement {
  const element = document.createElement('button');
  element.title = title;
  element.innerHTML = '<svg><path /></svg>';
  document.body.append(element);
  return element;
}

const tooltip = () => document.querySelector('.title-tooltip');
const hover = (target: Element) => target.dispatchEvent(new MouseEvent('mouseover', { bubbles: true }));
const leave = (target: Element) => target.dispatchEvent(new MouseEvent('mouseout', { bubbles: true }));

beforeEach(() => {
  vi.useFakeTimers();
  uninstall = installTitleTooltips();
});

afterEach(() => {
  uninstall();
  vi.useRealTimers();
  document.body.innerHTML = '';
});

describe('title tooltips', () => {
  it('shows the title after a short hover, from a child of the element too', () => {
    const element = button('Export request');
    hover(element.querySelector('path')!);
    expect(tooltip()).toBeNull();
    vi.advanceTimersByTime(500);
    expect(tooltip()?.textContent).toBe('Export request');
  });

  it('hides the native title while shown and puts it back afterwards', () => {
    const element = button('Import request');
    hover(element);
    vi.advanceTimersByTime(500);
    expect(element.hasAttribute('title')).toBe(false);
    leave(element);
    expect(tooltip()).toBeNull();
    expect(element.title).toBe('Import request');
  });

  it('keeps a title set while hovered', () => {
    const element = button('Old');
    hover(element);
    element.setAttribute('title', 'New');
    leave(element);
    expect(element.title).toBe('New');
  });

  it('goes away on click', () => {
    const element = button('Send');
    hover(element);
    vi.advanceTimersByTime(500);
    element.dispatchEvent(new MouseEvent('mousedown', { bubbles: true }));
    expect(tooltip()).toBeNull();
    expect(element.title).toBe('Send');
  });

  it('ignores an empty title', () => {
    const element = button('  ');
    hover(element);
    vi.advanceTimersByTime(500);
    expect(tooltip()).toBeNull();
  });

  it('shows opted-in tooltips on keyboard focus and dismisses them on blur', () => {
    const element = button('Reduce the search index size');
    element.setAttribute('data-lanius-tooltip-focus', '');
    element.focus();
    vi.advanceTimersByTime(500);
    expect(tooltip()?.textContent).toBe('Reduce the search index size');
    element.blur();
    expect(tooltip()).toBeNull();
    expect(element.title).toBe('Reduce the search index size');
  });
});
