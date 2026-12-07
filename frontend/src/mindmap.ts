type Branch = {
  element: SVGGElement; children: Branch[]; width: number; height: number;
  cx: number; cy: number; span: number; x: number; y: number;
};

/** Mermaid 12.1 fixes mind maps to TB; its radial layout can mix siblings and run edges through other nodes.
 * Keep its measured shapes and labels, then arrange disjoint subtrees on either side of the root. */
export function tidyMindmap(svg: SVGSVGElement) {
  const nodes = new Map<string, Branch>();
  for (const element of svg.querySelectorAll<SVGGElement>(".mindmap-node")) {
    const id = element.id.match(/node_(\d+)$/)?.[1];
    if (!id) continue;
    const b = element.getBBox();
    nodes.set(id, { element, children: [], width: b.width, height: b.height,
      cx: b.x + b.width / 2, cy: b.y + b.height / 2, span: 0, x: 0, y: 0 });
  }
  const edges: { element: SVGPathElement; from: Branch; to: Branch }[] = [];
  for (const element of svg.querySelectorAll<SVGPathElement>("path.edge")) {
    const ids = element.id.match(/edge_(\d+)_(\d+)$/);
    const from = ids && nodes.get(ids[1]);
    const to = ids && nodes.get(ids[2]);
    if (!from || !to) continue;
    from.children.push(to);
    edges.push({ element, from, to });
  }
  const root = [...nodes.values()].find((n) => n.element.classList.contains("section-root"));
  if (!root || edges.length !== nodes.size - 1) return;
  const gap = 12;
  const measure = (node: Branch): number => {
    node.span = Math.max(node.height, node.children.reduce((sum, child) => sum + measure(child) + gap, -gap));
    return node.span;
  };
  measure(root);
  // A contiguous split preserves the author's branch order; balance by measured subtree height, not node count.
  const branches = root.children;
  let split = branches.length;
  if (branches.length > 2) {
    let best = Infinity;
    for (let i = 1; i < branches.length; i++) {
      const difference = Math.abs(branches.slice(0, i).reduce((s, n) => s + n.span + gap, 0)
        - branches.slice(i).reduce((s, n) => s + n.span + gap, 0));
      if (difference < best) { best = difference; split = i; }
    }
  }
  const place = (children: Branch[], parent: Branch, side: number, depth: number) => {
    const total = children.reduce((sum, child) => sum + child.span + gap, -gap);
    let y = parent.y - total / 2;
    for (const node of children) {
      node.x = parent.x + side * (parent.width / 2 + 44 + node.width / 2);
      node.y = y + node.span / 2;
      node.element.dataset.depth = String(depth);
      place(node.children, node, side, depth + 1);
      y += node.span + gap;
    }
  };
  place(branches.slice(0, split), root, 1, 1);
  place(branches.slice(split), root, -1, 1);
  for (const node of nodes.values()) node.element.setAttribute("transform", `translate(${node.x - node.cx}, ${node.y - node.cy})`);
  for (const { element, from, to } of edges) {
    const side = Math.sign(to.x - from.x);
    const x1 = from.x + side * from.width / 2;
    const x2 = to.x - side * to.width / 2;
    const mid = (x1 + x2) / 2;
    element.setAttribute("d", `M${x1},${from.y} C${mid},${from.y} ${mid},${to.y} ${x2},${to.y}`);
    element.removeAttribute("data-points");
  }
  const all = [...nodes.values()];
  const left = Math.min(...all.map((n) => n.x - n.width / 2)) - 24;
  const top = Math.min(...all.map((n) => n.y - n.height / 2)) - 24;
  const width = Math.max(...all.map((n) => n.x + n.width / 2)) - left + 24;
  const height = Math.max(...all.map((n) => n.y + n.height / 2)) - top + 24;
  svg.setAttribute("viewBox", `${left} ${top} ${width} ${height}`);
  svg.setAttribute("width", String(width));
  svg.setAttribute("height", String(height));
  svg.style.maxWidth = "none";
}
