import { render, screen, fireEvent, waitFor, cleanup } from '@testing-library/react';
import { test, expect, vi, beforeEach } from 'vitest';
import '../folders.jsx';
const { FolderPanel } = globalThis;
import fs from 'node:fs';
let calls, folders, cases, runBusy;
beforeEach(() => {
  calls = []; runBusy = false;
  folders = [{ id:'f1', name:'Mixed', parent_id:null, test_count:1 }, { id:'f2', name:'Nested', parent_id:'f1' },
             { id:'f3', name:'Archive', parent_id:null, test_count:0 }];
  cases = [{ id:'c1', title:'Case one', app_id:'a1', application_name:'Application A', folder_id:'f1',
             steps:[{description:'Check the first system'}] }];
  vi.spyOn(window, 'confirm').mockReturnValue(true);
});
function response(status, value) { return Promise.resolve({ ok:status===200, status, json:()=>Promise.resolve(value) }); }
function request(url, opts={}) {
  const method=opts.method || 'GET', value=opts.body ? JSON.parse(opts.body) : null;
  calls.push({url,method,value});
  if (url==='/folders' && method==='GET') return response(200,{folders:[...folders]});
  if (url==='/folders' && method==='POST') {
    folders.push({id:'new',...value}); return response(200,folders[folders.length-1]);
  }
  if (method==='PUT' && url.startsWith('/test-cases/')) {
    cases[0]={...cases[0],folder_id:value.folder_id}; return response(200,cases[0]);
  }
  if (method==='PUT' && url.startsWith('/folders/')) {
    folders=folders.map(f=>f.id===url.split('/')[2]?{...f,...value}:f);
    return response(200,folders.find(f=>f.id===url.split('/')[2]));
  }
  if (method==='DELETE') { folders=folders.filter(f=>f.id!==url.split('/')[2]); return response(200,{deleted:true}); }
  if (url.endsWith('/cases')) {
    const fid=url.split('/')[2]; return response(200,{test_cases:cases.filter(c=>c.folder_id===fid)});
  }
  if (url==='/sessions') return response(200,{sessions:[{session_id:'browser-one'}]});
  if (url.endsWith('/run') && runBusy) { runBusy=false; return response(409,{detail:'in use'}); }
  if (url.endsWith('/run')) return response(200,{id:'job',status:'pending',cases:[],summary:{}});
  if (url==='/folder-runs/job') return response(200,{id:'job',status:'completed',cases:[
    {id:'c1',title:'Case one',application_name:'Application A',version:2,status:'failed',run_id:'run-one',reason:'Assertion failed'},
    {id:'c2',title:'Case two',application_name:'Application B',version:1,status:'not_run',run_id:null,reason:'Demo allowance reached'},
  ],summary:{failed:1,not_run:1}});
  return response(200,{});
}
async function openMixed(props={}) {
  render(<FolderPanel request={vi.fn(request)} report={vi.fn()} demo={false} onOpenCase={vi.fn()} onSystems={vi.fn()} {...props}/>);
  await screen.findByRole('button',{name:/^Mixed/});
  if(!props.demo) fireEvent.click(screen.getByRole('button',{name:/^Mixed/}));
  await screen.findByText('Case one');
  fireEvent.click(screen.getByLabelText('Expand Case one'));
}

test('creates a nested folder and renames/removes without deleting cases',async()=>{
  await openMixed();
  fireEvent.click(screen.getByText('New subsuite'));
  fireEvent.change(screen.getByLabelText('Suite name'),{target:{value:'New child'}});
  fireEvent.click(screen.getByText('Create suite'));
  await screen.findByRole('button',{name:/^New child/});
  expect(calls.find(c=>c.method==='POST').value).toEqual({name:'New child',parent_id:'f1'});
  fireEvent.click(screen.getByText('Rename suite'));
  fireEvent.change(screen.getByLabelText('Suite name'),{target:{value:'Renamed'}});
  fireEvent.click(screen.getByText('Save name'));
  await screen.findByRole('button',{name:/^Renamed/});
  fireEvent.click(screen.getByText('Remove suite'));
  await waitFor(()=>expect(calls.some(c=>c.url==='/folders/f1'&&c.method==='DELETE')).toBe(true));
  expect(calls.some(c=>c.method==='DELETE'&&c.url.startsWith('/test-cases/'))).toBe(false);
});

test('moves only the folder, preserving the case application',async()=>{
  await openMixed();
  fireEvent.change(screen.getByLabelText('Move Case one to suite'),{target:{value:'f3'}});
  await waitFor(()=>expect(screen.queryByText('Case one')).toBeNull());
  expect(calls.find(c=>c.url==='/test-cases/c1/folder').value).toEqual({folder_id:'f3'});
  expect(cases[0].app_id).toBe('a1');
});

