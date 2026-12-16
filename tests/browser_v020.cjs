const {chromium}=require('playwright');
const fs=require('node:fs');
const assert=require('node:assert/strict');

(async()=>{
  const browser=await chromium.launch({headless:true,channel:process.env.BROWSER_CHANNEL||'msedge'});
  try{
    const page=await browser.newPage({viewport:{width:1400,height:1000}});
    const version=fs.readFileSync('pyproject.toml','utf8').match(/^version = "([^"]+)"/m)[1];
    const html=file=>fs.readFileSync('app/web/'+file+'.html','utf8').replaceAll('__APP_VERSION__',version);
    const errors=[];let estimate,submit,estimates=0,requests=0,downloads=0;
    let releaseEstimate,releaseJob;
    const estimated=new Promise(done=>releaseEstimate=done);
    const queued=new Promise(done=>releaseJob=done);
    page.setDefaultTimeout(5000);
    page.on('pageerror',error=>errors.push(error.message));
    await page.route('http://preview.local/**',async route=>{
      const path=new URL(route.request().url()).pathname;
      if(path==='/')return route.fulfill({contentType:'text/html',body:html('index')});
      if(path==='/assets/dm-sans.woff2')return route.fulfill({contentType:'font/woff2',body:fs.readFileSync('app/web/dm-sans-latin-wght-normal.woff2')});
      if(path==='/assets/laicha.svg')return route.fulfill({contentType:'image/svg+xml',body:fs.readFileSync('app/web/laicha.svg')});
      if(path==='/assets/date-range-picker.js')return route.fulfill({contentType:'application/javascript',body:fs.readFileSync('app/web/date-range-picker.js','utf8')});
      if(path==='/api/v1/auth/me')return route.fulfill({json:{username:'preview',role:'superadmin',is_superadmin:true}});
      if(path==='/api/v1/query-estimates'){
        estimates++;await estimated;estimate=route.request().postDataJSON();
        return route.fulfill({json:{log_type:estimate.log_type,event_code:estimate.question,event_codes:estimate.question.split(' '),partition_start:estimate.start_date.replaceAll('-',''),partition_end:estimate.end_date.replaceAll('-',''),input_size_bytes:2147483648,complexity:1,udf_count:0,estimated_amount_cny:.6,price_per_gib_cny:.3,estimate_token:'mock',expires_at:new Date(Date.now()+600000).toISOString()}});
      }
      if(path==='/api/v1/query-requests'){requests++;await queued;submit=route.request().postDataJSON();return route.fulfill({json:{id:'v007-job'}});}
      if(path==='/api/v1/jobs/v007-job')return route.fulfill({json:{id:'v007-job',status:'succeeded',log_type:'client',event_code:'160036',event_codes:['160036','90059_0003'],missing_event_codes:[],detail_row_count:2,total_row_count:2,truncated:false,export_limit:200000,aggregation:[{event_date:'20261022',event_code:'160036-0001',pv:1,uv:1},{event_date:'20261022',event_code:'90059-0003',pv:1,uv:1}]}});
      if(path.endsWith('/download'))downloads++;
      if(path.endsWith('/download'))return route.fulfill({headers:{'Content-Disposition':'attachment; filename=mock.xlsx'},body:'mock'});
      return route.fulfill({json:{id:'preview'}});
    });

    await page.goto('http://preview.local/');
    const click=id=>page.locator(id).click();
    assert.equal(await page.locator('#switchView').count(),0);
    await page.locator('#appShell').waitFor({state:'visible'});
    assert.equal(await page.locator('#theme').inputValue(),'月白');
    assert.equal(await page.locator('#font').count(),0);
    assert.equal(await page.evaluate(async()=> (await document.fonts.load('14px "DM Sans"', 'PV 123')).length),1);
    assert.match(await page.locator('#dates').evaluate(el=>getComputedStyle(el).fontFamily),/DM Sans.*Microsoft YaHei/);
    fs.mkdirSync('outputs/v022',{recursive:true});
    assert.ok(await page.locator('#emptyStats').isVisible());
    assert.ok(await page.locator('.analytics-body').isHidden());
    await page.screenshot({path:'outputs/v022/initial.png',fullPage:true});
    await page.fill('#clientEventCode','160036');
    fs.mkdirSync('outputs/v020',{recursive:true});
    await click('#dates');await click('[data-act="3"]');
    await page.screenshot({path:'outputs/v020/date.png'});
    assert.ok(await page.locator('#cal').evaluate(el=>el.scrollWidth<=el.clientWidth));
    await click('[data-act="7"]');
    await click('#sum');
    await page.fill('#rules input','100');
    await click('[data-act="10"]');
    await page.locator('#rules input').last().fill('200');
    await click('.join button:last-child');
    await click('#fields button:nth-child(2)');
    await page.locator('#rules select').selectOption({label:'包含'});
    await page.fill('#rules input','abc');
    assert.ok(await page.locator('#editor').evaluate(el=>el.scrollWidth<=el.clientWidth));
    await page.screenshot({path:'outputs/v020/editor.png'});
    await click('[data-act="13"]');
    await click('#estimateButton');
    releaseEstimate();
    await page.waitForFunction(()=>!document.querySelector('#submitButton').disabled);

    await page.screenshot({path:'outputs/v020/new.png',fullPage:true});
    assert.equal(estimate.filters.value_filters.length,2);
    assert.deepEqual(estimate.filters.value_filters[0].connectors,['or']);
    assert.equal(Date.parse(estimate.end_date)-Date.parse(estimate.start_date),172800000);
    await page.evaluate(()=>{for(let i=0;i<20;i++){
      document.querySelector('#theme').selectedIndex=i%5;
      document.querySelector('#submitButton').click();
    }});
    releaseJob();
    await page.locator('#result a').waitFor();

    await page.waitForEvent('download',{timeout:4000}).catch(()=>{});
    assert.deepEqual(submit,{...estimate,estimate_token:'mock'});
    assert.deepEqual([estimates,requests,downloads],[1,1,1]);
    assert.equal(await page.locator('#pvUvChart .chart-event-label').count(),2);
    for(const width of [1366,1024,820,390]){
      await page.setViewportSize({width,height:820});
      assert.ok(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth),'overflow '+width);
    }
    for (const [trigger,dialog] of [['#sum','#editor'],['#dates','#cal']]){
      await click(trigger);
      assert.ok(await page.locator(dialog).evaluate(el=>el.scrollWidth<=el.clientWidth),'mobile overflow '+dialog);
      await page.keyboard.press('Escape');
    }
    await click('[data-log-type="web"]');
    assert.equal(await page.locator('#chips').isVisible(),false);
    await page.fill('#question','70081134');

    assert.equal(await page.locator('#question').inputValue(),'70081134');

    await click('[data-log-type="client"]');
    assert.equal(await page.locator('#chips button').count(),2);
    await click('#resetView');
    assert.equal(await page.locator('#clientEventCode').inputValue(),'');
    let approvals=0;
    await page.route('**/api/v1/mcp/plans/**', route=>{
      if(route.request().method()==='POST'){
        approvals++;
        return route.fulfill({json:{approved:true}});
      }
      return route.fulfill({json:{estimated_cny:'15.0000',approval_required:true,expires_at:Date.now()/1000+600,
        normalized_query:{events:['160036'],start:'20261210',end:'20261210',versions:['16.7.1'],
          version_mode:'greater_equal',result_mode:'details',cap:200000,fields:['sys','ver']}}});
    });
    await page.setViewportSize({width:1400,height:1000});
    let sessionReady=false;
    await page.route('**/api/v1/auth/me',route=>sessionReady
      ?route.fulfill({json:{username:'preview',role:'member'}})
      :route.fulfill({status:401,json:{detail:'请先登录。'}}));
    await page.route('**/api/v1/auth/login',route=>route.fulfill({json:{username:'preview',role:'member'}}));
    await page.goto('http://preview.local/?mcp=example');
    await page.fill('#loginUsername','preview');
    await page.fill('#loginPassword','isolated-test');
    await click('#loginButton');
    await page.getByText(/登录凭证未生效/).waitFor();
    assert.equal(await page.isVisible('#mcpApprove'),false);
    sessionReady=true;
    await page.fill('#loginPassword','isolated-test');
    await click('#loginButton');
    await page.waitForSelector('#mcpApprove');
    assert.match(await page.innerText('#mcpScope'),/15\.0000/);
    await page.screenshot({path:'outputs/v022/mcp.png'});
    await click('#mcpApprove');
    await page.waitForSelector('#mcpApprove',{state:'hidden'});
    assert.deepEqual([approvals,estimates,requests],[1,1,1]);
    await page.route('http://preview.local/admin/usage?v='+version,route=>route.fulfill({contentType:'text/html',body:html('usage')}));
    let admin=true;
    await page.route('**/api/v1/admin/usage?*',route=>{
      const day=new URL(route.request().url()).searchParams.get('end_date');
      return route.fulfill({json:{can_manage:admin,viewer:'preview',mcp_limit:100,daily_user_limit_cny:50,
        generated_at:new Date().toISOString(),recent_visits:[],
        users:[{username:'demo',query_count:3,mcp_count:1,consumed_amount_cny:2,mcp_amount_cny:1,
          active_days:1,page_views:1,export_count:2,cost_estimate_count:4}],
        daily:[{username:'demo',day,queries:3,amount:3,visits:1,estimates:4,exports:2}],
        recent_queries:[{username:'demo',source:'web',event_codes:['160036'],status:'succeeded',job_id:'x'}]}});
    });
    await page.route('**/api/v1/admin/queries/x/sql',route=>route.fulfill({json:{aggregation_sql:'SELECT 1'}}));
    await click('a[href="/admin/usage?v='+version+'"]');
    await page.waitForURL('http://preview.local/admin/usage?v='+version);
    await page.waitForSelector('.cell');
    assert.equal(await page.locator('.cell').count(),30);
    await click('#heatMetric button:last-child');
    assert.match(await page.innerText('.total:not(.date)'),/3\.00/);
    await click('#edit');
    assert.equal(await page.inputValue('#mcpLimit'),'100');
    await click('#view button:nth-child(2)');
    await click('summary');
    await page.waitForSelector('pre');
    assert.equal(await page.innerText('pre'),'SELECT 1');
    assert.equal(await page.innerText('#error'),'');
    admin=false;
    await page.reload();
    await page.waitForSelector('.cell');
    assert.ok(await page.locator('#edit').isHidden());
    assert.ok(await page.locator('#visits').isHidden());
    await page.setViewportSize({width:390,height:840});
    assert.ok(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth));
    await click('a[href="/?v='+version+'"]');
    await page.waitForURL('http://preview.local/?v='+version);
    await page.waitForSelector('#clientEventCode');
    assert.deepEqual([estimates,requests,downloads],[1,1,1]);
    assert.deepEqual(errors,[]);
    await page.route('**/oauth/policy',route=>route.fulfill({json:{enabled:true,policy:'aggregate'}}));
    // Simulate the external OAuth redirect, not a same-page fragment change.
    await page.goto('about:blank');
    // Simulate the external OAuth redirect, not a same-page fragment change.
    await page.goto('about:blank');
    await page.goto('http://preview.local/#chatgpt=scope=laicha.query');
    await page.waitForSelector('#chatgptAllow');
    assert.match(await page.innerText('#chatgptScope'),/preview.*PV/);
    assert.ok(await page.locator('#estimateButton').isHidden());
    await page.screenshot({path:'outputs/v022/chatgpt.png'});
    console.log('PASS v'+version+': OAuth consent, modern navigation, heatmap, SQL, one estimate, one submit, one download');
  }finally{await browser.close();}
})().catch(error=>{console.error(error);process.exitCode=1;});
