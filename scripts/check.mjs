// Release checks that need no model: both manifests and both marketplaces name the same plugins at the same
// version, every plugin folder has its LICENSE and NOTICE, skills have a name matching their folder and a
// description, and on a pull request any change to a plugin comes with a new version (the release workflow
// publishes a version once, on merge to main).
import { readFileSync, readdirSync, existsSync } from 'node:fs';
import { execFileSync } from 'node:child_process';

const errors = [];
const json = path => JSON.parse(readFileSync(path, 'utf8'));
const claudeMarket = json('.claude-plugin/marketplace.json');
const codexMarket = json('.agents/plugins/marketplace.json');
const codexEntries = new Map(codexMarket.plugins.map(entry => [entry.name, entry]));

for (const plugin of readdirSync('plugins', { withFileTypes: true }).filter(item => item.isDirectory())) {
  for (const file of ['LICENSE', 'NOTICE']) {
    if (!existsSync(`plugins/${plugin.name}/${file}`)) errors.push(`plugins/${plugin.name}/${file}: missing`);
  }
}

for (const entry of claudeMarket.plugins) {
  const dir = entry.source.replace(/^\.\//, '');
  const claude = json(`${dir}/.claude-plugin/plugin.json`);
  const codex = json(`${dir}/.codex-plugin/plugin.json`);
  if (claude.name !== entry.name || codex.name !== entry.name) errors.push(`${dir}: plugin names differ from the marketplace entry ${entry.name}`);
  if (new Set([entry.version, claude.version, codex.version]).size !== 1) errors.push(`${dir}: versions differ (marketplace ${entry.version}, Claude ${claude.version}, Codex ${codex.version})`);
  if (codexEntries.get(entry.name)?.source?.path !== entry.source) errors.push(`${entry.name}: missing or different in .agents/plugins/marketplace.json`);
  codexEntries.delete(entry.name);

  for (const skill of readdirSync(`${dir}/skills`)) {
    const file = `${dir}/skills/${skill}/SKILL.md`;
    if (!existsSync(file)) { errors.push(`${file}: missing`); continue; }
    const front = readFileSync(file, 'utf8').match(/^---\n([\s\S]*?)\n---/)?.[1] || '';
    if (front.match(/^name:\s*(.+)$/m)?.[1].trim() !== skill) errors.push(`${file}: name must be ${skill}`);
    if (!/^description:\s*\S/m.test(front)) errors.push(`${file}: description missing`);
  }

  const base = process.env.BASE_REF;
  if (base) {
    const changed = execFileSync('git', ['diff', '--name-only', `origin/${base}...HEAD`, '--', dir], { encoding: 'utf8' }).trim();
    let before = null;
    try { before = JSON.parse(execFileSync('git', ['show', `origin/${base}:${dir}/.claude-plugin/plugin.json`], { encoding: 'utf8' })).version; } catch {}
    if (changed && before === claude.version) errors.push(`${dir}: changed without a version bump (still ${before})`);
  }
}
for (const name of codexEntries.keys()) errors.push(`${name}: only in .agents/plugins/marketplace.json`);

if (errors.length) { console.error(errors.map(error => `✘ ${error}`).join('\n')); process.exit(1); }
console.log(`✔ ${claudeMarket.plugins.length} plugin(s) consistent`);
