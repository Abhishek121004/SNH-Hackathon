(() => {
  const $ = (s, root=document) => root.querySelector(s);
  const $$ = (s, root=document) => [...root.querySelectorAll(s)];
  const API='/api';
  let workspace=null, currentUser=null, workflow=null, pollTimer=null, busy=false, authMode='login', currentView='overview';
  const safe=v=>String(v??'').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
  $('#shortcutLabel').textContent=/Mac|iPhone|iPad/.test(navigator.platform)?'⌘ K':'Ctrl K';
  async function request(path,options={}){
    const res=await fetch(API+path,{...options,credentials:'same-origin',headers:{'Content-Type':'application/json',...(options.headers||{})}});
    const data=await res.json().catch(()=>({error:'The server returned an unreadable response.'}));
    if(!res.ok){if(res.status===401&&path!=='/login'){currentUser=null;showAuth('Your session expired. Sign in again.');}throw new Error(data.error||`Request failed (${res.status})`);}
    return data;
  }
  function toast(message,good=true){const item=document.createElement('div');item.className='toast';item.innerHTML=`<span style="color:${good?'#8cddba':'#f2a28e'}">${good?'✓':'!'}</span>${safe(message)}`;$('#toastRegion').append(item);setTimeout(()=>item.remove(),3500);}
  function money(value,currency=workspace?.currency||'USD'){try{return new Intl.NumberFormat(undefined,{style:'currency',currency}).format(Number(value||0));}catch{return `${currency} ${Number(value||0).toFixed(2)}`;}}
  function timeAgo(value){const minutes=Math.max(0,(Date.now()-new Date(value).getTime())/60000);return minutes<1?'now':minutes<60?`${Math.floor(minutes)}m ago`:minutes<1440?`${Math.floor(minutes/60)}h ago`:`${Math.floor(minutes/1440)}d ago`;}
  function setGrowth(element,current,previous){const a=Number(current||0),b=Number(previous||0);if(!b){element.textContent='—';element.className='trend-neutral';return;}const pct=(a-b)/b*100;element.textContent=`${pct>=0?'↗':'↘'} ${Math.abs(pct).toFixed(1)}%`;element.className=pct>=0?'trend-up':'trend-down';}

  async function refreshState(){
    workspace=await request('/state');const d=workspace.dashboard;
    $('#workspaceName').textContent=workspace.workspaceName;$('#workspaceCrumb').textContent=workspace.workspaceName;$('#workspaceMark').textContent=workspace.workspaceName.trim().slice(0,1).toUpperCase();
    $('#authWorkspaceName').textContent=workspace.workspaceName.toUpperCase();
    const hour=new Date().getHours();$('#greeting').textContent=hour<12?'Good morning':hour<18?'Good afternoon':'Good evening';
    $('#currentMonthLabel').textContent=monthLabel(workspace.periods.current);
    $('#metricRevenue').textContent=money(d.revenue);
    $('#metricPayments').textContent=Number(d.payments).toLocaleString();$('#metricProducts').textContent=String(d.products);$('#metricAttention').textContent=String(d.attention);
    setGrowth($('#revenueGrowth'),d.revenue,d.previousRevenue);setGrowth($('#orderGrowth'),d.payments,d.previousPayments);
    $('#productCount').textContent=String(d.products);$('#categoryCount').textContent=`${new Set(workspace.products.map(p=>p.category)).size} categories`;
    $('#attentionSummary').innerHTML=`<i></i>${d.attention} failed payment${d.attention===1?'':'s'}`;$('.nav-dot').hidden=d.attention===0;
    const list=$('#recentActivity');
    const entries=workspace.audit.length?workspace.audit.slice(0,4):workspace.payments.slice(0,4).map(p=>({title:`Failed payment · ${p.id}`,detail:`${p.customer} · ${money(p.amount,p.currency)} · ${p.reason}`,type:'pay',created_at:p.created_at}));
    list.innerHTML=entries.length?entries.map(e=>`<div class="activity-row"><span class="activity-type ${safe(e.type)}">${e.type==='pay'?'⊘':e.type==='report'?'▤':e.type==='product'?'◈':'✳'}</span><span class="activity-copy"><strong>${safe(e.title)}</strong><small>${safe(e.detail)}${e.actor_name?` · by ${safe(e.actor_name)}`:''}</small></span><span class="activity-time">${timeAgo(e.created_at)}</span></div>`).join(''):'<div class="empty-activity">No workflow actions yet. Run an intent to add the first audit entry.</div>';
    const integration=workspace.integration,live=integration.mode==='live',cached=integration.mode==='cached';const source=live?(integration.last_sync?`WooCommerce + Razorpay · synced ${timeAgo(integration.last_sync)}`:'WooCommerce + Razorpay · sync required'):cached?`Cached store snapshot · last synced ${timeAgo(integration.last_sync)}`:integration.mode==='incomplete'?`Missing Render settings: ${integration.missing.join(', ')}`:'Demo seed data · local SQLite';
    const canBuild=integration.mode==='demo'||(live&&Boolean(integration.last_sync));
    const catalog=workspace.workflowCatalog||[];
    $('#workflowSuggestions').innerHTML=catalog.map(item=>`<button class="suggestion" data-intent="${safe(item.example)}">${safe(item.title)} <span>↗</span></button>`).join('');
    const iconClass={compare:'violet',payment:'amber',report:'mint'};
    $('#quickActions').innerHTML=catalog.map(item=>`<button class="quick-action" data-intent="${safe(item.example)}"><span class="quick-action-icon ${iconClass[item.kind]||'violet'}">${safe(item.symbol)}</span><span><strong>${safe(item.title)}</strong><small>${safe(item.summary)}</small></span><b>↗</b></button>`).join('');
    const paymentExample=catalog.find(item=>item.kind==='payment')?.example||'';
    $('#attentionIssuesButton').hidden=!canBuild||!paymentExample;$('#attentionIssuesButton').dataset.intent=paymentExample;
    $('#intentInput').disabled=!canBuild;$('#runIntent').disabled=!canBuild;$('#workflowSuggestions').hidden=!canBuild;$('#quickActions').hidden=!canBuild;$('#helpExample').hidden=!canBuild;
    if(!canBuild)$('#intentInput').placeholder=integration.mode==='incomplete'?'Complete the commerce connection to build workflows…':cached?'Reconnect the store to build workflows…':'Sync the store before building workflows…';
    else $('#intentInput').placeholder=catalog.find(item=>item.kind==='compare')?.example||'Describe an outcome to build a workflow…';
    $('#connectionStatus').innerHTML=`<i></i>${safe(source)}`;$('#footerDataSource').textContent=source;$('#dataModeLabel').innerHTML=`<span class="sparkle">✳</span> ${live?'CONNECTED STORE DATA':cached?'CACHED STORE DATA':integration.mode==='incomplete'?'CONNECTION NEEDS SETUP':'DEMO WORKSPACE DATA'}`;
    $('#syncStoreButton').hidden=currentUser.role!=='admin'||!live;$('#resetDemo').hidden=currentUser.role!=='admin'||integration.mode!=='demo';
    if(!['overview','members'].includes(currentView))renderDataView(currentView);
  }
  function workflowMarkup(){
    const section=$('#workflowSection');section.classList.remove('hidden');
    if(workflow.clarification){
      section.innerHTML=`<div class="workflow-card"><div class="workflow-header"><div class="workflow-title-wrap"><div class="workflow-symbol">?</div><div><div class="workflow-eyebrow">NEEDS CLARIFICATION</div><h2>What outcome should I prepare?</h2><p class="workflow-subtitle">${safe(workflow.message||`I couldn’t map “${workflow.intent}” to a valid workflow. Choose the outcome that best matches.`)}</p></div></div><button class="close-workflow" aria-label="Close workflow">×</button></div><div class="workflow-body" style="padding:14px 17px;display:block"><div class="clarify-box"><strong>Choose an outcome</strong><div class="clarify-options">${workflow.options.map(x=>`<button data-kind="${safe(x.kind)}">${safe(x.label)}</button>`).join('')}</div></div></div></div>`;
      $('.close-workflow',section).onclick=closeWorkflow;$$('[data-kind]',section).forEach(b=>b.onclick=()=>createWorkflow(workspace.workflowCatalog.find(item=>item.kind===b.dataset.kind)?.example||''));return;
    }
    const spec=workflow.spec,role=currentUser.role,allowed=currentUser.permissions.includes(spec.permission);
    const completed=workflow.steps.filter(s=>s.status==='done').length;
    const steps=workflow.steps.map((s,i)=>`<div class="step-row ${safe(s.status)}"><span class="step-marker">${s.status==='done'?'✓':s.status==='failed'?'!':s.status==='running'?'↻':s.status==='blocked'?'×':i+1}</span><span class="step-copy"><strong>${safe(s.name)}</strong><small>${safe(s.description)}</small></span><span class="step-status">${s.status==='done'?'VERIFIED':s.status==='running'?'RUNNING':s.status==='failed'?'FAILED':s.status==='blocked'?'BLOCKED':'QUEUED'}</span></div>`).join('');
    let resultDetails='';
    if(workflow.result?.products)resultDetails=`<div class="result-data">${workflow.result.products.map(p=>`<div><strong>${safe(p.name)}</strong><span>${money(p.revenue)} net revenue</span><b>${Number(p.orders_count||0).toLocaleString()} orders</b></div>`).join('')}</div>`;
    if(workflow.result?.report)resultDetails=`<div class="result-data report-data"><div><strong>${safe(workflow.result.report.id)}</strong><span>Saved to Reports · ${safe(workflow.result.report.period)}</span><b>READY</b></div></div>`;
    const result=workflow.result?`<div class="workflow-result ${safe(workflow.result.type)}"><span class="result-icon">${workflow.result.type==='success'?'✓':'!'}</span><div><strong>${safe(workflow.result.title)}</strong><div>${safe(workflow.result.message)}</div>${resultDetails}${workflow.result.checks?`<div class="verify-list">${workflow.result.checks.map(x=>`<span>${safe(x)}</span>`).join('')}</div>`:''}</div></div>`:'';
    const canRun=allowed&&!busy&&!['complete','running'].includes(workflow.status);
    const canRetry=workflow.status==='failed'&&!busy;
    section.innerHTML=`<div class="workflow-card"><div class="workflow-header"><div class="workflow-title-wrap"><div class="workflow-symbol">${safe(spec.symbol)}</div><div><div class="workflow-eyebrow">SERVER WORKFLOW · ${completed}/${workflow.steps.length} STEPS COMPLETE</div><h2>${safe(spec.title)}</h2><p class="workflow-subtitle">${safe(spec.summary)}</p></div></div><div class="workflow-controls"><span class="identity-pill"><i></i>${safe(currentUser.role_label)}</span><button class="close-workflow" aria-label="Close workflow">×</button></div></div><div class="workflow-body"><div class="steps-area">${!allowed?`<div class="workflow-result error"><span class="result-icon">!</span><div><strong>Permission required</strong><div>Your ${safe(currentUser.role_label.toLowerCase())} account cannot ${safe(spec.permission_label.toLowerCase())}. Sign in with an authorized workspace account to continue.</div></div></div>`:''}<div class="workflow-steps">${steps}</div></div><aside class="workflow-side"><div class="permission-summary"><strong>Backend permission check</strong><div class="permission-line"><span>${safe(spec.permission_label)}</span><b class="${allowed?'allowed':'denied'}">${allowed?'ALLOWED':'DENIED'}</b></div><div class="permission-line"><span>Signed in</span><span>${safe(currentUser.email)}</span></div></div>${canRetry?'<button id="retryWorkflow" class="recover-button">↻ Retry from failed step</button>':''}<button id="executeWorkflow" class="execute-button" ${canRun?'':'disabled'}>${busy?'Executing…':workflow.status==='complete'?'Workflow complete':allowed?'Run workflow →':'Permission denied'}</button></aside></div>${result}<div class="failure-tools"><label><input id="failNext" type="checkbox" ${workflow.status!=='planned'?'disabled':''}/> Simulate API failure</label><span class="failure-note">Inject a transient service error and retry</span></div></div>`;
    $('.close-workflow',section).onclick=closeWorkflow;
    $('#executeWorkflow',section).onclick=()=>execute(false);if($('#retryWorkflow',section))$('#retryWorkflow',section).onclick=()=>execute(true);
  }
  async function createWorkflow(intent){
    try{
      const result=await request('/workflows',{method:'POST',body:JSON.stringify({intent})});
      if(result.clarification)workflow={clarification:true,intent:result.intent,message:result.message,options:result.options};
      else workflow={...result,spec:result.spec};
      workflowMarkup();$('#workflowSection').scrollIntoView({behavior:'smooth',block:'nearest'});
    }catch(e){toast(e.message,false);}
  }
  async function execute(retry){
    if(!workflow||busy)return;
    try{
      const failure=!retry&&$('#failNext')?.checked;
      busy=true;workflow.status='running';workflowMarkup();
      await request(`/workflows/${workflow.id}/${retry?'retry':'execute'}`,{method:'POST',body:JSON.stringify({fail_next:failure})});
      await pollWorkflow();
    }catch(e){busy=false;workflow.status='planned';workflowMarkup();toast(e.message,false);}
  }
  async function pollWorkflow(){
    clearTimeout(pollTimer);
    try{
      const next=await request(`/workflows/${workflow.id}`);workflow={...workflow,...next,spec:workflow.spec};
      workflowMarkup();
      if(workflow.status==='running'){pollTimer=setTimeout(pollWorkflow,360);return;}
      busy=false;workflowMarkup();await refreshState();
      if(workflow.status==='complete')toast('Workflow complete. Backend verified the application state.');
      else toast(workflow.result?.message||'Workflow failed. Review the failed step and retry.',false);
    }catch(e){busy=false;toast(`Could not refresh workflow: ${e.message}`,false);}
  }
  function closeWorkflow(){clearTimeout(pollTimer);workflow=null;busy=false;$('#workflowSection').classList.add('hidden');}
  function openIntent(text){$('#intentInput').value=text;createWorkflow(text);}
  async function loadMembers(){
    const host=$('#membersSection');host.classList.remove('hidden');host.innerHTML='<div class="panel members-panel"><p>Loading workspace members…</p></div>';
    try{
      const data=await request('/users');
      host.innerHTML=`<div class="panel members-panel"><div class="panel-head"><div><h2>Workspace members</h2><p>Roles control which workflows each account can execute.</p></div><span class="members-count">${data.users.length} accounts</span></div><div class="member-table-wrap"><table class="member-table"><thead><tr><th>MEMBER</th><th>EMAIL</th><th>WORKSPACE ROLE</th><th>JOINED</th></tr></thead><tbody>${data.users.map(u=>`<tr><td><strong>${safe(u.name)}</strong>${u.id===currentUser.id?'<small>You</small>':''}</td><td>${safe(u.email)}</td><td><select class="member-role" data-member-id="${u.id}" ${u.id===currentUser.id?'disabled':''} aria-label="Role for ${safe(u.name)}">${Object.entries(data.roles).map(([key,value])=>`<option value="${key}" ${u.role===key?'selected':''}>${safe(value.label)}</option>`).join('')}</select></td><td>${new Date(u.created_at).toLocaleDateString()}</td></tr>`).join('')}</tbody></table></div><div class="members-note">New accounts are read-only by default. Workspace admins can assign analyst or admin access to trusted members.</div></div>`;
      $$('.member-role',host).forEach(select=>select.onchange=async()=>{const original=data.users.find(u=>String(u.id)===select.dataset.memberId)?.role;select.disabled=true;try{const result=await request(`/users/${select.dataset.memberId}/role`,{method:'POST',body:JSON.stringify({role:select.value})});toast(`${result.user.name} is now ${result.user.role_label}.`);await refreshState();await loadMembers();}catch(error){select.value=original;select.disabled=false;toast(error.message,false);}});
    }catch(error){host.innerHTML=`<div class="panel members-panel"><div class="workflow-result error"><strong>Could not load members</strong><span>${safe(error.message)}</span></div></div>`;}
  }
  function monthLabel(period){if(!period)return '—';return new Intl.DateTimeFormat(undefined,{month:'long',year:'numeric'}).format(new Date(`${period}-01T12:00:00`));}
  function renderDataView(view){
    if(!workspace||!['products','payments','reports','activity'].includes(view))return;
    const host=$('#workspaceDataSection'),head={products:'Products',payments:'Payments',reports:'Reports',activity:'Activity'}[view];
    const source=workspace.integration.mode==='live'?(workspace.integration.last_sync?'Connected store data':'Store connection requires an initial sync'):workspace.integration.mode==='cached'?'Cached store snapshot':workspace.integration.mode==='incomplete'?'Commerce connection incomplete':'Demo workspace data';let columns=[],rows=[],empty='No records are available yet.';
    if(view==='products'){
      columns=['PRODUCT','CATEGORY',`${monthLabel(workspace.periods.previous).toUpperCase()} NET REVENUE`,`${monthLabel(workspace.periods.previous).toUpperCase()} ORDERS`];
      rows=workspace.products.slice(0,100).map(p=>[p.name,p.category,money(p.revenue),Number(p.orders_count||0).toLocaleString()]);empty=workspace.integration.mode==='incomplete'?'Complete the WooCommerce and Razorpay environment setup to load commerce data.':workspace.integration.mode==='cached'?'The cached store snapshot has no products. Reconnect the provider to sync again.':'No products found. Sync the connected store to load its catalog.';
    }else if(view==='payments'){
      columns=['PAYMENT / ORDER','CUSTOMER','AMOUNT','STATUS','REASON'];
      rows=workspace.payments.map(p=>[p.id,p.customer,money(p.amount,p.currency),p.status,p.reason]);empty=workspace.integration.mode==='incomplete'?'Complete the WooCommerce and Razorpay environment setup to load commerce data.':workspace.integration.mode==='live'&&!workspace.integration.last_sync?'Sync the connected store to load recent failed payments.':'No failed payments found in the synchronized 90-day window.';
    }else if(view==='reports'){
      columns=['REPORT','PERIOD','NET REVENUE','ORDERS','CREATED'];
      rows=workspace.reports.map(r=>[r.title,r.period,money(r.revenue,r.currency),Number(r.transactions||0).toLocaleString(),new Date(r.created_at).toLocaleString()]);empty=workspace.integration.mode==='incomplete'?'Reports are hidden until the commerce connection is complete.':workspace.integration.mode==='live'&&!workspace.integration.last_sync?'Sync the connected store before creating store reports.':'No reports saved yet. Describe a report in the intent composer.';
    }else{
      columns=['ACTION','DETAIL','PERFORMED BY','TIME'];
      rows=workspace.audit.map(a=>[a.title,a.detail,a.actor_name||'System',new Date(a.created_at).toLocaleString()]);empty='No workspace activity has been recorded yet.';
    }
    const body=rows.length?`<tbody>${rows.map(row=>`<tr>${row.map(value=>`<td>${safe(value)}</td>`).join('')}</tr>`).join('')}</tbody>`:'';
    host.innerHTML=`<div class="panel data-view-panel"><div class="panel-head"><div><h2>${head}</h2><p>${source} · ${rows.length.toLocaleString()} records${view==='products'&&workspace.dashboard.products>rows.length?' · showing the first '+rows.length:''}</p></div>${view==='products'||view==='payments'?`<span class="members-count">${view==='products'?workspace.dashboard.products:workspace.dashboard.attention} ${view==='products'?'products':'failed'}</span>`:''}</div>${rows.length?`<div class="member-table-wrap"><table class="member-table"><thead><tr>${columns.map(c=>`<th>${safe(c)}</th>`).join('')}</tr></thead>${body}</table></div>`:`<div class="empty-data-view">${safe(empty)}</div>`}</div>`;
  }
  function setView(view){
    const names={overview:'Overview',products:'Products',payments:'Payments',reports:'Reports',activity:'Activity',members:'Members'};
    if(view==='members'&&currentUser.role!=='admin'){toast('Workspace admin permission required.',false);return;}
    currentView=view;$('#crumbCurrent').textContent=names[view]||'Overview';$$('.nav-item').forEach(b=>b.classList.toggle('active',b.dataset.view===view));
    const overview=view==='overview';
    for(const selector of ['.welcome-row','.intent-panel','.metrics-grid','.lower-grid','.page-footer'])$(selector).classList.toggle('hidden',!overview);
    closeWorkflow();$('#membersSection').classList.toggle('hidden',view!=='members');$('#workspaceDataSection').classList.toggle('hidden',!['products','payments','reports','activity'].includes(view));
    if(view==='members')loadMembers();else if(!overview)renderDataView(view);
  }

  $('#runIntent').onclick=()=>openIntent($('#intentInput').value);
  $('#intentInput').addEventListener('keydown',e=>{if(e.key==='Enter'&&!e.shiftKey){e.preventDefault();openIntent(e.currentTarget.value);}});
  document.addEventListener('click',event=>{const button=event.target.closest('[data-intent]');if(button?.dataset.intent)openIntent(button.dataset.intent);});
  $$('.nav-item').forEach(b=>b.onclick=()=>setView(b.dataset.view));
  $$('[data-view]').filter(b=>!b.classList.contains('nav-item')).forEach(b=>b.onclick=()=>setView(b.dataset.view));
  $('#helpExample').onclick=()=>{const example=workspace?.workflowCatalog?.[0]?.example;if(example)openIntent(example);};
  $('#resetDemo').onclick=async()=>{try{await request('/reset',{method:'POST',body:'{}'});closeWorkflow();await refreshState();toast('Demo workspace data reset.');}catch(e){toast(e.message,false);}};
  $('#syncStoreButton').onclick=async()=>{const button=$('#syncStoreButton');button.disabled=true;button.textContent='Syncing…';try{const result=await request('/sync',{method:'POST',body:'{}'});await refreshState();toast(`Synced ${result.products} products and ${result.orders} orders.`);}catch(error){toast(error.message,false);}finally{button.disabled=false;button.textContent='Sync store ↻';}};
  document.addEventListener('keydown',e=>{if((e.metaKey||e.ctrlKey)&&e.key.toLowerCase()==='k'){e.preventDefault();$('#intentInput').focus();}});
  function setAuthMode(mode){authMode=mode;const signup=mode==='signup';$('#authTitle').textContent=signup?'Create your account':'Welcome back';$('#authSubtitle').textContent=signup?'Create an account to start working in your workspace.':'Sign in to continue to your workspace.';$('#loginButton').innerHTML=signup?'Create account <span>↗</span>':'Sign in <span>↗</span>';$('#authModePrompt').textContent=signup?'Already have an account?':'New to IntentOS?';$('#authModeToggle').textContent=signup?'Sign in':'Create an account';$('#signupNameField').classList.toggle('hidden',!signup);$('#signupRoleNote').classList.toggle('hidden',!signup);$('#signupName').required=signup;$('#loginPassword').setAttribute('minlength',signup?'12':'0');$('#loginPassword').autocomplete=signup?'new-password':'current-password';$('#loginError').textContent='';}
  function showAuth(message=''){currentUser=null;$('.app-shell').classList.add('hidden');$('#authView').classList.remove('hidden');setAuthMode('login');$('#loginError').textContent=message;$('#loginEmail').focus();}
  async function showApp(user){currentUser=user;currentView='overview';setView('overview');$('#authView').classList.add('hidden');$('.app-shell').classList.remove('hidden');$('#userName').textContent=user.name;$('#userRole').textContent=user.role_label;$('#welcomeName').textContent=user.name.split(/\s+/)[0];$('#membersNav').hidden=user.role!=='admin';await refreshState();const initials=user.name.split(/\s+/).map(x=>x[0]).join('').slice(0,2).toUpperCase();$('#userAvatar').textContent=initials;$('#topAvatar').textContent=initials;}
  $('#authModeToggle').onclick=()=>setAuthMode(authMode==='login'?'signup':'login');
  $('#loginForm').onsubmit=async event=>{event.preventDefault();const button=$('#loginButton');button.disabled=true;$('#loginError').textContent='';const body={email:$('#loginEmail').value,password:$('#loginPassword').value};if(authMode==='signup')body.name=$('#signupName').value;try{const data=await request(authMode==='signup'?'/register':'/login',{method:'POST',body:JSON.stringify(body)});$('#loginPassword').value='';await showApp(data.user);}catch(error){$('#loginError').textContent=error.message;}finally{button.disabled=false;}};
  async function logout(){try{await request('/logout',{method:'POST',body:'{}'});}catch{}closeWorkflow();currentUser=null;showAuth();}
  $('#logoutButton').onclick=logout;$('#logoutSidebarButton').onclick=logout;
  (async()=>{try{const health=await request('/health');$('#devLoginHint').classList.toggle('hidden',!health.development);$('#authWorkspaceName').textContent=health.workspaceName.toUpperCase();const response=await fetch(API+'/session',{credentials:'same-origin'});if(!response.ok){showAuth();return;}const data=await response.json();await showApp(data.user);}catch(e){showAuth(`Cannot connect to the API. Start the server with python server.py · ${e.message}`);}})();
})();
