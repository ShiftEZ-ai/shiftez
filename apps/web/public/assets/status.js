(() => { const summary=document.getElementById('summary'), services=document.getElementById('services');
  fetch('/api/public/status',{credentials:'omit',cache:'no-store'}).then(r=>{if(!r.ok)throw new Error('unavailable');return r.json();}).then(data=>{
    const state=String(data.status||'unknown'); summary.textContent=state==='operational'?'All systems are operational':state==='degraded'?'Some systems are degraded':'Service status is being checked';
    for(const service of Array.isArray(data.services)?data.services:[]){const row=document.createElement('div');row.className='status-row';const name=document.createElement('span');name.textContent=String(service.name||'Service');const value=document.createElement('span');value.className='status '+String(service.status||'unknown');value.textContent=String(service.status||'unknown');row.append(name,value);services.append(row);}
  }).catch(()=>{summary.textContent='Status is temporarily unavailable. Please try again shortly.';});
})();
