import test from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";

const read = (path) => readFileSync(new URL(path, import.meta.url), "utf8");
const page = read("../app/page.tsx");
const css = read("../app/product-home.css");
const hero = read("../components/SaathiHero.jsx");
const heroCss = read("../components/SaathiHero.css");

test("homepage loads the layout for its below-hero sections", () => {
  assert.match(page, /import "\.\/product-home\.css"/);
  for (const name of ["product-wrap", "product-proof", "product-flow", "product-flow-card", "product-capabilities", "capability-grid", "capability-card", "trust-panel", "product-footer"]) {
    assert.ok(page.includes(name), name);
    assert.ok(css.includes(".product-home ." + name), name);
  }
  assert.match(css, /\.product-home \.product-flow \{ grid-template-columns: repeat\(4,/);
  assert.match(css, /\.product-home \.capability-grid \{ grid-template-columns: repeat\(3,/);
  assert.match(css, /@media \(max-width: 640px\)/);
});

test("voice waveform is before the text and participates in layout", () => {
  assert.ok(hero.indexOf('className="bento-wave"') < hero.indexOf('className="bento-copy"'));
  assert.match(heroCss, /\.bento-wave \{ position: static;/);
  assert.match(heroCss, /\.bento-1 \{ display: grid;/);
  assert.match(heroCss, /prefers-reduced-motion:\s*reduce/);
  assert.match(hero, /when available/);
});
