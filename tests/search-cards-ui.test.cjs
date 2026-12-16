const assert = require('node:assert/strict');
const {readFileSync} = require('node:fs');
const {join} = require('node:path');
const {test} = require('node:test');
const vm = require('node:vm');
const app = readFileSync(join(__dirname, '../src/web/static/app.js'), 'utf8');
const browsedScript = readFileSync(join(__dirname, '../src/web/static/browsed.js'), 'utf8');

class Element {
  constructor(tag) { this.tagName=tag;this.children=[];this.attributes={};this.className='';this.style={setProperty(){}}; }
  set textContent(value) { this.text=String(value);this.children=[]; }
  get textContent() { return (this.text||'')+this.children.map(child=>child.textContent).join(''); }
  set innerHTML(value) { assert.equal(value,'<svg></svg>'); }
  setAttribute(name,value) { this.attributes[name]=String(value); }
  get classList() {
    const names=()=>this.className.split(' ').filter(Boolean);
    return {contains:name=>names().includes(name),toggle:(name,on)=>{const set=new Set(names());if(on)set.add(name);else set.delete(name);this.className=[...set].join(' ');}};
  }
  append(...children) { this.children.push(...children); }
  replaceChildren(...children) { this.text='';this.children=children; }
  querySelectorAll(selector) {
    return this.children.flatMap(child=>[...(selector===child.tagName||selector.startsWith('.')&&child.className.split(' ').includes(selector.slice(1))?[child]:[]),...child.querySelectorAll(selector)]);
  }
}
function harness(){
  const opened=[],searches=[],resumed=[];
  const roots={'reader-dialog':{open:false},'detail-dialog':{open:false}};
  const context=vm.createContext({document:{createElement:tag=>new Element(tag)},$:id=>roots[id],state:{detailRequest:0},
    openComic:(...args)=>opened.push(args),resumeComic:item=>resumed.push(item),sourceName:id=>id,readLocal:()=>null,readingLast:()=>null,
    coverBox:()=>new Element('span'),libraryActions:()=>new Element('div'),svgIcon:()=>'<svg></svg>',
    startSearch:(...args)=>searches.push(args),toast:message=>{throw new Error(message);},
  });
  vm.runInContext(readFileSync(join(__dirname, '../src/web/static/comic-authors.js'), 'utf8'),context);
  vm.runInContext(browsedScript,context);
  vm.runInContext(app.slice(app.indexOf('function node('),app.indexOf('// The toast')),context);
  vm.runInContext(app.slice(app.indexOf('function bookCategories('),app.indexOf('async function loadLibrary(')),context);
  vm.runInContext(app.slice(app.indexOf('function card('),app.indexOf('function libraryActions(')),context);
  return {context,opened,searches,resumed};
}
const book={id:'1',source:'jm',title:'春日书信',authors:['作者一','作者二']};

test('普通卡片与书库卡片的作者按钮不嵌套，点击作者不打开作品',async()=>{
  for(const library of [false,true]){
    const h=harness(),card=h.context.card(book,{library});
    const authors=card.querySelectorAll('.author-link');
    assert.equal(authors.length,2);
    assert.ok(card.querySelectorAll('button').every(button=>button.querySelectorAll('button').length===0));
    await authors[1].onclick();
    assert.equal(h.opened.length,0);assert.equal(h.searches[0][0],'作者二');
    assert.equal(h.searches[0][1],'');assert.equal(h.searches[0][2].mode,'author');
    await card.querySelectorAll('.card-open')[0].onclick();
    assert.equal(h.opened[0][0].id,'1');
  }
});

test('书库卡片同时显示手动分类和云收藏分类',()=>{
  const h=harness(),card=h.context.card({...book,library_category:'追更',library_categories:['JM 收藏','追更']},{library:true});
  assert.match(card.textContent,/JM 收藏 \/ 追更/);assert.doesNotMatch(card.textContent,/未分类/);
});

test('历史卡片显示阅读进度，只有播放按钮直接进入阅读页，点击其他部分打开简介',async()=>{
  const h=harness(),history={chapterName:'第一章',index:3,total:20};
  const card=h.context.card(book,{history});
  assert.match(card.textContent,/第一章 · 4\/20 页/);assert.equal(card.querySelectorAll('.author-link').length,0);
  await card.querySelectorAll('.card-open')[0].onclick();assert.equal(h.opened[0][1]?.resume,undefined);
  const play=card.querySelectorAll('.cover-play');assert.equal(play.length,1);assert.equal(play[0].tagName,'button');
  assert.equal(card.querySelectorAll('.card-open')[0].querySelectorAll('.cover-play').length,0);
  await play[0].onclick();assert.equal(h.resumed[0].id,'1');assert.equal(h.opened.length,1);
  assert.equal(h.context.card(book).querySelectorAll('.cover-play').length,0);
});

