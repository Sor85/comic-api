'use strict';
// Browsed marks: a search or browse result card that stays at least half on screen for BROWSED_DWELL ms
// is recorded on the server. Cards only dim from the snapshot taken when a list loads, so the list the
// user is scrolling never changes under them; cards browsed now show as browsed on the next load.
const BROWSED_DWELL=600;
const browsed={known:new Set(),session:new Set(),pending:new Set(),timer:0,observer:null,dwell:new Map(),failingSince:0};
const browsedKey=item=>`${item.source}:${String(item.id)}`;
const isBrowsed=item=>!!item?.source&&browsed.known.has(browsedKey(item));
const browsedBody=keys=>JSON.stringify({items:[...keys].map(key=>{const at=key.indexOf(':');return {source:key.slice(0,at),id:key.slice(at+1)};})});

// Snapshot for a freshly loaded list: server marks plus this page's unsent marks. A slow or failed
// lookup never holds the results back; the list then shows without marks.
async function lookupBrowsed(items){
  for(const key of browsed.session)browsed.known.add(key);
  const keys=new Set(items.filter(item=>item.source&&item.id!=null).map(browsedKey));
  if(!keys.size)return;
  const lookup=api('/api/browsed/lookup',{method:'POST',body:browsedBody(keys),cache:'no-store'})
    .then(data=>{for(const item of data.items||[])browsed.known.add(browsedKey(item));}).catch(()=>{});
  await Promise.race([lookup,new Promise(resolve=>setTimeout(resolve,1500))]);
}

function watchBrowsed(cards){
  if(typeof IntersectionObserver!=='function')return;
  browsed.observer??=new IntersectionObserver(entries=>{
    for(const entry of entries){
      const el=entry.target;
      if(entry.isIntersecting&&!document.hidden){
        if(!browsed.dwell.has(el))browsed.dwell.set(el,setTimeout(()=>{browsed.dwell.delete(el);browsed.observer.unobserve(el);markBrowsed(el.browsedItem);},BROWSED_DWELL));
      }else{clearTimeout(browsed.dwell.get(el));browsed.dwell.delete(el);}
    }
  },{threshold:.5});
  for(const el of cards)if(el.browsedItem&&!browsed.session.has(browsedKey(el.browsedItem)))browsed.observer.observe(el);
}
// Called before a list is replaced so cards that left the DOM stop counting.
function unwatchBrowsed(){
  for(const timer of browsed.dwell.values())clearTimeout(timer);
  browsed.dwell.clear();browsed.observer?.disconnect();
}

function markBrowsed(item){
  if(!item?.source||item.id==null)return;
  const key=browsedKey(item);if(browsed.session.has(key))return;
  browsed.session.add(key);
  if(browsed.known.has(key))return;
  browsed.pending.add(key);
  clearTimeout(browsed.timer);browsed.timer=setTimeout(flushBrowsed,1500);
}
// Marks are idempotent on the server, so a retry that resends a delivered batch is harmless.
async function flushBrowsed(keepalive=false){
  clearTimeout(browsed.timer);
  if(!browsed.pending.size)return;
  const batch=[...browsed.pending].slice(0,500);
  for(const key of batch)browsed.pending.delete(key);
  try{
    await api('/api/browsed',{method:'POST',body:browsedBody(batch),keepalive});
    browsed.failingSince=0;
    if(browsed.pending.size)browsed.timer=setTimeout(flushBrowsed,0);
  }catch{
    for(const key of batch)browsed.pending.add(key);
    browsed.failingSince||=Date.now();
    if(!keepalive)browsed.timer=setTimeout(flushBrowsed,15000);
  }
}

async function clearBrowsed(){
  browsed.pending.clear();clearTimeout(browsed.timer);
  await api('/api/browsed',{method:'DELETE'});
  browsed.known.clear();browsed.session.clear();
}