test('recursive run renders failures and not-run cases separately with per-case reports',async()=>{
  await openMixed();
  fireEvent.click(screen.getByLabelText('Run all tests in Mixed'));
  await screen.findByText('Suite execution completed');
  expect(screen.getAllByText('Failed').length).toBeGreaterThan(0);
  expect(screen.getAllByText('Not run').length).toBeGreaterThan(0);
  expect(screen.getByText('Demo allowance reached')).toBeDefined();
  expect(screen.getAllByText('Download evidence report')).toHaveLength(1);
  expect(screen.getByText('Evidence report')).toBeDefined();
  expect(screen.getAllByText('Report')).toHaveLength(1);
  expect(screen.queryByText('Passed')).toBeNull();
  expect(calls.find(c=>c.url==='/folders/f1/run').value).toEqual({headless:true,session_id:''});
});

test('demo shows cases and running but no mutation or own-browser controls',async()=>{
  await openMixed({demo:true});
  for(const text of ['New suite','Rename suite','Remove suite','Use my own browser (extension)'])
    expect(screen.queryByText(text)).toBeNull();
  expect(screen.queryByLabelText('Move Case one to suite')).toBeNull();
  expect(screen.getByLabelText('Run all tests in Mixed')).toBeDefined();
});

test('own-browser folder run carries the selected session',async()=>{
  await openMixed();
  fireEvent.click(screen.getByRole('checkbox'));
  await screen.findByRole('option',{name:'browser-one'});
  fireEvent.click(screen.getByLabelText('Run all tests in Mixed'));
  await waitFor(()=>expect(calls.some(c=>c.url.endsWith('/run'))).toBe(true));
  expect(calls.find(c=>c.url.endsWith('/run')).value).toEqual({headless:false,session_id:'browser-one'});
});

test('folders open in place, several at once, with subfolders under their parent and no folder-only view',async()=>{
  await openMixed();
  expect(screen.queryByText('Open →')).toBeNull();
  expect(screen.queryByText('All folders')).toBeNull();
  fireEvent.click(screen.getByRole('button',{name:/^Archive/}));
  fireEvent.click(screen.getByRole('button',{name:/^Nested/}));
  await waitFor(()=>expect(screen.getAllByRole('button',{expanded:true})).toHaveLength(4));
  expect(screen.getByText('Case one')).toBeDefined();
  fireEvent.click(screen.getByRole('button',{name:/^Archive/}));
  await waitFor(()=>expect(screen.getAllByRole('button',{expanded:true})).toHaveLength(3));
  expect(screen.getByText('Check the first system')).toBeDefined();
});

test('numbered steps carry the class whose rule insets them inside the card',async()=>{
  await openMixed();
  expect(screen.getByText('Check the first system').closest('ol').className).toBe('flat-steps');
  expect(screen.getByText('Steps \u00B7 1')).toBeDefined();
  const css=fs.readFileSync('index.html','utf8');
  expect(css).toMatch(/\.flat-steps \{[^}]*list-style:none/);
  expect(css).toMatch(/\.case-steps \{[^}]*padding-left:28px/);
});

test('a busy browser is a notice with a manual try again, never an alert or an automatic retry',async()=>{
  runBusy=true;
  await openMixed();
  fireEvent.click(screen.getByLabelText('Run all tests in Mixed'));
  const notice=await screen.findByRole('status');
  expect(notice.textContent).toContain('did not start');
  expect(screen.queryByRole('alert')).toBeNull();
  await new Promise(r=>setTimeout(r,30));
  expect(calls.filter(c=>c.url.endsWith('/run'))).toHaveLength(1);
  fireEvent.click(screen.getByText('Try again'));
  await screen.findByText('Suite execution completed');
  expect(calls.filter(c=>c.url.endsWith('/run'))).toHaveLength(2);
  expect(screen.queryByRole('status')).toBeNull();
});

test('an older, slower load never puts a moved case back in its folder',async()=>{
  let hold=false, release;
  const slow=(url,opts)=>{
    if(hold&&url==='/folders/f1/cases'){
      hold=false;
      const stale=cases.filter(c=>c.folder_id==='f1');
      return new Promise(done=>{release=()=>done({ok:true,status:200,json:()=>Promise.resolve({test_cases:stale})});});
    }
    return request(url,opts);
  };
  await openMixed({request:vi.fn(slow)});
  fireEvent.click(screen.getByRole('button',{name:/^Mixed/}));
  await waitFor(()=>expect(screen.queryByText('Case one')).toBeNull());
  hold=true;
  fireEvent.click(screen.getByRole('button',{name:/^Mixed/}));
  await screen.findByText('Case one');
  fireEvent.change(screen.getByLabelText('Move Case one to suite'),{target:{value:'f3'}});
  await waitFor(()=>expect(screen.queryByText('Case one')).toBeNull());
  release();
  await new Promise(r=>setTimeout(r,30));
  expect(screen.queryByText('Case one')).toBeNull();
});

