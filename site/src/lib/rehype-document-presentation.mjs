/**
 * Preserve native HTML semantics while adding the two document-only structures
 * that Markdown cannot express directly: a labelled scroll region for tables,
 * and a figure/caption for locally hosted technical plates.
 * No DOM manipulation, runtime JavaScript, or additional dependencies.
 */
const isElement = (node, tagName) =>
  node?.type === 'element' && node.tagName === tagName;
const elements = (node) =>
  (node?.children ?? []).filter((child) => child.type === 'element');
const plainText = (node) =>
  node?.type === 'text' ? node.value : (node?.children ?? []).map(plainText).join('');

function wrapTable(table) {
  const row = elements(elements(table).find((child) => isElement(child, 'thead')))
    .find((child) => isElement(child, 'tr'));
  const label = elements(row).filter((child) => isElement(child, 'th'))
    .map((child) => plainText(child).trim()).filter(Boolean).join(' / ');
  return {
    type: 'element',
    tagName: 'div',
    properties: {
      className: ['sf-table-scroll'],
      tabIndex: 0,
      ...(label ? { role: 'region', ariaLabel: label } : {}),
    },
    children: [table],
  };
}

function plateLink(node) {
  if (!isElement(node, 'p')) return;
  const children = elements(node);
  if (children.length !== 1 || !isElement(children[0], 'a')) return;
  const link = children[0];
  const images = elements(link);
  if (images.length !== 1 || !isElement(images[0], 'img')) return;
  const src = images[0].properties?.src;
  if (typeof src !== 'string' || !src.startsWith('/ServerFS_MCP/figures/docs/')) return;
  return link;
}

function plateCaption(node) {
  if (!isElement(node, 'p')) return;
  const children = elements(node);
  if (children.length !== 1 || !isElement(children[0], 'em')) return;
  return children[0];
}

function transform(parent) {
  if (!Array.isArray(parent.children)) return;
  for (let i = 0; i < parent.children.length; i += 1) {
    const child = parent.children[i];
    if (isElement(child, 'table')) {
      parent.children[i] = wrapTable(child);
      continue;
    }
    const link = plateLink(child);
    if (link) {
      let j = i + 1;
      while (parent.children[j]?.type === 'text' &&
             !parent.children[j].value.trim()) j += 1;
      const caption = plateCaption(parent.children[j]);
      if (caption) {
        parent.children.splice(i, j - i + 1, {
          type: 'element',
          tagName: 'figure',
          properties: { className: ['sf-plate'] },
          children: [
            link,
            { type: 'element', tagName: 'figcaption', properties: {}, children: caption.children },
          ],
        });
        continue;
      }
    }
    transform(child);
  }
}

export default function rehypeDocumentPresentation() {
  return transform;
}
