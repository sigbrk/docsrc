import {test} from 'node:test';
import assert from 'node:assert/strict';
import {execFileSync} from 'node:child_process';
import {readFileSync,readdirSync} from 'node:fs';
import {join,resolve} from 'node:path';
import {homedir} from 'node:os';
import {outputDirectory} from '../scripts/output.mjs';

test('Firefox output defaults to artifacts and the command line overrides the environment',()=>{
  assert.equal(outputDirectory([],{}),resolve('artifacts'));
  const env={DOCSRC_FIREFOX_OUT_DIR:'~/Downloads'};
  assert.equal(outputDirectory([],env),join(homedir(),'Downloads'));
  assert.equal(outputDirectory(['--out-dir','my builds'],env),resolve('my builds'));
  assert.throws(()=>outputDirectory(['--out-dir=dist/packages']),/outside dist/);
  assert.throws(()=>outputDirectory(['--out-dir=']),/non-empty/);
});

function files(root,dir=''){
  return readdirSync(join(root,dir),{withFileTypes:true}).flatMap(entry=>{
    const path=join(dir,entry.name);
    return entry.isDirectory()?files(root,path):[path];
  }).sort();
}

test('XPI contains all and only built extension files at the archive root',()=>{
  const xpi=join(outputDirectory(),'docsrc-firefox.xpi');
  execFileSync('unzip',['-tq',xpi]);
  const names=execFileSync('unzip',['-Z1',xpi],{encoding:'utf8'}).trim().split('\n')
    .filter(name=>!name.endsWith('/')).sort();
  assert.deepEqual(names,files('dist'));
  for(const name of names)
    assert.deepEqual(execFileSync('unzip',['-p',xpi,name]),readFileSync(join('dist',name)),name);
  for(const name of ['ui.css','ibm-plex-mono-bold.woff2','ibm-plex-mono-OFL.txt'])
    assert.deepEqual(readFileSync(join('dist',name)),readFileSync(join('../../src/docsrc/server/static/vendor/dardatech-ui/assets',name)),name);
  const meter=readFileSync(join('dist','meter.css'),'utf8');
  assert.match(meter,/\.meter-track\[data-indeterminate\]/);
  assert.ok(readFileSync('../../src/docsrc/server/static/vendor/dardatech-ui/assets/dashboard.css','utf8').includes(meter));
  const manifest=JSON.parse(execFileSync('unzip',['-p',xpi,'manifest.json'],{encoding:'utf8'}));
  assert.equal(manifest.browser_specific_settings.gecko.id,'capture@docsrc.local');
  assert.match(manifest.content_security_policy.extension_pages,/\bfont-src 'self';/);
  for(const path of [manifest.background.page,manifest.action.default_popup,manifest.options_ui.page,
    ...Object.values(manifest.icons),'js/background.js','js/popup.js','js/options.js'])
    assert.ok(names.includes(path),path);
});