test('Run all tests is on the suite line even when collapsed, with its count, and is separate from expanding',async()=>{
  render(<FolderPanel request={vi.fn(request)} report={vi.fn()} demo={false} onOpenCase={vi.fn()} onSystems={vi.fn()}/>);
  const run=await screen.findByLabelText('Run all tests in Mixed');
  expect(screen.getByRole('heading',{name:'Test suites'})).toBeDefined();
  expect(screen.getByRole('button',{name:/^Mixed/}).getAttribute('aria-expanded')).toBe('false');
  fireEvent.click(run);
  await waitFor(()=>expect(calls.some(c=>c.url==='/folders/f1/run')).toBe(true));
  expect(screen.getByRole('button',{name:/^Mixed/}).getAttribute('aria-expanded')).toBe('false');
});

test('Open test case opens that exact case with its suite path',async()=>{
  const onOpenCase=vi.fn();
  await openMixed({onOpenCase});
  fireEvent.click(screen.getByText('Open test case'));
  expect(onOpenCase.mock.calls[0][0].id).toBe('c1');
  expect(onOpenCase.mock.calls[0][1]).toEqual(['Mixed']);
});

test('the demo starts with its suites open and its cases closed, without Systems',async()=>{
  render(<FolderPanel request={vi.fn(request)} report={vi.fn()} demo={true} onOpenCase={vi.fn()} onSystems={vi.fn()}/>);
  await screen.findByText('Case one');
  expect(screen.getByRole('button',{name:/^Mixed/}).getAttribute('aria-expanded')).toBe('true');
  expect(screen.getByLabelText('Expand Case one').getAttribute('aria-expanded')).toBe('false');
  expect(screen.queryByText('Systems')).toBeNull();
});

test('a new test case is created in the suite for the chosen system and opens',async()=>{
  const onOpenCase=vi.fn();
  const req=(url,opts={})=>{
    if(url==='/applications') return response(200,{applications:[{id:'a1',name:'System A'}]});
    if(url==='/folders/f1/cases'&&opts.method==='POST'){calls.push({url,method:'POST',value:JSON.parse(opts.body)});return response(200,{id:'new-case',title:'Fresh',folder_id:'f1'});}
    return request(url,opts);
  };
  await openMixed({request:vi.fn(req),onOpenCase});
  fireEvent.click(screen.getByText('New test case'));
  fireEvent.change(await screen.findByLabelText('Test case title'),{target:{value:'Fresh'}});
  await screen.findByRole('option',{name:'System A'});
  fireEvent.click(screen.getByText('Create test case'));
  await waitFor(()=>expect(onOpenCase).toHaveBeenCalled());
  expect(calls.find(c=>c.url==='/folders/f1/cases'&&c.method==='POST').value).toEqual({title:'Fresh',app_id:'a1'});
  expect(onOpenCase.mock.calls[0][1]).toEqual(['Mixed']);
});

function casePage(props={},over={}){
  const tc={id:'c1',title:'Case one',app_id:'a1',application_name:'System A',version:3,steps:[{description:'Check the first system'}],...over};
  const seen=[];
  const req=(url,opts={})=>{
    seen.push({url,method:opts.method||'GET',body:opts.body?JSON.parse(opts.body):null});
    if(url==='/test-cases/c1'&&opts.method==='PUT'){Object.assign(tc,JSON.parse(opts.body),{version:tc.version+1});return response(200,{...tc});}
    if(url==='/test-cases/c1') return response(200,{...tc});
    if(url==='/test-cases/c1/prepare') return response(200,{title:tc.title,steps:[{intent:'x'}],version:tc.version});
    if(url==='/test-cases/compile-text') return response(200,{title:tc.title,steps:[{intent:'demo'}]});
    return response(200,{});
  };
  const onRun=vi.fn(), onSaved=vi.fn();
  render(<globalThis.TestCasePage caseId="c1" request={req} demo={false} sessionCount={0} onRun={onRun} onSaved={onSaved} {...props}/>);
  return {seen,onRun,onSaved};
}

test('the test case page names the case, its system and revision, and has no Documents',async()=>{
  casePage();
  await screen.findByRole('heading',{name:'Case one'});
  expect(screen.getByText(/System A/).textContent).toContain('Revision 3');
  expect(screen.queryByText(/Documents/)).toBeNull();
});

test('saving writes only this case, and an unsaved edit cannot be run',async()=>{
  const {seen,onSaved}=casePage();
  const steps=await screen.findByLabelText('Test steps');
  fireEvent.change(steps,{target:{value:'First\nSecond'}});
  expect(screen.getByText('Run test').disabled).toBe(true);
  fireEvent.click(screen.getByText('Save'));
  await waitFor(()=>expect(onSaved).toHaveBeenCalled());
  const put=seen.find(c=>c.method==='PUT');
  expect(put.url).toBe('/test-cases/c1');
  expect(put.body.steps).toEqual([{step_number:1,description:'First'},{step_number:2,description:'Second'}]);
  await waitFor(()=>expect(screen.getByText('Run test').disabled).toBe(false));
  expect(screen.getByText(/System A/).textContent).toContain('Revision 4');
});

