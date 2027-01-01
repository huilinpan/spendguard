// Synthetic interview instance. Compare the UI to settled amounts, including a net outflow.
module.exports=async function({base,js,click,rpc,until,check,size,shot,step,wait}) {
  const value=sel=>js(s=>document.querySelector(s).value,sel);
  const text=sel=>js(s=>document.querySelector(s).innerText,sel);
  const has=async(sel,part)=>(await text(sel)).includes(part);
  async function ready() {
    await until(()=>document.querySelector('#stage')?.getAttribute('aria-busy')==='false');
    if(await js(()=>document.querySelector('#notice.error'))) throw Error('Unexpected studio notice');
  }
  const act=async(sel,label)=>{step(sel);await click(sel,label);await ready();};
  async function change(sel,val) {
    step(sel+' '+val);
    await js((s,v)=>{
      const node=document.querySelector(s);node.value=v;
      node.dispatchEvent(new Event('change',{bubbles:true}));
    },sel,val);
    await ready();
  }
  const key=async(key,code)=>{
    for(const type of ['keyDown','keyUp'])
      await rpc('Input.dispatchKeyEvent',{type,key,windowsVirtualKeyCode:code,
        text:key==='Enter'&&type==='keyDown'?'\r':''});
    await ready();
  };
  const point=async(sel,fx=.5,fy=.5)=>{
    const pt=await js((s,x,y)=>{
      const r=document.querySelector(s).getBoundingClientRect();
      return {x:r.left+r.width*x,y:r.top+r.height*y};
    },sel,fx,fy);
    await rpc('Input.dispatchMouseEvent',{type:'mouseMoved',...pt});
    return pt;
  };
  const close=async()=>{
    await act('#close');await wait(70);
    if(await js(()=>document.querySelector('#drawer').open)) throw Error('drawer not closed');
  };
  const primary='#flowMonth',compare='#compareMonth';
  const plot='.months button',active='.months [aria-current=true]';
  const main='.period:first-child',other='.period:last-child';
  const list='#inside',filters='.flow-filters button';
  await rpc('Page.navigate',{url:base+'/interview'});
  await ready();
  check('133-latest',await value(primary)==='12'&&await value(compare)==='auto'&&await has(main,'987,540.37')&&await has(main,'220,000.00'));
  check('133-auto-november',await has(other,'885,894.10')&&await has(other,'950,501.88'));
  check('134-plot',await js(()=>document.querySelectorAll('#trend circle').length===24&&document.querySelectorAll('.months button').length===12));
  await shot('overview','header');
  await point(plot+'[data-month="05"]');
  check('134-hover',await js(()=>{
    const t=document.querySelector('[data-month="05"] .flow-tip');
    return t.offsetWidth>0&&t.innerText.includes('799,149.20')&&t.innerText.includes('815,964.12');
  }));
  check('134-transient',await value(primary)==='12'&&await js(()=>!document.querySelector('dialog[open]')));
  await shot('hover','header');
  await point('#title');
  await change(primary,'01');
  check('133-january',await js(()=>document.querySelector('#compareOpen').disabled)&&await has('#compareCost','—'));
  await change(compare,'12');
  check('133-explicit',await has(other,'987,540.37')&&await has(main,'736,089.18'));
  await change(primary,'04');
  check('133-pinned',await value(compare)==='12'&&await has(main,'1,195,789.56'));
  await change(primary,'12');
  check('133-no-self',await value(compare)==='auto'&&await has(other,'950,501.88'));
  await js(s=>document.querySelector(s).focus(),active);
  await key('ArrowLeft',37);
  check('134-left',await value(primary)==='11'&&await js(()=>document.activeElement.dataset.month==='11'));
  await key('Home',36);await key('ArrowLeft',37);
  check('134-start',await value(primary)==='01');
  await key('End',35);await key('ArrowRight',39);
  check('134-end',await value(primary)==='12');
  await key('Escape',27);
  check('134-escape',await js(s=>!document.querySelector(s+' .flow-tip').offsetWidth,active));
  await key('Enter',13);
  check('135-key-open',await has('#dtitle','12 月')&&await has('.flow-summary','767,540.37')&&await has(list,'201 条记录'));
  await act(filters,'客户回款');
  check('135-receipts',await has(list,'171 条记录')&&await has(list,'结果净额 ¥ 987,540.37')&&await js(()=>!document.querySelector('[data-direction=out]')));
  await act(filters,'采购支出');
  check('135-paid',await has(list,'30 条记录')&&await has(list,'结果净额 ¥ -220,000.00')&&await js(()=>!document.querySelector('[data-direction=in]')));
  await js(()=>{document.querySelector('#inside input').value='ZZZ000';document.querySelector('#inside form').requestSubmit();});
  await ready();
  check('135-empty',await has(list,'没有匹配的流水')&&await has(list,'结果净额 ¥ 0.00')&&!await has('.flow-summary','净流入'));
  await act(filters,'全部流水');
  check('135-clear',await has(list,'201 条记录')&&await has('.flow-summary','767,540.37'));
  await key('Escape',27);await wait(90);
  check('136-unobstructed',await js(s=>!document.querySelector(s+' .flow-tip').offsetWidth,active));
  check('136-key-return',await js(()=>document.activeElement.dataset.month==='12'&&!document.querySelector('#drawer').open));
  await act('#barMode');
  check('134-bars',await js(()=>document.querySelectorAll('#trend rect').length===24&&!document.querySelector('#trend circle')&&document.querySelector('#barMode').ariaPressed==='true'));
  await change(compare,'05');
  await size(1366,768);await shot('compare','header');
  await act('#compareOpen');
  check('135-outflow',await has('#dtitle','05 月')&&await has('.flow-summary','-16,814.92')&&await has(list,'436 条记录'));
  await shot('drawer','header');
  await close();
  check('136-compare-return',await value(compare)==='05'&&await value(primary)==='12'&&await js(()=>document.activeElement.id==='compareOpen'));
  await act(plot+'[data-month="11"]');
  await act(filters,'采购支出');
  await act('#inside button','下一页');
  check('135-paging',await has(list,'2 / 11')&&await has(list,'-950,501.88'));
  const bookmark=await js(()=>{
    const t=document.querySelectorAll('.rowitem')[14];
    t.scrollIntoView({block:'center'});
    return [t.innerText,document.querySelector('#drawer').scrollTop];
  });
  await act('#inside .rowitem:nth-of-type(15)');
  check('136-origin',await has('#dtitle','原始记录')&&await has(list,'采购支出'));
  await act('.ref');
  check('136-related',await has('#dtitle','FK-')&&await has(list,'已付'));
  await act('#inside button','← 返回上一级');
  check('136-back-one',await has('#dtitle','LS-FK-'));
  await act('#inside button','← 返回上一级');
  check('136-back-list',await value('#inside input')==='采购支出'&&await has(list,'2 / 11')&&await has('#dtitle','11 月'));
  check('136-bookmark',await js(([label,y])=>y>0&&document.activeElement.innerText===label&&Math.abs(document.querySelector('#drawer').scrollTop-y)<=1,bookmark));
  await close();
  check('136-back-chart',await value(primary)==='11'&&await value(compare)==='05'&&await js(()=>document.querySelector('#barMode').ariaPressed==='true'));
  await change('#dept','技术研发');
  check('135-scope',await has(main,'110,854.62')&&await has(main,'120,874.29')&&await has(other,'111,122.04')&&!await has(main,'950,501.88'));
  await act('#flowOpen');
  check('135-dept-total',await has('#dtitle','技术研发')&&await has(list,'54 条记录')&&await has('.flow-summary','-10,019.67'));
  await close();await act('#refresh');
  check('133-refresh',await value(primary)==='11'&&await value(compare)==='05'&&await value('#dept')==='技术研发');
  await change('#dept','');
  await act('#lineMode');
  check('134-lines',await js(()=>document.querySelectorAll('#trend circle').length===24&&!document.querySelector('#trend rect')));
  const arc=await point('#risk>svg',.85,.3);
  check('137-risk-hover',await js(()=>document.querySelector('#risk .highlight')?.innerText.includes('疑似拆单')&&document.querySelector('#risk text').textContent==='10'));
  for(const type of ['mousePressed','mouseReleased']) await rpc('Input.dispatchMouseEvent',{type,...arc,button:'left',clickCount:1});
  await ready();
  check('137-risk-evidence',await has(list,'疑似拆单')&&await has(list,'10 条记录'));
  await close();await point('#title');
  await act('#theme');await act('#barMode');await act('#collapse');
  await shot('dark','header');
  await change(primary,'04');
  for(const w of [1024,820,430,390,360,320]) {
    await size(w,844);await wait(120);
    check('137-fit-'+w,await js(()=>{
      const chart=document.querySelector('.chart').getBoundingClientRect();
      const svg=document.querySelector('#trend svg').getBoundingClientRect();
      if([...document.querySelectorAll('#trend text')].some(n=>n.getBoundingClientRect().left<svg.left)) return false;
      return document.documentElement.scrollWidth<=innerWidth&&
        [...document.querySelectorAll('.period b,.tick,#trend text')].every(n=>{
          const r=n.getBoundingClientRect();
          return r.width>0&&r.left>=chart.left&&r.right<=chart.right;
        });
    }));
    if(w===390) await shot('mobile-dark','.chart');
  }
  await size(390,844);await act('#theme');await act('#lineMode');
  await shot('mobile','.chart');
  const scroll=await js(()=>scrollY);
  await act('#flowOpen');
  check('135-narrow-money',await has('.flow-summary','402,248.40')&&await js(()=>document.querySelector('#drawer').scrollWidth<=document.querySelector('#drawer').clientWidth));
  await shot('mobile-drawer','.chart');
  await close();
  check('136-page-scroll',scroll>0&&await js(y=>Math.abs(scrollY-y)<=1&&document.activeElement.id==='flowOpen',scroll));
  check('138-unchanged',await has('#metrics','5,590,601.05')&&await has('#riskCount','30'));
};
