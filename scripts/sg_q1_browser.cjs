// Disposable synthetic data and a fresh local browser profile, as in sg_l_browser.
module.exports=async function({base,js,click,rpc,until,check,size,shot,step}) {
  const ready=()=>until(()=>document.querySelector('#stage')?.getAttribute('aria-busy')==='false');
  const act=async sel=>{step(sel);await click(sel);await ready();};
  const key=async(key,code,modifiers=0)=>{
    for(const type of ['keyDown','keyUp'])
      await rpc('Input.dispatchKeyEvent',{type,key,windowsVirtualKeyCode:code,modifiers,
        text:key==='Enter'&&type==='keyDown'?'\r':''});
  };
  const jump=()=>key('k',75,2);
  const insert=text=>rpc('Input.insertText',{text});
  const selected=()=>js(()=>document.querySelector('nav [aria-current=true]').dataset.view);
  await rpc('Page.navigate',{url:base+'/interview'});
  await ready();
  check('127-start',await selected()==='home'&&await js(()=>document.querySelector('#metrics').innerText.includes('5,590,601.05')));
  check('127-icons',await js(()=>[...document.querySelectorAll('i[data-icon]')].every(i=>i.querySelector('path')?.hasAttribute('d'))));
  check('127-external',await js(()=>[...document.querySelectorAll('nav a')].every(a=>a.target==='_blank'&&a.rel==='noopener')));
  await shot('home','header');
  await size(1366,768);
  await shot('projector','header');
  await act('#collapse');
  check('128-collapse',await js(()=>document.querySelector('aside').offsetWidth<100&&document.querySelector('#collapse').getAttribute('aria-expanded')==='false'));
  check('128-labels',await js(()=>[...document.querySelectorAll('nav button, nav a')].every(n=>n.title&&n.offsetWidth&&n.offsetHeight)));
  await act('#theme');
  const dark=()=>js(()=>getComputedStyle(document.documentElement).colorScheme==='dark');
  check('130-dark',await dark());
  await shot('dark','header');
  await jump();
  check('129-focus',await js(()=>document.activeElement.id==='jumpInput'&&document.querySelectorAll('#jumpList button').length===11));
  await key('ArrowDown',40);
  check('129-first',await js(()=>document.activeElement.textContent.includes('经营驾驶舱')));
  await key('ArrowUp',38);
  await insert('复核');
  check('129-filter',await js(()=>document.querySelectorAll('#jumpList button').length===2));
  await shot('jump','header');
  await key('ArrowDown',40);await key('ArrowDown',40);await key('Enter',13);await ready();
  check('129-keyboard-route',await selected()==='workflow');
  await act('#collapse');
  check('128-expand',await js(()=>document.querySelector('aside').offsetWidth>=180));
  await js(()=>document.querySelector('#jump').focus());
  await act('#jump');await insert('<svg onload=x>');
  check('129-empty',await js(()=>!document.querySelector('#jumpList button,#jumpList svg')&&document.querySelector('#jumpList').innerText.includes('没有匹配')));
  await key('Enter',13);
  check('129-no-submit',await js(()=>document.querySelector('#jumpDialog').open));
  await key('Escape',27);
  check('129-escape',await js(()=>!document.querySelector('#jumpDialog').open&&document.activeElement.id==='jump'));
  await jump();await insert('拆单');await key('Enter',13);await ready();
  check('129-quick-preview',await selected()==='lab');
  await js(()=>{const input=document.querySelector('#form [name=third]');input.value='10000.01';input.dispatchEvent(new Event('input',{bubbles:true}));});
  await act('#preview');
  const before=await js(()=>document.querySelector('#decision').innerText);
  await act('#theme');await act('#collapse');await act('#jump');await act('#jumpClose');
  check('130-preserve-preview',before.includes('48,000.01')&&await js(t=>document.querySelector('#decision').innerText===t&&document.querySelector('#form [name=third]').value==='10000.01',before));
  await jump();await insert('拆单');await key('Enter',13);await ready();
  check('129-current-keeps-form',await js(t=>document.querySelector('#decision').innerText===t&&document.querySelector('#form [name=third]').value==='10000.01',before));
  check('130-light',!await dark());
  await act('#theme');await act('#collapse');await act('#jump');await insert('收支');await key('Enter',13);await ready();
  check('129-drawer',await js(()=>document.querySelector('#drawer').open&&document.querySelector('#dtitle').textContent.includes('资金流水')));
  await jump();
  check('129-no-stacked-dialogs',await js(()=>!document.querySelector('#jumpDialog').open&&document.querySelector('#drawer').open));
  await act('#close');
  const views=['home','assistant','lab','workflow','inspection','review','delivery','center'];
  for(const width of [1280,1024,390,320]) {
    await size(width,width===1280?940:844);
    for(const view of views) {
      await act('nav [data-view='+view+']');
      check('131-'+width+'-'+view,await selected()===view&&await dark()&&await js(v=>{
        const active=document.querySelector('nav [aria-current=true]').getBoundingClientRect();
        return document.documentElement.scrollWidth<=innerWidth&&document.getElementById(v).offsetWidth>0
          &&!document.querySelector('#notice.error')&&active.left>=0&&active.right<=innerWidth;
      },view));
      if(width===1280&&['assistant','workflow','delivery','review'].includes(view)) await shot(view,'header');
      if(width===390&&view==='home') await shot('mobile-dark','aside');
    }
  }
  await size(390,844);
  await act('#menu');
  check('128-all',await js(()=>document.querySelector('#menu').getAttribute('aria-expanded')==='true'&&document.querySelector('nav').scrollWidth<=document.querySelector('nav').clientWidth));
  await act('#theme');
  await shot('all','aside');
  await act('nav [data-view=home]');
  check('128-return',await selected()==='home'&&await js(()=>document.querySelector('#menu').getAttribute('aria-expanded')==='false'));
  await shot('mobile','aside');
  await act('#jump');await insert('PDF');
  check('129-contract-link',await js(()=>document.querySelector('#jumpList').innerText.includes('合同审查')&&document.querySelector('#jumpList').innerText.includes('新窗口')));
  await act('#jumpClose');
  await act('#theme');
  await rpc('Emulation.setEmulatedMedia',{media:'print'});
  check('130-print',!await dark());
  await rpc('Emulation.setEmulatedMedia',{media:'screen'});
  check('130-back',await dark());
  await rpc('Page.reload');await until(()=>document.readyState==='complete'&&!document.documentElement.classList.contains('dark'));await ready();
  check('130-no-persistence',!await dark()&&await selected()==='home');
};