test('running links the run to this case and revision',async()=>{
  const {seen,onRun}=casePage();
  await screen.findByRole('heading',{name:'Case one'});
  fireEvent.click(screen.getByText('Run test'));
  await waitFor(()=>expect(onRun).toHaveBeenCalled());
  expect(seen.some(c=>c.url==='/test-cases/c1/prepare')).toBe(true);
  const a=onRun.mock.calls[0];
  expect(a[4]).toBe(true);
  expect(a[5]).toEqual(expect.objectContaining({app_id:'a1',test_case_id:'c1',label:'System: System A, revision 3'}));
  expect(a[5].attempt).toBeGreaterThan(0);
});

test('a title-only save sends no steps, and an edit keeps the whole saved step of each unchanged line',async()=>{
  const rich={step_number:7,description:'Keep this',expected_result:'It shows',test_data:'x',user_text:'Keep this'};
  const first=casePage({}, {steps:[rich,{step_number:8,description:'Old line',expected_result:'Stale'}]});
  fireEvent.change(await screen.findByLabelText('Test case title'),{target:{value:'Renamed'}});
  fireEvent.click(screen.getByText('Save'));
  await waitFor(()=>expect(first.onSaved).toHaveBeenCalledTimes(1));
  expect(first.seen.find(c=>c.method==='PUT').body).toEqual({title:'Renamed'});
  await waitFor(()=>expect(screen.getByLabelText('Test case title').value).toBe('Renamed'));
  fireEvent.change(screen.getByLabelText('Test steps'),{target:{value:'New line\nKeep this'}});
  fireEvent.click(screen.getByText('Save'));
  await waitFor(()=>expect(first.onSaved).toHaveBeenCalledTimes(2));
  expect(first.seen.filter(c=>c.method==='PUT')[1].body.steps).toEqual([{step_number:1,description:'New line'},{...rich,step_number:2}]);
});

test('an unchanged repeated step keeps its own criterion, and an edit that cannot be told apart is refused',async()=>{
  const one={step_number:1,description:'Click Next',expected_result:'Page two'}, two={step_number:2,description:'Click Next',expected_result:'Page three'};
  const {seen,onSaved}=casePage({}, {steps:[one,two]});
  fireEvent.change(await screen.findByLabelText('Test steps'),{target:{value:'Open navigation\nClick Next'}});
  fireEvent.click(screen.getByText('Save'));
  await waitFor(()=>expect(onSaved).toHaveBeenCalled());
  expect(seen.find(c=>c.method==='PUT').body.steps).toEqual([{step_number:1,description:'Open navigation'},two]);
});

test('removing one of two identical steps is refused instead of guessed',async()=>{
  const {seen}=casePage({}, {steps:[{step_number:1,description:'Click Next',expected_result:'A'},{step_number:2,description:'Click Next',expected_result:'B'}]});
  fireEvent.change(await screen.findByLabelText('Test steps'),{target:{value:'Click Next'}});
  fireEvent.click(screen.getByText('Save'));
  expect((await screen.findByRole('alert')).textContent).toContain('ambiguous');
  expect(seen.some(c=>c.method==='PUT')).toBe(false);
});

test('adding a step identical to steps with different data is refused, and to plain steps is allowed',async()=>{
  const rich=casePage({}, {steps:[{step_number:1,description:'Click Next',expected_result:'A'},{step_number:2,description:'Click Next',expected_result:'B'}]});
  fireEvent.change(await screen.findByLabelText('Test steps'),{target:{value:'Click Next\nClick Next\nClick Next'}});
  fireEvent.click(screen.getByText('Save'));
  expect((await screen.findByRole('alert')).textContent).toContain('ambiguous');
  expect(rich.seen.some(c=>c.method==='PUT')).toBe(false);
  cleanup();
  const plain=casePage({}, {steps:[{step_number:1,description:'Click Next'},{step_number:2,description:'Click Next'}]});
  fireEvent.change(await screen.findByLabelText('Test steps'),{target:{value:'Click Next\nClick Next\nClick Next'}});
  fireEvent.click(screen.getByText('Save'));
  await waitFor(()=>expect(plain.onSaved).toHaveBeenCalled());
  expect(plain.seen.find(c=>c.method==='PUT').body.steps).toHaveLength(3);
});

