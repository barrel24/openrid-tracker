const svgNS = "http://www.w3.org/2000/svg";
const colours = { new: "#ff6978", returning: "#ffba49", known: "#61dafb",
  own: "#47d18c", unresolved: "#b4bdd0" };

function svg(tag, attrs) {
  const result = document.createElementNS(svgNS, tag);
  for (const [key, value] of Object.entries(attrs)) result.setAttribute(key, value);
  return result;
}

function project(lat, lon) {
  const y = Math.min(85.05112878, Math.max(-85.05112878, lat)) * Math.PI / 180;
  return { x: (lon + 180) / 360, y: (1 - Math.asinh(Math.tan(y)) / Math.PI) / 2 };
}

class OpenRidMap extends HTMLElement {
  constructor() {
    super();
    const shadow = this.attachShadow({mode: "open"});
    const style = document.createElement("style");
    style.textContent = `
      ha-card { display:block; padding:16px; }
      h2 { margin:0 0 12px; font-size:1.1rem; }
      svg.map { width:100%; height:auto; display:block; border-radius:8px; background:#26384b; }
      .legend { display:flex; flex-wrap:wrap; gap:12px; margin-top:8px; }
      .legend[hidden], a[hidden] { display:none; }
      ul { margin:8px 0 0; padding-left:20px; }
      a { display:inline-block; margin-top:8px; color:var(--primary-text-color); }
    `;
    const card = document.createElement("ha-card");
    const title = document.createElement("h2");
    title.textContent = "Live Remote ID aircraft";
    this.status = document.createElement("p");
    this.status.setAttribute("role", "status");
    this.map = svg("svg", {viewBox: "0 0 640 380", class:"map", role:"img",
      "aria-label": "Map of reported aircraft positions"});
    this.legend = document.createElement("div");
    this.legend.className = "legend";
    for (const [name, colour] of Object.entries(colours)) {
      const label = document.createElement("span");
      const dot = document.createElement("span");
      dot.style.color = colour;
      dot.textContent = "● ";
      dot.setAttribute("aria-hidden", "true");
      label.append(dot, name[0].toUpperCase() + name.slice(1));
      this.legend.append(label);
    }
    this.list = document.createElement("ul");
    this.attribution = document.createElement("a");
    this.attribution.href = "https://www.openstreetmap.org/copyright";
    this.attribution.textContent = "© OpenStreetMap contributors";
    card.append(title, this.status, this.map, this.legend, this.list, this.attribution);
    shadow.append(style, card);
  }

  setConfig(config) {
    this.config = {entity: config.entity || "sensor.drone_tracker_live_aircraft",
      tiles: config.tiles === true};
    this.previous = undefined;
  }

  set hass(hass) {
    if (!this.config) return;
    const state = hass.states[this.config.entity];
    if (state && this.previous === state) return;
    this.previous = state;
    const available = state && !["unknown", "unavailable"].includes(state.state);
    const raw = available && state.attributes.aircraft;
    const aircraft = Array.isArray(raw) ? raw.filter(a => a &&
      Number.isFinite(a.lat) && Math.abs(a.lat) <= 90 &&
      Number.isFinite(a.lon) && Math.abs(a.lon) <= 180) : [];
    this.status.textContent = available ? (aircraft.length ?
      `${aircraft.length} aircraft with a reported position` : "No aircraft with a reported position") :
      "Tracker unavailable";
    this.list.replaceChildren();
    this.map.replaceChildren();
    this.map.style.display = aircraft.length ? "" : "none";
    this.legend.hidden = !aircraft.length;
    this.attribution.hidden = !aircraft.length || !this.config.tiles;
    if (!aircraft.length) return;

    const entries = aircraft.map(a => ({...a, ...project(a.lat, a.lon)}));
    // Unwrap longitudes around the first point to handle the date line.
    const reference = entries[0].x;
    for (const entry of entries) entry.x -= Math.round(entry.x - reference);
    const xs = entries.map(a => a.x), ys = entries.map(a => a.y);
    const [minX, maxX] = [Math.min(...xs), Math.max(...xs)];
    const [minY, maxY] = [Math.min(...ys), Math.max(...ys)];
    const zoom = Math.min(14, Math.max(0, Math.floor(Math.log2(Math.min(
      560 / (256 * Math.max(maxX - minX, 1e-6)),
      300 / (256 * Math.max(maxY - minY, 1e-6)))))));
    const count = 2 ** zoom, scale = 256 * count;
    const left = scale * (minX + maxX) / 2 - 320;
    const top = scale * (minY + maxY) / 2 - 190;

    if (this.config.tiles) {
      for (let x = Math.floor(left / 256); x * 256 < left + 640; x++) {
        for (let y = Math.max(0, Math.floor(top / 256)); y < count && y * 256 < top + 380; y++) {
          const tileX = ((x % count) + count) % count;
          this.map.append(svg("image", {x: x * 256 - left, y: y * 256 - top,
            width: 256, height: 256,
            href: `https://tile.openstreetmap.org/${zoom}/${tileX}/${y}.png`}));
        }
      }
    }

    for (const a of entries) {
      const label = String(a.name || "Unidentified aircraft");
      const classification = Object.hasOwn(colours, a.classification) ? a.classification : "unresolved";
      const marker = svg("g", {transform:`translate(${a.x * scale - left},${a.y * scale - top})`});
      const title = svg("title", {});
      title.textContent = `${label} · ${classification}`;
      marker.append(title, svg("circle", {r:15, fill:"#101c2a", stroke:colours[classification],
        "stroke-width":3}));
      marker.append(svg("path", {d:"M-7 -7 L7 7 M7 -7 L-7 7", stroke:"#fff",
        "stroke-linecap":"round", "stroke-width":2}));
      for (const [cx, cy] of [[-7,-7],[-7,7],[7,-7],[7,7]]) {
        marker.append(svg("circle", {cx, cy, r:2.5, fill:colours[classification]}));
      }
      this.map.append(marker);
      const row = document.createElement("li");
      row.textContent = `${label} · ${classification} · ${a.lat.toFixed(5)}, ${a.lon.toFixed(5)}`;
      this.list.append(row);
    }
  }

  getCardSize() { return 5; }
}

if (!customElements.get("openrid-map")) customElements.define("openrid-map", OpenRidMap);
