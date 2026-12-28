// Erzeugt guide_images.py (PNG als Base64) aus den SVG-Zeichnungen unten.
// Aufruf im Projektordner: node tools/guide-bilder/erzeugen.js   (braucht Playwright)
const fs = require('fs'), path = require('path');
const { chromium } = require('playwright');
const B = '#4CA6F0', D = '#0E7AD4', G = '#5BC76B', R = '#E5484D', Y = '#E8A33D', L = '#E8E8EE', M = '#6B6B78', K = '#16161A';
const T = (x, y, s, c, t) => `<text x="${x}" y="${y}" font-family="DejaVu Sans,Arial" font-weight="bold" font-size="${s}" fill="${c}" text-anchor="middle">${t}</text>`;
const mon = (x, y, w, h, inner = '') => `<rect x="${x}" y="${y}" width="${w}" height="${h}" rx="6" fill="${K}" stroke="${M}" stroke-width="3"/>${inner}<path d="M${x + w / 2 - 9} ${y + h + 2}h18l3 10h-24z" fill="${M}"/><rect x="${x + w / 2 - 22}" y="${y + h + 11}" width="44" height="4" rx="2" fill="${M}"/>`;
const mic = (x, y, k = 1, c = B) => `<g transform="translate(${x} ${y}) scale(${k})"><rect x="-10" y="-26" width="20" height="34" rx="10" fill="${c}"/><path d="M-18-6v4a18 18 0 0 0 36 0v-4M0 16v12M-10 28h20" fill="none" stroke="${L}" stroke-width="4" stroke-linecap="round"/></g>`;
const spk = (x, y, k = 1, c = B, f = L) => `<g transform="translate(${x} ${y}) scale(${k})"><path d="M-22-9h12L6-22v44L-10 9h-12z" fill="${f}"/><path d="M14-10a14 14 0 0 1 0 20M22-18a26 26 0 0 1 0 36" fill="none" stroke="${c}" stroke-width="4" stroke-linecap="round"/></g>`;
const win = (x, y, w, h) => `<rect x="${x}" y="${y}" width="${w}" height="${h}" rx="3" fill="#34343E"/><rect x="${x + 5}" y="${y + 6}" width="${w * .5}" height="4" rx="2" fill="${M}"/><rect x="${x + 5}" y="${y + 14}" width="${w * .7}" height="4" rx="2" fill="${M}"/>`;
const arrow = (x, y) => `<path d="M${x} ${y}h16m-6-6l6 6-6 6" fill="none" stroke="${M}" stroke-width="3" stroke-linecap="round" stroke-linejoin="round"/>`;
const beep = x => `<rect x="${x}" y="34" width="38" height="38" rx="7" fill="#F4F4F8"/>${spk(x + 17, 53, .55, D, '#3A3A44')}`;
const I = {
  welcome: [280, 120, mon(85, 14, 110, 74, `<circle cx="140" cy="51" r="19" fill="${R}"/><circle cx="140" cy="51" r="8" fill="#fff"/>`) + spk(44, 52, .9) + mic(238, 50, .9)],
  sound: [280, 120, mon(24, 18, 96, 64, spk(68, 50, .85)) + T(150, 62, 26, M, '+') + mic(200, 54, 1.15, G)],
  bench: [280, 120, `<path d="M80 96a60 60 0 0 1 30-52" fill="none" stroke="${R}" stroke-width="12"/><path d="M114 42a60 60 0 0 1 52 0" fill="none" stroke="${Y}" stroke-width="12"/><path d="M170 44a60 60 0 0 1 30 52" fill="none" stroke="${G}" stroke-width="12"/><path d="M140 96l34-30" stroke="${L}" stroke-width="6" stroke-linecap="round"/><circle cx="140" cy="96" r="9" fill="${L}"/>`],
  calib: [280, 120, mon(24, 18, 96, 64, `<rect x="48" y="32" width="48" height="34" rx="3" fill="#F4F4F8"/>`) + spk(158, 52, .85) + mic(234, 50, 1, G) + `<path d="M196 52h10" stroke="${M}" stroke-width="3" stroke-linecap="round" stroke-dasharray="1 7"/>`],
  start: [280, 120, beep(8) + beep(56) + beep(104) + arrow(153, 53) + `<circle cx="226" cy="53" r="30" fill="${G}"/><path d="M217 38v30l24-15z" fill="#fff"/>` + T(75, 98, 12, L, 'Warten') + T(226, 104, 12, G, 'Jetzt loslegen')],
  startplain: [280, 120, `<circle cx="140" cy="58" r="36" fill="${R}"/><circle cx="140" cy="58" r="14" fill="#fff"/>`],
  video: [150, 100, mon(22, 8, 106, 66, `<path d="M65 25v32l27-16z" fill="${B}"/>`)],
  audio: [150, 100, mic(75, 46, 1.35) + `<path d="M22 36v20M34 28v36M116 28v36M128 36v20" stroke="${M}" stroke-width="4" stroke-linecap="round"/>`],
  full: [150, 100, mon(22, 8, 106, 66, win(32, 18, 44, 40) + win(82, 26, 36, 32) + `<rect x="25" y="11" width="100" height="60" rx="4" fill="none" stroke="${R}" stroke-width="4"/>`)],
  region: [150, 100, mon(22, 8, 106, 66, win(32, 18, 44, 40) + win(82, 26, 36, 32) + `<rect x="50" y="26" width="48" height="34" fill="${R}" fill-opacity=".18" stroke="${R}" stroke-width="3" stroke-dasharray="6 4"/>`)],
};
(async () => {
  const b = await chromium.launch(), out = [];
  {
    const p = await b.newPage({ deviceScaleFactor: 2.5 });   // CTkImage skaliert herunter
    for (const [n, [w, h, svg]] of Object.entries(I)) {
      await p.setContent(`<body style="margin:0"><svg id="s" style="display:block" width="${w}" height="${h}" viewBox="0 0 ${w} ${h}">${svg}</svg>`);
      const png = await p.locator('#s').screenshot({ omitBackground: true });
      out.push(`    "${n}": (${w}, ${h},\n${png.toString('base64').match(/.{1,96}/g).map(l => `        "${l}"`).join('\n')}\n    ),`);
    }
    await p.close();
  }
  await b.close();
  fs.writeFileSync(path.join(__dirname, '..', '..', 'guide_images.py'),
    `"""\nguide_images.py\n===============\nBilder des Assistenten: {Name: (Breite, Höhe, PNG als Base64 in 2,5-facher Größe)}.\nErzeugt mit tools/guide-bilder/erzeugen.js - nicht von Hand ändern.\nAls Modul eingebettet, damit PyInstaller keine Zusatzdateien braucht.\n"""\n\nIMAGES = {\n${out.join('\n')}\n}\n`);
})();