test('unchanged repeated steps keep their shared data when the steps around them change',async()=>{
  const next={description:'Click Next',expected_result:'Next section'};
  const {seen,onSaved}=casePage({}, {steps:[{description:'Open old'},next,next,{description:'Close old'}]});
  fireEvent.change(await screen.findByLabelText('Test steps'),{target:{value:'Open new\nClick Next\nClick Next\nClose new'}});
  fireEvent.click(screen.getByText('Save'));
  await waitFor(()=>expect(onSaved).toHaveBeenCalled());
  expect(seen.find(c=>c.method==='PUT').body.steps.map(s=>s.expected_result)).toEqual([undefined,'Next section','Next section',undefined]);
});

test('a revision that changed since opening is reloaded, never run under the old label',async()=>{
  let version=3;
  const steps=[{description:'Old saved'}];
  const seen=[];
  const req=(url,opts={})=>{
    seen.push(url);
    if(url==='/test-cases/c1/prepare'){version=4;steps[0]={description:'New saved'};return response(200,{title:'Case one',steps:[{intent:'new'}],version:4});}
    return response(200,{id:'c1',title:'Case one',app_id:'a1',application_name:'System A',version,steps:[...steps]});
  };
  const onRun=vi.fn();
  render(<globalThis.TestCasePage caseId="c1" request={req} demo={false} sessionCount={0} onRun={onRun} onSaved={vi.fn()}/>);
  await screen.findByRole('heading',{name:'Case one'});
  fireEvent.click(screen.getByText('Run test'));
  expect((await screen.findByRole('alert')).textContent).toContain('changed');
  expect(onRun).not.toHaveBeenCalled();
  await waitFor(()=>expect(screen.getByText(/System A/).textContent).toContain('Revision 4'));
  expect(screen.getByLabelText('Test steps').value).toBe('New saved');
});

test('the demo page is read-only and runs through the demo path',async()=>{
  const {seen,onRun}=casePage({demo:true});
  await screen.findByText('Check the first system');
  expect(screen.queryByLabelText('Test steps')).toBeNull();
  expect(screen.queryByText('Save')).toBeNull();
  fireEvent.click(screen.getByText('Run test'));
  await waitFor(()=>expect(onRun).toHaveBeenCalled());
  expect(seen.some(c=>c.url==='/test-cases/compile-text')).toBe(true);
  expect(seen.some(c=>c.url.endsWith('/prepare'))).toBe(false);
});

test('the row toggle is a native control and is not nested with Run',async()=>{
  await openMixed();
  const toggle=screen.getByLabelText('Collapse Case one');
  expect(toggle.tagName).toBe('BUTTON');
  expect(toggle.contains(screen.getByLabelText('Run Case one'))).toBe(false);
  expect(toggle.contains(screen.getByText('Case one'))).toBe(true);
  fireEvent.click(screen.getByText('Case one'));
  expect(screen.getByLabelText('Expand Case one').getAttribute('aria-expanded')).toBe('false');
});

test('a case first seen finished shows no invented duration',async()=>{
  await openMixed();
  fireEvent.click(screen.getByLabelText('Run all tests in Mixed'));
  await screen.findByText('Suite execution completed');
  expect(screen.queryByText(/0\.0 s/)).toBeNull();
});

test('the count pill keeps the white number readable',()=>{
  expect(fs.readFileSync('index.html','utf8')).toMatch(/\.pill-on \{[^}]*background:rgba\(0,0,0,\.22\)/);
});

test('the shell scopes its primary button so other pages keep theirs',()=>{
  const css=fs.readFileSync('index.html','utf8');
  expect(css.slice(css.indexOf('REQ-610'))).not.toMatch(/\.btn-primary/);
  expect(css).toMatch(/body\.embed \.app-body:not\(\.on-tree\)/);
});

test('more than eight steps show eight and expand in place',async()=>{
  cases[0]={...cases[0],steps:Array.from({length:13},(_,i)=>({description:'Step '+(i+1)}))};
  await openMixed();
  expect(screen.queryByText('Step 9')).toBeNull();
  fireEvent.click(screen.getByText('Show all 13 steps'));
  expect(screen.getByText('Step 13')).toBeDefined();
  expect(screen.queryByText('Show all 13 steps')).toBeNull();
});

test('the header and footer share one column and the footer has no top border',()=>{
  const css=fs.readFileSync('index.html','utf8');
  expect(css).toMatch(/\.tr-inner \{[^}]*max-width:1024px/);
  expect(css).not.toMatch(/\.tr-footer \{[^}]*border-top/);
});

test('a test still being prepared counts as a run, without an evidence button',async()=>{
  const req=(url,opts={})=>{
    if(url==='/folder-runs/job') return response(200,{id:'job',status:'running',summary:{},cases:[{id:'c1',title:'Case one',application_name:'A',version:1,status:'running',run_id:null,reason:''}]});
    return request(url,opts);
  };
  await openMixed({request:vi.fn(req)});
  fireEvent.click(screen.getByLabelText('Run all tests in Mixed'));
  await screen.findByText('Last result');
  expect(screen.queryByText(/Not run yet/)).toBeNull();
  expect(screen.queryByText('Evidence report')).toBeNull();
});

