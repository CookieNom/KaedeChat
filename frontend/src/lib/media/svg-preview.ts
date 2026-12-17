// Parse inert XML and rebuild a small geometry-only subset. No scripts,
// foreign content, stylesheets, filters, links or network references.
export async function rasterSvg(file: Blob) {
  if (file.size > 512 * 1024) throw new Error('SVG is too large.');
  const xml = await file.text();
  if (/<!(?!--)|<\?(?!xml\s)/i.test(xml)) throw new Error('Unsupported SVG.');
  const root = new DOMParser().parseFromString(xml, 'image/svg+xml').documentElement;
  if (root.localName !== 'svg' || root.namespaceURI !== 'http://www.w3.org/2000/svg')
    throw new Error('Invalid SVG.');
  const tags = new Set([
    'svg',
    'g',
    'rect',
    'path',
    'circle',
    'ellipse',
    'polygon',
    'polyline',
    'line',
    'title',
    'desc'
  ]);
  const attrs = new Set(
    'viewBox width height x y x1 y1 x2 y2 r cx cy rx ry d points fill fill-rule stroke stroke-width stroke-linecap stroke-linejoin transform opacity fill-opacity stroke-opacity'.split(
      ' '
    )
  );
  let count = 0;
  function copy(source: Element, depth: number): Element {
    if (
      ++count > 4096 ||
      depth > 32 ||
      !tags.has(source.localName) ||
      source.namespaceURI !== root.namespaceURI
    )
      throw new Error('Unsupported SVG.');
    const target = document.createElementNS(root.namespaceURI, source.localName);
    for (const attr of source.attributes) {
      if (attr.name === 'xmlns') continue;
      if (!attrs.has(attr.name) || /url|[^a-z0-9.,#%\s()+-]/i.test(attr.value))
        throw new Error('Unsupported SVG attribute.');
      target.setAttribute(attr.name, attr.value);
    }
    for (const child of source.children) {
      if (['metadata', 'desc', 'title'].includes(child.localName)) continue;
      target.appendChild(copy(child, depth + 1));
    }
    return target;
  }
  const safe = copy(root, 0);
  const view = safe.getAttribute('viewBox')?.split(/[ ,]+/).map(Number);
  const width = view?.[2] ?? parseFloat(safe.getAttribute('width') ?? '300');
  const height = view?.[3] ?? parseFloat(safe.getAttribute('height') ?? '150');
  if (!(width > 0 && height > 0 && width <= 32768 && height <= 32768))
    throw new Error('Invalid SVG dimensions.');
  if (!view) safe.setAttribute('viewBox', `0 0 ${width} ${height}`);
  const scale = Math.min(1, 2048 / Math.max(width, height));
  safe.setAttribute('width', String(Math.max(1, Math.round(width * scale))));
  safe.setAttribute('height', String(Math.max(1, Math.round(height * scale))));
  const url = URL.createObjectURL(
    new Blob([new XMLSerializer().serializeToString(safe)], { type: 'image/svg+xml' })
  );
  try {
    const image = new Image();
    image.src = url;
    await image.decode();
    const canvas = new OffscreenCanvas(image.naturalWidth, image.naturalHeight);
    canvas.getContext('2d')!.drawImage(image, 0, 0);
    return await canvas.convertToBlob({ type: 'image/png' });
  } finally {
    URL.revokeObjectURL(url);
  }
}
