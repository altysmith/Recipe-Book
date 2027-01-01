const assert=require('node:assert/strict');
const {spawn}=require('node:child_process');
const fs=require('node:fs'),os=require('node:os'),path=require('node:path');
const {chromium}=require('playwright');
(async()=>{
 const root=path.resolve(__dirname,'..'),data=fs.mkdtempSync(path.join(os.tmpdir(),'recipe-menu-autosave-'));
 const port=18773,base=`http://127.0.0.1:${port}`;
 const server=spawn(process.env.BUNDLED_PYTHON||'python',['server.py','--port',String(port)],{cwd:root,env:{...process.env,RECIPE_DATA_DIR:data},windowsHide:true,stdio:'ignore'});
 let browser;
 try{
  for(let i=0;i<50;i++){try{if((await fetch(base+'/health')).ok)break}catch{}if(i===49)throw Error('Server did not start');await new Promise(r=>setTimeout(r,100))}
  browser=await chromium.launch({headless:true,channel:'msedge'});
  const context=await browser.newContext({viewport:{width:390,height:844},serviceWorkers:'block'});
  const errors=[];context.on('page',page=>page.on('pageerror',e=>errors.push(e.message)));
  const page=await context.newPage();
  await page.goto(base+'/');
  assert.match(await page.locator('#site-version').innerText(),/v35/);
  await page.getByText('Website version history',{exact:true}).click();
  assert.match(await page.locator('.version-history').innerText(),/Weekly menu autosave/);
  assert.equal(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth),true);
  await page.goto(base+'/menu?week=2027-01-02');
  await page.locator('#menu-days textarea').first().fill('Saturday soup');
  await page.locator('#menu-snacks').fill('Apples\nCrackers');
  await page.locator('#menu-lunches').fill('Leftovers');
  await page.locator('#menu-sweet-treats').fill('Brownies');
  await page.getByText('Saved automatically for both of you.').waitFor();
  assert.equal(await page.locator('#menu-form').isVisible(),true,'autosave keeps typing open');
  const saved=await (await fetch(base+'/api/weekly-menu/2027-01-02')).json();
  assert.equal(saved.days[0],'Saturday soup');assert.equal(saved.snacks,'Apples\nCrackers');assert.equal(saved.lunches,'Leftovers');assert.equal(saved.sweet_treats,'Brownies');
  const wife=await browser.newPage();await wife.goto(base+'/menu?week=2027-01-02');
  await wife.locator('#menu-display').waitFor({state:'visible'});
  assert.match(await wife.locator('#menu-display').innerText(),/Saturday soup/);await wife.close();
  // Failed writes survive closing a tab, including when the menu read also fails.
  await context.route('**/api/weekly-menu',route=>route.abort());
  await page.locator('#menu-days textarea').first().fill('Recovered after crash');
  await page.getByText('Could not sync yet.',{exact:false}).waitFor();
  await page.close();
  const recovered=await context.newPage();
  await context.route('**/api/weekly-menu/*',route=>route.abort());
  await recovered.goto(base+'/menu?week=2027-01-02');
  assert.equal(await recovered.locator('#menu-days textarea').first().inputValue(),'Recovered after crash');
  await context.unroute('**/api/weekly-menu/*');
  // Drafts for separate weeks remain independent when saves cannot reach the server.
  await recovered.locator('#menu-next').click();
  await recovered.locator('#menu-days textarea').first().fill('Next week draft');
  await recovered.locator('#menu-prev').click();
  assert.equal(await recovered.locator('#menu-days textarea').first().inputValue(),'Recovered after crash');
  await context.unroute('**/api/weekly-menu');
  await recovered.evaluate(()=>dispatchEvent(new Event('online')));
  await recovered.getByText('Saved automatically for both of you.').waitFor();
  await recovered.locator('#menu-next').click();
  assert.equal(await recovered.locator('#menu-days textarea').first().inputValue(),'Next week draft');
  await recovered.getByText('Saved automatically for both of you.').waitFor();
  assert.equal((await (await fetch(base+'/api/weekly-menu/2027-01-09')).json()).days[0],'Next week draft');
  // An older, slow save must never discard typing made while it is in flight.
  let release,started;const held=new Promise(r=>release=r),requestStarted=new Promise(r=>started=r);let first=true;
  await context.route('**/api/weekly-menu',async route=>{if(first){first=false;started();await held}await route.continue()});
  await recovered.locator('#menu-days textarea').first().fill('Older save');
  await requestStarted;
  await recovered.locator('#menu-days textarea').first().fill('Newest typing');
  release();
  await recovered.getByText('Saved automatically for both of you.').waitFor();
  assert.equal(await recovered.locator('#menu-days textarea').first().inputValue(),'Newest typing');
  assert.equal((await (await fetch(base+'/api/weekly-menu/2027-01-09')).json()).days[0],'Newest typing');
  assert.equal(await recovered.evaluate(()=>localStorage.getItem('weekly-menu-draft-v1:2027-01-09')),null);
  assert.deepEqual(errors,[]);
  console.log('Menu autosave passed: all fields, second device, tab closure, failed reads/writes, reconnect, separate weeks, in-flight edits, and mobile version history.');
 }finally{await browser?.close();server.kill();fs.rmSync(data,{recursive:true,force:true})}
})().catch(e=>{console.error(e);process.exitCode=1});