test('an unknown result reads Not run with dashes and no Report',async()=>{
  await openMixed();
  expect(screen.getAllByText('Not run').length).toBeGreaterThan(0);
  expect(screen.queryByText('Report')).toBeNull();
  expect(screen.queryByText('Evidence report')).toBeNull();
  expect(screen.getByText('Not run yet — run the test to collect a result and evidence.')).toBeDefined();
  expect(screen.queryByText('Last result')).toBeNull();
  expect(screen.getByText('Open test case').className).toContain('btn-outline');
});

test('a row Run starts that case and does not toggle the row',async()=>{
  const onRunCase=vi.fn();
  await openMixed({onRunCase});
  fireEvent.click(screen.getByLabelText('Run Case one'));
  expect(onRunCase.mock.calls[0][0].id).toBe('c1');
  expect(onRunCase.mock.calls[0][1]).toEqual(['Mixed']);
  expect(screen.getByLabelText('Collapse Case one')).toBeDefined();
});

test('Run all tests runs the top-level suites one after another and stops when one is refused',async()=>{
  folders=[{id:'f1',name:'Mixed',parent_id:null,test_count:1},{id:'f3',name:'Archive',parent_id:null,test_count:1},{id:'f4',name:'Zed',parent_id:null,test_count:1}];
  let n=0;
  const req=(url,opts={})=>{
    if(url.endsWith('/run')){calls.push({url,method:'POST'});n+=1;return n===3?response(409,{detail:'in use'}):response(200,{id:'job'+n,status:'pending',cases:[],summary:{}});}
    if(url.startsWith('/folder-runs/')) return response(200,{id:url.split('/')[2],status:'completed',cases:[],summary:{}});
    return request(url,opts);
  };
  render(<FolderPanel request={vi.fn(req)} report={vi.fn()} demo={false} onOpenCase={vi.fn()} onSystems={vi.fn()} onRunCase={vi.fn()}/>);
  await screen.findByLabelText('Run all tests in Mixed');
  fireEvent.click(screen.getByText('Run all tests'));
  await screen.findByRole('status');
  expect(calls.filter(c=>c.url.endsWith('/run')).map(c=>c.url)).toEqual(['/folders/f3/run','/folders/f1/run','/folders/f4/run']);
  await new Promise(r=>setTimeout(r,30));
  expect(calls.filter(c=>c.url.endsWith('/run'))).toHaveLength(3);
});

test('a row Run on the case page runs once and is consumed',async()=>{
  const onAutoRan=vi.fn();
  const {onRun}=casePage({autoRun:{own:false},onAutoRan});
  await waitFor(()=>expect(onRun).toHaveBeenCalledTimes(1));
  expect(onAutoRan).toHaveBeenCalledTimes(1);
});

test('failed loading is visible instead of an empty successful view',async()=>{
  render(<FolderPanel request={()=>response(503,{detail:'Service unavailable'})} demo={false}/>);
  expect((await screen.findByRole('alert')).textContent).toContain('Service unavailable');
});

// REQ-481 clause 8: each test row shows its newest stored run after a reload
const worded = d => d.status === 'running' ? 'running' : d.results.every(r => r.status === 'passed') ? 'passed' : 'failed';
function withStored(run, status=200) {
  cases[0] = { ...cases[0], latest_run:'run-9' };
  return vi.fn((url,opts={}) => {
    if (url==='/runs/run-9') { calls.push({url,method:'GET',headers:opts.headers}); return response(status, run); }
    return request(url,opts);
  });
}

test('a test case with a stored run shows that result after a reload, with its report',async()=>{
  const req = withStored({ run_id:'run-9', status:'completed', results:[{status:'passed'}], started_at:1000, finished_at:1012.5 });
  await openMixed({ request:req, outcome:worded });
  await screen.findByText('Last result');
  expect(screen.getAllByText('Passed').length).toBeGreaterThan(0);
  expect(screen.queryByText(/Not run yet/)).toBeNull();
  expect(screen.getByText('12.5 s')).toBeDefined();
  expect(screen.getByText('Report')).toBeDefined();
  expect(screen.getByText('Evidence report')).toBeDefined();
  const asked = calls.filter(c => c.url==='/runs/run-9');
  expect(asked.length).toBe(1);                                         // read once, not followed
  expect(asked[0].headers['X-TestRobin-Background']).toBe('1');         // REQ-594: reading a result is not use
});

