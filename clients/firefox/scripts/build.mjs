import {rmSync, mkdtempSync, mkdirSync, cpSync, existsSync, renameSync, readFileSync, writeFileSync} from 'node:fs';
import {spawnSync} from 'node:child_process';
import {resolve} from 'node:path';
import {outputDirectory} from './output.mjs';
const output=outputDirectory(process.argv.slice(2));
const artifact=resolve(output,'docsrc-firefox.xpi');
// Clear stale CI output, but only replace a user's external package on success.
if(output===resolve('artifacts')) rmSync(artifact,{force:true});
const compiler = existsSync('node_modules/typescript/bin/tsc') ? [process.execPath, 'node_modules/typescript/bin/tsc'] : ['tsc'];
const version = spawnSync(compiler[0], [...compiler.slice(1),'--version'], {encoding:'utf8'});
if (version.stdout?.trim() !== 'Version 5.8.3') throw Error('TypeScript 5.8.3 required; install the pinned compiler per README.');
rmSync('dist',{recursive:true,force:true});mkdirSync('dist');
const result=spawnSync(compiler[0],[...compiler.slice(1),'-p','tsconfig.json'],{stdio:'inherit'});
if(result.status!==0) process.exit(result.status||1);
cpSync('static','dist',{recursive:true});
const sharedUi='../../src/docsrc/server/static/vendor/dardatech-ui/assets';
for (const name of ['ui.css','ibm-plex-mono-bold.woff2','ibm-plex-mono-OFL.txt'])
  cpSync(sharedUi+'/'+name,'dist/'+name);
// Reuse the pinned dashboard meter without importing the rest of the dashboard layout.
const meter=readFileSync(sharedUi+'/dashboard.css','utf8').match(/^\.meter\{[^]*?(?=^\.reader-task-header\{)/m)?.[0];
if (!meter?.includes('@keyframes meter-sweep')) throw Error('The shared dashboard meter styles changed.');
writeFileSync('dist/meter.css',meter);
for (const name of ['PRIVACY.md','THIRD_PARTY_NOTICES.md']) cpSync(name,'dist/'+name);

// An XPI is a ZIP of dist's contents, not of the containing directory.
mkdirSync(output,{recursive:true});
const temp=mkdtempSync(resolve(output,'.docsrc-firefox-'));
try {
  const pending=resolve(temp,'package.xpi');
  const archive=spawnSync('zip',['-q','-X','-r',pending,'.'],{cwd:'dist',stdio:'inherit'});
  if(archive.error || archive.status!==0)
    throw Error('Firefox packaging failed; install the zip command and retry.',{cause:archive.error});
  renameSync(pending,artifact);
} finally {
  rmSync(temp,{recursive:true,force:true});
}
console.log('Unsigned Firefox package:',artifact);
