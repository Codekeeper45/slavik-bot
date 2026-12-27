# Скилл: Мини-игра на HTML5 Canvas в одном файле
Генерирует самодостаточный HTML-файл с игрой на canvas (движение WASD, сбор монет, преследователи, HUD, коллизии с препятствиями) и отправляет его в чат через send_file.

## Когда использовать
- Просят сделать мини-игру/интерактив в одном HTML-файле
- Нужен аркадный прототип на canvas с управлением и HUD
- Просят 'игру в телеграме' как отправляемый HTML-файл

## Рецепт
```python
import os

HTML = r'''<!DOCTYPE html>
<html lang="ru">
<head>
<meta charset="UTF-8">
<title>Canvas Mini Game</title>
<style>
  html,body{margin:0;height:100%;background:#0d0f14;overflow:hidden;font-family:-apple-system,Segoe UI,Roboto,sans-serif}
  canvas{display:block;margin:0 auto;background:#20242c}
  #hud{position:fixed;top:12px;left:12px;color:#e8e8e8;font-size:15px;line-height:1.5;text-shadow:0 2px 6px #000;pointer-events:none}
  #hud b{color:#ffd166}
  #tip{position:fixed;bottom:12px;left:12px;color:#8b93a1;font-size:13px;pointer-events:none}
</style>
</head>
<body>
<canvas id="c" width="960" height="620"></canvas>
<div id="hud">SCORE: <b id="score">0</b> &nbsp; CHASERS: <span id="stars">-</span></div>
<div id="tip">WASD / arrows - move. Collect coins, avoid chasers.</div>
<script>
const c=document.getElementById('c'),x=c.getContext('2d');
const W=c.width,H=c.height;
let score=0;
const keys={};
addEventListener('keydown',e=>{keys[e.key.toLowerCase()]=1;if(['arrowup','arrowdown','arrowleft','arrowright',' '].includes(e.key.toLowerCase()))e.preventDefault();});
addEventListener('keyup',e=>{keys[e.key.toLowerCase()]=0;});

const blocks=[];
const bw=110,bh=90,gap=70;
for(let by=0;by<4;by++)for(let bx=0;bx<6;bx++){
  const r={x:60+bx*(bw+gap),y:60+by*(bh+gap),w:bw,h:bh};
  if(r.x+r.w<W-40 && r.y+r.h<H-40) blocks.push(r);
}
const car={x:W/2,y:H-20,ang:-Math.PI/2,v:0};
const chasers=[{x:80,y:H-60,v:0},{x:W-90,y:40,v:0}];
const coins=[];
function spawnCoin(){let p,ok=false,t=0;
  while(!ok&&t++<80){p={x:40+Math.random()*(W-80),y:40+Math.random()*(H-80),r:9};
    ok=!blocks.some(b=>p.x>b.x-14&&p.x<b.x+b.w+14&&p.y>b.y-14&&p.y<b.y+b.h+14);}
  if(ok)coins.push(p);}
for(let i=0;i<9;i++)spawnCoin();

function hit(px,py,rad=13){return blocks.some(b=>px>b.x-rad&&px<b.x+b.w+rad&&py>b.y-rad&&py<b.y+b.h+rad);}

function loop(){
  const up=keys['w']||keys['arrowup'],dn=keys['s']||keys['arrowdown'];
  const lf=keys['a']||keys['arrowleft'],rt=keys['d']||keys['arrowright'];
  if(up)car.v=Math.min(car.v+0.22,4.6);
  if(dn)car.v=Math.max(car.v-0.28,-2.2);
  car.v*=0.965;
  if(Math.abs(car.v)>0.15){
    car.ang+=(lf?-1:0)*0.055*Math.sign(car.v)+(rt?1:0)*0.055*Math.sign(car.v);
  }
  const nx=car.x+Math.cos(car.ang)*car.v, ny=car.y+Math.sin(car.ang)*car.v;
  if(!hit(nx,ny)){car.x=nx;car.y=ny;} else {car.v*=-0.25;}
  car.x=Math.max(18,Math.min(W-18,car.x));car.y=Math.max(18,Math.min(H-18,car.y));

  for(let i=coins.length-1;i>=0;i--){
    const co=coins[i];
    if(Math.hypot(co.x-car.x,co.y-car.y)<20){coins.splice(i,1);score+=10;spawnCoin();}
  }

  for(const ch of chasers){
    const dx=car.x-ch.x,dy=car.y-ch.y,d=Math.hypot(dx,dy)||1;
    const sp=1.35;
    const tx=ch.x+dx/d*sp, ty=ch.y+dy/d*sp;
    if(!hit(tx,ty,10)){ch.x=tx;ch.y=ty;}
    if(d<22){score=Math.max(0,score-5);ch.x=80;ch.y=H-60;}
  }

  x.fillStyle='#20242c';x.fillRect(0,0,W,H);
  x.fillStyle='#2c313b';
  for(const b of blocks)x.fillRect(b.x,b.y,b.w,b.h);
  x.fillStyle='#ffd166';
  for(const co of coins){x.beginPath();x.arc(co.x,co.y,co.r,0,7);x.fill();}
  x.fillStyle='#ff5c5c';
  for(const ch of chasers){x.beginPath();x.arc(ch.x,ch.y,11,0,7);x.fill();}
  x.save();x.translate(car.x,car.y);x.rotate(car.ang);
  x.fillStyle='#4cc9f0';x.fillRect(-14,-8,28,16);
  x.restore();

  document.getElementById('score').textContent=score;
  document.getElementById('stars').textContent=chasers.length;
  requestAnimationFrame(loop);
}
loop();
</script>
</body>
</html>'''

path = '/workspace/canvas_mini_game.html'
with open(path, 'w', encoding='utf-8') as f:
    f.write(HTML)
print(inspect_artifact(path))  # проверка размера, внешних ссылок и наличия canvas
send_file(path, caption='Мини-игра на HTML5 Canvas — открой файл в браузере (WASD / стрелки)')
```

## Проверка и выдача
- Проверь файл через `inspect_artifact(path)` — убедись, что нет сломанных внешних CDN-зависимостей (для автономной игры всё должно работать оффлайн в одном `.html`).
- Если проект состоит из нескольких файлов (`index.html`, `style.css`, `game.js`, ассеты) — положи их в папку с `README.md`, упакуй через `package_files(["my_game"], output="my_game.zip")` и отправь ZIP через `send_file`.
- После отправки файла с понятной подписью, если добавить нечего — возвращай `[SILENT]`.