test('a stored run that cannot be read is said so, never shown as Not run',async()=>{
  const req = withStored({ error:'TestRobin could not read this evidence.' }, 500);
  await openMixed({ request:req, outcome:worded });
  await screen.findByText("This test's latest result could not be read. Reload the page to try again.");
  expect(screen.queryByText(/Not run yet/)).toBeNull();
  expect(screen.getAllByText('Inconclusive').length).toBeGreaterThan(0);
});

test('an answer for another run is not taken as this test\'s result',async()=>{
  const req = withStored({ run_id:'someone-else', status:'completed', results:[{status:'passed'}] });
  await openMixed({ request:req, outcome:worded });
  await screen.findByText("This test's latest result could not be read. Reload the page to try again.");
  expect(screen.queryByText('Passed')).toBeNull();
});

test('a run this visit starts after the listing was read is shown instead of the stored one',async()=>{
  const req = withStored({ run_id:'run-9', status:'completed', results:[{status:'passed'}], started_at:1000, finished_at:1012.5 });
  const props = { request:req, report:vi.fn(), demo:false, onOpenCase:vi.fn(), onSystems:vi.fn(), outcome:worded };
  const view = render(<FolderPanel {...props}/>);
  fireEvent.click(await screen.findByRole('button',{name:/^Mixed/}));
  await screen.findByText('Case one');
  await screen.findAllByText('Passed');                                  // the stored run shows
  view.rerender(<FolderPanel {...props} caseResults={{ c1:{ status:'failed', run_id:'run-now', order:3, started:1, finished:2 } }}/>);
  await screen.findAllByText('Failed');                                  // then this visit runs the case: that is newer
  expect(screen.queryByText('Passed')).toBeNull();
});

// The newest run wins, wherever it was started
test('a stored run the listing names after this visit ran the case is shown instead of this visit\'s older run',async()=>{
  const req = withStored({ run_id:'run-9', status:'completed', results:[{status:'passed'}], started_at:1000, finished_at:1012.5 });
  await openMixed({ request:req, outcome:worded, caseResults:{ c1:{ status:'failed', run_id:'run-earlier', order:3, started:1, finished:2 } } });
  await screen.findAllByText('Passed');                                  // another tab or person ran it since: the listing says so
  expect(screen.queryByText('Failed')).toBeNull();
});

test('the same run seen live in this visit is not replaced by its stored reading',async()=>{
  const req = withStored({ run_id:'run-9', status:'running', results:[], started_at:1000 });
  await openMixed({ request:req, outcome:worded, caseResults:{ c1:{ status:'failed', run_id:'run-9', order:3, started:1, finished:2 } } });
  await waitFor(() => expect(calls.some(c => c.url==='/runs/run-9')).toBe(true));
  await screen.findAllByText('Failed');
});

// Only the run the newest listing names may speak for a case
function deferred() { let done; const promise = new Promise(r => { done = r; }); return { promise, done }; }
function twoListings() {
  const old = deferred();
  const req = vi.fn((url,opts={}) => {
    if (url==='/runs/run-old') return old.promise;
    if (url==='/runs/run-new') return response(200,{ run_id:'run-new', status:'completed', results:[{status:'passed'}], started_at:2000, finished_at:2003 });
    return request(url,opts);
  });
  return { req, old };
}
async function reopenWithNewer(req) {
  cases[0] = { ...cases[0], latest_run:'run-old' };
  render(<FolderPanel request={req} report={vi.fn()} demo={false} onOpenCase={vi.fn()} onSystems={vi.fn()} outcome={worded}/>);
  fireEvent.click(await screen.findByRole('button',{name:/^Mixed/}));
  await screen.findByText('Case one');
  cases[0] = { ...cases[0], latest_run:'run-new' };                      // someone ran it again
  fireEvent.click(screen.getByRole('button',{name:/^Mixed/}));           // close,
  fireEvent.click(screen.getByRole('button',{name:/^Mixed/}));           // and open again: a new listing
  await screen.findAllByText('Passed');
}

test('a late answer for a run the listing no longer names does not replace the newer result',async()=>{
  const { req, old } = twoListings();
  await reopenWithNewer(req);
  old.done({ ok:true, status:200, json:()=>Promise.resolve({ run_id:'run-old', status:'completed', results:[{status:'failed'}] }) });
  await new Promise(r => setTimeout(r, 20));
  expect(screen.getAllByText('Passed').length).toBeGreaterThan(0);
  expect(screen.queryByText('Failed')).toBeNull();
});

test('a late error for a run the listing no longer names does not make the newer result unreadable',async()=>{
  const { req, old } = twoListings();
  await reopenWithNewer(req);
  old.done({ ok:false, status:500, json:()=>Promise.resolve({ error:'TestRobin could not read this evidence.' }) });
  await new Promise(r => setTimeout(r, 20));
  expect(screen.getAllByText('Passed').length).toBeGreaterThan(0);
  expect(screen.queryByText(/could not be read/)).toBeNull();
});

