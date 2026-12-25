// Export reproducible macOS assets with the Terminal workspace's existing sharp dependency.
const sharp = require(require.resolve('sharp', {paths:[require('node:path').resolve(__dirname,'../services/terminal')]}));
const fs = require('node:fs');
const path = require('node:path');
const {execFileSync} = require('node:child_process');
const source = path.resolve(__dirname, '../console/Brand');
const output = path.join(source, 'Resources');
const temp = fs.mkdtempSync(path.join(require('node:os').tmpdir(), 'otter-'));
const set = path.join(temp, 'GeminiBridge.iconset');
async function render() {
  fs.mkdirSync(output, {recursive:true});
  fs.mkdirSync(set);
  const svg = fs.readFileSync(path.join(source, 'Otter.svg'), 'utf8');
  const icon = await sharp(Buffer.from(svg), {density:144}).resize(1024).png().toBuffer();
  const mascot = await sharp(Buffer.from(svg.replace(/<g id="tile">[\s\S]*?<\/g>/, '')), {density:144})
    .extract({left:248, top:248, width:1552, height:1552}).resize(768).png().toBuffer();
  fs.writeFileSync(path.join(source,'Otter.png'),mascot);
  fs.writeFileSync(path.join(source,'GeminiBridge.png'),icon);
  for (const points of [16,32,128,256,512]) {
    for (const scale of [1,2]) {
      const size = points * scale;
      await sharp(icon).resize(size).png().toFile(path.join(set,`icon_${points}x${points}${scale===2?'@2x':''}.png`));
    }
  }
  execFileSync('/usr/bin/iconutil', ['-c','icns',set,'-o',path.join(output,'GeminiBridge.icns')]);
  await sharp(mascot).resize(112).png().toFile(path.join(output,'Otter.png'));
  const mark = fs.readFileSync(path.join(source,'Menu.svg'),'utf8');
  for (const alert of [false,true]) {
    const glyph = alert ? mark.replace('</svg>', '<circle cx="16.4" cy="13.5" r="4.5" fill="white"/><circle cx="16.4" cy="13.5" r="3.1"/></svg>') : mark;
    for(const scale of [1,2]) {
      const raster = sharp(Buffer.from(glyph),{density:576});
      // Remove the white ring from the template by using its inverse luminance as opacity.
      const {data,info}=await raster.ensureAlpha().raw().toBuffer({resolveWithObject:true});
      for(let i=0;i<data.length;i+=4) {
        data[i+3]=Math.round(data[i+3]*(255-data[i])/255);
        data[i]=data[i+1]=data[i+2]=0;
      }
      await sharp(data,{raw:info}).resize(20*scale,18*scale).png().toFile(path.join(output,`Bridge${alert?'Alert':''}Template${scale===2?'@2x':''}.png`));
    }
  }
}
render().finally(()=>fs.rmSync(temp,{recursive:true,force:true}));