test('结果卡片标识书库与云收藏，收藏状态变更后刷新',async()=>{
  const h=harness(),calls=[],results={children:[]};
  Object.assign(h.context,{
    inLibrary:item=>item.source==='jm'&&item.id==='1',
    sourcePlugin:id=>({id,enabled:true,capabilities:['favorites'],account:{authenticated:id==='bika'}}),
    enc:encodeURIComponent,URLSearchParams,api:async path=>{calls.push(path);return {ids:['b2']};},
  });
  h.context.document.querySelectorAll=selector=>selector==='.card'?results.children:[];
  h.context.state.favoriteIds={};h.context.state.browseRequest=7;
  vm.runInContext(app.slice(app.indexOf('// Result cards mark'),app.indexOf('function card(')),h.context);
  const bika={id:'b2',source:'bika',title:'夏日'},plain=h.context.card({...book,id:'9'},{marks:true});
  const local=h.context.card(book,{marks:true}),favorite=h.context.card(bika,{marks:true});
  results.children.push(plain,local,favorite);
  const marks=card=>card.querySelectorAll('.cover-mark').map(mark=>{assert.equal(mark.textContent,'');assert.equal(mark.attributes['aria-label'],mark.title);return mark.className.split(' ')[1];});
  assert.deepEqual(marks(local),['library']);assert.deepEqual(marks(favorite),[]);assert.ok(plain.querySelectorAll('.cover-marks')[0].hidden);
  assert.equal(h.context.card(book).querySelectorAll('.cover-marks').length,0);
  await h.context.loadResultFavorites([book,bika],7);
  assert.equal(calls.length,1);assert.match(calls[0],/^\/api\/bika\/favorite-ids\?ids=b2$/);
  assert.deepEqual(marks(favorite),['favorite']);assert.match(favorite.querySelectorAll('.favorite')[0].title,/哔咔收藏/);
  h.context.setFavoriteMark('bika','b2',false);assert.deepEqual(marks(favorite),[]);
});

test('结果卡片按加载时的浏览快照变暗并带已浏览标记，本次停留的卡片不立即变化',async()=>{
  const h=harness(),posts=[];
  Object.assign(h.context,{inLibrary:()=>false,setTimeout:()=>0,clearTimeout(){},
    api:async(path,options={})=>{posts.push([path,JSON.parse(options.body||'null')]);return path==='/api/browsed/lookup'?{items:[{source:'jm',id:'1'}]}:{success:true};}});
  h.context.state.favoriteIds={};
  vm.runInContext(app.slice(app.indexOf('// Result cards mark'),app.indexOf('function card(')),h.context);
  const other={...book,id:'2'};
  await h.context.lookupBrowsed([book,other,{title:'无来源'}]);
  assert.deepEqual(posts[0],['/api/browsed/lookup',{items:[{source:'jm',id:'1'},{source:'jm',id:'2'}]}]);
  const seen=h.context.card(book,{marks:true}),fresh=h.context.card(other,{marks:true});
  assert.ok(seen.classList.contains('card-browsed'));assert.ok(!fresh.classList.contains('card-browsed'));
  assert.deepEqual(seen.querySelectorAll('.cover-mark').map(mark=>mark.className),['cover-mark browsed']);
  assert.match(seen.querySelectorAll('.cover-mark')[0].title,/已浏览/);
  // A card browsed now is queued for the server but keeps its look until the next list loads.
  h.context.markBrowsed(other);h.context.markBrowsed(other);h.context.markBrowsed(book);
  fresh.syncState();assert.ok(!fresh.classList.contains('card-browsed'));
  await h.context.flushBrowsed();
  assert.deepEqual(posts.at(-1),['/api/browsed',{items:[{source:'jm',id:'2'}]}]);
  await h.context.lookupBrowsed([]);
  assert.ok(h.context.card(other,{marks:true}).classList.contains('card-browsed'));
});

test('浏览记录上报失败时保留待发送项并在下次重试',async()=>{
  const h=harness();let fail=true;const posts=[];
  Object.assign(h.context,{setTimeout:()=>0,clearTimeout(){},api:async(path,options)=>{if(fail)throw new Error('offline');posts.push(JSON.parse(options.body));return {};}});
  h.context.markBrowsed(book);await h.context.flushBrowsed();
  assert.equal(posts.length,0);fail=false;await h.context.flushBrowsed();
  assert.deepEqual(posts,[{items:[{source:'jm',id:'1'}]}]);
  await h.context.flushBrowsed();assert.equal(posts.length,1);
});

test('阅读记录晚于卡片加载时，刷新后补上读至标签',()=>{
  const h=harness(),cards=[];let reading=null;
  Object.assign(h.context,{readingLast:()=>reading});
  h.context.document.querySelectorAll=selector=>selector==='.card'?cards:[];
  vm.runInContext(app.slice(app.indexOf('function refreshCardStates('),app.indexOf('// Favorite marks come from')),h.context);
  const card=h.context.card(book);cards.push(card);
  const tag=()=>card.querySelectorAll('.cover-tag')[0];
  assert.ok(tag().hidden);assert.equal(tag().textContent,'');
  reading={chapterName:'第 1 章'};h.context.refreshCardStates();
  assert.ok(!tag().hidden);assert.equal(tag().textContent,'读至 第 1 章');
  assert.equal(h.context.card(book,{history:{chapterName:'',index:0,total:1}}).querySelectorAll('.cover-tag').length,0);
});

test('新增作者脚本在主脚本前加载，交互样式声明排版基线且不改鼠标样式',()=>{
  const html=readFileSync(join(__dirname,'../src/web/templates/index.html'),'utf8');
  assert.ok(html.indexOf('/static/comic-authors.js')<html.indexOf('/static/app.js'));
  const css=readFileSync(join(__dirname,'../src/web/static/app.css'),'utf8');
  for(const name of ['comic-authors']){
    const rule=css.match(new RegExp(`\\.${name}\\{([^}]+)\\}`))[1];
    assert.match(rule,/font-size:/);assert.match(rule,/line-height:/);assert.doesNotMatch(rule,/cursor:/);
  }
});