test('a re-read scheduled for a run the listing no longer names is dropped',async()=>{
  vi.useFakeTimers({ shouldAdvanceTime:true });
  try {
    cases[0] = { ...cases[0], latest_run:'run-old' };
    const asked = [];
    const req = vi.fn((url,opts={}) => {
      if (url.startsWith('/runs/')) asked.push(url);
      if (url==='/runs/run-old') return response(200,{ run_id:'run-old', status:'running', results:[], started_at:1000 });
      if (url==='/runs/run-new') return response(200,{ run_id:'run-new', status:'completed', results:[{status:'passed'}], started_at:2000, finished_at:2003 });
      return request(url,opts);
    });
    render(<FolderPanel request={req} report={vi.fn()} demo={false} onOpenCase={vi.fn()} onSystems={vi.fn()} outcome={worded}/>);
    fireEvent.click(await screen.findByRole('button',{name:/^Mixed/}));
    await screen.findByText('Case one');
    await waitFor(() => expect(asked).toEqual(['/runs/run-old']));       // its re-read is scheduled for 5 s on
    cases[0] = { ...cases[0], latest_run:'run-new' };
    fireEvent.click(screen.getByRole('button',{name:/^Mixed/}));
    fireEvent.click(screen.getByRole('button',{name:/^Mixed/}));
    await screen.findAllByText('Passed');
    await vi.advanceTimersByTimeAsync(11000);
    expect(asked.filter(u => u==='/runs/run-old').length).toBe(1);       // the old run is never read again
    expect(screen.getAllByText('Passed').length).toBeGreaterThan(0);
  } finally { vi.useRealTimers(); }
});

// A newer listing supersedes an older read also when both name the SAME run
async function reopenSameRun(late) {
  cases[0] = { ...cases[0], latest_run:'run-9' };
  const first = deferred(); const asked = [];
  const req = vi.fn((url,opts={}) => {
    if (url==='/runs/run-9') { asked.push(url); return asked.length===1 ? first.promise
      : response(200,{ run_id:'run-9', status:'completed', results:[{status:'passed'}], started_at:2000, finished_at:2003 }); }
    return request(url,opts);
  });
  render(<FolderPanel request={req} report={vi.fn()} demo={false} onOpenCase={vi.fn()} onSystems={vi.fn()} outcome={worded}/>);
  fireEvent.click(await screen.findByRole('button',{name:/^Mixed/}));
  await screen.findByText('Case one');
  fireEvent.click(screen.getByRole('button',{name:/^Mixed/}));           // close,
  fireEvent.click(screen.getByRole('button',{name:/^Mixed/}));           // and open again: a new listing, the same run
  await screen.findAllByText('Passed');
  first.done(late);                                                      // only now the first read answers
  await new Promise(r => setTimeout(r, 20));
  return asked;
}

test('an older read of the same run that answers late as running does not undo its completed result or poll again',async()=>{
  vi.useFakeTimers({ shouldAdvanceTime:true });
  try {
    const asked = await reopenSameRun({ ok:true, status:200, json:()=>Promise.resolve({ run_id:'run-9', status:'running', results:[], started_at:2000 }) });
    expect(screen.getAllByText('Passed').length).toBeGreaterThan(0);
    expect(screen.queryByText('Running')).toBeNull();
    await vi.advanceTimersByTimeAsync(11000);
    expect(asked.length).toBe(2);                                        // the superseded read schedules nothing
  } finally { vi.useRealTimers(); }
});

test('an older read of the same run that fails late does not make its completed result unreadable',async()=>{
  await reopenSameRun({ ok:false, status:500, json:()=>Promise.resolve({ error:'TestRobin could not read this evidence.' }) });
  expect(screen.getAllByText('Passed').length).toBeGreaterThan(0);
  expect(screen.queryByText(/could not be read/)).toBeNull();
});

test('a test case with no stored run asks for nothing and reads Not run',async()=>{
  const req = vi.fn(request);
  await openMixed({ request:req, outcome:worded });
  expect(calls.some(c => c.url.startsWith('/runs/'))).toBe(false);
  expect(screen.getByText('Not run yet — run the test to collect a result and evidence.')).toBeDefined();
});

test('without the property the page\'s own outcome rule words the stored run, and with no rule at all it is unreadable',async()=>{
  const run = { run_id:'run-9', status:'completed', results:[{status:'passed'}], started_at:1000, finished_at:1012.5 };
  globalThis.runOutcome = worded;
  try {
    await openMixed({ request:withStored(run) });
    await screen.findByText('Last result');
    expect(screen.getAllByText('Passed').length).toBeGreaterThan(0);
  } finally { delete globalThis.runOutcome; }
  cleanup();
  await openMixed({ request:withStored(run) });
  await screen.findByText("This test's latest result could not be read. Reload the page to try again.");
  expect(screen.queryByText(/Not run yet/)).toBeNull();
});
