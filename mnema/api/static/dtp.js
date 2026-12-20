/* Кастомный popup для input[type="datetime-local"] (стили .dtp-* в base.html).
 * Родной popup Chrome закрыт (mousedown preventDefault + скрытая иконка),
 * вместо него — свой: календарь даты + колонки часов и минут (кратно 5).
 * Значение пишется в родной input в формате YYYY-MM-DDTHH:MM.
 *
 * Правила удобства (12.2026):
 *  - пустое поле → предвыбрано «сейчас» (вверх до 5 минут); прошлые даты
 *    остаются доступны (архивные встречи);
 *  - пара «начало → окончание» (input[name=start_at]/[name=end_at] одной
 *    формы): после выбора начала окончание подставляется «начало + 30 мин»,
 *    если оно пустое или перестало быть позже начала;
 *  - в списке окончания нельзя выбрать день или время до начала (и
 *    симметрично — в списке начала после конца): дни и часы дизейблятся;
 *  - при открытии колонки «Час»/«Мин» прокручиваются к выбранному времени
 *    (иначе «сейчас» 15:30 оставалось за видимой областью), а после клика
 *    прокрутка колонок не сбрасывается к началу.
 *
 * Чистые функции экспортируются для тестов: node --test tests/js/
 */
(function(){
'use strict';
var MONTHS=['Январь','Февраль','Март','Апрель','Май','Июнь','Июль','Август','Сентябрь','Октябрь','Ноябрь','Декабрь'];
var END_OFFSET_MIN = 30; // подстановка «Окончания» после выбора начала

function pad(n){return String(n).padStart(2,'0');}
function parse(v){
  var m=/^(\d{4})-(\d{2})-(\d{2})T(\d{2}):(\d{2})$/.exec(v||'');
  if(!m||isNaN(new Date(v+':00').getTime())) return null;
  return {y:+m[1],mo:+m[2]-1,d:+m[3],h:+m[4],mi:+m[5]};
}
function fmt(t){return t.y+'-'+pad(t.mo+1)+'-'+pad(t.d)+'T'+pad(t.h)+':'+pad(t.mi);}
function clone(t){return JSON.parse(JSON.stringify(t));}
function snapMin(t){var r=Math.round(t.mi/5)*5; if(r===60){r=0;t.h+=1;} if(t.h===24){t.h=0;var d=new Date(t.y,t.mo,t.d+1);t.y=d.getFullYear();t.mo=d.getMonth();t.d=d.getDate();} t.mi=r; return t;}
function ceilMin(t){
  var r=t.mi+((5-t.mi%5)%5);
  if(r===60){r=0;t.h+=1;}
  if(t.h===24){t.h=0;var d=new Date(t.y,t.mo,t.d+1);t.y=d.getFullYear();t.mo=d.getMonth();t.d=d.getDate();}
  t.mi=r; return t;
}
function addMin(t,n){
  var d=new Date(t.y,t.mo,t.d,t.h,t.mi+n);
  return {y:d.getFullYear(),mo:d.getMonth(),d:d.getDate(),h:d.getHours(),mi:d.getMinutes()};
}
function toDraft(d){return {y:d.getFullYear(),mo:d.getMonth(),d:d.getDate(),h:d.getHours(),mi:d.getMinutes()};}
function mins(t){return t.h*60+t.mi;}
function cmpDT(a,b){
  if(a.y!==b.y) return a.y<b.y?-1:1;
  if(a.mo!==b.mo) return a.mo<b.mo?-1:1;
  if(a.d!==b.d) return a.d<b.d?-1:1;
  if(mins(a)!==mins(b)) return mins(a)<mins(b)?-1:1;
  return 0;
}
function sameDay(a,b){return a&&b&&a.y===b.y&&a.mo===b.mo&&a.d===b.d;}
function cmpDay(a,b){return cmpDT({y:a.y,mo:a.mo,d:a.d,h:0,mi:0},{y:b.y,mo:b.mo,d:b.d,h:0,mi:0});}
/* Окончание: пустое, равное или раньше начала → начало+offset; валидное — не трогать. */
function endBump(startT,endT,offset){
  return (!endT||cmpDT(endT,startT)<=0)?addMin(startT,offset):null;
}
/* День целиком вне диапазона пары (для календаря). */
function dayDisabled(dayT,minT,maxT){
  if(minT&&cmpDay(dayT,minT)<0) return true;
  if(maxT&&cmpDay(dayT,maxT)>0) return true;
  return false;
}
/* Конкретное время дня (для колонок часов/минут). */
function optDisabled(hh,mm,dayT,minT,maxT){
  if(minT){
    if(cmpDay(dayT,minT)<0) return true;
    if(sameDay(dayT,minT)&&mins({h:hh,mi:mm})<mins(minT)) return true;
  }
  if(maxT){
    if(cmpDay(dayT,maxT)>0) return true;
    if(sameDay(dayT,maxT)&&mins({h:hh,mi:mm})>mins(maxT)) return true;
  }
  return false;
}
function optHourDisabled(hh,dayT,minT,maxT){
  if(minT&&sameDay(dayT,minT)&&hh<minT.h) return true;
  if(maxT&&sameDay(dayT,maxT)&&hh>maxT.h) return true;
  return false;
}
/* Целевой scrollTop колонки часов/минут.
 * center — выбранный пункт по центру (при открытии пикера),
 * иначе — минимальный сдвиг, чтобы пункт просто был виден (после клика). */
function colScrollTop(prev, delta, itemH, viewH, maxScroll, center){
  var t;
  if(center) t=prev+delta-(viewH-itemH)/2;
  else if(delta<0) t=prev+delta;
  else if(delta+itemH>viewH) t=prev+delta+itemH-viewH;
  else t=prev;
  if(t<0) t=0;
  if(t>maxScroll) t=maxScroll;
  return t;
}
/* Нижняя граница: значение пары (начало для окончания) важнее min инпута. */
function minBound(inpMin, pairStartValue){
  var s=parse(pairStartValue);
  if(s) return s;
  return inpMin?parse(inpMin):null;
}
/* Дефолт пустого поля: «сейчас» (вверх до 5 мин); для окончания — начало+offset. */
function defaultFor(inp,now){
  if(isEndInput(inp)){
    var st=pairStart(inp);
    var sv=st?parse(st.value):null;
    if(sv) return addMin(sv,END_OFFSET_MIN);
  }
  return ceilMin(toDraft(now||new Date()));
}

/* ---------------- DOM-склейка ---------------- */
var panel=null,cur=null,view=null,draft=null,minT=null,maxT=null;

function isEndInput(inp){return inp.name==='end_at'||inp.id==='id_end_at';}
function isStartInput(inp){return inp.name==='start_at'||inp.id==='id_start_at';}
function scopeOf(inp){var f=inp.closest&&inp.closest('form');return f||document;}
function pairStart(inp){return scopeOf(inp).querySelector('input[name="start_at"], #id_start_at, #edit_start_at');}
function pairEnd(inp){return scopeOf(inp).querySelector('input[name="end_at"], #id_end_at, #edit_end_at');}

function syncPair(inp,t){
  if(!isStartInput(inp)) return;
  var end=pairEnd(inp);
  if(!end) return;
  var nb=endBump(t,parse(end.value),END_OFFSET_MIN);
  if(nb){
    end.value=fmt(nb);
    end.dispatchEvent(new Event('input',{bubbles:true}));
    end.dispatchEvent(new Event('change',{bubbles:true}));
  }
}
function emit(){
  cur.value=draft?fmt(draft):'';
  cur.dispatchEvent(new Event('input',{bubbles:true}));
  cur.dispatchEvent(new Event('change',{bubbles:true}));
}
/* Колонки часов/минут: выбранный пункт в зоне видимости.
 * center=true — по центру (открытие), иначе — минимальный сдвиг.
 * Считаем по getBoundingClientRect: у .dtp-col-l нет position, offsetTop
 * отсчитывается от всей панели, и центрирование съезжало бы на высоту шапки. */
function scrollCols(center){
  ['#dtpH','#dtpM'].forEach(function(sel){
    var l=panel&&panel.querySelector(sel); if(!l||!l.clientHeight) return;
    var s=l.querySelector('.dtp-opt.sel'); if(!s) return;
    var lr=l.getBoundingClientRect(), sr=s.getBoundingClientRect();
    l.scrollTop=colScrollTop(l.scrollTop,sr.top-lr.top,sr.height,l.clientHeight,
      Math.max(0,l.scrollHeight-l.clientHeight),!!center);
  });
}
function ensure(){
  if(panel) return panel;
  panel=document.createElement('div');
  panel.className='dtp'; panel.hidden=true;
  panel.addEventListener('mousedown',function(e){e.preventDefault();});
  panel.addEventListener('click',function(e){
    var b=e.target.closest('[data-act]'); if(!b||b.disabled) return;
    var a=b.getAttribute('data-act');
    if(!draft){ var n=new Date(); draft={y:n.getFullYear(),mo:n.getMonth(),d:n.getDate(),h:0,mi:0}; }
    if(a==='prev'){ view.mo--; if(view.mo<0){view.mo=11;view.y--;} }
    else if(a==='next'){ view.mo++; if(view.mo>11){view.mo=0;view.y++;} }
    else if(a==='day'){ var d=parse(b.getAttribute('data-v')); draft.y=d.y;draft.mo=d.mo;draft.d=d.d; }
    else if(a==='hour'){ draft.h=+b.getAttribute('data-v'); }
    else if(a==='min'){ draft.mi=+b.getAttribute('data-v'); }
    else if(a==='today'){ var t=new Date(); draft.y=t.getFullYear();draft.mo=t.getMonth();draft.d=t.getDate(); view={y:draft.y,mo:draft.mo}; }
    else if(a==='clear'){ draft=null; emit(); close(); return; }
    else if(a==='ok'){ var f=cur; close(); if(f) f.focus(); return; }
    snapMin(draft); emit(); render();
  });
  document.body.appendChild(panel);
  return panel;
}
function render(){
  var y=view.y, mo=view.mo;
  var first=new Date(y,mo,1), start=new Date(y,mo,1-((first.getDay()+6)%7));
  var today=new Date();
  var dayMin=minT?clone(minT):null, dayMax=maxT?clone(maxT):null;
  var h='<div class="dtp-left"><div class="dtp-head">'+
    '<button type="button" class="dtp-nav" data-act="prev" aria-label="Предыдущий месяц">‹</button>'+
    '<span class="dtp-title">'+MONTHS[mo]+' '+y+'</span>'+
    '<button type="button" class="dtp-nav" data-act="next" aria-label="Следующий месяц">›</button></div><div class="dtp-grid">';
  ['Пн','Вт','Ср','Чт','Пт','Сб','Вс'].forEach(function(d){h+='<span class="dtp-dow">'+d+'</span>';});
  for(var i=0;i<42;i++){
    var d=new Date(start.getFullYear(),start.getMonth(),start.getDate()+i);
    var dd=toDraft(d);
    var sel=draft&&sameDay(dd,draft);
    var isToday=sameDay(dd,toDraft(today));
    var dis=dayDisabled(dd,minT,maxT);
    h+='<button type="button" data-act="day" data-v="'+d.getFullYear()+'-'+pad(d.getMonth()+1)+'-'+pad(d.getDate())+'T00:00"'+(dis?' disabled':'')+
      ' class="dtp-day'+(d.getMonth()!==mo?' other':'')+(isToday?' today':'')+(sel?' sel':'')+'">'+d.getDate()+'</button>';
  }
  var todayDis=dayDisabled(toDraft(today),minT,maxT);
  h+='</div><div class="dtp-foot"><button type="button" data-act="clear">Очистить</button>'+
    '<button type="button" data-act="today"'+(todayDis?' disabled':'')+'>Сегодня</button>'+
    '<button type="button" class="primary" data-act="ok">Готово</button></div></div>';
  h+='<div class="dtp-times"><div class="dtp-col"><div class="dtp-col-h">Час</div><div class="dtp-col-l" id="dtpH">';
  for(var hh=0;hh<24;hh++){
    var hdis=optHourDisabled(hh,draft||toDraft(today),minT,maxT);
    h+='<button type="button" data-act="hour" data-v="'+hh+'"'+(hdis?' disabled':'')+' class="dtp-opt'+(draft&&draft.h===hh?' sel':'')+'">'+pad(hh)+'</button>';
  }
  h+='</div></div><div class="dtp-col"><div class="dtp-col-h">Мин</div><div class="dtp-col-l" id="dtpM">';
  for(var mm=0;mm<60;mm+=5){
    var mdis=optDisabled(draft?draft.h:0,mm,draft||toDraft(today),minT,maxT);
    h+='<button type="button" data-act="min" data-v="'+mm+'"'+(mdis?' disabled':'')+' class="dtp-opt'+(draft&&draft.mi===mm?' sel':'')+'">'+pad(mm)+'</button>';
  }
  h+='</div></div></div>';
  var prevH=panel?panel.querySelector('#dtpH'):null, prevM=panel?panel.querySelector('#dtpM'):null;
  var sh=prevH?prevH.scrollTop:0, sm=prevM?prevM.scrollTop:0;
  ensure().innerHTML=h;
  // innerHTML сбрасывает прокрутку колонок — возвращаем её, иначе после каждого
  // клика список часов/минут уезжал бы в начало
  var nh=panel.querySelector('#dtpH'), nm=panel.querySelector('#dtpM');
  if(nh) nh.scrollTop=sh;
  if(nm) nm.scrollTop=sm;
  if(draft&&!panel.hidden) scrollCols(false);
}
function place(){
  var p=ensure();
  p.hidden=false;
  p.style.left='0px'; p.style.top='0px';
  var r=cur.getBoundingClientRect(), w=p.offsetWidth, ht=p.offsetHeight;
  var x=Math.max(4,Math.min(r.left,window.innerWidth-w-4));
  var yy=r.bottom+6;
  if(yy+ht>window.innerHeight-4) yy=Math.max(4,r.top-ht-6);
  p.style.left=x+'px'; p.style.top=yy+'px';
}
function open(inp){
  close();
  cur=inp;
  var t=parse(inp.value);
  draft=t?snapMin(clone(t)):defaultFor(inp);
  minT=maxT=null;
  if(isEndInput(inp)){
    var s=pairStart(inp); minT=minBound(inp.min, s?s.value:'');
  }else{
    minT=inp.min?parse(inp.min):null;
    if(isStartInput(inp)){
      var e=pairEnd(inp); if(e) maxT=parse(e.value);
    }
  }
  var n=new Date();
  view=t?{y:t.y,mo:t.mo}:{y:draft.y,mo:draft.mo};
  render(); place();
  // панель становится видимой только в place(): прокрутка до этого момента
  // не работает (display:none), поэтому центрируем выбранное время уже после
  scrollCols(true);
}
function close(){
  // пара «начало → окончание» синхронизируется по финальному закоммиченному
  // значению (не по промежуточным кликам в пикере): конец подставится
  // «начало+30», только когда пикер закрыт и начало реально записано.
  if(cur){
    var t=parse(cur.value);
    if(t) syncPair(cur,t);
  }
  if(panel) panel.hidden=true;
  cur=null; minT=maxT=null;
}
if(typeof document!=='undefined'){
  document.addEventListener('mousedown',function(e){
    var inp=e.target.closest&&e.target.closest('input[type="datetime-local"]');
    if(inp){ e.preventDefault(); open(inp); return; }
    if(cur&&panel&&!panel.hidden&&!panel.contains(e.target)) close();
  });
  document.addEventListener('keydown',function(e){
    if(cur&&panel&&!panel.hidden&&e.key==='Escape') close();
  });
  // время, введённое с клавиатуры в родной инпут, округляем до 5 и
  // синхронизируем пару (сдвиг начала позже конца подравнивает конец)
  document.addEventListener('change',function(e){
    var t=e.target;
    if(t&&t.matches&&t.matches('input[type="datetime-local"]')&&t!==cur){
      var p=parse(t.value);
      if(p){
        var s=snapMin(p), f=fmt(s);
        if(f!==t.value) t.value=f;
        syncPair(t,s);
      }
    }
  },true);
}

/* Экспорт чистых функций для node --test (tests/js/) */
if(typeof module!=='undefined'&&module.exports){
  module.exports={MONTHS:MONTHS,END_OFFSET_MIN:END_OFFSET_MIN,
    pad:pad,parse:parse,fmt:fmt,clone:clone,snapMin:snapMin,ceilMin:ceilMin,
    addMin:addMin,toDraft:toDraft,mins:mins,cmpDT:cmpDT,sameDay:sameDay,
    endBump:endBump,minBound:minBound,dayDisabled:dayDisabled,optDisabled:optDisabled,
    optHourDisabled:optHourDisabled,colScrollTop:colScrollTop};
}
})();
