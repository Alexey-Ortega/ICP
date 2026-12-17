(function(){
  htmx.config.historyCacheSize=0;
  try {
    window.localStorage.removeItem('htmx-history-cache');
  } catch (error) {
    if (!(error instanceof DOMException)) throw error;
  }

  const reduced = window.matchMedia('(prefers-reduced-motion: reduce)').matches;
  const commandHistory = [];
  let historyIndex = 0;
  const commandNames = [
    'ayuda','gastos','metas','fijos','tarjetas','proyeccion','simular','resumen','saldo','disponible','hoy','calendario',
    'presupuestos','historial','comparar','ahorro','limpiar','respaldos','estadisticas','patrimonio','cierre'
  ];
  let audioContext;
  const visibleStamps = new Set();

  function playLocalSound(kind) {
    const AudioContextClass=window.AudioContext || window.webkitAudioContext;
    if (document.body.dataset.sounds !== '1' || !AudioContextClass) return;
    audioContext = audioContext || new AudioContextClass();
    if (audioContext.state === 'suspended') audioContext.resume();
    const now = audioContext.currentTime;
    if (kind === 'paper') {
      const buffer = audioContext.createBuffer(1, audioContext.sampleRate * .07, audioContext.sampleRate);
      const samples = buffer.getChannelData(0);
      for (let i=0;i<samples.length;i++) samples[i]=(Math.random()*2-1)*(1-i/samples.length);
      const noise = audioContext.createBufferSource();
      const gain = audioContext.createGain();
      noise.buffer = buffer;
      gain.gain.setValueAtTime(.035,now);
      gain.gain.exponentialRampToValueAtTime(.001,now+.07);
      noise.connect(gain).connect(audioContext.destination);
      noise.start(now);
      return;
    }
    const oscillator = audioContext.createOscillator();
    const gain = audioContext.createGain();
    oscillator.type = kind === 'typewriter' ? 'square' : 'triangle';
    const startFrequency = kind === 'stamp' ? 115 : 760;
    const endFrequency = kind === 'stamp' ? 48 : 420;
    const duration = kind === 'stamp' ? .13 : .025;
    oscillator.frequency.setValueAtTime(startFrequency,now);
    oscillator.frequency.exponentialRampToValueAtTime(endFrequency,now+duration);
    gain.gain.setValueAtTime(kind === 'stamp' ? .11 : .035,now);
    gain.gain.exponentialRampToValueAtTime(.001,now+duration);
    oscillator.connect(gain).connect(audioContext.destination);
    oscillator.start(now);
    oscillator.stop(now+duration);
  }

  function formatCents(cents) {
    const negative=cents<0n;
    const absolute=negative?-cents:cents;
    const pesos=(absolute/100n).toLocaleString('es-MX');
    const remainder=(absolute%100n).toString().padStart(2,'0');
    return (negative?'-':'')+'$'+pesos+'.'+remainder;
  }

  function animateCounters(root) {
    (root || document).querySelectorAll('[data-counter]').forEach(function(el){
      if (reduced) return;
      const targetCents = BigInt(el.dataset.counter || '0');
      const target = Number(targetCents);
      if (!Number.isSafeInteger(target)) {
        el.textContent=formatCents(targetCents);
        return;
      }
      const obj = {n:0};
      gsap.to(obj,{n:target,duration:.55,ease:'power2.out',onUpdate:function(){
        el.textContent=formatCents(BigInt(Math.round(obj.n)));
      }});
    });
  }

  function animateTypewriter(root) {
    if (reduced) return;
    (root || document).querySelectorAll('[data-typer]').forEach(function(row){
      if (row.dataset.typewriterDone) return;
      row.dataset.typewriterDone='1';
      const desc=row.querySelector('.desc');
      if (!desc) return;
      gsap.fromTo(desc,{clipPath:'inset(0 100% 0 0)'},{clipPath:'inset(0 0% 0 0)',duration:.48,ease:'steps(30)',clearProps:'clipPath'});
    });
  }

  let visiblePeriod;
  function animateSheet(root) {
    const sheet = root.querySelector('#main-sheet');
    if (!sheet || reduced) return;
    const next = sheet.dataset.periodStart;
    const previous = visiblePeriod;
    visiblePeriod = next;
    if (previous === next) return;
    const direction = previous && next < previous ? -1 : 1;
    gsap.fromTo(sheet, {
      transformPerspective: 1600, rotateY: direction * -12, x: direction * 18,
      transformOrigin: direction > 0 ? 'left center' : 'right center',
      filter: 'brightness(.9)'
    }, {
      rotateY: 0, x: 0, filter: 'brightness(1)', duration: .52,
      ease: 'power3.out', clearProps: 'transform,transformOrigin,filter'
    });
  }

  function animateNewStamps(root) {
    if (reduced) return;
    (root || document).querySelectorAll('.stamp').forEach(function(stamp){
      gsap.fromTo(stamp,{scale:1.6,opacity:0,rotate:-18},{scale:1,opacity:.88,rotate:-8,duration:.42,ease:'bounce.out'});
    });
  }

  function animateRegisteredTransactions(root) {
    (root || document).querySelectorAll('[data-new-transaction="true"]').forEach(function(row){
      row.classList.add('new-movement');
      row.dataset.newTransaction='';
      playLocalSound('typewriter');
    });
  }

  function markVisibleStamps(root, announceNew) {
    (root || document).querySelectorAll('.fixed-row.paid .stamp').forEach(function(stamp){
      const id=stamp.closest('.fixed-row')?.id;
      if (!id) return;
      if (announceNew && !visibleStamps.has(id)) playLocalSound('stamp');
      visibleStamps.add(id);
    });
    if (!root || root === document || root.id === 'app') {
      for (const id of visibleStamps) {
        if (!(root || document).querySelector('#'+CSS.escape(id)+' .stamp')) visibleStamps.delete(id);
      }
    }
  }

  function clearNewTransactionMarker() {
    const url=new URL(location.href);
    if (!url.searchParams.has('new_tx')) return;
    url.searchParams.delete('new_tx');
    history.replaceState(history.state,'',url.pathname+url.search+url.hash);
  }

  document.addEventListener('DOMContentLoaded', function(){
    animateCounters(document);
    const sheetName=new URLSearchParams(location.search).get('hoja');
    if(['patrimonio','cierre','calendario'].includes(sheetName)) {
      const month=new URLSearchParams(location.search).get('month');
      openPanel(sheetName,month?{month}:undefined,false);
      history.replaceState(history.state,'','/app?start='+encodeURIComponent(currentStart()));
    }
    animateTypewriter(document);
    animateSheet(document);
    animateNewStamps(document);
    animateRegisteredTransactions(document);
    markVisibleStamps(document,false);
    clearNewTransactionMarker();
  });

  document.body.addEventListener('htmx:afterSwap',function(evt){
    if(evt.detail.target.id==='app'){
      const start=evt.detail.target.querySelector('#main-sheet')?.dataset.periodStart;
      document.querySelectorAll('.commands [hx-get]').forEach(button=>{
        button.setAttribute('hx-get',button.getAttribute('hx-get').split('?')[0]+'?start='+start);
        htmx.process(button);
      });
    }
    animateCounters(evt.detail.target);
    animateTypewriter(evt.detail.target);
    animateRegisteredTransactions(evt.detail.target);
    if (evt.detail.target && evt.detail.target.id === 'app') {
      animateSheet(evt.detail.target);
      const start=evt.detail.target.querySelector('#main-sheet')?.dataset.periodStart;
      const terminalPath=document.querySelector('#terminal-path');
      if(start && terminalPath) terminalPath.textContent='root@icp:~/quincena-'+start+'$';
      markVisibleStamps(evt.detail.target,true);
    }
    animateNewStamps(evt.detail.target);
    clearNewTransactionMarker();
    if (evt.detail.target && evt.detail.target.id === 'panel-content') {
      document.querySelector('#panel')?.classList.add('open');
    }
  });

  function closePanel() {
    const panel=document.querySelector('#panel');
    const content=document.querySelector('#panel-content');
    if (panel) panel.classList.remove('open');
    if (content) content.innerHTML='';
  }

  document.addEventListener('DOMContentLoaded',function(){
    document.querySelector('#panel-close')?.addEventListener('click',closePanel);
  });
  document.addEventListener('keydown',function(event){
    if(event.key==='Escape') closePanel();
  });

  function currentStart() {
    const match = location.search.match(/[?&]start=([^&]+)/);
    return match
      ? decodeURIComponent(match[1])
      : document.querySelector('#main-sheet')?.dataset.periodStart
        || document.querySelector('#terminal-input')?.dataset.todayStart;
  }

  function openPanel(name, extra={}, withSound=true) {
    const params=new URLSearchParams({start:currentStart()});
    Object.entries(extra).forEach(([key,value])=>params.set(key,value));
    if(withSound) playLocalSound('paper');
    htmx.ajax('GET','/panel/'+name+'?'+params.toString(),{target:'#panel-content',swap:'innerHTML'});
  }

  function remember(command) {
    if (commandHistory[commandHistory.length - 1] !== command) commandHistory.push(command);
    historyIndex = commandHistory.length;
  }

  function token() {
    return document.querySelector('input[name="_csrf"]')?.value || '';
  }

  async function postCommand(path, values) {
    const body = new URLSearchParams({...values, _csrf:token()});
    const response = await fetch(path + '?start=' + encodeURIComponent(currentStart()), {
      method:'POST',
      headers:{
        'Content-Type':'application/x-www-form-urlencoded;charset=UTF-8',
        'X-CSRF-Token':token()
      },
      body
    });
    if (!response.ok) {
      const message = (await response.text()).slice(0,180);
      throw new Error(message || 'No se pudo ejecutar el comando.');
    }
    const txId=new URL(response.url,location.origin).searchParams.get('new_tx');
    const refreshUrl='/app?start='+encodeURIComponent(currentStart())+(txId?'&new_tx='+encodeURIComponent(txId):'');
    await htmx.ajax('GET',refreshUrl,{target:'#app',swap:'innerHTML'});
  }

  document.addEventListener('submit', async function(event){
    const form = event.target.closest('#terminal-line');
    if (!form) return;
    event.preventDefault();
    const input = form.querySelector('#terminal-input');
    const command = input.value.trim();
    if (!command) return;

    remember(command);
    const word = command.toLowerCase().trim();
    const panels = {
      estadisticas:'estadisticas',estadísticas:'estadisticas',patrimonio:'patrimonio',cierre:'cierre',
      ayuda:'ayuda',gastos:'gastos',metas:'metas',fijos:'fijos',
      tarjetas:'tarjetas',proyeccion:'proyeccion',proyección:'proyeccion',
      calendario:'calendario',
      resumen:'resumen',saldo:'resumen',disponible:'resumen',
      presupuestos:'presupuestos',historial:'historial',
      comparar:'comparar',ahorro:'ahorro',respaldos:'respaldos'
    };
    if (panels[word]) {
      openPanel(panels[word]);
      input.value='';
      return;
    }
    if (word === 'limpiar') {
      closePanel();
      input.value='';
      input.placeholder='Terminal limpia. Escribe ayuda para ver comandos.';
      return;
    }
    if (word === 'hoy') {
      location.href='/app?start='+encodeURIComponent(input.dataset.todayStart);
      return;
    }

    const match = command.match(/^([+-])\s+([0-9]+(?:[.,][0-9]{1,2})?)\s+(.+)$/);
    const budget = command.match(/^presupuesto\s+(.+)\s+([0-9]+(?:[.,][0-9]{1,2})?)$/i);
    const planned = command.match(/^ahorro\s+([0-9]+(?:[.,][0-9]{1,2})?)$/i);
    const simulation = command.match(/^simular\s+([0-9]+(?:[.,][0-9]{1,2})?)\s+(.+)$/i);
    if (simulation) {
      const amount=simulation[1].replace(',','.');
      const description=simulation[2].trim();
      if (!description || description.length>120) {
        input.placeholder='Describe la compra con hasta 120 caracteres.';
        return;
      }
      openPanel('simular',{amount,description});
      input.value='';
      return;
    }
    try {
      if (match) {
        const parts = match[3].trim().split(/\s+/);
        const category = parts.shift() || 'General';
        const description = parts.join(' ') || category;
        await postCommand('/tx/create',{
          kind:match[1] === '+' ? 'income' : 'expense',
          amount:match[2].replace(',','.'),
          category,
          description,
          date:input.dataset.today
        });
      } else if (budget) {
        await postCommand('/budgets/set',{
          category:budget[1].trim(),
          amount:budget[2].replace(',','.'),
          start:currentStart()
        });
      } else if (planned) {
        await postCommand('/savings/plan',{
          amount:planned[1].replace(',','.'),
          start:currentStart()
        });
      } else {
        input.placeholder='No reconozco el comando. Escribe ayuda para ver opciones.';
        return;
      }
    } catch (error) {
      input.placeholder='Error: '+error.message;
      return;
    }
    input.value='';
    input.placeholder='ayuda · gastos · saldo · disponible · presupuesto comida 1500 · - 100 comida tacos';
  });

  document.addEventListener('keydown',function(event){
    const input=event.target.closest('#terminal-input');
    if(!input) return;
    if(event.key==='ArrowUp'){
      if(!commandHistory.length) return;
      event.preventDefault();
      historyIndex=Math.max(0,historyIndex-1);
      input.value=commandHistory[historyIndex];
    } else if(event.key==='ArrowDown'){
      if(!commandHistory.length) return;
      event.preventDefault();
      historyIndex=Math.min(commandHistory.length,historyIndex+1);
      input.value=historyIndex===commandHistory.length?'':commandHistory[historyIndex];
    } else if(event.key==='Tab'){
      const prefix=input.value.trim().toLowerCase();
      if(!prefix) return;
      const choices=commandNames.filter(name=>name.startsWith(prefix));
      if(choices.length===1){
        event.preventDefault();
        input.value=choices[0]+' ';
      } else if(choices.length>1){
        event.preventDefault();
        input.placeholder='Sugerencias: '+choices.join(', ');
      }
    }
  });

  document.querySelector('.commands')?.addEventListener('click',function(event){
    const button=event.target.closest('[data-terminal-command]');
    if(!button) return;
    const input=document.querySelector('#terminal-input');
    input.value=button.dataset.terminalCommand;
    input.form.requestSubmit();
  });
  document.querySelector('.commands')?.addEventListener('click',function(event){
    if(event.target.closest('[hx-get^="/panel/"]')) playLocalSound('paper');
  });

  document.addEventListener('submit',function(event){
    const form=event.target.closest('#simulation-confirmation');
    if(form && !window.confirm('¿Confirmas registrar esta compra como gasto? Esta acción no se puede deshacer desde la simulación.')){
      event.preventDefault();
    }
  });

  document.addEventListener('submit',async function(event){
    const form=event.target.closest('#restore-form');
    if(!form) return;
    event.preventDefault();
    const feedback=document.querySelector('#restore-feedback');
    const button=form.querySelector('button[type="submit"]');
    button.disabled=true;
    try {
      const response=await fetch(form.action,{
        method:'POST',
        headers:{'X-CSRF-Token':token()},
        body:new FormData(form)
      });

      if(!response.ok){
        feedback.textContent=(await response.text()).slice(0,240);
        button.disabled=false;
        return;
      }
      const destination=new URL(response.url,location.origin);
      if(destination.origin!==location.origin) throw new Error('Destino de restauración no local.');
      location.assign(destination.href);
    } catch(error) {
      feedback.textContent='Error al restaurar: '+error.message;
      button.disabled=false;
    }
  });
})();
