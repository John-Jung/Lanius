/**
 * Show `title` text on hover, or on keyboard focus for controls that opt in.
 *
 * The desktop webview does not show the native `title` tooltip, so icon-only
 * buttons gave no hint of what they do. One listener draws the tooltip for
 * every element with a title instead of each component carrying its own.
 * While the tooltip is up the title moves to a data attribute, so a browser
 * that does show native tooltips does not show two.
 */

import './titleTooltips.css';

const SHOW_DELAY_MS = 450;
const GAP = 6;
const MARGIN = 4;
const STASH = 'data-lanius-title';

/** Install the listeners; returns a function that removes them. */
export function installTitleTooltips(root: Document = document): () => void {
  let tip: HTMLDivElement | null = null;
  let anchor: Element | null = null;
  let timer: number | undefined;

  const restore = () => {
    if (!anchor) return;
    const text = anchor.getAttribute(STASH);
    anchor.removeAttribute(STASH);
    // React may have set a new title meanwhile; that one wins.
    if (text !== null && !anchor.hasAttribute('title')) anchor.setAttribute('title', text);
  };

  const hide = () => {
    window.clearTimeout(timer);
    timer = undefined;
    restore();
    anchor = null;
    tip?.remove();
    tip = null;
  };

  const show = (target: Element, text: string) => {
    tip = root.createElement('div');
    tip.className = 'title-tooltip';
    tip.textContent = text;
    root.body.appendChild(tip);

    const box = target.getBoundingClientRect();
    const width = tip.offsetWidth;
    const height = tip.offsetHeight;
    const viewWidth = root.documentElement.clientWidth;
    const viewHeight = root.documentElement.clientHeight;
    const left = Math.min(
      Math.max(MARGIN, box.left + box.width / 2 - width / 2),
      viewWidth - width - MARGIN,
    );
    // Below by default; above when the element sits at the bottom edge.
    const below = box.bottom + GAP;
    const top = below + height + MARGIN > viewHeight ? box.top - GAP - height : below;
    tip.style.left = `${Math.max(MARGIN, left)}px`;
    tip.style.top = `${Math.max(MARGIN, top)}px`;
  };

  const schedule = (target: Element | null) => {
    if (target === anchor) return;
    hide();
    if (!target) return;
    const text = target.getAttribute('title')?.trim();
    if (!text) return;
    anchor = target;
    target.setAttribute(STASH, target.getAttribute('title') ?? '');
    target.removeAttribute('title');
    timer = window.setTimeout(() => {
      timer = undefined;
      if (anchor === target && target.isConnected) show(target, text);
    }, SHOW_DELAY_MS);
  };

  const over = (event: MouseEvent) => {
    if (event.target instanceof Element) schedule(event.target.closest(`[title], [${STASH}]`));
  };

  const focus = (event: FocusEvent) => {
    if (event.target instanceof Element && event.target.hasAttribute('data-lanius-tooltip-focus')) {
      schedule(event.target);
    }
  };

  const blur = (event: FocusEvent) => {
    if (event.target === anchor && anchor?.hasAttribute('data-lanius-tooltip-focus')) hide();
  };

  const out = (event: MouseEvent) => {
    if (!anchor) return;
    const next = event.relatedTarget;
    if (next instanceof Node && anchor.contains(next)) return;
    hide();
  };

  root.addEventListener('mouseover', over);
  root.addEventListener('mouseout', out);
  root.addEventListener('focusin', focus);
  root.addEventListener('focusout', blur);
  // A click, key press or scroll means the hint has done its job.
  root.addEventListener('mousedown', hide, true);
  root.addEventListener('keydown', hide, true);
  root.addEventListener('scroll', hide, true);
  window.addEventListener('blur', hide);
  return () => {
    hide();
    root.removeEventListener('mouseover', over);
    root.removeEventListener('mouseout', out);
    root.removeEventListener('focusin', focus);
    root.removeEventListener('focusout', blur);
    root.removeEventListener('mousedown', hide, true);
    root.removeEventListener('keydown', hide, true);
    root.removeEventListener('scroll', hide, true);
    window.removeEventListener('blur', hide);
  };
}
