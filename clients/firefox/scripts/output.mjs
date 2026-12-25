import {homedir} from 'node:os';
import {resolve,sep} from 'node:path';
import {parseArgs} from 'node:util';

export function outputDirectory(args=[],env=process.env){
  const {values}=parseArgs({args,options:{'out-dir':{type:'string'}}});
  const path=values['out-dir']??env.DOCSRC_FIREFOX_OUT_DIR??'artifacts';
  if(!path.trim()) throw Error('Specify a non-empty Firefox output directory.');
  const dir=resolve(path.replace(/^~(?=\/|$)/,()=>homedir()));
  const dist=resolve('dist');
  if(dir===dist || dir.startsWith(dist+sep)) throw Error('Choose an output directory outside dist/.');
  return dir;
}
