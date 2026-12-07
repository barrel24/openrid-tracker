const assert = require("node:assert/strict");

class Element {
  constructor(tag) {
    this.tagName = tag;
    this.children = [];
    this.style = {};
    this.attrs = {};
  }
  attachShadow() { return this.shadowRoot = new Element("shadow"); }
  setAttribute(key, value) { this.attrs[key] = value; }
  append(...nodes) { this.children.push(...nodes); }
  replaceChildren(...nodes) { this.children = nodes; }
}

global.HTMLElement = Element;
global.document = {createElement: tag => new Element(tag),
  createElementNS: (_, tag) => new Element(tag)};
let Card;
global.customElements = {get: () => undefined, define: (_, type) => { Card = type; }};
require("../home-assistant/openrid-map.js");

const card = new Card();
card.setConfig({entity: "sensor.synthetic", tiles: true});
const name = "<img onerror='synthetic'>";
card.hass = {states: {"sensor.synthetic": {state: "3", attributes: {aircraft: [
  {lat: 10, lon: 179.9, name, classification: "new"},
  {lat: 10, lon: -179.9, name: "Synthetic two", classification: "own"},
  {lat: 91, lon: 0, name: "Invalid"},
]}}}};
assert.equal(card.list.children.length, 2);
assert.ok(card.list.children[0].textContent.startsWith(name));
assert.equal(card.map.children.filter(child => child.tagName === "g").length, 2);
assert.ok(card.map.children.filter(child => child.tagName === "image")
  .every(child => child.attrs.href.startsWith("https://tile.openstreetmap.org/")));
assert.equal(card.attribution.hidden, false);
card.hass = {states: {"sensor.synthetic": {state: "unavailable", attributes: {}}}};
assert.equal(card.map.children.length, 0);
assert.equal(card.status.textContent, "Tracker unavailable");
card.setConfig({entity: "sensor.synthetic", tiles: false});
card.hass = {states: {"sensor.synthetic": {state: "1", attributes: {
  aircraft: [{lat: 10, lon: 20, name: "Synthetic", classification: "new"}],
}}}};
assert.equal(card.map.children[0].tagName, "g");
assert.equal(card.attribution.hidden, true);
console.log("Dynamic map: multiple markers, invalid coordinates, untrusted label text, unavailable state and tile opt-out passed.");
