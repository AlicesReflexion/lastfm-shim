// Reads and cuts notation with Verovio, one JSON value per line in and out.
//   pae: "@clef:…"        -> {notes, bars}, or null if the code has errors
//   mei: "<score-partwise…" -> {mei, notes, bars}
import readline from 'readline';
import createVerovioModule from 'verovio/wasm';
import { VerovioToolkit } from 'verovio/esm';

console.log = console.warn = console.error = () => {};  // before Verovio keeps them for its messages
const tk = new VerovioToolkit(await createVerovioModule());
const attr = (tag, name) => (tag.match(new RegExp(` ${name}="([^"]*)"`)) || [])[1] || '';

function read(mei) {
  const music = mei.slice(mei.indexOf('<section'));
  const first = (music.match(/<staff\b[^>]* n="(\d+)"[^>]*>(?:(?!<\/staff>)[\s\S])*?<note\b/) || [])[1];
  const notes = [];
  // Only the highest staff with notes, and no grace notes: sources differ most in those.
  for (const staff of music.matchAll(/<staff\b([^>]*)>([\s\S]*?)<\/staff>/g)) {
    if (attr(staff[1], 'n') !== first) continue;
    for (const note of staff[2].matchAll(/<note\b([^>]*)>/g))
      if (!attr(note[1], 'grace')) notes.push(attr(note[1], 'pname') + attr(note[1], 'oct'));
  }
  return { notes, bars: (music.match(/<measure\b/g) || []).length };
}

// A third of the size, without what only matters for a whole score.
const small = (mei) => mei
  .replace(/^[\s\S]*?(?=<mei )/, '')
  .replace(/<meiHead[\s\S]*?<\/meiHead>/, '<meiHead><fileDesc><titleStmt><title/></titleStmt><pubStmt/></fileDesc></meiHead>')
  .replace(/<(?:expansion|instrDef)\b[^>]*\/>/g, '')
  .replace(/<(?:slur|tie)\b[^>]*\/>/g, (line) => (line.includes(' startid=') && line.includes(' endid=') ? line : ''))  // cut in two
  .replace(/ (?:dur\.ppq|ppq|val|vgrp)="[^"]*"/g, '')
  .replace(/>\s+</g, '><').replace(/ \/>/g, '/>').trim();

const commands = {
  pae(code) {
    tk.setOptions({ inputFrom: 'pae' });
    if (!tk.loadData(code) || tk.getLog()) return null;
    return read(tk.getMEI({ removeIds: true }));
  },
  mei(musicxml) {
    tk.setOptions({ inputFrom: 'xml' });
    if (!tk.loadData(musicxml)) return null;
    const mei = small(tk.getMEI({ removeIds: true }));
    tk.setOptions({ inputFrom: 'mei' });
    return tk.loadData(mei) ? { mei, ...read(mei) } : null;
  },
};

const run = commands[process.argv[2]];
for await (const line of readline.createInterface({ input: process.stdin, crlfDelay: Infinity })) {
  let out = null;
  try { out = run(JSON.parse(line)); } catch { /* not readable */ }
  process.stdout.write(JSON.stringify(out) + '\n');
}
