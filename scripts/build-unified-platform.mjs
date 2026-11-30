// Reproducible build: AI Vue library + canonical React shell, without an iframe.
import fs from 'node:fs';import path from 'node:path';import {spawnSync} from 'node:child_process';import {fileURLToPath} from 'node:url';import {createHash} from 'node:crypto';
const root=path.resolve(path.dirname(fileURLToPath(import.meta.url)),'..');
const ai=process.argv[2]&&path.resolve(process.argv[2]);
if(!ai||!fs.existsSync(path.join(ai,'vite.embedded.config.mjs')))throw Error('Usage: node scripts/build-unified-platform.mjs <AI repository>');
function run(args,cwd,env={}){const p=spawnSync(process.execPath,args,{cwd,stdio:'inherit',env:{...process.env,...env}});if(p.status!==0)throw Error('Build failed');}
run(['node_modules/vite/bin/vite.js','build','--config','vite.embedded.config.mjs'],ai);
const output=path.join(root,'frontend/public/ai-assets');fs.mkdirSync(output,{recursive:true});
const files={};
for(const name of ['ai-workspace.js','ai-workspace.css']){
 const data=fs.readFileSync(path.join(ai,'dist-embedded',name));fs.writeFileSync(path.join(output,name),data);files[name]=createHash('sha256').update(data).digest('hex');
}
const source=spawnSync('git',['rev-parse','HEAD'],{cwd:ai,encoding:'utf8'}).stdout.trim();
fs.writeFileSync(path.join(output,'manifest.json'),JSON.stringify({source,files},null,2));
run(['node_modules/react-scripts/bin/react-scripts.js','build'],path.join(root,'frontend'),{CI:'true',GENERATE_SOURCEMAP:'false'});
