import { defaultTreeAdapter, html, parse, serializeOuter, type DefaultTreeAdapterTypes } from 'parse5';

const MAX_STYLESHEETS = 32;
const MAX_STYLESHEET_URL = 4096;
const MAX_INLINE_CHARS = 2 * 1024 * 1024;

type Element = DefaultTreeAdapterTypes.Element;

function resolveHttpUrl(value: string, base: string): string | null {
  try {
    const url = new URL(value, base);
    if ((url.protocol !== 'http:' && url.protocol !== 'https:') || url.username || url.password) return null;
    url.hash = '';
    return url.href.length <= MAX_STYLESHEET_URL ? url.href : null;
  } catch {
    return null;
  }
}

function stylesheetLinks(source: string) {
  const nodes: DefaultTreeAdapterTypes.Node[] = [parse(source, { scriptingEnabled: false, sourceCodeLocationInfo: true })];
  const links: { element: Element; alternate: boolean; start: number; end: number }[] = [];
  let baseHref: string | undefined;
  while (nodes.length) {
    const node = nodes.pop()!;
    if ('tagName' in node && node.namespaceURI === html.NS.HTML) {
      if (node.tagName === 'base' && baseHref === undefined) {
        baseHref = node.attrs.find(({ name }) => name === 'href')?.value;
      }
      if (node.tagName === 'link' && node.sourceCodeLocation) {
        const rel = node.attrs.find(({ name }) => name === 'rel')?.value.toLowerCase().split(/[\t\n\f\r ]+/);
        if (rel?.includes('stylesheet')) {
          const { startOffset: start, endOffset: end } = node.sourceCodeLocation;
          links.push({ element: node, alternate: rel.includes('alternate'), start, end });
        }
      }
    }
    if ('childNodes' in node) {
      for (let i = node.childNodes.length - 1; i >= 0; i -= 1) nodes.push(node.childNodes[i]);
    }
  }
  return { baseHref, links: links.sort((a, b) => a.start - b.start) };
}

export async function inlineCapturedStylesheets(
  source: string,
  pageUrl: string,
  load: (urls: string[]) => Promise<Record<string, string>>,
): Promise<string> {
  const { baseHref, links } = stylesheetLinks(source);
  if (!links.length) return source;
  const base = baseHref === undefined ? pageUrl : resolveHttpUrl(baseHref, pageUrl) ?? pageUrl;
  const urls = new Set<string>();
  const replacements = links.map(({ element, alternate, start, end }) => {
    const href = element.attrs.find(({ name }) => name === 'href')?.value.trim();
    const disabled = alternate || element.attrs.some(({ name }) => name === 'disabled');
    const url = href && !disabled ? resolveHttpUrl(href, base) : null;
    if (url && urls.size < MAX_STYLESHEETS) urls.add(url);
    return { url, element, start, end };
  });
  const stylesheets = urls.size ? await load([...urls]) : {};
  const output: string[] = [];
  let remaining = MAX_INLINE_CHARS;
  let position = 0;
  for (const { url, element, start, end } of replacements) {
    output.push(source.slice(position, start));
    position = end;
    const css = url && Object.hasOwn(stylesheets, url) ? stylesheets[url] : undefined;
    if (!css || css.length > remaining) continue;
    // Keep a literal closing tag inside CSS strings or comments in the style element.
    const escaped = css.replace(/<(?=\/style)/gi, '\\3c ');
    if (escaped.length > remaining) continue;
    const style = defaultTreeAdapter.createElement('style', html.NS.HTML,
      element.attrs.filter(({ name }) => name === 'media' || name === 'title'));
    defaultTreeAdapter.appendChild(style, defaultTreeAdapter.createTextNode(escaped));
    output.push(serializeOuter(style));
    remaining -= escaped.length;
  }
  output.push(source.slice(position));
  return output.join('');
}
