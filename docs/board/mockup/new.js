{
const $=i=>document.getElementById(i), esc=s=>String(s).replace(/[&<>"']/g,c=>'&#'+c.charCodeAt(0)+';');
const AGENTS=['Atlas','Sage','Spectre','Malachi','Alfred','Halford'],TEAMS=['Agent Hub team','Tenure team','ULM team'];
let S={
 v:7,del:'',tab:'board',filter:'All',open:'',adding:false,alerts:true,
 sorter:true,acct:'Not chosen',showSkip:false,
 skipped:[{n:'Banter in a group chat',w:'Jokes and reactions, nothing to do.',s:'iMessage'},{n:'Store newsletter',w:'Advertising.',s:'Personal Gmail'},{n:'“Sounds good, thanks”',w:'Only a thank-you.',s:'Business Gmail'}],
 src:[
  {g:'Email',n:'Personal Gmail',w:'New mail in your own account.'},
  {g:'Email',n:'Business Gmail',w:'New mail in your Google Workspace account.'},
  {g:'Calendar and files',n:'Google Calendar',w:'Calls, flights and changes to them.'},
  {g:'Calendar and files',n:'Google Drive',w:'New files, files shared with you, and edits.'},
  {g:'Messages',n:'iMessage group chats',w:'Only the chats you choose.',b:'Choose chats'},
  {g:'Later',n:'School Outlook',w:'Your school has to allow it first.',later:true},
  {g:'Later',n:'Work Outlook',w:'Your company has to allow it first.',later:true},
  {g:'Later',n:'Instagram group chats',w:'Instagram doesn’t offer a way to read these yet.',later:true}],
 projects:[
  {id:'deck',dom:'',name:'Message about a deck due Friday',owner:null,tone:'warn',state:'Needs an owner',unclear:true,line:'Could be Yuen AI or Brew Grit.',act:'Open',result:'Nothing started yet',found:'iMessage (example)',why:'It names a deck but no company, and the sender works on both.'},
  {id:'yuen',why:'It talks about the Yuen AI launch. No agent owns Yuen AI yet.',dom:'Business › Yuen AI',name:'Yuen AI launch',owner:null,tone:'warn',state:'Needs an owner',line:'Due Dec 31. Both Duets suggested it.',need:true,act:'Review',result:'Nothing started yet',found:'Atlas and Sage',also:'YenAI'},
  {id:'renew',why:'A renewal with a date, so it went to Personal.',dom:'Personal',name:'Renewal decision',owner:['You'],tone:'bad',state:'Due today',line:'It renews Dec 29 unless you act.',need:true,act:'Decide',result:'Waiting for your decision',found:'Sage'},
  {id:'community',why:'It’s part of the Yuen AI work.',dom:'Business › Yuen AI',name:'Community automation',owner:['Sage'],tone:'ok',state:'Ready to review',line:'Three briefs are ready.',need:true,act:'Review',result:'Bmb batch 1 starter (ZIP)',found:'Atlas and Sage'},
  {id:'brew',why:'It’s a reply in a Brew Grit thread.',dom:'Business › Brew Grit',name:'Brew Grit outreach',owner:null,tone:'ok',state:'Ready to review',line:'A note is drafted.',need:true,act:'Review',result:'Draft note',found:'Sage'},
  {id:'lib',why:'It names Tenure’s business library.',dom:'Business › Tenure',name:'Business library',owner:null,tone:'go',state:'Working',line:'Checking the other 100 methods against their sources.',act:'Open',result:'Business library: what it is and how it scored',found:'Atlas',also:'Tenure library'},
  {id:'tenure',why:'It’s about Tenure’s code.',dom:'Business › Tenure',name:'Tenure Company Brain tests',owner:null,tone:'go',state:'Working',line:'Full test run on PR #47.',act:'Open',result:'Test run in progress',found:'Atlas'},
  {id:'hub',why:'It’s about the hub itself.',dom:'Agent Hub',name:'Agent Hub fixes',owner:null,tone:'go',state:'Working',line:'Fixing each issue-log problem at its root.',act:'Open',result:'Fixes in progress',found:'Sage'},
  {id:'train',why:'It came from your employer’s training system.',dom:'Work',name:'Two Newton trainings',owner:['You'],tone:'',state:'Due Dec 31',line:'Only you can take these.',act:'Open',result:'Reminder emails arrived today',found:'Atlas and Sage'}],
 domains:[
  {n:'School',o:[],w:'UT Dallas, classes, exams, professors',p:[]},
  {n:'Work',o:[],w:'Your job: shifts, trainings, HR',p:[]},
  {n:'Business',o:[],w:'Everything you’re building or selling',p:[
   {n:'Tenure',o:['Atlas'],w:'Company Brain, business library'},
   {n:'Yuen AI',o:[],w:'The launch, community automation'},
   {n:'Brew Grit',o:['Sage'],w:'Outreach'}]},
  {n:'Agent Hub',o:['Sage'],w:'The hub, Brain, Jarvis, agent teams',p:[]},
  {n:'Personal',o:[],w:'Travel, renewals, bills, family',p:[]}],
 openDom:'Business', rest:[],edit:'',addPart:-1,
 clash:'First one you start',
 speak:{Atlas:false,Sage:false,Jarvis:false,Malachi:false,Alfred:false,Spectre:false},
 cats:[
  {n:'Important senders',w:'Companies or addresses, like your bank.',e:'Alert me right away',v:[]},
  {n:'Important people',w:'People whose messages you don’t want to miss.',e:'Put it on the board',v:[]},
  {n:'Critical words',w:'Words in a title, like “board meeting”.',e:'Alert me, even at night',v:[]}],
 add:-1,newCat:false,
 parts:{'Facts':'On','Alerts':'On','Agents that act':'On','Outside words':'On'},
 priv:{'Names in phone alerts':false,'Read travel emails in full':false}
};
const KEEP=JSON.parse(JSON.stringify(S));
const opt=(a,v)=>a.map(x=>`<option${x===v?' selected':''}>${esc(x)}</option>`).join('');
const paths=()=>S.domains.flatMap(d=>[d.n,...d.p.map(x=>d.n+' › '+x.n)]);
const ownerOf=path=>{const[a,b]=(path||'').split(' › '),d=S.domains.find(x=>x.n===a);if(!d)return[];const x=b&&d.p.find(y=>y.n===b);return(x&&x.o)||d.o||[]};
const own=p=>p.owner||ownerOf(p.dom);
const last=t=>t.split(' › ').pop();
const at=k=>{const[i,j]=k.split('.');return j===undefined?S.domains[+i]:S.domains[+i].p[+j]};
const slot=k=>{const[t,v]=k.split(':');
 if(t==='p'){const p=S.projects.find(x=>x.id===v);return{name:p.name,get:()=>p.owner,set:o=>p.owner=o,up:p.dom?last(p.dom):'',base:()=>ownerOf(p.dom),empty:'Not decided'}}
 if(t==='rest')return{name:'things that fit no domain',get:()=>S.rest,set:o=>S.rest=o,up:'',base:()=>[],empty:'Ask me'};
 const x=at(v),d=S.domains[+v.split('.')[0]],part=v.includes('.');return{name:x.n,get:()=>x.o,set:o=>x.o=o,up:part?d.n:'',base:()=>d.o,empty:'Not decided'}};
const label=(k,short)=>{const c=slot(k),a=c.get()||c.base();if(!a.length)return c.empty;const t=short?(a.length>1?a[0]+' +'+(a.length-1):a[0]):a.length>3?a.slice(0,2).join(', ')+' +'+(a.length-2):a.join(', ');return t+(!short&&!c.get()?' · same as '+c.up:'')};
const pickBtn=(k,short)=>{const c=slot(k),a=c.get()||c.base();return `<button type="button" class="n-pick${a.length||c.empty==='Ask me'?'':' none'}" id="pk-${k.replace(/[:.]/g,'-')}" data-pick="${k}"${short?' data-short':''} aria-haspopup="dialog" aria-expanded="false" title="${esc(a.join(', '))}" aria-label="Who owns ${esc(c.name)}: ${esc(a.join(', ')||c.empty)}"><span>${esc(label(k,short))}</span>${chev}</button>`};
const chev='<svg viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="2" aria-hidden="true"><path d="M6 3l5 5-5 5"/></svg>';
const row=p=>{const o=S.open===p.id,no=!own(p).length&&!p.done,st=p.done?'Done':no?(p.unclear?'Unclear':'Needs an owner'):p.state==='Needs an owner'?'Assigned':p.state,tone=p.done?'':no?'warn':p.state==='Needs an owner'?'go':p.tone;return `<div class="n-row ${tone?'t-'+tone:''}"><div class="n-main" data-open="${p.id}"><strong>${esc(p.name)}</strong><span class="n-st"><i class="n-dot"></i><b>${esc(st)}</b><span>${esc(p.line)}</span></span></div>
${pickBtn('p:'+p.id,true)}
<button type="button" class="n-act${p.need&&!p.done&&!no&&p.state!=='Needs an owner'?' primary':''}" ${no?`data-pick="p:${p.id}"`:'data-say'}>${no?'Assign':p.done||p.state==='Needs an owner'?'Open':p.act}</button>
<button type="button" class="n-x" data-open="${p.id}" aria-expanded="${o}" aria-label="Details of ${esc(p.name)}">${chev}</button></div>${p.learn?`<div class="n-learn"><span>Send messages like this to <b>${esc(own(p)[0])}</b> next time?</span><button type="button" data-learn="${p.id}|y">Yes</button><button type="button" class="ghost" data-learn="${p.id}|n">Only this one</button></div>`:''}${o?more(p):''}`};
const more=p=>`<div class="n-more"><dl><dt>Domain</dt><dd><select id="dom-${p.id}" data-dom="${p.id}" aria-label="Domain of ${esc(p.name)}" style="max-width:260px">${opt([...paths(),'None'],p.dom||'None')}</select></dd>${p.why?`<dt>Why it’s here</dt><dd>${esc(p.why)}</dd>`:''}<dt>Latest result</dt><dd>${esc(p.result)}</dd>${own(p).length>1?`<dt>Leads</dt><dd>${esc(own(p)[0])}, with ${esc(own(p).slice(1).join(', '))}</dd>`:''}<dt>Found by</dt><dd>${esc(p.found)}</dd>${p.also?`<dt>Also called</dt><dd>${esc(p.also)}</dd>`:''}</dl><div class="row"><button type="button" data-done="${p.id}">${p.done?'Reopen':'Mark done'}</button><button type="button" class="ghost" data-say>History</button><button type="button" class="danger n-del" id="del-${p.id}" data-del1="${p.id}">Delete</button></div>${S.del===p.id?`<div class="n-learn n-warn"><span><b>Delete ${esc(p.name)}?</b> It leaves the board. ${own(p).length&&!own(p).includes('You')?esc(own(p)[0])+' is told to stop. ':''}The original messages and files stay where they are.</span><button type="button" class="danger" data-del2="${p.id}">Delete</button><button type="button" class="ghost" id="delno" data-del1="${p.id}">Keep</button></div>`:''}</div>`;
const group=(t,a)=>a.length?`<section><h2>${t} <span class="n-n">${a.length}</span></h2><div class="n-list">${a.map(row).join('')}</div></section>`:'';
const sw=(on,k,l)=>`<button type="button" class="n-sw" role="switch" aria-checked="${on}" data-sw="${esc(k)}" aria-label="${esc(l)}"></button>`;
const mineOf=f=>S.projects.filter(p=>!p.done&&(f==='All'||own(p).includes(f))).length;
const filterBtn=()=>{const on=S.filter!=='All';return `<button type="button" class="n-pick n-fil${on?' on':''}" id="pk-filter" data-pick="filter" aria-haspopup="dialog" aria-expanded="false" aria-label="Whose projects to show, now ${on?esc(S.filter):'everyone’s'}"><span>${on?'Owner: '+esc(S.filter):'All owners'}</span>${chev}</button>`};
const skips=()=>S.skipped.length?`<section><button type="button" class="n-link n-parts" id="skipb" data-skips aria-expanded="${S.showSkip}">${chev}Skipped today: ${S.skipped.length}</button>${S.showSkip?`<p class="n-hint" style="margin:6px 0 8px">Haiku saw nothing to do in these. Bring one back if it was wrong.</p><div class="n-list">${S.skipped.map((x,i)=>`<div class="n-set"><span><strong>${esc(x.n)}</strong><small>${esc(x.w)} ${esc(x.s)}.</small></span><button type="button" data-back="${i}">Bring back</button></div>`).join('')}</div>`:''}</section>`:'';
function board(){
 const a=S.projects.filter(p=>S.filter==='All'||own(p).includes(S.filter)),ask=p=>!p.done&&(!own(p).length||(p.need&&p.state!=='Needs an owner')),n=a.filter(ask),w=a.filter(p=>!p.done&&!ask(p)),d=a.filter(p=>p.done);
 return `<div class="n-bar"><div class="n-who">${filterBtn()}</div><button type="button" class="primary" data-adding>${S.adding?'Cancel':'New project'}</button></div>
 ${S.adding?`<form class="n-list" data-form="project"><div class="n-add"><input type="text" id="np" name="name" maxlength="80" required placeholder="Project name" aria-label="Project name" autocomplete="off"><select id="npo" name="dom" aria-label="Domain">${opt(['Pick a domain',...paths()],'Pick a domain')}</select><button class="primary">Add</button></div></form>`:''}
 ${group('Needs you',n)}${group('In progress',w)}${group('Done',d)}${a.length?'':'<div class="n-list"><p class="n-empty" style="margin:0">No projects here.</p></div>'}
 ${S.filter==='All'?skips():''}
 <p class="n-foot">New mail, messages, files and events show here once you connect them. <button type="button" class="n-link" data-tab="settings">Connect sources</button></p>
 <p class="n-foot">Mockup. Projects come from your two Duet screenshots; the unclear message and the skipped ones are made up; owners and domains are suggestions.</p>`}
const what=(x,k,extra='')=>S.edit===k?`<form data-form="what" class="n-ed"><input type="text" id="wh" name="name" maxlength="200" value="${esc(x.w)}" placeholder="What counts as ${esc(x.n)}" aria-label="What counts as ${esc(x.n)}" autocomplete="off"><button>Save</button><button type="button" class="danger" data-del="${k}">Remove</button></form>`:`<small>${esc(x.w||'Say what counts as this.')} <button type="button" class="n-link" data-edit="${k}" aria-label="Edit what counts as ${esc(x.n)}">Edit</button>${extra}</small>`;
const names=d=>[...new Set(d.p.flatMap(x=>(x.o||d.o).length?x.o||d.o:['not decided']))].join(', ');
const domain=(d,i)=>{const o=S.openDom===d.n,adding=S.addPart===i,has=d.p.length>0;
 return `<div class="n-set tall"><span><strong>${esc(d.n)}</strong>${what(d,''+i,has?'':` · <button type="button" class="n-link" data-split="${i}">Split into parts</button>`)}${has?`<button type="button" class="n-link n-parts" data-dopen="${esc(d.n)}" aria-expanded="${o}">${chev}${d.p.length} part${d.p.length>1?'s':''}${o?'':': '+esc(names(d))}</button>`:''}</span><span class="n-own">${has?`<small>Anything not in a part</small>`:''}${pickBtn('d:'+i)}</span></div>
 ${(has&&o)||adding?`<div class="n-sub">${d.p.map((x,j)=>`<div class="n-set tall"><span><strong>${esc(x.n)}</strong>${what(x,i+'.'+j)}</span>${pickBtn('d:'+i+'.'+j)}</div>`).join('')}<form class="n-add" data-form="part" data-i="${i}"><input type="text" id="pt-${i}" name="name" maxlength="60" required placeholder="Add a part of ${esc(d.n)}" aria-label="Add a part of ${esc(d.n)}" autocomplete="off"><button>Add</button></form></div>`:''}`};
function rules(){return `<section><h2>Who owns what</h2><p class="n-hint">Haiku works out which domain something belongs to. The agents or team you tick here get it. Your descriptions help it choose.</p><div class="n-list">${S.domains.map(domain).join('')}<div class="n-set tall"><span><strong>Haiku isn’t sure</strong><small>It fits no domain, or could fit two.</small></span>${pickBtn('rest')}</div><form class="n-add" data-form="area"><input type="text" id="na" name="name" maxlength="60" required placeholder="Add a domain" aria-label="Add a domain" autocomplete="off"><button>Add</button></form></div><p class="n-hint" style="margin:10px 0 0">A part’s owner beats the domain’s. An owner you pick for one project beats both.</p></section>
 <section><h2>When two agents find the same thing</h2><div class="n-list"><div class="n-set tall"><span><strong>If nobody owns it yet</strong><small>The other is told it’s taken.</small></span><select id="clash" data-clash aria-label="If nobody owns it yet">${opt(['First one you start','Ask me who takes it'],S.clash)}</select></div></div></section>
 <section><h2>Who may speak for you</h2><p class="n-hint">When one of these says you said something, it’s saved without asking you.</p><div class="n-list">${Object.entries(S.speak).map(([k,v])=>`<div class="n-set"><strong>${k}</strong>${sw(v,'speak.'+k,k+' may speak for you')}</div>`).join('')}</div></section>
 <section><h2>What counts as important</h2><div class="n-list">${S.cats.map(cat).join('')}${newCat()}</div></section>`}
const EFFECT=['Alert me, even at night','Alert me right away','Put it on the board','Save it for the summary'];
const cat=(c,i)=>`<div class="n-cat"><div class="n-set tall"><span><strong>${esc(c.n)}</strong><small>${esc(c.w||'Words, senders or topics.')}${c.mine?` <button type="button" class="n-link" data-catdel="${i}" aria-label="Remove ${esc(c.n)}">Remove</button>`:''}</small></span><select id="ef-${i}" data-effect="${i}" aria-label="What happens for ${esc(c.n)}">${opt(EFFECT,c.e)}</select></div><div class="n-chips">${c.v.map((x,j)=>`<button type="button" data-rm="${i}|${j}" aria-label="Remove ${esc(x)}">${esc(x)} ×</button>`).join('')}${S.add===i?`<form data-form="list" class="n-ed"><input type="text" id="nl" name="name" maxlength="80" required aria-label="Add to ${esc(c.n)}" placeholder="Add one" autocomplete="off"><button>Add</button></form>`:`<button type="button" data-addto="${i}" aria-label="Add to ${esc(c.n)}">Add</button>`}</div></div>`;
const newCat=()=>S.newCat?`<form class="n-newcat" data-form="cat"><label>Name<input type="text" id="nc" name="name" maxlength="60" required placeholder="Like Deadlines" autocomplete="off"></label><label>What to look for<input type="text" id="ncw" name="what" maxlength="200" placeholder="Like exams, due dates, final notices" autocomplete="off"></label><label>What happens<select id="nce" name="effect">${opt(EFFECT,EFFECT[1])}</select></label><div class="row"><button class="primary">Add category</button><button type="button" class="ghost" data-newcat>Cancel</button></div></form>`:`<div class="n-add"><button type="button" id="ncb" data-newcat>Add a category</button></div>`;
const DOES={'Facts':'Remembers what you say about yourself and your projects.','Alerts':'Sends reminders, and a summary at 8 AM and 6 PM.','Agents that act':'Gives each thing to one agent at a time.','Outside words':'Marks messages that carry someone else’s words.'};
function settings(){return `<section><h2>Sources</h2><p class="n-hint">The hub reads each source once and shares what matters, so agents don’t each have to check it.</p>${[...new Set(S.src.map(x=>x.g))].map(g=>`<h3 class="n-g">${g}</h3><div class="n-list">${S.src.map((x,i)=>x.g!==g?'':`<div class="n-set${x.later?' dim':''}"><span><strong>${esc(x.n)}</strong><small>${esc(x.w)}${x.later?'':x.on?' <b class="n-on">Connected</b>':' Not connected.'}</small></span>${x.later?'<small>Not planned yet</small>':`<button type="button" id="src-${i}" class="${x.on?'':'primary'}" data-src="${i}">${x.on?'Disconnect':x.b||'Connect'}</button>`}</div>`).join('')}</div>`).join('')}</section>
 <section><h2>Sorting</h2><div class="n-list"><div class="n-set"><span><strong>Haiku sorts new messages</strong><small>Drops banter, finds what needs doing and picks the domain. It can’t send or change anything.</small></span>${sw(S.sorter,'top.sorter','Haiku sorts new messages')}</div><div class="n-set tall"><span><strong>Claude account</strong><small>Sorting counts toward this account’s plan limits.</small></span><select id="acct" data-acct aria-label="Claude account for sorting">${opt(['Not chosen','Atlas’s account','Sage’s account'],S.acct)}</select></div></div></section>
 <section><h2>Parts of the board</h2><p class="n-hint">Trial records what it would do and tells no one.</p><div class="n-list">${Object.entries(S.parts).map(([k,v])=>`<div class="n-set tall"><span><strong>${k}</strong><small>${DOES[k]}</small></span><div class="n-seg" role="group" aria-label="${k}">${['Off','Trial','On'].map(m=>`<button type="button" data-part="${k}|${m}" aria-pressed="${v===m}">${m}</button>`).join('')}</div></div>`).join('')}</div></section>
 <section><h2>Privacy</h2><div class="n-list">${Object.entries(S.priv).map(([k,v],i)=>`<div class="n-set"><span><strong>${k}</strong><small>${['Shows who or what an alert is about on your lock screen.','Finds times and gates in the text, not only the subject.'][i]}</small></span>${sw(v,'priv.'+k,k)}</div>`).join('')}</div></section>
 <section><h2>What agents know about you</h2><div class="n-list"><div class="n-set"><span><strong>Saved facts</strong><small>None yet</small></span><button type="button" data-say>See what agents are sent</button></div><form class="n-add" data-form="look"><input type="text" id="lk" name="name" maxlength="80" required placeholder="Look up a project, person or place" aria-label="Look up a project, person or place" autocomplete="off"><button>Look up</button><button type="button" class="danger" data-say>Forget…</button></form></div></section>`}
const VIEW={board,rules,settings};
function draw(focus){
 const id=focus||document.activeElement?.id;
 for(const t in VIEW){const on=S.tab===t;$('p-'+t).hidden=!on;$('tab-'+t).setAttribute('aria-selected',on);$('tab-'+t).tabIndex=on?0:-1;if(on)$('p-'+t).innerHTML=VIEW[t]()}
 $('bell').innerHTML=`<i></i><span>Alerts</span> ${S.alerts?'on':'off'}`;$('bell').setAttribute('aria-pressed',S.alerts);$('bell').setAttribute('aria-label',S.alerts?'Alerts on. Press to stop.':'Alerts off. Press to resume.');
 if(id&&$(id))$(id).focus({preventScroll:true});
}
let t;const tip=document.createElement('div');tip.setAttribute('role','status');tip.style.cssText='position:fixed;left:50%;bottom:90px;transform:translateX(-50%);background:#111827;color:#fff;padding:10px 16px;border-radius:10px;font:14px/1.4 system-ui;z-index:99;display:none';document.body.append(tip);
const say=(m='Mockup: this does nothing here.')=>{tip.textContent=m;tip.style.display='block';clearTimeout(t);t=setTimeout(()=>tip.style.display='none',2200)};
let gone=null;const undo=m=>{say('');tip.innerHTML=esc(m)+' <button type="button" class="n-undo" data-undo>Undo</button>';clearTimeout(t);t=setTimeout(()=>{tip.style.display='none';gone=null},7000)};
const pop=document.createElement('div');pop.className='n-pop';pop.hidden=true;pop.setAttribute('role','dialog');document.body.append(pop);
let cur='',from='';
const find=()=>{const q=(pop.querySelector('#fq')?.value||'').trim().toLowerCase();let n=0;pop.querySelectorAll('[data-show]').forEach(b=>{const ok=b.dataset.show.toLowerCase().includes(q);b.hidden=!ok;n+=ok});pop.querySelectorAll('.n-gl').forEach(l=>l.hidden=!!q);pop.querySelector('#fnone').hidden=n>0};
const fill=()=>{if(cur==='filter'){pop.setAttribute('aria-label','Whose projects to show');const li=f=>`<button type="button" class="n-opt n-show" data-show="${f}" aria-pressed="${S.filter===f}"><span>${f==='All'?'All owners':f}</span><small>${mineOf(f)||''}</small></button>`;pop.innerHTML=`<input type="text" id="fq" placeholder="Find an agent or team" aria-label="Find an agent or team" autocomplete="off">${['All','You'].map(li).join('')}<b class="n-gl">Agents</b>${AGENTS.map(li).join('')}<b class="n-gl">Teams</b>${TEAMS.map(li).join('')}<p id="fnone" hidden>No agent or team with that name.</p>`;return}
 const c=slot(cur),o=c.get(),a=o||[],shown=o||c.base();
 pop.setAttribute('aria-label','Who owns '+c.name);
 pop.innerHTML=`${c.up?`<label class="n-opt"><input type="checkbox" data-up${o?'':' checked'}><span>Same as ${esc(c.up)}<small>${esc(c.base().join(', ')||'Not decided')}</small></span></label><hr>`:''}${[['',['You']],['Agents',AGENTS],['Teams',TEAMS]].map(([g,l])=>(g?`<b class="n-gl">${g}</b>`:'')+l.map(n=>{const on=a.includes(n);return `<div class="n-opt"><label><input type="checkbox" data-who="${n}"${on?' checked':''}><span>${n}</span></label>${on&&a.length>1?(a[0]===n?'<b class="n-lead">Leads</b>':`<button type="button" class="n-link" data-lead="${n}">Make lead</button>`):''}</div>`}).join('')).join('')}<p>${o===null?c.up?'Tick someone to choose different owners here.':'Tick an agent, a team or yourself.':a.length>1?'The lead splits the work and gives you one answer.':a.length?'Tick more to share it.':c.empty==='Ask me'?'Nobody ticked: you’re asked.':'Nobody ticked: not decided yet.'}</p>`;
 const b=$(from);if(b){b.querySelector('span').textContent=label(cur,'short' in b.dataset);b.classList.toggle('none',!shown.length&&c.empty!=='Ask me')}};
const shut=back=>{if(!cur)return;const f=from,k=cur;cur=from='';if(k.startsWith('p:')){const p=S.projects.find(x=>x.id===k.slice(2));if(p.unclear){p.learn=!!own(p).length&&!own(p).includes('You');if(own(p).length)p.line='You sent it to '+own(p).join(', ')+'.'}}if(back)$(f)?.focus({preventScroll:true});pop.hidden=true;draw(f)};
const menu=(k,b)=>{const id='pk-'+k.replace(/[:.]/g,'-'),same=cur===k;shut();if(same)return;b=$(id);cur=k;from=id;fill();pop.style.maxHeight='';pop.hidden=false;b.setAttribute('aria-expanded','true');
 const q=b.getBoundingClientRect(),w=Math.min(Math.max(q.width,260),innerWidth-24),h=pop.offsetHeight;pop.style.width=w+'px';pop.style.left=Math.max(12,Math.min(k==='filter'?q.left:q.right-w,innerWidth-w-12))+'px';
 const bar=document.querySelector('.tabbar'),end=innerHeight-(bar&&bar.offsetHeight?bar.offsetHeight+22:12),below=end-q.bottom-6,above=q.top-18,down=below>=Math.min(h,above);
 pop.style.maxHeight=Math.max(180,down?below:above)+'px';const hh=Math.min(pop.scrollHeight+2,Math.max(180,down?below:above));pop.style.top=(down?q.bottom+6:Math.max(12,q.top-hh-6))+'px';pop.querySelector('input').focus()};
pop.addEventListener('input',e=>{if(e.target.id==='fq')find()});
pop.addEventListener('change',e=>{if(e.target.id==='fq')return;const d=e.target.dataset,c=slot(cur);if('up' in d)c.set(e.target.checked?null:[...c.base()]);else{const a=(c.get()||[]).filter(x=>x!==d.who);if(e.target.checked)a.push(d.who);c.set(a)}
 const key=d.who?`[data-who="${d.who}"]`:'[data-up]';fill();pop.querySelector(key).focus()});
pop.addEventListener('click',e=>{const f=e.target.closest('[data-show]');if(f){S.filter=f.dataset.show;return shut(true)}
 const n=e.target.dataset.lead;if(!n)return;const c=slot(cur);c.set([n,...c.get().filter(x=>x!==n)]);fill();pop.querySelector(`[data-who="${n}"]`).focus()});
document.addEventListener('pointerdown',e=>{if(!pop.hidden&&!pop.contains(e.target)&&!e.target.closest('[data-pick]'))shut()});
document.addEventListener('keydown',e=>{if(e.key==='Escape')shut(true)});
let wide=innerWidth;addEventListener('resize',()=>{if(innerWidth!==wide){wide=innerWidth;shut()}});addEventListener('scroll',e=>{if(!pop.hidden&&!pop.contains(e.target))shut()},true);
const P=i=>S.projects.find(p=>p.id===i);
const tab=x=>{S.tab=x;history.replaceState(null,'','#'+x);draw();scrollTo(0,0)};
document.addEventListener('click',e=>{
 if(pop.contains(e.target))return;
 if(e.target.closest('[data-act=theme]')){const r=document.documentElement,d=r.dataset.theme?r.dataset.theme==='dark':!matchMedia('(prefers-color-scheme: light)').matches;r.dataset.theme=d?'light':'dark';return}
 const a=e.target.closest('a');if(a){e.preventDefault();if(!a.classList.contains('on'))say();return}
 const b=e.target.closest('button,[data-open]');if(!b)return;const d=b.dataset;
 if(b.id==='bell'){S.alerts=!S.alerts;S.parts.Alerts=S.alerts?'On':'Off';draw();return say(S.alerts?'Alerts are on.':'Alerts stopped. Critical news still comes.')}
 if(d.tab)return tab(d.tab);
 if(d.open){S.del='';S.open=S.open===d.open?'':d.open;return draw()}
 if(d.filter){S.filter=d.filter;return draw()}
 if('skips' in d){S.showSkip=!S.showSkip;return draw('skipb')}
 if(d.back){const x=S.skipped.splice(+d.back,1)[0];S.projects.unshift({id:'b'+Date.now(),dom:'',name:x.n,owner:null,state:'Needs an owner',unclear:true,line:'You brought it back.',act:'Open',result:'Nothing started yet',found:x.s});return draw()}
 if(d.learn){const[i,y]=d.learn.split('|');P(i).learn=false;P(i).unclear=false;draw();return say(y==='y'?'Haiku will remember that.':'Only this one, then.')}
 if(d.src){const x=S.src[+d.src];x.on=!x.on;draw();return say(x.on?'In the real one, you’d sign in or choose chats here.':'Disconnected.')}
 if(d.del1){S.del=S.del===d.del1?'':d.del1;return draw(S.del?'delno':'del-'+d.del1)}
 if(d.del2){const i=S.projects.findIndex(p=>p.id===d.del2);gone=[i,S.projects.splice(i,1)[0]];S.del=S.open='';draw('pk-filter');return undo('Deleted.')}
 if('undo' in d){if(gone)S.projects.splice(gone[0],0,gone[1]);gone=null;draw();return say('It’s back.')}
 if('adding' in d){S.adding=!S.adding;return draw(S.adding?'np':'')}
 if(d.pick)return menu(d.pick,b);
 if(d.done){const p=P(d.done);p.done=!p.done;S.open='';return draw()}
 if(d.sw){const i=d.sw.indexOf('.'),g=d.sw.slice(0,i),k=d.sw.slice(i+1);if(g==='top')S[k]=!S[k];else S[g][k]=!S[g][k];return draw()}
 if(d.part){const[k,m]=d.part.split('|');S.parts[k]=m;if(k==='Alerts')S.alerts=m==='On';return draw()}
 if(d.edit){S.edit=d.edit;return draw('wh')}
 if(d.dopen){S.openDom=S.openDom===d.dopen?'':d.dopen;S.addPart=-1;return draw()}
 if(d.split){S.addPart=+d.split;S.openDom=S.domains[+d.split].n;return draw('pt-'+d.split)}
 if(d.del){const[i,j]=d.del.split('.');j===undefined?S.domains.splice(+i,1):S.domains[+i].p.splice(+j,1);S.edit='';S.addPart=-1;const ok=paths();S.projects.forEach(p=>{if(!ok.includes(p.dom)){p.dom=ok.includes(p.dom.split(' › ')[0])?p.dom.split(' › ')[0]:'';if(!p.dom&&!p.owner)p.owner=[]}});return draw()}
 if(d.addto){S.add=+d.addto;return draw('nl')}
 if('newcat' in d){S.newCat=!S.newCat;return draw(S.newCat?'nc':'ncb')}
 if(d.catdel){S.cats.splice(+d.catdel,1);S.add=-1;return draw('ncb')}
 if(d.rm){const[k,j]=d.rm.split('|');S.cats[+k].v.splice(+j,1);return draw()}
 if('say' in d||(b.type==='button'&&b.closest('.side,.top,.tabbar,.sheet')&&!b.classList.contains('pl-i')))say();
});
document.addEventListener('change',e=>{const d=e.target.dataset,v=e.target.value;
 if('clash' in d)S.clash=v;
 else if('acct' in d)S.acct=v;
 else if(d.effect)S.cats[+d.effect].e=v;
 else if(d.dom){const p=P(d.dom);p.dom=v==='None'?'':v;if(!p.dom&&!p.owner)p.owner=[];draw()}
});
document.addEventListener('submit',e=>{e.preventDefault();const f=e.target,k=f.dataset.form,n=f.elements.name?.value.trim();if(!n)return;
 if(k==='project'){const v=f.elements.dom.value,dm=paths().includes(v)?{n:v}:null,none=!ownerOf(v).length;S.projects.unshift({id:'n'+Date.now(),name:n,dom:dm?dm.n:'',owner:dm?null:[],tone:'go',state:none?'Needs an owner':'Assigned',line:dm&&!none?'Went to '+ownerOf(v).join(', ')+' from '+last(v)+'.':'Just added.',need:none,act:'Open',result:'Nothing yet',found:'You'});S.adding=false;S.filter='All';draw()}
 else if(k==='area'){if(S.domains.some(d=>d.n.toLowerCase()===n.toLowerCase()))return say('You already have that domain.');S.domains.push({n,o:[],w:'',p:[]});S.edit=''+(S.domains.length-1);draw('wh')}
 else if(k==='part'){const i=+f.dataset.i,d=S.domains[i];if(d.p.some(x=>x.n.toLowerCase()===n.toLowerCase()))return say('You already have that part.');d.p.push({n,o:null,w:''});S.openDom=d.n;S.addPart=-1;draw('pt-'+i)}
 else if(k==='what'){at(S.edit).w=n;S.edit='';draw()}
 else if(k==='list'){S.cats[S.add].v.push(n);draw('nl')}
 else if(k==='cat'){if(S.cats.some(c=>c.n.toLowerCase()===n.toLowerCase()))return say('You already have that category.');const w=f.elements.what.value.trim();S.cats.push({n,w:'',e:f.elements.effect.value,v:w?w.split(',').map(x=>x.trim()).filter(Boolean):[],mine:true});S.newCat=false;draw('ncb')}
 else say('Nothing is saved under that name.');
});
document.querySelector('.n-tabs').addEventListener('keydown',e=>{const k=Object.keys(VIEW),d={ArrowRight:1,ArrowLeft:-1}[e.key];if(d&&e.target.dataset.tab){const x=k[(k.indexOf(S.tab)+d+3)%3];tab(x);$('tab-'+x).focus()}});
const fromHash=()=>{const h=location.hash.slice(1);if(VIEW[h])S.tab=h};
addEventListener('hashchange',()=>{fromHash();draw()});
const start=d=>{if(d&&d.v===7&&d.projects&&d.domains&&Array.isArray(d.domains[0]?.o)&&d.cats)S={...KEEP,...d};fromHash();draw()};
window.claude?.hot?.snapshot?.(()=>S);
window.claude?.hot?.ready?window.claude.hot.ready(start):start(window.claude?.hot?.data);
}
