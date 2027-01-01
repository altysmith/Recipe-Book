const assert=require('node:assert/strict');
const {spawn}=require('node:child_process');
const fs=require('node:fs'),os=require('node:os'),path=require('node:path');
const {chromium}=require('playwright');
(async()=>{
 const root=path.resolve(__dirname,'..'),data=fs.mkdtempSync(path.join(os.tmpdir(),'recipe-sunday-menu-'));
 const base='http://127.0.0.1:18774';
 const server=spawn(process.env.BUNDLED_PYTHON||'python',['server.py','--port','18774'],{cwd:root,env:{...process.env,RECIPE_DATA_DIR:data},windowsHide:true,stdio:'ignore'});
 let browser;
 try{
  for(let i=0;i<50;i++){try{if((await fetch(base+'/health')).ok)break}catch{}if(i===49)throw Error('Server did not start');await new Promise(r=>setTimeout(r,100))}
  const get=async week=>(await fetch(base+'/api/weekly-menu/'+week)).json();
  for(const key of ['2026-12-26','2027-01-02','2027-01-09']){
   const week=new Date(key+'T12:00:00');
   const days=Array.from({length:7},(_,i)=>{const day=new Date(week);day.setDate(day.getDate()+i);return 'Saved '+day.toISOString().slice(0,10)});
   const response=await fetch(base+'/api/weekly-menu',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({week_start:key,days,snacks:key+' snacks',lunches:key+' lunches',sweet_treats:key+' treats'})});assert.equal(response.ok,true);
  }
  browser=await chromium.launch({headless:true,channel:'msedge'});
  const context=await browser.newContext({viewport:{width:390,height:844},serviceWorkers:'block'});
  await context.addInitScript(()=>{
   const OriginalDate=Date;
   window.Date=class extends OriginalDate{constructor(...args){super(...(args.length?args:['2027-01-01T12:00:00']))}static now(){return new OriginalDate('2027-01-01T12:00:00').getTime()}};
  });
  const page=await context.newPage(),errors=[];page.on('pageerror',e=>errors.push(e.message));
  await page.goto(base+'/');await page.locator('#menu-link').click();
  await page.locator('#menu-display').waitFor({state:'visible'});
  assert.equal(await page.evaluate(()=>menuKey(menuWeek)),'2026-12-27');
  assert.deepEqual(await page.locator('.menu-display-day h3').allTextContents(),['Sunday','Monday','Tuesday','Wednesday','Thursday','Friday','Saturday']);
  assert.match(await page.locator('.menu-display-day').last().innerText(),/Saved 2027-01-02/);
  await page.locator('#menu-next').click();await page.locator('#menu-display').waitFor({state:'visible'});
  assert.equal(await page.evaluate(()=>menuKey(menuWeek)),'2027-01-03');
  assert.match(await page.locator('.menu-display-day').first().innerText(),/Saved 2027-01-03/);
  // Updating a menu opened from Home must keep its selected week.
  await page.locator('#site-update').click();await page.waitForURL('**/menu?week=2027-01-03');
  await page.locator('#menu-display').waitFor({state:'visible'});
  assert.equal(await page.evaluate(()=>menuKey(menuWeek)),'2027-01-03');
  await page.goto(base+'/menu?week=2027-01-02');await page.locator('#menu-display').waitFor({state:'visible'});
  assert.equal(await page.evaluate(()=>menuKey(menuWeek)),'2026-12-27','old Saturday links open the week containing that date');
  assert.match(page.url(),/week=2026-12-27$/);
  assert.equal(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth),true);
  await context.close();
  const recovery=await browser.newContext({viewport:{width:390,height:844},serviceWorkers:'block'});
  await recovery.addInitScript(()=>{
   if(localStorage.getItem('legacy-draft-seeded'))return;
   localStorage.setItem('legacy-draft-seeded','yes');
   localStorage.setItem('weekly-menu-draft-v1:2027-01-02',JSON.stringify({week_start:'2027-01-02',days:['Draft Jan 2','Draft Jan 3','Draft Jan 4','Draft Jan 5','Draft Jan 6','Draft Jan 7','Draft Jan 8'],snacks:'Draft snacks',lunches:'Draft lunches',sweet_treats:'Draft treats'}));
  });
  await recovery.route('**/api/weekly-menu',route=>route.abort());
  const restored=await recovery.newPage();restored.on('pageerror',e=>errors.push(e.message));
  await restored.goto(base+'/menu?week=2027-01-03');
  await restored.locator('#menu-days textarea').first().waitFor();
  assert.equal(await restored.locator('#menu-days textarea').first().inputValue(),'Draft Jan 3');
  assert.equal(await restored.locator('#menu-snacks').inputValue(),'Draft snacks');
  assert.equal(await restored.evaluate(()=>localStorage.getItem('weekly-menu-draft-v1:2027-01-02')),null);
  assert.ok(await restored.evaluate(()=>localStorage.getItem('weekly-menu-draft-v2:2026-12-27')));
  await restored.locator('#menu-prev').click();
  assert.equal(await restored.locator('#menu-days textarea').last().inputValue(),'Draft Jan 2');
  await restored.locator('#menu-snacks').fill('Edited recovered snacks');
  await recovery.unroute('**/api/weekly-menu');
  await restored.evaluate(()=>dispatchEvent(new Event('online')));
  await restored.getByText('Saved automatically for both of you.').waitFor();
  const current=await get('2026-12-27');
  assert.equal(current.days[0],'Saved 2026-12-27');assert.equal(current.days[6],'Draft Jan 2');
  assert.equal(current.snacks,'Edited recovered snacks');assert.equal(current.lunches,'2026-12-26 lunches');
  assert.equal(await restored.locator('#menu-days textarea').first().inputValue(),'Saved 2026-12-27');
  await restored.locator('#menu-next').click();await restored.getByText('Saved automatically for both of you.').waitFor();
  const next=await get('2027-01-03');
  assert.equal(next.days[0],'Draft Jan 3');assert.equal(next.days[5],'Draft Jan 8');assert.equal(next.days[6],'Saved 2027-01-09');
  assert.equal(next.lunches,'Draft lunches');
  assert.deepEqual(errors,[]);
  console.log('Sunday menus passed: Jan 2/current week, Jan 3/next week, day labels, old links, update links, and v35 draft recovery without losing saved days or extras.');
 }finally{await browser?.close();server.kill();fs.rmSync(data,{recursive:true,force:true})}
})().catch(e=>{console.error(e);process.exitCode=1});
