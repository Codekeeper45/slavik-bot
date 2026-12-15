import {apiFetch, el, toast} from "../api.js?v=109";

const base="/api/v2/telemetry";
const row=(...nodes)=>el("div",{class:"row",style:"flex-wrap:wrap;gap:8px"},...nodes);
const button=(text,onclick)=>el("button",{class:"btn sm",type:"button",text,onclick});
const text=(value)=>el("span",{text:value});
const json=(name,value)=>el("details",{},el("summary",{text:name,style:"cursor:pointer"}),
  el("pre",{style:"white-space:pre-wrap;overflow-wrap:anywhere;font-size:12px",text:JSON.stringify(value,null,2)}));
function download(name, obj){
  const url=URL.createObjectURL(new Blob([JSON.stringify(obj,null,2)],{type:"application/json"}));
  el("a",{href:url,download:name+".json"}).click();
  setTimeout(()=>URL.revokeObjectURL(url),3000);
}

export function inspector(host,chatId=0,initial=""){
  const input=el("input",{placeholder:"Ссылка Telegram, #ход, msg:123 или turn_id",value:initial,
    "aria-label":"Сцена",style:"flex:1;min-width:min(250px,100%)"});
  const body=el("div",{class:"col",style:"gap:10px;min-width:0"});
  const panel=el("section",{class:"col",style:"gap:12px;min-width:0"},
    el("style",{text:".scene-pair{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:16px}.scene-pair>div{overflow-wrap:anywhere;overflow:auto;max-height:62vh}.scene-mobile{display:none}@media(max-width:740px){.scene-mobile{display:flex}.scene-pair{display:block}.scene-pair[data-side='chat']>div+div,.scene-pair[data-side='models']>div:first-child{display:none}}"}),
    row(input,button("Открыть сцену",()=>load()),button("Сравнить версии",compare)),body);
  host.appendChild(panel);
  input.onkeydown=e=>{if(e.key==="Enter")load()};
  async function compare(){
    try{
      const list=await apiFetch(base+"/compare?chat_id="+(chatId||0));
      body.replaceChildren(text("Время хода в секундах · P50 / P90 / P95 · стоимость расчётная"),
        ...list.map(r=>row(el("strong",{text:r.version||"Без версии"}),text(r.kind+" · "+r.n+" ходов"),
          text([r.p50_ms,r.p90_ms,r.p95_ms].map(n=>(n/1000).toFixed(1)).join(" / ")),
          text("Ошибок инструментов "+r.tool_errors+" · проверено "+r.reviewed+" · $"+r.estimated_usd))));
    }catch(e){toast(e.message,"danger")}
  }
  async function load(scale=1){
    if(!input.value.trim())return input.focus();
    body.replaceChildren(text("Загружаю сцену…"));
    try{
      const s=await apiFetch(base+"/scene?"+new URLSearchParams({ref:input.value,chat_id:chatId||0,before:30*scale,after:15*scale}));
      const chat=el("div",{},el("strong",{text:"История чата"}));
      const models=el("div",{},el("strong",{text:"Контекст и действия"}));
      const grid=el("div",{class:"scene-pair","data-side":"chat"},chat,models);
      let anchor;
      for(const m of s.timeline){
        const pos=m.msg_id===s.msg_id?"Запрос":m.msg_id>s.msg_id?"Позже":m.in_tail===null?"Окно неизвестно":m.in_tail?"В окне":"Вне окна";
        const line=el("p",{},el("small",{class:"muted",text:pos+" · #"+m.msg_id+" · тема "+m.thread_id+(m.reply_to_msg_id?" ↳ "+m.reply_to_msg_id:"")+" · "+new Date(m.ts*1000).toLocaleTimeString()}),
          el("br"),el("strong",{text:m.sender_name+" "}),text(m.text||m.media_desc||m.media_type));
        if(m.msg_id===s.msg_id){line.style.borderLeft="3px solid currentColor";line.style.paddingLeft="8px";anchor=line}
        chat.append(line);
      }
      if(!s.timeline.length)chat.append(el("p",{text:"Нет доступной переписки"}));
      const pictures=el("div",{style:"display:flex;flex-wrap:wrap;gap:8px"});
      models.append(pictures);
      for(const r of s.spans){
        if(r.data?.jpeg && r.kind.startsWith("art.")){
          pictures.append(el("figure",{style:"flex:1;min-width:120px;margin:0"},
            el("img",{src:"data:image/jpeg;base64,"+r.data.jpeg,alt:r.kind,style:"width:100%"}),
            el("figcaption",{text:r.kind+" · "+r.artifact_id.slice(0,8)})));
        }
        const name=r.data?.model||r.kind;
        models.append(json([name,r.ms?r.ms+" мс":"",r.ok===0?"ошибка":"",r.job_id].filter(Boolean).join(" · "),r.data?.jpeg?{...r.data,jpeg:undefined}:r.data??r));
      }
      if(s.turn.final_text)models.append(el("p",{},el("strong",{text:"Ответ · "}),text(s.turn.final_text)));
      if(s.legacy_steps_incomplete)models.append(el("p",{text:"Старая запись инструментов оборвана"}));
      if(s.turn.steps?.length)models.append(json("Шаги в журнале · "+s.turn.steps.length,s.turn.steps));
      if(!s.spans.length)models.append(el("p",{text:"Входы моделей не сохранены"}));
      const mobile=row(button("Чат",()=>grid.dataset.side="chat"),button("Модели",()=>grid.dataset.side="models"));
      mobile.classList.add("scene-mobile");
      body.replaceChildren(row(el("strong",{text:"#"+(s.turn.id||s.turn_id)}),
        text(({partial:"Частичная история",metrics:"Только метрики",captured:"Есть запись"})[s.source]),
        button("Скачать JSON",()=>download("scene-"+s.turn_id,s)),
        scale<10?button("Больше контекста",()=>load(Math.min(10,scale*2))):null),
        row(...s.tasks.filter(t=>t.turn_id!==s.turn_id).map(t=>button(t.turn_id+" · "+t.state,()=>{input.value=t.turn_id;load()}))),
        mobile,grid,
        ...(s.review?[
          row(text("До первой квитанции, мс · "+(s.review.first_receipt_ms??"нет")),
              text("Без промежуточных сообщений · "+(s.review.first_non_progress_ms??"нет"))),
          el("p",{text:s.review.stages.map(x=>x.kind+(x.status?" ("+x.status+")":"")).join(" → ")}),
          json("Поручение, поправки и сигналы для ревью", {requirements:s.review.requirements,
            signals:s.review.signals,queued_without_receipt:s.review.queued_without_receipt}),
          json("Черновик, редактура и решение Terra",{edits:s.review.edits,final:s.review.final}),
          json("Этапы и время",s.review.stages),json("Модели по всей задаче",s.usage_by_model)
        ]:[]),
        json("Задачи и доставка",{tasks:s.tasks,delivery:s.delivery,outcome:s.outcome,elapsed_ms:s.elapsed_ms,recorder:s.recorder}),
        json("Исходники арта и правки",{art:s.art,edits:s.edits}),
        json("Реакции и ответы",s.feedback||[]),json("Токены и расчёт затрат",s.usage),
        json("Оценки",s.grades||[]));
      if(anchor)chat.scrollTop=Math.max(0,anchor.offsetTop-chat.firstElementChild.offsetTop-chat.clientHeight/2);
      if(s.chat_id<0 && s.turn.id){
        const fields={};
        const grades=row();
        for(const name of ["Результат","Точность","Инструменты","Скорость","Характер","Юмор","Оригинальность","Арт"]){
          fields[name]=el("input",{type:"number",min:0,max:10,style:"width:58px","aria-label":name});
          grades.append(el("label",{},text(name+" "),fields[name]));
        }
        const evidence=el("textarea",{placeholder:"Что произошло, номера сообщений, вклад GLM и Terra"});
        const alternative=el("input",{placeholder:"Другое возможное объяснение"});
        const confidence=el("select",{},...["низкая","средняя","высокая"].map(x=>el("option",{text:x})));
        const save=button("Сохранить оценку",async()=>{
          const scores=Object.fromEntries(Object.entries(fields).filter(([,i])=>i.value!=="").map(([k,i])=>[k,+i.value]));
          if(!Object.keys(scores).length||!evidence.value.trim())return toast("Укажите оценку и наблюдение","danger");
          try{
            save.disabled=true;
            await apiFetch(base+"/scene/"+encodeURIComponent(s.turn_id)+"/grade",{method:"POST",body:{scores,evidence:evidence.value,alternative:alternative.value,confidence:confidence.value}});
            await load(scale);
          }catch(e){toast(e.message,"danger")}finally{save.disabled=false}
        });
        body.append(el("details",{},el("summary",{text:"Оценить вручную · 0–10, пропуск без штрафа"}),
          el("div",{class:"col"},grades,evidence,alternative,row(text("Уверенность"),confidence,save))));
      }
    }catch(e){body.replaceChildren(text(e.message))}
  }
}
